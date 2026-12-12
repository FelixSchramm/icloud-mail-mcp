"""Drafts, scheduled sending and the background scheduler."""

import base64
import datetime as dt
import json
import smtplib
import threading
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import pytest

import server
from server import ToolError

BERLIN = ZoneInfo("Europe/Berlin")
UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


async def call(client, name, args=None):
    """Call a tool and decode its result.

    :param client: Connected MCP client.
    :param name: Tool name.
    :param args: Tool arguments.
    :return: ``(is_error, payload)``; payload is parsed JSON or text.
    """
    result = await client.call_tool(name, args or {})
    if result.structured_content is not None and not result.is_error:
        data = result.structured_content
        return False, data.get("result", data)
    text = result.content[0].text
    try:
        return result.is_error, json.loads(text)
    except ValueError:
        return result.is_error, text


def stored(box, folder):
    """Return the parsed mails of a fake folder.

    :param box: Fake mailbox.
    :param folder: Folder name.
    :return: List of fake messages.
    """
    return list(box.mails.get(folder, []))


def add_scheduled(
    box, when, subject="Geplant", bcc=None, flags=("\\Seen",), extra=None
):
    """Put a scheduled mail into the schedule folder.

    :param box: Fake mailbox.
    :param when: Send time (aware datetime).
    :param subject: Subject line.
    :param bcc: Optional Bcc header.
    :param flags: IMAP flags.
    :param extra: More headers as a dict.
    :return: uid of the stored mail.
    """
    if server.SCHEDULE_FOLDER not in box.mails:
        box.folder.create(server.SCHEDULE_FOLDER)
    em = EmailMessage()
    em["From"] = "Test Person <test@icloud.com>"
    em["To"] = "bob@example.com"
    if bcc:
        em["Bcc"] = bcc
    em["Subject"] = subject
    em["Date"] = "Sat, 12 Dec 2026 10:00:00 +0100"
    em["Message-ID"] = "<plan@icloud.com>"
    em[server.H_SCHEDULED] = when.isoformat()
    for k, v in (extra or {}).items():
        em[k] = v
    em.set_content("Hallo")
    _, dat = box.append(
        em.as_bytes(), server.SCHEDULE_FOLDER, flag_set=list(flags)
    )
    return str(box.next_uid)


@pytest.fixture
def failing_smtp(monkeypatch):
    """SMTP that always fails on sending.

    :param monkeypatch: pytest fixture.
    :return: List that counts attempts.
    """
    tries = []

    class BrokenSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self, **kwargs):
            pass

        def login(self, user, password):
            pass

        def send_message(self, msg):
            tries.append(msg)
            raise smtplib.SMTPServerDisconnected("weg")

    monkeypatch.setattr(server.smtplib, "SMTP", BrokenSMTP)
    return tries


# --- create_draft -----------------------------------------------------------


@pytest.mark.anyio
async def test_create_draft_stores_without_sending(client, box, smtp):
    r"""The draft lands in Drafts with \Draft, nothing is sent."""
    attachment = {
        "filename": "a.pdf",
        "content_base64": base64.b64encode(b"%PDF").decode(),
        "content_type": "application/pdf",
    }
    is_error, data = await call(
        client,
        "create_draft",
        {
            "to": ["bob@example.com"],
            "cc": ["carol@example.com"],
            "bcc": ["dave@example.com"],
            "subject": "Entwurf",
            "body": "Hallo",
            "attachments": [attachment],
        },
    )
    assert not is_error, data
    assert smtp == []
    assert data["ordner"] == "Drafts"
    assert data["uid"] == str(box.next_uid)
    assert data["anhaenge"] == 1
    (draft,) = stored(box, "Drafts")
    assert set(draft.flags) == {"\\Draft", "\\Seen"}
    assert draft.subject == "Entwurf"
    assert "dave@example.com" in draft.bcc
    assert [a.filename for a in draft.attachments] == ["a.pdf"]


@pytest.mark.anyio
async def test_create_draft_uses_special_use_folder(client, box, smtp):
    r"""A folder flagged \Drafts wins over the name fallback."""
    box.folders.append(("Entwürfe", ("\\Drafts",)))
    box.mails["Entwürfe"] = []
    is_error, data = await call(
        client,
        "create_draft",
        {"to": ["bob@example.com"], "subject": "x", "body": "y"},
    )
    assert not is_error, data
    assert data["ordner"] == "Entwürfe"
    assert len(stored(box, "Entwürfe")) == 1
    assert stored(box, "Drafts") == []


@pytest.mark.anyio
async def test_create_draft_without_drafts_folder(client, box, smtp):
    """Without any drafts folder the tool explains the problem."""
    box.folders = [f for f in box.folders if f[0] != "Drafts"]
    is_error, text = await call(
        client,
        "create_draft",
        {"to": ["bob@example.com"], "subject": "x", "body": "y"},
    )
    assert is_error
    assert "Kein Entwurfsordner" in text
    assert box.appended == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"to": ["kaputt"]}, "Kein gültiger Empfänger"),
        (
            {
                "to": ["bob@example.com"],
                "attachments": [
                    {"filename": "a.txt", "content_base64": "%%%"}
                ],
            },
            "ungültiges Base64",
        ),
    ],
)
async def test_create_draft_rejects_bad_input(
    client, box, smtp, args, message
):
    """Bad recipients or Base64 stop before anything is stored.

    :param client: Connected MCP client.
    :param box: Fake mailbox.
    :param smtp: Fake SMTP.
    :param args: Tool arguments without subject and body.
    :param message: Expected part of the error.
    """
    is_error, text = await call(
        client, "create_draft", {"subject": "x", "body": "y", **args}
    )
    assert is_error
    assert message in text
    assert box.appended == []


# --- time parsing ---------------------------------------------------------


@pytest.mark.parametrize(
    ("send_at", "tz", "expected"),
    [
        ("2026-12-14T08:00", "Europe/Berlin", "2026-12-14T07:00:00+00:00"),
        ("2027-03-01T08:00", "Europe/Berlin", "2027-03-01T07:00:00+00:00"),
        ("2026-12-14T14:00", "Asia/Bangkok", "2026-12-14T07:00:00+00:00"),
        (
            "2026-12-14T08:00+01:00",
            "Asia/Bangkok",
            "2026-12-14T07:00:00+00:00",
        ),
    ],
)
def test_parse_send_at(send_at, tz, expected):
    """Local times use the zone, times with offset ignore it.

    :param send_at: Input.
    :param tz: Time zone argument.
    :param expected: UTC result.
    """
    now = dt.datetime(2026, 12, 12, tzinfo=UTC)
    assert server._parse_send_at(send_at, tz, now).isoformat() == expected


def test_parse_send_at_summer_time():
    """In summer Berlin is two hours ahead of UTC."""
    now = dt.datetime(2027, 6, 1, tzinfo=UTC)
    when = server._parse_send_at("2027-07-01T08:00", "Europe/Berlin", now)
    assert when.isoformat() == "2027-07-01T06:00:00+00:00"


@pytest.mark.parametrize(
    ("send_at", "tz", "message"),
    [
        ("2026-12-11T08:00", "Europe/Berlin", "Vergangenheit"),
        ("2027-06-01T08:00", "Europe/Berlin", "90 Tage"),
        ("morgen früh", "Europe/Berlin", "kein gültiger Zeitpunkt"),
        ("2026-12-14T08:00", "Mars/Olympus", "Unbekannte Zeitzone"),
    ],
)
def test_parse_send_at_rejects(send_at, tz, message):
    """Past, far future, nonsense and unknown zones are refused.

    :param send_at: Input.
    :param tz: Time zone argument.
    :param message: Expected part of the error.
    """
    with pytest.raises(ToolError, match=message):
        server._parse_send_at(send_at, tz, NOW)


def test_fmt_local_uses_berlin():
    """Times are shown in the configured zone."""
    when = dt.datetime(2026, 12, 14, 7, 0, tzinfo=UTC)
    assert server._fmt_local(when) == "14.12.2026 08:00 (Europe/Berlin)"


# --- schedule_email / list_scheduled / cancel_scheduled ---------------------


def future_local(days=2, hour=8):
    """Return a local Berlin time in the near future as ISO text.

    :param days: Days from today.
    :param hour: Hour of day.
    :return: ``(iso_without_offset, aware_utc_datetime)``.
    """
    base = dt.datetime.now(BERLIN) + dt.timedelta(days=days)
    local = base.replace(hour=hour, minute=0, second=0, microsecond=0)
    return local.strftime("%Y-%m-%dT%H:%M"), local.astimezone(UTC)


@pytest.mark.anyio
async def test_schedule_email_stores_in_schedule_folder(client, box, smtp):
    """The mail is stored with its UTC send time and not sent yet."""
    send_at, when = future_local()
    is_error, data = await call(
        client,
        "schedule_email",
        {
            "to": ["bob@example.com"],
            "bcc": ["dave@example.com"],
            "subject": "Später",
            "body": "Hallo",
            "send_at": send_at,
        },
    )
    assert not is_error, data
    assert smtp == []
    assert (server.SCHEDULE_FOLDER, ()) in box.folders
    assert data["versand_utc"] == when.isoformat()
    assert "(Europe/Berlin)" in data["versand_um"]
    (mail,) = stored(box, server.SCHEDULE_FOLDER)
    assert mail.headers["x-scheduled-at"] == (when.isoformat(),)
    assert "dave@example.com" in mail.bcc
    assert "\\Flagged" not in mail.flags


@pytest.mark.anyio
async def test_schedule_email_rejects_past(client, box, smtp):
    """A time in the past is refused and nothing is stored."""
    is_error, text = await call(
        client,
        "schedule_email",
        {
            "to": ["bob@example.com"],
            "subject": "x",
            "body": "y",
            "send_at": "2020-01-01T08:00",
        },
    )
    assert is_error
    assert "Vergangenheit" in text
    assert box.appended == []


@pytest.mark.anyio
async def test_list_scheduled(client, box):
    """Scheduled mails come back sorted with a status."""
    add_scheduled(box, NOW + dt.timedelta(days=2), subject="später")
    add_scheduled(box, NOW + dt.timedelta(days=1), subject="früher")
    add_scheduled(
        box,
        NOW + dt.timedelta(days=3),
        subject="pausiert",
        flags=("\\Seen", "\\Flagged"),
    )
    add_scheduled(
        box,
        NOW + dt.timedelta(days=4),
        subject="wackelig",
        extra={server.H_ATTEMPTS: "2"},
    )
    is_error, data = await call(client, "list_scheduled")
    assert not is_error, data
    assert [m["betreff"] for m in data] == [
        "früher",
        "später",
        "pausiert",
        "wackelig",
    ]
    status = {m["betreff"]: m["status"] for m in data}
    assert status["früher"] == "geplant"
    assert status["pausiert"].startswith("angehalten")
    assert status["wackelig"].startswith("erneuter Versuch")
    assert all(kw.get("mark_seen") is False for kw in box.fetch_kwargs)


@pytest.mark.anyio
async def test_list_scheduled_without_folder(client, box):
    """No schedule folder simply means no scheduled mails."""
    is_error, data = await call(client, "list_scheduled")
    assert not is_error
    assert data == []


@pytest.mark.anyio
async def test_cancel_scheduled_moves_to_drafts(client, box):
    """Cancelled mails are kept as drafts, not deleted."""
    uid = add_scheduled(box, NOW + dt.timedelta(days=1))
    is_error, data = await call(client, "cancel_scheduled", {"uids": [uid]})
    assert not is_error, data
    assert stored(box, server.SCHEDULE_FOLDER) == []
    assert len(stored(box, "Drafts")) == 1
    assert data["mails"][0]["neue_uid"] == str(int(uid) + 100)
    assert data["noch_geplant"] == []


@pytest.mark.anyio
async def test_cancel_scheduled_unknown_uid(client, box):
    """Unknown uids change nothing."""
    add_scheduled(box, NOW + dt.timedelta(days=1))
    is_error, text = await call(client, "cancel_scheduled", {"uids": ["7"]})
    assert is_error
    assert "Nichts geändert" in text
    assert len(stored(box, server.SCHEDULE_FOLDER)) == 1


# --- background sending -----------------------------------------------------


def test_process_due_sends_once(box, smtp):
    """A due mail is sent exactly once and removed from the folder."""
    add_scheduled(box, NOW - dt.timedelta(minutes=1), bcc="dave@example.com")
    stats = server._process_due(NOW)
    assert stats == {"gesendet": 1, "erneut_geplant": 0, "aufgegeben": 0}
    (out,) = smtp
    assert out[server.H_SCHEDULED] is None
    assert out["Date"] != "Sat, 12 Dec 2026 10:00:00 +0100"
    assert out["Bcc"] == "dave@example.com"  # smtplib takes it from here
    assert stored(box, server.SCHEDULE_FOLDER) == []
    (copy,) = stored(box, "Sent Messages")
    assert not copy.bcc
    assert "x-scheduled-at" not in copy.headers
    assert server._process_due(NOW + dt.timedelta(hours=1))["gesendet"] == 0
    assert len(smtp) == 1


def test_process_due_waits_for_time(box, smtp):
    """Mails whose time has not come stay untouched."""
    add_scheduled(box, NOW + dt.timedelta(minutes=1))
    assert server._process_due(NOW)["gesendet"] == 0
    assert smtp == []
    assert len(stored(box, server.SCHEDULE_FOLDER)) == 1


def test_process_due_skips_flagged(box, smtp):
    """A flagged mail is paused and never sent."""
    add_scheduled(
        box, NOW - dt.timedelta(minutes=1), flags=("\\Seen", "\\Flagged")
    )
    assert server._process_due(NOW)["gesendet"] == 0
    assert smtp == []


def test_process_due_without_folder(box, smtp):
    """Without a schedule folder nothing happens."""
    assert server._process_due(NOW) == {
        "gesendet": 0,
        "erneut_geplant": 0,
        "aufgegeben": 0,
    }


def test_process_due_retries_later(box, failing_smtp):
    """An SMTP error schedules a retry instead of losing the mail."""
    add_scheduled(box, NOW - dt.timedelta(minutes=1))
    stats = server._process_due(NOW)
    assert stats["erneut_geplant"] == 1
    (mail,) = stored(box, server.SCHEDULE_FOLDER)
    assert mail.headers["x-schedule-attempts"] == ("1",)
    assert "\\Flagged" not in mail.flags
    assert server._process_due(NOW + dt.timedelta(minutes=5)) == {
        "gesendet": 0,
        "erneut_geplant": 0,
        "aufgegeben": 0,
    }
    later = NOW + dt.timedelta(minutes=server.RETRY_MINUTES + 1)
    assert server._process_due(later)["erneut_geplant"] == 1
    assert len(failing_smtp) == 2


def test_process_due_gives_up(box, failing_smtp):
    """After the last attempt the mail stays flagged and is not retried."""
    add_scheduled(
        box,
        NOW - dt.timedelta(minutes=1),
        extra={server.H_ATTEMPTS: str(server.MAX_SEND_ATTEMPTS - 1)},
    )
    assert server._process_due(NOW)["aufgegeben"] == 1
    (mail,) = stored(box, server.SCHEDULE_FOLDER)
    assert "\\Flagged" in mail.flags
    server._process_due(NOW + dt.timedelta(days=1))
    assert len(failing_smtp) == 1


def test_no_second_send_after_crash(box, smtp, monkeypatch):
    """If removal fails after sending, the flag prevents a second send."""
    add_scheduled(box, NOW - dt.timedelta(minutes=1))

    def broken(mb, uids):
        raise RuntimeError("Absturz")

    original = server._uid_expunge
    monkeypatch.setattr(server, "_uid_expunge", broken)
    server._process_due(NOW)
    monkeypatch.setattr(server, "_uid_expunge", original)
    server._process_due(NOW + dt.timedelta(hours=1))
    assert len(smtp) == 1
    (mail,) = stored(box, server.SCHEDULE_FOLDER)
    assert "\\Flagged" in mail.flags


def test_scheduler_loop_survives_errors(monkeypatch):
    """The loop keeps running after a failed pass and stops on request."""
    calls = []
    stop = threading.Event()

    def fake_process():
        calls.append(1)
        if len(calls) == 1:
            raise OSError("kein Netz")
        if len(calls) >= 3:
            stop.set()
        return {"gesendet": 0}

    monkeypatch.setattr(server, "_process_due", fake_process)
    server._scheduler_loop(stop, interval=0.001, first_delay=0)
    assert len(calls) == 3


def test_start_scheduler_runs_in_background(monkeypatch):
    """The scheduler runs as a daemon thread that can be stopped."""
    ran = threading.Event()

    def fake_process():
        ran.set()
        return {}

    monkeypatch.setattr(server, "_process_due", fake_process)
    monkeypatch.setattr(
        server,
        "_scheduler_loop",
        lambda stop, interval: (fake_process(), stop.wait(5)),
    )
    thread, stop = server.start_scheduler(interval=0.01)
    assert thread.daemon
    assert ran.wait(2)
    stop.set()
    thread.join(2)
    assert not thread.is_alive()

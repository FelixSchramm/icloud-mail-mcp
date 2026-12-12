"""Drafts, scheduled sending and the background scheduler."""

import base64
import datetime as dt
import json
import smtplib
import threading
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import pytest
from conftest import make_msg
from imap_tools import MailboxLoginError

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
    box,
    when,
    subject="Geplant",
    bcc=None,
    flags=("\\Seen",),
    extra=None,
    sender="Test Person <test@icloud.com>",
    signed=True,
    tamper=False,
    folder=None,
):
    """Put a scheduled mail into the schedule folder.

    :param box: Fake mailbox.
    :param when: Send time (aware datetime).
    :param subject: Subject line.
    :param bcc: Optional Bcc header.
    :param flags: IMAP flags.
    :param extra: More headers as a dict.
    :param sender: From header.
    :param signed: Add a valid signature like ``schedule_email`` does.
    :param tamper: Change the subject after signing.
    :param folder: Target folder, default ``SCHEDULE_FOLDER``.
    :return: uid of the stored mail.
    """
    folder = folder or server.SCHEDULE_FOLDER
    if folder not in box.mails:
        box.folder.create(folder)
    em = EmailMessage()
    em["From"] = sender
    em["To"] = "bob@example.com"
    if bcc:
        em["Bcc"] = bcc
    em["Subject"] = subject
    em["Date"] = "Sat, 12 Dec 2026 10:00:00 +0100"
    em["Message-ID"] = "<plan@icloud.com>"
    em[server.H_SCHEDULED] = when.isoformat()
    em.set_content("Hallo")
    if signed:
        em[server.H_SIGNATURE] = server._signature(em)
    if tamper:
        del em["Subject"]
        em["Subject"] = subject + " (geändert)"
    for k, v in (extra or {}).items():
        em[k] = v
    box.append(em.as_bytes(), folder, flag_set=list(flags))
    return str(box.next_uid)


def zero(**changes):
    """Return scheduler counters with some values set.

    :param changes: Counters to set.
    :return: Full counter dict.
    """
    stats = server._new_stats()
    stats.update(changes)
    return stats


def notices(box):
    """Return the subjects of notice mails in INBOX.

    :param box: Fake mailbox.
    :return: Subjects.
    """
    return [m.subject for m in stored(box, "INBOX")]


@pytest.fixture
def failing_smtp(smtp):
    """SMTP that fails before any mail data is sent (certain failure).

    :param smtp: Fake SMTP fixture.
    :return: The fake's sent list (stays empty).
    """
    smtp.fake.fail_on = "starttls"
    smtp.fake.error = smtplib.SMTPServerDisconnected("weg")
    return smtp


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
        ("2026-12-14", "Europe/Berlin", "keine Uhrzeit"),
        ("2027-03-28T02:30", "Europe/Berlin", "Zeitumstellung"),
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
async def test_schedule_email_other_time_zone(client, box, smtp):
    """A time given for another zone is also shown in that zone."""
    base = dt.datetime.now(ZoneInfo("Asia/Bangkok")) + dt.timedelta(days=2)
    send_at = base.replace(hour=14, minute=0).strftime("%Y-%m-%dT%H:%M")
    is_error, data = await call(
        client,
        "schedule_email",
        {
            "to": ["bob@example.com"],
            "subject": "x",
            "body": "y",
            "send_at": send_at,
            "timezone": "Asia/Bangkok",
        },
    )
    assert not is_error, data
    assert data["versand_in_angegebener_zeitzone"].endswith(
        "14:00 (Asia/Bangkok)"
    )
    assert data["versand_um"].endswith("(Europe/Berlin)")


@pytest.mark.anyio
async def test_scheduled_mail_is_signed_and_sendable(client, box, smtp):
    """A mail from schedule_email passes the scheduler's checks."""
    send_at, when = future_local()
    is_error, data = await call(
        client,
        "schedule_email",
        {
            "to": [
                f"Empfänger Nummer {i} <empfaenger{i}@example.com>"
                for i in range(6)
            ],
            "cc": ["Jörg Übermaß <joerg@example.com>"],
            "subject": "Mietanpassung für die Praxis – März 2027 " * 3,
            "body": "Hallo Jörg,\nFrom Berlin mit Grüßen\n",
            "send_at": send_at,
        },
    )
    assert not is_error, data
    stats = server._process_due(when + dt.timedelta(minutes=1))
    assert stats == zero(gesendet=1)
    assert smtp[0]["Subject"].startswith("Mietanpassung für die Praxis")
    assert len(smtp[0].rcpts) == 7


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
    assert "ohne Signatur" not in status["früher"]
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
    (draft,) = stored(box, "Drafts")
    assert "\\Draft" in draft.flags
    assert not any(h.startswith("x-schedul") for h in draft.headers)
    assert data["mails"][0]["neue_uid"] == draft.uid
    assert data["noch_geplant"] == []
    # Zurückschieben in "Geplant" führt nicht zum Versand.
    box.add(server.SCHEDULE_FOLDER, draft)
    assert server._process_due(NOW + dt.timedelta(days=2)) == zero()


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
    assert server._process_due(NOW) == zero(gesendet=1)
    (out,) = smtp
    for name in server.SCHEDULE_HEADERS:
        assert out[name] is None
    assert out["Bcc"] is None
    assert "dave@example.com" in out.rcpts
    assert out["Date"] != "Sat, 12 Dec 2026 10:00:00 +0100"
    assert stored(box, server.SCHEDULE_FOLDER) == []
    (copy,) = stored(box, "Sent Messages")
    assert not copy.bcc
    assert "x-scheduled-at" not in copy.headers
    assert server._process_due(NOW + dt.timedelta(hours=1)) == zero()
    assert len(smtp) == 1


def test_process_due_waits_for_time(box, smtp):
    """Mails whose time has not come stay untouched."""
    add_scheduled(box, NOW + dt.timedelta(minutes=1))
    assert server._process_due(NOW) == zero()
    assert smtp == []
    assert len(stored(box, server.SCHEDULE_FOLDER)) == 1


@pytest.mark.parametrize("flag", ["\\Flagged", "\\Deleted"])
def test_process_due_skips_flagged_and_deleted(box, smtp, flag):
    """Paused or deleted mails are never sent.

    :param box: Fake mailbox.
    :param smtp: Fake SMTP.
    :param flag: Flag that stops sending.
    """
    add_scheduled(box, NOW - dt.timedelta(minutes=1), flags=("\\Seen", flag))
    assert server._process_due(NOW) == zero()
    assert smtp == []


def test_process_due_without_folder(box, smtp):
    """Without a schedule folder nothing happens."""
    assert server._process_due(NOW) == zero()


def test_process_due_finds_folder_ignoring_case(box, smtp, monkeypatch):
    """The schedule folder is found even if its case differs."""
    monkeypatch.setattr(server, "SCHEDULE_FOLDER", "geplant")
    add_scheduled(box, NOW - dt.timedelta(minutes=1), folder="Geplant")
    assert server._process_due(NOW) == zero(gesendet=1)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"signed": False},
        {"tamper": True},
        {"sender": "Evil <evil@example.com>"},
    ],
)
def test_untrusted_mails_are_not_sent(box, smtp, kwargs):
    """Only mails signed by schedule_email from the account are sent.

    :param box: Fake mailbox.
    :param smtp: Fake SMTP.
    :param kwargs: How the mail is broken.
    """
    add_scheduled(box, NOW - dt.timedelta(minutes=1), **kwargs)
    assert server._process_due(NOW) == zero(nicht_signiert=1)
    assert smtp == []
    (mail,) = stored(box, server.SCHEDULE_FOLDER)
    assert "\\Flagged" in mail.flags
    assert notices(box)[0].startswith("Geplante Mail nicht gesendet")
    assert server._process_due(NOW + dt.timedelta(hours=1)) == zero()


def test_overdue_mail_is_paused(box, smtp):
    """After a long outage a mail is paused instead of sent late."""
    add_scheduled(box, NOW - dt.timedelta(hours=server.MAX_LATE_HOURS + 1))
    assert server._process_due(NOW) == zero(zu_spaet=1)
    assert smtp == []
    assert len(notices(box)) == 1


def test_process_due_retries_later(box, failing_smtp):
    """A certain SMTP error schedules a retry instead of losing the mail."""
    add_scheduled(box, NOW - dt.timedelta(minutes=1))
    assert server._process_due(NOW) == zero(erneut_geplant=1)
    (mail,) = stored(box, server.SCHEDULE_FOLDER)
    assert mail.headers["x-schedule-attempts"] == ("1",)
    assert "\\Flagged" not in mail.flags
    assert server._process_due(NOW + dt.timedelta(minutes=5)) == zero()
    later = NOW + dt.timedelta(minutes=server.RETRY_MINUTES + 1)
    assert server._process_due(later) == zero(erneut_geplant=1)
    (mail,) = stored(box, server.SCHEDULE_FOLDER)
    assert mail.headers["x-schedule-attempts"] == ("2",)


def test_recipients_refused_is_retried(box, smtp):
    """A refusal by the server is certain, so the mail is retried."""
    smtp.fake.fail_on = "sendmail"
    smtp.fake.error = smtplib.SMTPRecipientsRefused(
        {"bob@example.com": (550, b"no")}
    )
    add_scheduled(box, NOW - dt.timedelta(minutes=1))
    assert server._process_due(NOW) == zero(erneut_geplant=1)


def test_process_due_gives_up(box, failing_smtp):
    """After the last attempt the mail stays flagged with a notice."""
    add_scheduled(
        box,
        NOW - dt.timedelta(minutes=1),
        extra={server.H_ATTEMPTS: str(server.MAX_SEND_ATTEMPTS - 1)},
    )
    assert server._process_due(NOW) == zero(aufgegeben=1)
    (mail,) = stored(box, server.SCHEDULE_FOLDER)
    assert "\\Flagged" in mail.flags
    assert len(notices(box)) == 1
    assert server._process_due(NOW + dt.timedelta(hours=1)) == zero()


def test_retry_append_failure_unflags_original(box, failing_smtp):
    """If the retry copy cannot be stored, the original is retried."""
    add_scheduled(box, NOW - dt.timedelta(minutes=1))
    box.fail_append_to = server.SCHEDULE_FOLDER
    assert server._process_due(NOW) == zero(erneut_geplant=1)
    (mail,) = stored(box, server.SCHEDULE_FOLDER)
    assert "\\Flagged" not in mail.flags


def test_uncertain_delivery_is_not_retried(box, smtp):
    """If SMTP breaks during sending, the mail is never sent again."""
    smtp.fake.fail_on = "sendmail"
    smtp.fake.error = smtplib.SMTPServerDisconnected("weg")
    add_scheduled(box, NOW - dt.timedelta(minutes=1))
    assert server._process_due(NOW) == zero(unklar=1)
    (mail,) = stored(box, server.SCHEDULE_FOLDER)
    assert "\\Flagged" in mail.flags
    assert len(notices(box)) == 1
    smtp.fake.fail_on = None
    assert server._process_due(NOW + dt.timedelta(hours=1)) == zero()
    assert smtp == []


def test_quit_error_after_sending_counts_as_sent(box, smtp):
    """An error while closing the connection does not cause a resend."""
    smtp.fake.quit_error = smtplib.SMTPResponseException(421, b"bye")
    add_scheduled(box, NOW - dt.timedelta(minutes=1))
    assert server._process_due(NOW) == zero(gesendet=1)
    assert server._process_due(NOW + dt.timedelta(hours=1)) == zero()
    assert len(smtp) == 1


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


# --- send_email behaviour shared with the scheduler -------------------------


@pytest.mark.anyio
async def test_send_email_reports_uncertain_delivery(client, box, smtp):
    """A broken connection during sending is reported as unclear."""
    smtp.fake.fail_on = "sendmail"
    smtp.fake.error = smtplib.SMTPServerDisconnected("weg")
    is_error, text = await call(
        client,
        "send_email",
        {"to": ["bob@example.com"], "subject": "x", "body": "y"},
    )
    assert is_error
    assert "Versand unklar" in text
    assert stored(box, "Sent Messages") == []


@pytest.mark.anyio
async def test_send_email_does_not_mangle_from_lines(client, box, smtp):
    """Body lines starting with 'From ' arrive unchanged."""
    is_error, _ = await call(
        client,
        "send_email",
        {
            "to": ["bob@example.com"],
            "subject": "x",
            "body": "Hallo\nFrom here on\n",
        },
    )
    assert not is_error
    assert b"\r\nFrom here on" in smtp[0].raw
    assert b">From" not in smtp[0].raw


@pytest.mark.anyio
async def test_move_into_schedule_folder_is_refused(client, box):
    """Only schedule_email may put mails into the schedule folder."""
    box.folder.create(server.SCHEDULE_FOLDER)
    box.add("INBOX", make_msg(1))
    is_error, text = await call(
        client,
        "move_email",
        {"uids": ["1"], "folder": "INBOX", "target_folder": "Geplant"},
    )
    assert is_error
    assert "schedule_email" in text
    assert len(stored(box, "INBOX")) == 1


# --- scheduler thread -------------------------------------------------------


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


def test_scheduler_backs_off_after_login_errors(monkeypatch):
    """Failed logins make the loop wait longer, success resets it."""
    results = [MailboxLoginError("x", "NO")] * 3 + [{"gesendet": 0}]

    def fake_process():
        r = results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    class Stop:
        def __init__(self):
            self.delays = []

        def wait(self, delay):
            self.delays.append(delay)
            return len(self.delays) > 4

    monkeypatch.setattr(server, "_process_due", fake_process)
    stop = Stop()
    server._scheduler_loop(stop, interval=60, first_delay=0)
    assert stop.delays == [0, 300, 600, 1200, 60]


def test_only_one_scheduler(tmp_path, monkeypatch):
    """A second scheduler on the same lock file does not start."""
    monkeypatch.setattr(server, "_LOCK_HANDLE", [])
    path = str(tmp_path / "plan.lock")
    assert server._single_instance(path)
    assert server.start_scheduler(lock_path=path) is None
    for handle in server._LOCK_HANDLE:
        handle.close()


def test_start_scheduler_runs_in_background(tmp_path, monkeypatch):
    """The scheduler runs as a daemon thread and stops on request."""
    monkeypatch.setattr(server, "_LOCK_HANDLE", [])
    ran = threading.Event()

    def fake_process():
        ran.set()
        return {}

    monkeypatch.setattr(server, "_process_due", fake_process)
    result = server.start_scheduler(
        interval=0.01, lock_path=str(tmp_path / "a.lock"), first_delay=0
    )
    assert result is not None
    thread, stop = result
    assert thread.daemon
    assert ran.wait(2)
    stop.set()
    thread.join(2)
    assert not thread.is_alive()
    for handle in server._LOCK_HANDLE:
        handle.close()

"""Safety rules: nothing is lost, read or sent by accident."""

import base64
import smtplib

import pytest
from conftest import make_msg
from imap_tools import MailboxLoginError

import server
from server import ToolError

pytestmark = pytest.mark.anyio


async def call(client, name, args):
    """Call a tool and return ``(is_error, first text block)``.

    :param client: Connected MCP client.
    :param name: Tool name.
    :param args: Tool arguments.
    :return: Error flag and text.
    """
    result = await client.call_tool(name, args)
    return result.is_error, result.content[0].text


# --- reading never marks mails as seen -------------------------------------


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("list_emails", {}),
        ("get_email", {"uid": "1"}),
        ("read_attachment", {"uid": "1", "index": 0}),
        ("get_attachment_file", {"uid": "1", "index": 0}),
    ],
)
async def test_reading_never_marks_seen(client, box, tool, args):
    """Every fetch passes ``mark_seen=False``.

    :param client: Connected MCP client.
    :param box: Fake mailbox.
    :param tool: Read tool.
    :param args: Its arguments.
    """
    box.add("INBOX", make_msg(1, attachments=[("a.txt", b"x", "text/plain")]))
    await call(client, tool, args)
    assert box.fetch_kwargs
    assert all(kw.get("mark_seen") is False for kw in box.fetch_kwargs)


# --- delete -----------------------------------------------------------------


async def test_delete_moves_to_trash(client, box):
    """Default delete is a move into the trash, nothing is expunged."""
    box.add("INBOX", make_msg(1))
    is_error, _ = await call(client, "delete_email", {"uids": ["1"]})
    assert not is_error
    assert [m.uid for m in box.mails["Deleted Messages"]] == ["1"]
    assert not any(c[0] == "EXPUNGE" for c in box.client.calls)


async def test_permanent_outside_trash_is_refused(client, box):
    """``permanent=True`` outside the trash changes nothing."""
    box.add("INBOX", make_msg(1))
    is_error, text = await call(
        client, "delete_email", {"uids": ["1"], "permanent": True}
    )
    assert is_error
    assert "nur im Papierkorb" in text
    assert box.client.calls == []
    assert len(box.mails["INBOX"]) == 1


async def test_delete_in_trash_needs_permanent(client, box):
    """Deleting inside the trash without ``permanent`` is refused."""
    box.add("Deleted Messages", make_msg(1))
    is_error, text = await call(
        client,
        "delete_email",
        {"uids": ["1"], "folder": "Deleted Messages"},
    )
    assert is_error
    assert "bereits im Papierkorb" in text
    assert box.client.calls == []


async def test_permanent_delete_uses_uid_expunge(client, box):
    """Permanent delete flags and expunges only the given uids."""
    box.add("Deleted Messages", make_msg(1), make_msg(2))
    is_error, _ = await call(
        client,
        "delete_email",
        {"uids": ["1"], "folder": "Deleted Messages", "permanent": True},
    )
    assert not is_error
    assert ("STORE", "1", "+FLAGS.SILENT", r"(\Deleted)") in box.client.calls
    assert ("EXPUNGE", "1") in box.client.calls
    assert [m.uid for m in box.mails["Deleted Messages"]] == ["2"]


async def test_delete_unknown_uids_changes_nothing(client, box):
    """If no uid exists, nothing is touched."""
    is_error, text = await call(client, "delete_email", {"uids": ["42"]})
    assert is_error
    assert "Nichts geändert" in text
    assert box.client.calls == []


async def test_delete_rejects_bad_uid_before_connecting(client, monkeypatch):
    """Invalid uids fail before any IMAP connection is opened."""

    def fail(*args, **kwargs):
        raise AssertionError("must not connect")

    monkeypatch.setattr(server, "_mailbox", fail)
    is_error, text = await call(client, "delete_email", {"uids": ["1*"]})
    assert is_error
    assert "Ungültige uid" in text


# --- move fallback ----------------------------------------------------------


def test_uid_move_falls_back_to_uidplus(box):
    """Without MOVE the server uses UID COPY + STORE + UID EXPUNGE."""
    box.client.caps = b"IMAP4rev1 UIDPLUS"
    method, _ = server._uid_move(box, ["1"], "Archive")
    assert method.startswith("UID COPY")
    cmds = [c[0] for c in box.client.calls]
    assert cmds == ["UID", "STORE", "EXPUNGE"]


def test_uid_move_fallback_reads_copyuid(box, monkeypatch):
    """The fallback maps old to new uids from the tagged COPY response."""
    box.client.caps = b"IMAP4rev1 UIDPLUS"
    monkeypatch.setattr(
        box.client,
        "_simple_command",
        lambda *args: ("OK", [b"[COPYUID 1700000 5:6 105:106] Done"]),
    )
    _, new = server._uid_move(box, ["5", "6"], "Archive")
    assert new == {"5": "105", "6": "106"}


def test_uid_move_without_move_or_uidplus_aborts(box):
    """Without MOVE and UIDPLUS nothing is changed, never plain EXPUNGE."""
    box.client.caps = b"IMAP4rev1"
    with pytest.raises(ToolError, match="weder MOVE noch UIDPLUS"):
        server._uid_move(box, ["1"], "Archive")
    assert box.client.calls == []


def test_uid_expunge_requires_uidplus(box):
    """Permanent delete is refused without UIDPLUS."""
    box.client.caps = b"IMAP4rev1 MOVE"
    with pytest.raises(ToolError, match="kein UIDPLUS"):
        server._uid_expunge(box, ["1"])
    assert box.client.calls == []


# --- send -------------------------------------------------------------------


async def test_bcc_not_in_sent_copy(client, box, smtp):
    """Bcc recipients are not stored in the Sent Messages copy."""
    is_error, text = await call(
        client,
        "send_email",
        {
            "to": ["bob@example.com"],
            "bcc": ["geheim@example.com"],
            "subject": "Test",
            "body": "Hallo",
        },
    )
    assert not is_error, text
    assert "(+ Bcc)" in text
    assert b"geheim@example.com" not in box.appended[0][1]


async def test_send_without_valid_recipient(client, box, smtp):
    """No valid ``to`` address means nothing is sent."""
    is_error, text = await call(
        client,
        "send_email",
        {"to": ["kein-empfaenger"], "subject": "x", "body": "x"},
    )
    assert is_error
    assert "Kein gültiger Empfänger" in text
    assert smtp == []


async def test_send_rejects_bad_base64(client, box, smtp):
    """Broken attachments stop the send before SMTP."""
    is_error, text = await call(
        client,
        "send_email",
        {
            "to": ["bob@example.com"],
            "subject": "x",
            "body": "x",
            "attachments": [
                {"filename": "a.bin", "content_base64": "%%%nope"}
            ],
        },
    )
    assert is_error
    assert "ungültiges Base64" in text
    assert smtp == []


async def test_send_sanitises_attachment_name(client, box, smtp):
    """Reserved characters in attachment names are replaced."""
    await call(
        client,
        "send_email",
        {
            "to": ["bob@example.com"],
            "subject": "x",
            "body": "x",
            "attachments": [
                {
                    "filename": "a<b>?.txt",
                    "content_base64": base64.b64encode(b"x").decode(),
                }
            ],
        },
    )
    names = [p.get_filename() for p in smtp[0].iter_attachments()]
    assert names == ["a_b__.txt"]


async def test_failed_sent_copy_is_only_a_hint(client, monkeypatch, smtp):
    """A failing copy to Sent Messages does not fail the send."""

    def broken(*args, **kwargs):
        raise OSError("imap down")

    monkeypatch.setattr(server, "_mailbox", broken)
    is_error, text = await call(
        client,
        "send_email",
        {"to": ["bob@example.com"], "subject": "x", "body": "x"},
    )
    assert not is_error
    assert len(smtp) == 1
    assert "konnte nicht abgelegt werden" in text


# --- friendly error messages ------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (MailboxLoginError("x", "NO"), "iCloud-Login fehlgeschlagen"),
        (smtplib.SMTPAuthenticationError(535, b"no"), "SMTP-Login"),
        (TimeoutError("slow"), "Verbindungsfehler zu iCloud"),
        (KeyError("boom"), "Unerwarteter Fehler in list_folders"),
    ],
)
async def test_errors_become_readable(client, monkeypatch, exc, expected):
    """Exceptions turn into short German messages without traceback.

    :param client: Connected MCP client.
    :param monkeypatch: pytest fixture.
    :param exc: Exception raised while opening the mailbox.
    :param expected: Text the user should see.
    """

    def raise_it(*args, **kwargs):
        raise exc

    monkeypatch.setattr(server, "_mailbox", raise_it)
    is_error, text = await call(client, "list_folders", {})
    assert is_error
    assert expected in text
    assert "Traceback" not in text


async def test_missing_credentials(client, monkeypatch):
    """Without an app password the tools explain how to set it up."""
    monkeypatch.setattr(server, "ICLOUD_APP_PASSWORD", "")
    is_error, text = await call(client, "list_folders", {})
    assert is_error
    assert "noch nicht eingerichtet" in text

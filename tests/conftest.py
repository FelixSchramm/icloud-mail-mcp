"""Shared fixtures: fake IMAP mailbox, fake SMTP and an MCP client.

No test talks to iCloud. Environment variables are set before ``server``
is imported, because the server reads its configuration at import time.
"""

import os
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

import pytest

os.environ.update(
    ICLOUD_EMAIL="test@icloud.com",
    ICLOUD_APP_PASSWORD="xxxx-xxxx-xxxx-xxxx",
    SENDER_NAME="Test Person",
    MCP_TOKEN="t" * 40,
    PUBLIC_HOST="hal.example.ts.net",
    OWNER_NAME="Testperson",
)

from imap_tools import MailMessage  # noqa: E402
from mcp import Client  # noqa: E402

import server  # noqa: E402


class FakeMsg:
    """Real ``MailMessage`` with a fixed uid and fixed flags.

    :param msg: Parsed message.
    :param uid: IMAP uid to report.
    :param flags: IMAP flags to report.
    """

    def __init__(self, msg, uid, flags):
        """Store the message, uid and flags."""
        self._msg = msg
        self.uid = str(uid)
        self.flags = tuple(flags)

    def __getattr__(self, name):
        """Delegate everything else to the wrapped message."""
        return getattr(self._msg, name)


def make_msg(
    uid,
    subject="Hallo",
    sender="Alice <alice@example.com>",
    body="Text",
    html=None,
    flags=(),
    attachments=(),
):
    r"""Build a fake mail.

    :param uid: IMAP uid.
    :param subject: Subject line.
    :param sender: From header.
    :param body: Plain text body.
    :param html: Optional HTML alternative.
    :param flags: IMAP flags such as ``\Seen``.
    :param attachments: Tuples ``(filename, bytes, content_type)``.
    :return: A :class:`FakeMsg`.
    """
    em = EmailMessage()
    em["From"] = sender
    em["To"] = "test@icloud.com"
    em["Subject"] = subject
    em["Date"] = "Fri, 27 Nov 2026 10:00:00 +0100"
    em["Message-ID"] = f"<{uid}@example.com>"
    em.set_content(body)
    if html is not None:
        em.add_alternative(html, subtype="html")
    for name, data, ctype in attachments:
        main, _, sub = ctype.partition("/")
        em.add_attachment(data, maintype=main, subtype=sub, filename=name)
    return FakeMsg(MailMessage.from_bytes(em.as_bytes()), uid, flags)


class FakeFolderManager:
    """Stand-in for ``MailBox.folder``.

    :param box: Owning fake mailbox.
    """

    def __init__(self, box):
        """Remember the owning mailbox."""
        self.box = box

    def list(self):
        """List folders like imap_tools does.

        :return: Objects with ``name`` and ``flags``.
        """
        return [
            type("Folder", (), {"name": n, "flags": f})()
            for n, f in self.box.folders
        ]

    def create(self, name):
        """Create a folder.

        :param name: Folder name.
        """
        self.box.folders.append((name, ()))
        self.box.mails[name] = []

    def set(self, name):
        """Select a folder.

        :param name: Folder name.
        """
        if name not in self.box.mails:
            raise RuntimeError(f"no such folder: {name}")
        self.box.current = name


class FakeClient:
    """Minimal ``imaplib`` stand-in for MOVE, STORE, EXPUNGE and SEARCH.

    STORE changes the flags of the fake mails, so tests can see them.

    :param box: Owning fake mailbox.
    """

    def __init__(self, box):
        """Set up call log and capabilities."""
        self.box = box
        self.calls = []
        self.caps = b"IMAP4rev1 MOVE UIDPLUS"
        self.untagged_responses = {}

    def capability(self):
        """Return the configured capabilities.

        :return: imaplib-style ``(typ, data)``.
        """
        return "OK", [self.caps]

    def _simple_command(self, *args):
        """Record a raw command (used for ``UID COPY``).

        :param args: Command and arguments.
        :return: imaplib-style ``(typ, data)``.
        """
        self.calls.append(args)
        return "OK", [b""]

    def uid(self, cmd, *args):
        """Run a UID command against the fake folders.

        :param cmd: IMAP command.
        :param args: Command arguments.
        :return: imaplib-style ``(typ, data)``.
        """
        self.calls.append((cmd, *args))
        current = self.box.current
        mails = self.box.mails[current]
        if cmd == "SEARCH":
            wanted = args[1].split(",")
            hits = [m.uid for m in mails if m.uid in wanted]
            return "OK", [" ".join(hits).encode()]
        if cmd == "STORE":
            uids = args[0].split(",")
            flags = set(args[2].strip("()").split())
            for m in mails:
                if m.uid in uids:
                    if args[1].startswith("+"):
                        m.flags = tuple(set(m.flags) | flags)
                    else:
                        m.flags = tuple(set(m.flags) - flags)
            return "OK", [b""]
        if cmd in ("MOVE", "EXPUNGE"):
            uids = args[0].split(",")
            target = args[1] if cmd == "MOVE" else None
            if isinstance(target, bytes):
                target = target.decode().strip('"')
            moved = [m for m in mails if m.uid in uids]
            self.box.mails[current] = [m for m in mails if m.uid not in uids]
            if cmd == "MOVE":
                self.box.mails[target].extend(moved)
                new = ",".join(str(int(u) + 100) for u in uids)
                self.untagged_responses["COPYUID"] = [
                    f"1 {args[0]} {new}".encode()
                ]
        return "OK", [b""]


class FakeMailBox:
    """In-memory stand-in for ``imap_tools.MailBox``."""

    def __init__(self):
        """Create the iCloud default folders, all empty."""
        self.folders = [
            ("INBOX", ()),
            ("Archive", ("\\Archive",)),
            ("Deleted Messages", ("\\Trash",)),
            ("Sent Messages", ("\\Sent",)),
            ("Drafts", ()),
        ]
        self.mails = {n: [] for n, _ in self.folders}
        self.current = "INBOX"
        self.folder = FakeFolderManager(self)
        self.client = FakeClient(self)
        self.appended = []
        self.fetch_kwargs = []
        self.next_uid = 1000
        self.fail_append_to = None

    def __enter__(self):
        """Support ``with``."""
        return self

    def __exit__(self, *exc):
        """Support ``with``; never swallow exceptions."""
        return False

    def add(self, folder, *msgs):
        """Put mails into a folder.

        :param folder: Folder name.
        :param msgs: Mails from :func:`make_msg`.
        """
        self.mails[folder].extend(msgs)

    def fetch(self, criteria=None, uid_list=None, **kwargs):
        """Return mails of the current folder.

        Criteria are ignored except for uid lists, the server filters by
        date and sender on the real IMAP side.

        :param criteria: imap_tools criteria (``AND(uid=...)`` supported).
        :param uid_list: Explicit uids.
        :param kwargs: Recorded for assertions (``mark_seen`` etc.).
        :return: Iterator of mails.
        """
        self.fetch_kwargs.append(kwargs)
        mails = list(self.mails[self.current])
        if uid_list is not None:
            mails = [m for m in mails if m.uid in uid_list]
        if kwargs.get("reverse"):
            mails.reverse()
        if kwargs.get("limit"):
            mails = mails[: kwargs["limit"]]
        return iter(mails)

    def append(self, data, folder, **kwargs):
        """Record an APPEND and store the message in the folder.

        :param data: Raw message bytes.
        :param folder: Target folder.
        :param kwargs: Flags and date.
        :return: imaplib-style ``(typ, data)`` with APPENDUID.
        """
        if self.fail_append_to == folder:
            raise RuntimeError("APPEND failed")
        if folder not in self.mails:
            # iCloud answers NO [TRYCREATE]; imap_tools raises.
            raise RuntimeError(f"NO [TRYCREATE] {folder}")
        self.appended.append((folder, data, kwargs))
        self.next_uid += 1
        msg = MailMessage.from_bytes(data)
        flags = kwargs.get("flag_set") or ()
        self.mails[folder].append(FakeMsg(msg, self.next_uid, flags))
        return "OK", [f"[APPENDUID 1 {self.next_uid}] Done".encode()]


@pytest.fixture
def box(monkeypatch):
    """Replace ``server._mailbox`` with an in-memory mailbox.

    :param monkeypatch: pytest fixture.
    :return: The :class:`FakeMailBox`.
    """
    fake = FakeMailBox()

    def _open(folder="INBOX"):
        if folder:
            try:
                fake.folder.set(folder)
            except RuntimeError:
                raise server.ToolError(
                    f"Ordner '{folder}' nicht gefunden."
                ) from None
        return fake

    monkeypatch.setattr(server, "_mailbox", _open)
    return fake


class FakeSMTP:
    """Stand-in for ``smtplib.SMTP`` that records sent mails.

    Each recorded mail is the parsed wire data with two extra attributes:
    ``rcpts`` (envelope recipients) and ``raw`` (bytes as transmitted).
    Class attributes let tests make single steps fail.
    """

    sent: list = []
    fail_on: str | None = None
    error: Exception | None = None
    quit_error: Exception | None = None

    def __init__(self, *args, **kwargs):
        """Pretend to connect; may fail on ``connect``."""
        self._step("connect")

    def _step(self, name):
        """Raise the configured error at the configured step.

        :param name: Step name.
        """
        if type(self).fail_on == name:
            raise type(self).error

    def starttls(self, **kwargs):
        """Pretend to start TLS; may fail on ``starttls``."""
        self._step("starttls")

    def login(self, user, password):
        """Pretend to log in; may fail on ``login``.

        :param user: User name.
        :param password: Password.
        """
        self._step("login")

    def sendmail(self, from_addr, to_addrs, msg):
        """Record the mail; may fail on ``sendmail``.

        :param from_addr: Envelope sender.
        :param to_addrs: Envelope recipients.
        :param msg: Raw message bytes.
        :return: Refused recipients (none).
        """
        self._step("sendmail")
        parsed = BytesParser(policy=policy.default).parsebytes(msg)
        parsed.rcpts = list(to_addrs)
        parsed.raw = msg
        type(self).sent.append(parsed)
        return {}

    def quit(self):
        """Close the session; may raise ``quit_error``."""
        if type(self).quit_error is not None:
            raise type(self).quit_error

    def close(self):
        """Close the socket."""


@pytest.fixture
def smtp(monkeypatch):
    """Capture outgoing mails instead of sending them.

    :param monkeypatch: pytest fixture.
    :return: List that receives every sent mail (see :class:`FakeSMTP`);
        its ``fake`` attribute is the SMTP class, to configure failures.
    """

    class Sent(list):
        pass

    sent = Sent()

    class Configured(FakeSMTP):
        pass

    Configured.sent = sent
    monkeypatch.setattr(server.smtplib, "SMTP", Configured)
    sent.fake = Configured
    return sent


@pytest.fixture
def anyio_backend():
    """Run async tests on asyncio only."""
    return "asyncio"


@pytest.fixture
async def client():
    """Connect an in-process MCP client to the server.

    :return: Connected :class:`mcp.Client`.
    """
    async with Client(server.mcp) as c:
        yield c

"""Unit tests for pure helper functions in ``server``."""

import io
import json

import pytest
from conftest import make_msg
from pypdf import PdfWriter

import server
from server import ToolError


class TestHtmlToText:
    """``_html_to_text`` turns mail HTML into readable text."""

    def test_strips_tags_and_unescapes(self):
        """Tags vanish, entities are decoded."""
        assert server._html_to_text("<b>A&amp;B</b>") == "A&B"

    def test_drops_script_and_style(self):
        """Script and style content never leaks into the text."""
        raw = "<style>p{}</style><script>alert(1)</script><p>Hi</p>"
        assert server._html_to_text(raw) == "Hi"

    def test_block_tags_become_newlines(self):
        """``<br>`` and ``</p>`` produce line breaks."""
        assert server._html_to_text("a<br>b</p>c") == "a\nb\nc"


class TestBodyText:
    """``_body_text`` prefers plain text and falls back to HTML."""

    def test_prefers_plain_text(self):
        """Plain text wins when present."""
        msg = make_msg(1, body="plain", html="<p>html</p>")
        assert server._body_text(msg) == "plain"

    def test_falls_back_to_html(self):
        """Empty plain text uses the HTML part."""
        msg = make_msg(1, body="   ", html="<p>nur html</p>")
        assert server._body_text(msg) == "nur html"


def test_cut_keeps_short_text():
    """Short text is returned unchanged."""
    assert server._cut("abc", 10) == "abc"


def test_cut_marks_truncation():
    """Long text is truncated with a note about the rest."""
    out = server._cut("x" * 15, 10)
    assert out.startswith("x" * 10)
    assert "5 weitere Zeichen" in out


def test_flags():
    """IMAP flags map to German booleans."""
    msg = make_msg(1, flags=("\\Seen", "\\Flagged"))
    assert server._flags(msg) == {
        "gelesen": True,
        "beantwortet": False,
        "markiert": True,
    }


class TestAddrList:
    """``_addr_list`` normalises recipient input."""

    @pytest.mark.parametrize("value", [None, "", []])
    def test_empty(self, value):
        """Empty input gives an empty list."""
        assert server._addr_list(value) == []

    def test_single_string(self):
        """A single address string is accepted."""
        assert server._addr_list("a@b.de") == ["a@b.de"]

    def test_keeps_display_name(self):
        """Display names survive."""
        assert server._addr_list(["Bob <bob@b.de>"]) == ["Bob <bob@b.de>"]

    def test_drops_invalid(self):
        """Strings without ``@`` are dropped."""
        assert server._addr_list(["kein-empfaenger", "a@b.de"]) == ["a@b.de"]


class TestCleanUids:
    """``_clean_uids`` validates uid lists for write tools."""

    def test_deduplicates_and_strips(self):
        """Duplicates and whitespace are removed, order kept."""
        assert server._clean_uids([" 3", "1", "3"]) == ["3", "1"]

    @pytest.mark.parametrize("bad", ["abc", "0", "-1", "1.5"])
    def test_rejects_non_numbers(self, bad):
        """Anything but a positive integer is rejected."""
        with pytest.raises(ToolError, match="Ungültige uid"):
            server._clean_uids([bad])

    def test_rejects_empty(self):
        """An empty list is an error, not a no-op."""
        with pytest.raises(ToolError, match="Keine uids"):
            server._clean_uids([])

    def test_limit(self):
        """More than ``MAX_WRITE_UIDS`` is rejected."""
        uids = [str(i) for i in range(1, server.MAX_WRITE_UIDS + 2)]
        with pytest.raises(ToolError, match="Höchstens"):
            server._clean_uids(uids)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("5", ["5"]),
        ("5:7", ["5", "6", "7"]),
        ("5:7,9", ["5", "6", "7", "9"]),
        ("7:5", ["7", "6", "5"]),
    ],
)
def test_parse_uid_set(raw, expected):
    """IMAP uid sets expand to single uids.

    :param raw: uid set as sent by the server.
    :param expected: Expanded list.
    """
    assert server._parse_uid_set(raw) == expected


FOLDERS = [
    ("INBOX", ()),
    ("Papierkorb", ("\\Trash",)),
    ("Archive", ()),
]


def test_trash_folder_uses_special_use_flag():
    r"""The trash is found via the ``\Trash`` flag, not by name."""
    assert server._trash_folder(FOLDERS) == "Papierkorb"


def test_trash_folder_fallback():
    """Without the flag the iCloud default is used."""
    assert server._trash_folder([("INBOX", ())]) == "Deleted Messages"


def test_check_folder_inbox_case_insensitive():
    """INBOX matches in any case, as in the IMAP spec."""
    assert server._check_folder(FOLDERS, "inbox") == "INBOX"


def test_check_folder_unknown():
    """Unknown folders raise a helpful error."""
    with pytest.raises(ToolError, match="nicht gefunden"):
        server._check_folder(FOLDERS, "archive")


def test_clean_segment():
    """Reserved characters are replaced, leading dots stripped."""
    assert server._clean_segment('..a<b>:"c".pdf') == "a_b___c_.pdf"


def test_clean_segment_limits_length():
    """Names are cut to 120 characters."""
    assert len(server._clean_segment("a" * 300)) == 120


class TestExtractText:
    """``_extract_text`` reads attachments as text."""

    def test_plain_text(self):
        """UTF-8 text is decoded."""
        assert server._extract_text("a.txt", "", "Grüße".encode()) == "Grüße"

    def test_cp1252_fallback(self):
        """Windows-encoded text still decodes."""
        payload = "Grüße".encode("cp1252")
        assert server._extract_text("a.csv", "", payload) == "Grüße"

    def test_json_pretty_printed(self):
        """JSON is re-indented."""
        out = server._extract_text("a.json", "", b'{"a":1}')
        assert json.loads(out) == {"a": 1}
        assert "\n" in out

    def test_html(self):
        """HTML attachments are converted to text."""
        assert server._extract_text("a.html", "", b"<p>Hi</p>") == "Hi"

    def test_pdf_without_text(self):
        """A scanned (text-less) PDF yields a hint, not an empty string."""
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        buf = io.BytesIO()
        writer.write(buf)
        out = server._extract_text("scan.pdf", "", buf.getvalue())
        assert "keinen extrahierbaren Text" in out

    def test_unknown_type(self):
        """Binary types return ``None``."""
        assert server._extract_text("a.zip", "application/zip", b"PK") is None

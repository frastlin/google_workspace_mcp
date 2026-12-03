"""
Unit tests for the Gmail draft tools: list, get, edit in place, and send.
"""

import base64
import os
import sys
from email import message_from_bytes, policy
from email.message import EmailMessage

import pytest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from gmail.gmail_draft_tools import (
    _get_gmail_draft_impl,
    _list_gmail_drafts_impl,
    _send_gmail_draft_impl,
    _update_gmail_draft_impl,
    apply_draft_edits,
    render_check,
)


def _gmail_ui_draft(
    plain="Hello Amy,\n\nSee the map.",
    html='<div>Hello Amy,</div><div><br></div><div>See the <a href="https://audiom.net">map</a>.</div>',
    attachment=("report.pdf", b"%PDF-1.4 fake"),
) -> bytes:
    """Build a draft shaped like one Gmail's web composer saves."""
    msg = EmailMessage()
    msg["From"] = "Brandon Biggs <brandon@example.com>"
    msg["To"] = "amy@example.com"
    msg["Cc"] = "boss@example.com"
    msg["Bcc"] = "archive@example.com"
    msg["Subject"] = "Re: Map question"
    msg["In-Reply-To"] = "<orig@example.com>"
    msg["References"] = "<first@example.com> <orig@example.com>"
    msg.set_content(plain)
    msg.add_alternative(html, subtype="html")
    if attachment:
        name, data = attachment
        msg.add_attachment(data, maintype="application", subtype="pdf", filename=name)
    return msg.as_bytes()


def _parse(raw: bytes) -> EmailMessage:
    return message_from_bytes(raw, policy=policy.default)


def _body(msg: EmailMessage, subtype: str) -> str:
    part = msg.get_body(preferencelist=(subtype,))
    return part.get_content() if part is not None else None


def _attachment_names(msg: EmailMessage) -> list:
    return [p.get_filename() for p in msg.walk() if p.get_filename()]


class TestApplyDraftEdits:
    def test_subject_only_keeps_body_attachment_and_threading(self):
        out = _parse(apply_draft_edits(_gmail_ui_draft(), subject="Re: Map question (updated)"))

        assert out["Subject"] == "Re: Map question (updated)"
        assert out["To"] == "amy@example.com"
        assert out["Bcc"] == "archive@example.com"
        assert out["In-Reply-To"] == "<orig@example.com>"
        assert out["References"] == "<first@example.com> <orig@example.com>"
        assert "See the map." in _body(out, "plain")
        assert 'href="https://audiom.net"' in _body(out, "html")
        assert _attachment_names(out) == ["report.pdf"]

    def test_plain_body_replaces_both_parts_and_keeps_attachment(self):
        out = _parse(
            apply_draft_edits(_gmail_ui_draft(), body="New text.\nLine two & more", body_format="plain")
        )

        assert _body(out, "plain").strip() == "New text.\nLine two & more"
        html = _body(out, "html")
        assert "New text.<br>" in html
        assert "&amp; more" in html
        assert "See the" not in html
        assert _attachment_names(out) == ["report.pdf"]

    def test_html_only_draft_stays_html_only(self):
        msg = EmailMessage()
        msg["To"] = "amy@example.com"
        msg["Subject"] = "Hi"
        msg.set_content("<p>Old</p>", subtype="html")

        out = _parse(apply_draft_edits(msg.as_bytes(), body='<p>New <a href="https://x.io">link</a></p>', body_format="html"))

        assert out.get_content_type() == "text/html"
        assert out.get_content().strip() == '<p>New <a href="https://x.io">link</a></p>'
        assert "&lt;" not in out.get_content()

    def test_inline_image_survives_body_edit(self):
        msg = EmailMessage()
        msg["Subject"] = "Logo"
        msg.set_content("old plain")
        msg.add_alternative('<p>old</p><img src="cid:logo1">', subtype="html")
        msg.get_payload()[1].add_related(
            b"\x89PNG fake", maintype="image", subtype="png", cid="<logo1>"
        )

        out = _parse(
            apply_draft_edits(msg.as_bytes(), body='<p>new</p><img src="cid:logo1">', body_format="html")
        )

        types = [p.get_content_type() for p in out.walk()]
        assert "image/png" in types
        assert "multipart/related" in types
        assert _body(out, "html").strip() == '<p>new</p><img src="cid:logo1">'
        assert _body(out, "plain").strip() == "new"

    def test_recipients_change_and_empty_string_clears(self):
        out = _parse(
            apply_draft_edits(
                _gmail_ui_draft(), to="new@example.com, two@example.com", cc="", bcc=None
            )
        )

        assert out["To"] == "new@example.com, two@example.com"
        assert out["Cc"] is None
        assert out["Bcc"] == "archive@example.com"
        assert out["Subject"] == "Re: Map question"

    def test_add_replace_and_remove_attachments(self):
        raw = apply_draft_edits(
            _gmail_ui_draft(),
            add_attachments=[("notes.txt", "text/plain", b"hi")],
        )
        out = _parse(raw)
        assert _attachment_names(out) == ["report.pdf", "notes.txt"]
        assert "See the map." in _body(out, "plain")

        out = _parse(
            apply_draft_edits(raw, add_attachments=[("report.pdf", "application/pdf", b"%PDF v2")])
        )
        assert sorted(_attachment_names(out)) == ["notes.txt", "report.pdf"]
        pdf = next(p for p in out.walk() if p.get_filename() == "report.pdf")
        assert pdf.get_content() == b"%PDF v2"

        out = _parse(apply_draft_edits(raw, remove_attachments=["report.pdf"]))
        assert _attachment_names(out) == ["notes.txt"]

    def test_removing_unknown_attachment_names_the_ones_present(self):
        with pytest.raises(ValueError, match="report.pdf"):
            apply_draft_edits(_gmail_ui_draft(), remove_attachments=["missing.doc"])

    def test_attachment_added_to_plain_only_draft(self):
        msg = EmailMessage()
        msg["Subject"] = "Plain"
        msg.set_content("just text")
        out = _parse(apply_draft_edits(msg.as_bytes(), add_attachments=[("a.csv", "text/csv", b"x,y")]))
        assert out.get_content_type() == "multipart/mixed"
        assert _attachment_names(out) == ["a.csv"]
        assert _body(out, "plain").strip() == "just text"


def _two_part(plain, html):
    msg = EmailMessage()
    msg.set_content(plain)
    msg.add_alternative(html, subtype="html")
    return _parse(msg.as_bytes())


class TestRenderCheck:
    def test_good_pair_passes(self):
        lines = render_check(
            _two_part("Hi\n\nSee map (https://a.io)", '<p>Hi</p><p>See <a href="https://a.io">map</a></p>')
        )
        assert lines == ["PASS: renders as rich text"]

    def test_html_only_passes_with_warning(self):
        msg = EmailMessage()
        msg.set_content("<p>Hi</p>", subtype="html")
        assert render_check(_parse(msg.as_bytes())) == [
            "PASS: renders as rich text",
            "WARN: no text/plain alternative part",
        ]

    def test_tags_in_plain_part_fail(self):
        lines = render_check(_two_part("<p>Hi</p>", "<p>Hi</p>"))
        assert any(line.startswith("FAIL") and "text/plain" in line for line in lines)

    def test_escaped_tags_in_html_fail(self):
        lines = render_check(_two_part("Hi", "&lt;p&gt;Hi&lt;/p&gt;"))
        assert any(line.startswith("FAIL") and "escaped" in line for line in lines)

    def test_markdown_link_in_html_fails(self):
        lines = render_check(_two_part("Hi", "<p>See [map](https://a.io)</p>"))
        assert any(line.startswith("FAIL") and "Markdown" in line for line in lines)

    def test_plain_only_fails(self):
        msg = EmailMessage()
        msg.set_content("Hi")
        lines = render_check(_parse(msg.as_bytes()))
        assert lines[0].startswith("FAIL") and "text/html" in lines[0]


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode()


def _service_with_draft(raw: bytes, draft_id="r-1", message_id="m1", thread_id="t1"):
    service = MagicMock()
    service.users().drafts().get().execute.return_value = {
        "id": draft_id,
        "message": {"id": message_id, "threadId": thread_id, "raw": _b64(raw)},
    }
    calls = {}

    def capture_update(**kwargs):
        calls["update"] = kwargs
        resp = MagicMock()
        resp.execute.return_value = {"id": draft_id, "message": {"id": "m2", "threadId": thread_id}}
        return resp

    service.users().drafts().update.side_effect = capture_update
    return service, calls


class TestUpdateDraftImpl:
    @pytest.mark.asyncio
    async def test_edit_keeps_thread_and_attachment_and_reports_render(self):
        service, calls = _service_with_draft(_gmail_ui_draft())

        result = await _update_gmail_draft_impl(
            service, "me@example.com", draft_id="r-1", body="<p>New</p>", body_format="html"
        )

        sent = calls["update"]
        assert sent["id"] == "r-1"
        assert sent["body"]["message"]["threadId"] == "t1"
        out = _parse(base64.urlsafe_b64decode(sent["body"]["message"]["raw"]))
        assert _attachment_names(out) == ["report.pdf"]
        assert out["In-Reply-To"] == "<orig@example.com>"
        assert "Draft updated" in result
        assert "PASS: renders as rich text" in result
        assert "report.pdf" in result

    @pytest.mark.asyncio
    async def test_thread_override_and_base64_attachment(self):
        service, calls = _service_with_draft(_gmail_ui_draft())

        result = await _update_gmail_draft_impl(
            service,
            "me@example.com",
            draft_id="r-1",
            thread_id="t9",
            attachments=[{"content": "dGVzdA==", "filename": "test.txt"}],
        )

        message = calls["update"]["body"]["message"]
        assert message["threadId"] == "t9"
        out = _parse(base64.urlsafe_b64decode(message["raw"]))
        assert _attachment_names(out) == ["report.pdf", "test.txt"]
        assert "test.txt" in result

    @pytest.mark.asyncio
    async def test_bad_attachment_fails_before_touching_the_draft(self):
        service, calls = _service_with_draft(_gmail_ui_draft())

        with pytest.raises(ValueError, match="filename"):
            await _update_gmail_draft_impl(
                service, "me@example.com", draft_id="r-1", attachments=[{"content": "dGVzdA=="}]
            )
        assert "update" not in calls

    @pytest.mark.asyncio
    async def test_from_name_keeps_current_address(self):
        service, calls = _service_with_draft(_gmail_ui_draft())

        await _update_gmail_draft_impl(service, "me@example.com", draft_id="r-1", from_name="B. Biggs")

        out = _parse(base64.urlsafe_b64decode(calls["update"]["body"]["message"]["raw"]))
        assert out["From"] == "\"B. Biggs\" <brandon@example.com>"


class TestGetSendList:
    @pytest.mark.asyncio
    async def test_get_shows_headers_attachments_bodies_and_render_check(self):
        service, _ = _service_with_draft(_gmail_ui_draft())

        result = await _get_gmail_draft_impl(service, "me@example.com", "r-1")

        for expected in (
            "Draft ID: r-1",
            "Message ID: m1",
            "Thread ID: t1",
            "Bcc: archive@example.com",
            "In-Reply-To: <orig@example.com>",
            "report.pdf (application/pdf, 13 bytes)",
            "PASS: renders as rich text",
            "--- text/plain ---",
            'href="https://audiom.net"',
        ):
            assert expected in result

    @pytest.mark.asyncio
    async def test_send_reports_recipients(self):
        service, _ = _service_with_draft(_gmail_ui_draft())
        service.users().drafts().send().execute.return_value = {"id": "sent1", "threadId": "t1"}

        result = await _send_gmail_draft_impl(service, "me@example.com", "r-1")

        service.users().drafts().send.assert_called_with(userId="me", body={"id": "r-1"})
        assert "Message ID: sent1" in result
        assert "To: amy@example.com" in result
        assert "Subject: Re: Map question" in result

    @pytest.mark.asyncio
    async def test_send_refuses_draft_without_recipients(self):
        msg = EmailMessage()
        msg["Subject"] = "No one"
        msg.set_content("hi")
        service, _ = _service_with_draft(msg.as_bytes())

        with pytest.raises(ValueError, match="no recipients"):
            await _send_gmail_draft_impl(service, "me@example.com", "r-1")
        service.users().drafts().send.assert_not_called()

    @pytest.mark.asyncio
    async def test_list_shows_headers_and_next_page(self):
        service = MagicMock()
        service.users().drafts().list().execute.return_value = {
            "drafts": [{"id": "r-1", "message": {"id": "m1", "threadId": "t1"}}],
            "nextPageToken": "NEXT",
        }
        service.users().messages().get().execute.return_value = {
            "snippet": "Hello Amy, see the map &amp; notes",
            "payload": {
                "headers": [
                    {"name": "To", "value": "amy@example.com"},
                    {"name": "Subject", "value": "Map question"},
                    {"name": "Date", "value": "Tue, 1 Dec 2026 10:00:00 -0800"},
                ]
            },
        }

        result = await _list_gmail_drafts_impl(service, "me@example.com", query="to:amy")

        assert "Draft ID: r-1 | Message ID: m1 | Thread ID: t1" in result
        assert "To: amy@example.com | Subject: Map question" in result
        assert "Preview: Hello Amy, see the map & notes" in result
        assert "page_token='NEXT'" in result

"""
Gmail draft tools: list drafts, read one draft, edit a draft in place, and
send a draft.

Editing works on the draft's raw MIME message. Only the fields the caller
passes change. Everything else (attachments, inline images, reply headers,
Bcc, quoted history) is kept byte for byte where possible.
"""

import asyncio
import base64
import binascii
import html as html_lib
import logging
import mimetypes
import re
from email import message_from_bytes, policy
from email.message import MIMEPart
from email.utils import formataddr, parseaddr
from html.parser import HTMLParser
from typing import Annotated, Dict, List, Literal, Optional, Sequence, Tuple

from pydantic import Field

from auth.scopes import GMAIL_COMPOSE_SCOPE
from auth.service_decorator import require_google_service
from core.server import server
from core.utils import handle_http_errors, validate_file_path

logger = logging.getLogger(__name__)

# (filename, mime type, file bytes)
NewAttachment = Tuple[str, str, bytes]

HTML_LIMIT = 20000


def apply_draft_edits(
    raw: bytes,
    *,
    subject: Optional[str] = None,
    to: Optional[str] = None,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    from_addr: Optional[str] = None,
    in_reply_to: Optional[str] = None,
    references: Optional[str] = None,
    body: Optional[str] = None,
    body_format: Literal["plain", "html"] = "plain",
    add_attachments: Optional[Sequence[NewAttachment]] = None,
    remove_attachments: Optional[Sequence[str]] = None,
) -> bytes:
    """Return ``raw`` with the requested edits applied.

    A header argument left as None keeps the draft's value. An empty string
    removes the header.
    """
    msg = message_from_bytes(raw, policy=policy.default)
    for name, value in (
        ("Subject", subject),
        ("From", from_addr),
        ("To", to),
        ("Cc", cc),
        ("Bcc", bcc),
        ("In-Reply-To", in_reply_to),
        ("References", references),
    ):
        if value is not None:
            _set_header(msg, name, value)
    if body is not None:
        _replace_body(msg, body, body_format)

    remove = list(remove_attachments or [])
    if remove:
        present = attachment_names(msg)
        missing = [name for name in remove if name not in present]
        if missing:
            raise ValueError(
                f"No attachment named {', '.join(missing)} on this draft. "
                f"Attachments present: {', '.join(present) or 'none'}."
            )
    # A new file with the same name as an existing one replaces it.
    remove += [name for name, _, _ in (add_attachments or [])]
    if remove:
        _remove_attachments(msg, set(remove))
    for name, mime_type, data in add_attachments or []:
        maintype, _, subtype = (mime_type or "application/octet-stream").partition("/")
        msg.add_attachment(
            data,
            maintype=maintype,
            subtype=subtype or "octet-stream",
            filename=name,
        )
    return msg.as_bytes()


def attachment_names(msg) -> List[str]:
    """Filenames of the parts a mail client lists as attachments."""
    return [p.get_filename() or "(unnamed)" for p in msg.walk() if p.is_attachment()]


def _remove_attachments(msg, names: set) -> None:
    for part in list(msg.walk()):
        if part.is_multipart():
            payload = part.get_payload()
            payload[:] = [
                child
                for child in payload
                if not (child.is_attachment() and child.get_filename() in names)
            ]


def _set_header(msg, name: str, value: str) -> None:
    """Replace a header. An empty string removes it."""
    del msg[name]
    if value:
        msg[name] = value


def _body_leaf(msg, subtype: str):
    part = msg.get_body(preferencelist=(subtype,))
    if part is not None and part.get_content_type() == f"text/{subtype}":
        return part
    return None


def _replace_body(msg, body: str, body_format: str) -> None:
    """Replace the message text, keeping every attachment and inline image.

    The draft's existing structure decides which parts are written: a plain
    and HTML pair stays a pair, an HTML-only draft stays HTML-only, and a
    plain-only draft gains an HTML part only when the new body is HTML.
    """
    if body_format == "html":
        html_text, plain_text = body, html_to_plain(body)
    else:
        plain_text, html_text = body, plain_to_html(body)

    plain_leaf = _body_leaf(msg, "plain")
    html_leaf = _body_leaf(msg, "html")

    if html_leaf is not None:
        html_leaf.set_content(html_text, subtype="html")
        if plain_leaf is not None:
            plain_leaf.set_content(plain_text)
    elif plain_leaf is not None:
        plain_leaf.set_content(plain_text)
        if body_format == "html":
            plain_leaf.add_alternative(html_text, subtype="html")
    elif msg.is_multipart():
        part = MIMEPart()
        part.set_content(plain_text)
        part.add_alternative(html_text, subtype="html")
        msg.get_payload().insert(0, part)
    else:
        msg.set_content(plain_text)
        if body_format == "html":
            msg.add_alternative(html_text, subtype="html")


def plain_to_html(text: str) -> str:
    """Escape plain text and keep its line breaks."""
    escaped = html_lib.escape(text, quote=False)
    return "<div>" + escaped.replace("\n", "<br>\n") + "</div>"


_BLOCK_TAGS = {
    "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
    "blockquote", "ul", "ol", "table",
}


class _PlainTextExtractor(HTMLParser):
    """Turn HTML into readable plain text, keeping paragraph breaks and link URLs."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list = []
        self._skip = 0
        self._href: list = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "br":
            self.out.append("\n")
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in _BLOCK_TAGS:
            self.out.append("\n")
        if tag == "a":
            self._href.append(dict(attrs).get("href") or "")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS and tag != "li":
            self.out.append("\n")
        elif tag == "a" and self._href:
            href = self._href.pop()
            if href.startswith(("http://", "https://")):
                self.out.append(f" ({href})")

    def handle_data(self, data):
        if not self._skip:
            self.out.append(" ".join(data.split("\n")))


def html_to_plain(html_text: str) -> str:
    """Plain-text alternative for an HTML body."""
    parser = _PlainTextExtractor()
    parser.feed(html_text)
    parser.close()
    lines = [line.strip() for line in "".join(parser.out).split("\n")]
    text = "\n".join(lines)
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text.strip()


_TAGS_IN_PLAIN = re.compile(r"<(p|br|div|a\s+href)\b", re.IGNORECASE)
_ESCAPED_TAGS = re.compile(r"&lt;/?(p|br|div|a|ol|ul|li|strong|em)\b", re.IGNORECASE)
_MARKDOWN = re.compile(r"\[[^\]\n]+\]\(https?://[^)\s]+\)|\*\*[^*\n]+\*\*")


def render_check(msg) -> List[str]:
    """Check that a draft renders as rich text with no visible markup.

    Returns PASS, WARN and FAIL lines. Any FAIL means the recipient would
    see raw HTML or Markdown, or no formatting at all.
    """
    html_leaf = _body_leaf(msg, "html")
    plain_leaf = _body_leaf(msg, "plain")
    fails: List[str] = []
    if html_leaf is None:
        fails.append("FAIL: no text/html part, so the draft shows as plain text")
    else:
        html_text = html_leaf.get_content()
        if _ESCAPED_TAGS.search(html_text):
            fails.append(
                "FAIL: the text/html part contains escaped tags (e.g., &lt;p&gt;), "
                "so the recipient sees raw HTML"
            )
        if _MARKDOWN.search(html_to_plain(html_text)):
            fails.append(
                "FAIL: the text/html part contains Markdown syntax "
                "(e.g., [text](url) or **bold**) that was never converted"
            )
    if plain_leaf is not None and _TAGS_IN_PLAIN.search(plain_leaf.get_content()):
        fails.append("FAIL: the text/plain part contains HTML tags the recipient will see")
    if fails:
        return fails
    lines = ["PASS: renders as rich text"]
    if plain_leaf is None:
        lines.append("WARN: no text/plain alternative part")
    return lines


def load_attachment(spec: Dict[str, str]) -> NewAttachment:
    """Read one attachment spec: {'path'} or {'content' (base64), 'filename'}.

    Optional 'filename' and 'mime_type' override what is detected. Raises
    ValueError with the reason when the spec cannot be used.
    """
    file_path = spec.get("path")
    filename = spec.get("filename")
    mime_type = spec.get("mime_type")
    if file_path:
        path_obj = validate_file_path(file_path)
        if not path_obj.exists():
            raise ValueError(f"Attachment file not found: {file_path}")
        data = path_obj.read_bytes()
        filename = filename or path_obj.name
        if not mime_type:
            mime_type = mimetypes.guess_type(str(path_obj))[0]
    elif spec.get("content"):
        if not filename:
            raise ValueError("An attachment given as 'content' also needs a 'filename'.")
        try:
            data = base64.b64decode(spec["content"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"Attachment '{filename}' content is not valid base64.") from exc
    else:
        raise ValueError("Each attachment needs either 'path' or 'content' and 'filename'.")
    safe_name = "".join(ch for ch in filename if ch not in "\r\n\x00") or "attachment"
    return safe_name, mime_type or "application/octet-stream", data


def _decode_raw(raw_b64: str) -> bytes:
    return base64.urlsafe_b64decode(raw_b64 + "=" * (-len(raw_b64) % 4))


def _parse_raw(raw: bytes):
    return message_from_bytes(raw, policy=policy.default)


async def _fetch_draft_raw(service, draft_id: str) -> Tuple[dict, bytes]:
    draft = await asyncio.to_thread(
        service.users().drafts().get(userId="me", id=draft_id, format="raw").execute
    )
    return draft, _decode_raw(draft["message"]["raw"])


def _attachment_summary(msg) -> str:
    parts = []
    for part in msg.walk():
        if part.is_attachment():
            size = len(part.get_payload(decode=True) or b"")
            parts.append(f"{part.get_filename() or '(unnamed)'} ({part.get_content_type()}, {size:,} bytes)")
    return "; ".join(parts) or "none"


def _header_lines(msg, names: Sequence[str]) -> List[str]:
    return [f"{name}: {msg[name]}" for name in names if msg[name]]


def format_draft(draft: dict, msg, include_html: bool = True) -> str:
    """Readable view of a draft: headers, attachments, render check, bodies."""
    message = draft.get("message", {})
    lines = [
        f"Draft ID: {draft.get('id')}",
        f"Message ID: {message.get('id')}",
        f"Thread ID: {message.get('threadId')}",
        *_header_lines(msg, ("From", "To", "Cc", "Bcc", "Subject", "In-Reply-To", "References")),
        f"Attachments: {_attachment_summary(msg)}",
        "Render check:",
        *[f"  {line}" for line in render_check(msg)],
    ]
    plain_leaf = _body_leaf(msg, "plain")
    html_leaf = _body_leaf(msg, "html")
    if plain_leaf is not None:
        lines += ["", "--- text/plain ---", plain_leaf.get_content().rstrip()]
    if html_leaf is not None and include_html:
        html_text = html_leaf.get_content().rstrip()
        if len(html_text) > HTML_LIMIT:
            html_text = html_text[:HTML_LIMIT] + f"\n[HTML truncated at {HTML_LIMIT:,} characters]"
        lines += ["", "--- text/html ---", html_text]
    elif html_leaf is not None and plain_leaf is None:
        lines += ["", "--- text/html, shown as text ---", html_to_plain(html_leaf.get_content())]
    return "\n".join(lines)


async def _list_gmail_drafts_impl(
    service,
    user_google_email: str,
    query: Optional[str] = None,
    max_results: int = 25,
    page_token: Optional[str] = None,
) -> str:
    params = {"userId": "me", "maxResults": max(1, min(max_results, 100))}
    if query:
        params["q"] = query
    if page_token:
        params["pageToken"] = page_token
    listing = await asyncio.to_thread(service.users().drafts().list(**params).execute)
    drafts = listing.get("drafts", [])
    if not drafts:
        return f"No drafts found for {user_google_email}" + (f" matching '{query}'." if query else ".")

    semaphore = asyncio.Semaphore(5)

    async def headers_for(draft):
        async with semaphore:
            return await asyncio.to_thread(
                service.users()
                .messages()
                .get(
                    userId="me",
                    id=draft["message"]["id"],
                    format="metadata",
                    metadataHeaders=["To", "Cc", "Subject", "Date"],
                )
                .execute
            )

    messages = await asyncio.gather(*(headers_for(d) for d in drafts), return_exceptions=True)
    lines = [f"Found {len(drafts)} draft(s) for {user_google_email}:", ""]
    for index, (draft, message) in enumerate(zip(drafts, messages), start=1):
        lines.append(
            f"{index}. Draft ID: {draft['id']} | Message ID: {draft['message']['id']}"
            f" | Thread ID: {draft['message'].get('threadId')}"
        )
        if isinstance(message, Exception):
            lines.append(f"   (could not read headers: {message})")
            continue
        headers = {h["name"].lower(): h["value"] for h in message.get("payload", {}).get("headers", [])}
        lines.append(
            f"   To: {headers.get('to', '(none)')} | Subject: {headers.get('subject', '(no subject)')}"
            f" | Date: {headers.get('date', '')}"
        )
        if headers.get("cc"):
            lines.append(f"   Cc: {headers['cc']}")
        if message.get("snippet"):
            lines.append(f"   Preview: {html_lib.unescape(message['snippet'])}")
    if listing.get("nextPageToken"):
        lines += ["", f"More drafts: pass page_token='{listing['nextPageToken']}'"]
    return "\n".join(lines)


async def _get_gmail_draft_impl(
    service, user_google_email: str, draft_id: str, include_html: bool = True
) -> str:
    draft, raw = await _fetch_draft_raw(service, draft_id)
    return format_draft(draft, _parse_raw(raw), include_html=include_html)


async def _update_gmail_draft_impl(
    service,
    user_google_email: str,
    draft_id: str,
    subject: Optional[str] = None,
    body: Optional[str] = None,
    body_format: str = "plain",
    to: Optional[str] = None,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    from_name: Optional[str] = None,
    from_email: Optional[str] = None,
    thread_id: Optional[str] = None,
    in_reply_to: Optional[str] = None,
    references: Optional[str] = None,
    attachments: Optional[List[Dict[str, str]]] = None,
    remove_attachments: Optional[List[str]] = None,
) -> str:
    """Edit a draft in place. Fields left as None keep the draft's current value."""
    if body_format not in ("plain", "html"):
        raise ValueError("body_format must be 'plain' or 'html'.")
    new_files = [load_attachment(spec) for spec in attachments or []]
    draft, raw = await _fetch_draft_raw(service, draft_id)

    from_addr = None
    if from_name is not None or from_email is not None:
        current_name, current_email = parseaddr(_parse_raw(raw)["From"] or "")
        address = from_email or current_email or user_google_email
        name = current_name if from_name is None else from_name
        from_addr = formataddr((name, address)) if name else address

    edited = apply_draft_edits(
        raw,
        subject=subject,
        to=to,
        cc=cc,
        bcc=bcc,
        from_addr=from_addr,
        in_reply_to=in_reply_to,
        references=references,
        body=body,
        body_format=body_format,
        add_attachments=new_files,
        remove_attachments=remove_attachments,
    )
    message_body = {"raw": base64.urlsafe_b64encode(edited).decode()}
    thread = thread_id or draft.get("message", {}).get("threadId")
    if thread:
        message_body["threadId"] = thread
    updated = await asyncio.to_thread(
        service.users()
        .drafts()
        .update(userId="me", id=draft_id, body={"message": message_body})
        .execute
    )
    msg = _parse_raw(edited)
    lines = [
        f"Draft updated! Draft ID: {updated.get('id', draft_id)}",
        *_header_lines(msg, ("To", "Cc", "Bcc", "Subject")),
        f"Attachments: {_attachment_summary(msg)}",
        "Render check:",
        *[f"  {line}" for line in render_check(msg)],
    ]
    return "\n".join(lines)


async def _send_gmail_draft_impl(service, user_google_email: str, draft_id: str) -> str:
    draft, raw = await _fetch_draft_raw(service, draft_id)
    msg = _parse_raw(raw)
    if not (msg["To"] or msg["Cc"] or msg["Bcc"]):
        raise ValueError(f"Draft {draft_id} has no recipients. Add 'to' with update_gmail_draft first.")
    sent = await asyncio.to_thread(
        service.users().drafts().send(userId="me", body={"id": draft_id}).execute
    )
    return "\n".join(
        [
            f"Draft sent! Message ID: {sent.get('id')} | Thread ID: {sent.get('threadId')}",
            *_header_lines(msg, ("To", "Cc", "Bcc", "Subject")),
            f"Attachments: {_attachment_summary(msg)}",
        ]
    )


@server.tool()
@handle_http_errors("list_gmail_drafts", is_read_only=True, service_type="gmail")
@require_google_service("gmail", "gmail_read")
async def list_gmail_drafts(
    service,
    user_google_email: str,
    query: Annotated[
        Optional[str],
        Field(description="Optional Gmail search query to filter drafts (e.g., 'to:amy@example.com', 'subject:invoice')."),
    ] = None,
    max_results: Annotated[int, Field(description="Drafts per page, 1 to 100.")] = 25,
    page_token: Annotated[Optional[str], Field(description="Token from a previous call for the next page.")] = None,
) -> str:
    """
    Lists Gmail drafts, newest first, with draft ID, message ID, thread ID, To, Subject, Date and a preview.
    Use get_gmail_draft to read one draft in full.
    """
    logger.info(f"[list_gmail_drafts] Email: '{user_google_email}', Query: '{query}'")
    return await _list_gmail_drafts_impl(service, user_google_email, query, max_results, page_token)


@server.tool()
@handle_http_errors("get_gmail_draft", is_read_only=True, service_type="gmail")
@require_google_service("gmail", "gmail_read")
async def get_gmail_draft(
    service,
    user_google_email: str,
    draft_id: Annotated[str, Field(description="The draft ID (e.g., 'r-2839009715937805087').")],
    include_html: Annotated[bool, Field(description="Include the full text/html part.")] = True,
) -> str:
    """
    Reads one Gmail draft: headers (including Bcc and reply headers), attachments, the plain and HTML
    bodies, and a render check that reports FAIL when the recipient would see raw HTML or Markdown.
    """
    logger.info(f"[get_gmail_draft] Email: '{user_google_email}', Draft ID: '{draft_id}'")
    return await _get_gmail_draft_impl(service, user_google_email, draft_id, include_html)


@server.tool()
@handle_http_errors("update_gmail_draft", service_type="gmail")
@require_google_service("gmail", GMAIL_COMPOSE_SCOPE)
async def update_gmail_draft(
    service,
    user_google_email: str,
    draft_id: Annotated[str, Field(description="The ID of the draft to edit.")],
    subject: Annotated[Optional[str], Field(description="New subject.")] = None,
    body: Annotated[
        Optional[str],
        Field(description="New body. Replaces the whole body, including any signature and quoted text in it."),
    ] = None,
    body_format: Annotated[
        Literal["plain", "html"], Field(description="Format of 'body'. The other part is generated from it.")
    ] = "plain",
    to: Annotated[Optional[str], Field(description="New To. Empty string removes it.")] = None,
    cc: Annotated[Optional[str], Field(description="New Cc. Empty string removes it.")] = None,
    bcc: Annotated[Optional[str], Field(description="New Bcc. Empty string removes it.")] = None,
    from_name: Annotated[Optional[str], Field(description="New sender display name.")] = None,
    from_email: Annotated[Optional[str], Field(description="New 'Send As' alias address.")] = None,
    thread_id: Annotated[Optional[str], Field(description="Move the draft into this thread.")] = None,
    in_reply_to: Annotated[Optional[str], Field(description="New In-Reply-To Message-ID.")] = None,
    references: Annotated[Optional[str], Field(description="New References Message-ID chain.")] = None,
    attachments: Annotated[
        Optional[List[Dict[str, str]]],
        Field(
            description="Files to add. Each: 'path', OR 'content' (standard base64) + 'filename'; optional 'mime_type'. "
            "A file with the same name as an existing attachment replaces it."
        ),
    ] = None,
    remove_attachments: Annotated[
        Optional[List[str]], Field(description="Filenames of attachments to remove.")
    ] = None,
) -> str:
    """
    Edits an existing Gmail draft in place. Only the fields you pass change. Everything else on the
    draft (attachments, inline images, reply threading, Bcc, other headers) is kept. Returns the
    resulting headers, attachments and a render check.
    """
    logger.info(f"[update_gmail_draft] Email: '{user_google_email}', Draft ID: '{draft_id}'")
    return await _update_gmail_draft_impl(
        service,
        user_google_email,
        draft_id=draft_id,
        subject=subject,
        body=body,
        body_format=body_format,
        to=to,
        cc=cc,
        bcc=bcc,
        from_name=from_name,
        from_email=from_email,
        thread_id=thread_id,
        in_reply_to=in_reply_to,
        references=references,
        attachments=attachments,
        remove_attachments=remove_attachments,
    )


@server.tool()
@handle_http_errors("send_gmail_draft", service_type="gmail")
@require_google_service("gmail", GMAIL_COMPOSE_SCOPE)
async def send_gmail_draft(
    service,
    user_google_email: str,
    draft_id: Annotated[str, Field(description="The ID of the draft to send.")],
) -> str:
    """
    Sends an existing Gmail draft exactly as saved, then removes it from Drafts. Reply drafts stay in
    their thread. Returns the sent message ID and who it went to. Read the draft with get_gmail_draft first.
    """
    logger.info(f"[send_gmail_draft] Email: '{user_google_email}', Draft ID: '{draft_id}'")
    return await _send_gmail_draft_impl(service, user_google_email, draft_id)

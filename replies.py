"""Reads the owner's replies to the daily email from the sending Gmail inbox.

Only messages FROM an address in OWNER_EMAILS are used. Each handled
message gets the Gmail label "agent-done" so it is never handled twice.
"""
import email
import imaplib
import os
import re
from email.header import decode_header, make_header
from email.utils import parseaddr

DONE_LABEL = "agent-done"


def owner_emails() -> list:
    return [e.strip().lower() for e in os.getenv("OWNER_EMAILS", "").split(",") if e.strip()]


def _decode(value) -> str:
    try:
        return str(make_header(decode_header(value or "")))
    except Exception:
        return str(value or "")


def _plain_text(msg) -> str:
    """The plain-text body; falls back to HTML with the tags stripped."""
    plain, html_body = "", ""
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() == "multipart" or part.get("Content-Disposition", "").startswith("attachment"):
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if part.get_content_type() == "text/plain" and not plain:
            plain = text
        elif part.get_content_type() == "text/html" and not html_body:
            html_body = re.sub(r"<br\s*/?>|</p>|</div>", "\n", text, flags=re.I)
            html_body = re.sub(r"<[^>]+>", "", html_body)
    return plain or html_body


def strip_quoted(text: str) -> str:
    """Keeps only what they typed, not the old email quoted underneath."""
    text = text.replace("\r\n", "\n")
    # "On Mon, Dec 28, 2026 at 6:45 AM <someone> wrote:" (can wrap onto 2 lines)
    text = re.split(r"\n\s*On .{0,200}?wrote:\s*\n", "\n" + text, maxsplit=1, flags=re.S)[0]
    text = re.split(r"\n-{2,}\s*Original Message|\n_{5,}|\nFrom: .+\nSent: ", text, maxsplit=1)[0]
    lines = [ln for ln in text.split("\n") if not ln.lstrip().startswith(">")]
    return "\n".join(lines).strip()[:2000]


def fetch_owner_replies(gmail_address: str, app_password: str) -> tuple:
    """Returns (connection, [(imap_id, sender, subject, body)]).
    Call mark_done(connection, imap_id) after each one is handled, then
    connection.logout()."""
    owners = owner_emails()
    if not owners:
        return None, []
    conn = imaplib.IMAP4_SSL("imap.gmail.com")
    conn.login(gmail_address, app_password)
    conn.select("INBOX")
    # Note: Gmail search treats a label on ONE message as a label on the
    # whole thread, so "-label:agent-done" would hide new replies in an old
    # thread. Instead, search by sender and check each message's own labels.
    query = f'from:({" OR ".join(owners)}) newer_than:14d'
    status, data = conn.search(None, "X-GM-RAW", f'"{query}"')
    found = []
    for imap_id in (data[0].split() if status == "OK" and data and data[0] else []):
        status, labels = conn.fetch(imap_id, "(X-GM-LABELS)")
        if status == "OK" and labels and DONE_LABEL in str(labels[0]):
            continue                      # this message was already handled
        status, parts = conn.fetch(imap_id, "(BODY.PEEK[])")
        if status != "OK" or not parts or not isinstance(parts[0], tuple):
            continue
        msg = email.message_from_bytes(parts[0][1])
        sender = parseaddr(msg.get("From", ""))[1].lower()
        if sender not in owners:          # double check, never trust the search alone
            continue
        body = strip_quoted(_plain_text(msg))
        if body:
            found.append((imap_id, sender, _decode(msg.get("Subject")), body))
        else:
            mark_done(conn, imap_id)      # empty reply: nothing to do
    return conn, found


def mark_done(conn, imap_id) -> None:
    conn.store(imap_id, "+X-GM-LABELS", f"({DONE_LABEL})")

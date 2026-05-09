from __future__ import annotations
from datetime import datetime, timezone
import time
import threading
import types as _types
from typing import Any
import imaplib
from fastapi import FastAPI, File, HTTPException, UploadFile
from typing import List
import hashlib
import re
import os
from imap_tools import MailBox

from app.ai_client import API_KEY, answer_email_question, enhance_email
from app.email_service import load_smtp_settings, send_email_smtp
from app.excel_utils import (
    detect_email_column,
    detect_first_name_column,
    parse_excel,
    personalize_message,
)
from app.schemas import EmailActionRequest, EnhanceRequest, GenerateRequest, PreviewRequest, PromptQueryRequest, SendRequest
from app.manual import ManualEmailSender
from bounce_check import check_bounces

from app.database import (
    init_db,
    create_user,
    get_user_by_email,
    create_senders_table,
    add_sender,
    get_senders,
    get_sender_by_id,
)

app = FastAPI(title="AI Email Automation Agent")
FAST_CONTEXT_EMAIL_LIMIT = 30
FAST_BODY_CHAR_LIMIT = 350

init_db()
create_senders_table()


def _clean_human_date(text: str) -> str:
    cleaned = text.lower().strip()
    cleaned = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def _parse_human_date(text: str) -> datetime | None:
    value = _clean_human_date(text)
    patterns = [
        "%d %B %Y",
        "%d %b %Y",
        "%Y-%m-%d",
        "%d/%m/%Y",
        "%d-%m-%Y",
    ]
    for fmt in patterns:
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _extract_date_range_from_question(question: str) -> tuple[datetime | None, datetime | None]:
    match = re.search(r"from\s+(.+?)\s+to\s+(.+?)(?:$|[?.!,])", question, flags=re.IGNORECASE)
    if not match:
        return None, None

    start_raw, end_raw = match.group(1), match.group(2)
    start = _parse_human_date(start_raw)
    end = _parse_human_date(end_raw)
    if not start or not end:
        return None, None
    if end < start:
        start, end = end, start
    end = end.replace(hour=23, minute=59, second=59, microsecond=0)
    start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, end


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _active_mail_credentials() -> tuple[str, str]:
    active = state.get("active_sender")
    if active and active.get("email") and active.get("password"):
        return active["email"], active["password"]
    env_user = os.getenv("SMTP_USER", "").strip()
    env_pass = os.getenv("SMTP_PASSWORD", "").strip()
    if env_user and env_pass:
        return env_user, env_pass
    raise HTTPException(status_code=400, detail="No active sender credentials found for email insights.")


def _extract_sender_email(raw_from: str) -> str:
    match = re.search(r"<([^>]+)>", raw_from or "")
    if match:
        return match.group(1).strip().lower()
    return (raw_from or "").strip().lower()


def _detect_intent(question: str) -> str:
    q = question.lower()
    if "action item" in q or "todo" in q or "next step" in q:
        return "action_items"
    if "unread" in q or "follow up" in q or "follow-up" in q:
        return "unread_followups"
    if "urgent" in q or "asap" in q or "immediately" in q or "priority" in q:
        return "urgent_mails"
    if "summary" in q or "summarize" in q or "overview" in q:
        return "summary"
    return "general_qa"


def _fetch_inbox_snippets(
    start: datetime | None,
    end: datetime | None,
    max_emails: int,
    include_body: bool = True,
    unread_only: bool = False,
) -> list[dict[str, Any]]:
    imap_host = os.getenv("IMAP_HOST", "imap.gmail.com").strip() or "imap.gmail.com"
    imap_user, imap_pass = _active_mail_credentials()
    snippets: list[dict[str, Any]] = []
    with MailBox(imap_host).login(imap_user, imap_pass) as mailbox:
        if max_emails <= 0:
            message_iter = mailbox.fetch(reverse=True)
        else:
            message_iter = mailbox.fetch(limit=max_emails, reverse=True)
        for msg in message_iter:
            msg_time = _to_utc(msg.date)
            if start and end and (msg_time < start or msg_time > end):
                continue
            if unread_only and "\\Seen" in (msg.flags or ()):
                continue
            body = ""
            if include_body:
                body = (msg.text or msg.html or "").strip()
                if len(body) > FAST_BODY_CHAR_LIMIT:
                    body = body[:FAST_BODY_CHAR_LIMIT] + "...(truncated)"
            snippets.append(
                {
                    "uid": str(msg.uid),
                    "date": msg_time.isoformat(),
                    "from": msg.from_ or "",
                    "sender_email": _extract_sender_email(msg.from_ or ""),
                    "subject": msg.subject or "",
                    "body": body,
                    "seen": "\\Seen" in (msg.flags or ()),
                    "flags": list(msg.flags or ()),
                }
            )
    return snippets


def _build_grounded_note(snippets: list[dict[str, Any]]) -> str:
    sender_count = len({s.get("sender_email", "") for s in snippets if s.get("sender_email")})
    return f"Based on {len(snippets)} emails from {sender_count} unique senders."


def _rule_intent_answer(intent: str, snippets: list[dict[str, Any]]) -> str:
    grounded = _build_grounded_note(snippets)
    if intent == "unread_followups":
        unread = [s for s in snippets if not s.get("seen", False)]
        if not unread:
            return f"{grounded}\n\nNo unread follow-up emails found in the scanned set."
        lines = [f"{grounded}", "", "Unread follow-up candidates:"]
        for e in unread[:12]:
            lines.append(f"- {e.get('date','')} | {e.get('from','')} | {e.get('subject','(no subject)')}")
        return "\n".join(lines)
    if intent == "urgent_mails":
        urgent_words = ("urgent", "asap", "immediately", "priority", "critical", "high priority")
        urgent = [s for s in snippets if any(w in (s.get("subject", "") + " " + s.get("body", "")).lower() for w in urgent_words)]
        if not urgent:
            return f"{grounded}\n\nNo strongly urgent emails found in the scanned set."
        lines = [f"{grounded}", "", "Urgent email candidates:"]
        for e in urgent[:12]:
            lines.append(f"- {e.get('date','')} | {e.get('from','')} | {e.get('subject','(no subject)')}")
        return "\n".join(lines)
    return ""


def _imap_login_raw() -> tuple[imaplib.IMAP4_SSL, str]:
    imap_host = os.getenv("IMAP_HOST", "imap.gmail.com").strip() or "imap.gmail.com"
    user, password = _active_mail_credentials()
    client = imaplib.IMAP4_SSL(imap_host)
    client.login(user, password)
    return client, user


@app.post("/api/email-insights/query")
def email_insights_query(payload: PromptQueryRequest):
    intent = _detect_intent(payload.question)
    start, end = _extract_date_range_from_question(payload.question)
    snippets = _fetch_inbox_snippets(
        start,
        end,
        payload.max_emails,
        include_body=True,
        unread_only=(intent == "unread_followups"),
    )
    if not snippets:
        return {
            "success": True,
            "answer": (
                "No matching emails were found for your query. "
                "Try scanning more emails, changing the question, or verifying IMAP credentials."
            ),
            "intent": intent,
            "emails_used": 0,
            "senders_used": 0,
            "start_date": start.date().isoformat() if start else None,
            "end_date": end.date().isoformat() if end else None,
        }

    context_lines = []
    context_subset = snippets[:FAST_CONTEXT_EMAIL_LIMIT]
    for idx, item in enumerate(context_subset, start=1):
        context_lines.append(
            f"[Email {idx}]\n"
            f"UID: {item['uid']}\n"
            f"Date: {item['date']}\n"
            f"From: {item['from']}\n"
            f"Seen: {item['seen']}\n"
            f"Subject: {item['subject']}\n"
            f"Body: {item['body']}\n"
        )
    context = "\n".join(context_lines)
    rule_answer = _rule_intent_answer(intent, snippets)
    grounded_note = _build_grounded_note(snippets)
    history = payload.history if payload.use_memory else []
    answer = rule_answer or answer_email_question(payload.question, context, grounded_note, history)
    senders_used = len({s.get("sender_email", "") for s in snippets if s.get("sender_email")})
    return {
        "success": True,
        "answer": answer,
        "intent": intent,
        "emails_used": len(snippets),
        "senders_used": senders_used,
        "start_date": start.date().isoformat() if start else None,
        "end_date": end.date().isoformat() if end else None,
    }


@app.get("/api/email-insights/recent")
def email_insights_recent(limit: int = 40):
    capped = max(5, min(limit, 200))
    snippets = _fetch_inbox_snippets(None, None, capped, include_body=False, unread_only=False)
    return {"success": True, "emails": snippets}


@app.post("/api/email-insights/action")
def email_insights_action(payload: EmailActionRequest):
    action = payload.action.strip().lower()
    uid = payload.uid.strip()
    if action == "unsubscribe":
        snippets = _fetch_inbox_snippets(None, None, 60, include_body=True, unread_only=False)
        target = next((s for s in snippets if s.get("uid") == uid), None)
        if not target:
            raise HTTPException(status_code=404, detail="Email not found for unsubscribe guidance.")
        links = re.findall(r"https?://[^\s\"'<>]+", target.get("body", ""), flags=re.IGNORECASE)
        unsub_links = [u for u in links if "unsubscribe" in u.lower()]
        if not unsub_links:
            return {
                "success": True,
                "message": "No explicit unsubscribe link found in this email body.",
                "uid": uid,
            }
        return {
            "success": True,
            "message": "Potential unsubscribe links detected.",
            "uid": uid,
            "unsubscribe_links": unsub_links[:5],
        }

    client, _ = _imap_login_raw()
    try:
        client.select("INBOX")
        if action == "mark_important":
            typ, _ = client.uid("STORE", uid, "+FLAGS", "(\\Flagged)")
            if typ != "OK":
                raise HTTPException(status_code=400, detail="Failed to mark email as important.")
            return {"success": True, "message": "Email marked as important.", "uid": uid}
        if action == "mark_unread":
            typ, _ = client.uid("STORE", uid, "-FLAGS", "(\\Seen)")
            if typ != "OK":
                raise HTTPException(status_code=400, detail="Failed to mark as unread.")
            return {"success": True, "message": "Email marked as unread.", "uid": uid}
        if action == "mark_read":
            typ, _ = client.uid("STORE", uid, "+FLAGS", "(\\Seen)")
            if typ != "OK":
                raise HTTPException(status_code=400, detail="Failed to mark as read.")
            return {"success": True, "message": "Email marked as read.", "uid": uid}
        if action == "move_to_trash":
            trash_folder = os.getenv("IMAP_TRASH_FOLDER", "[Gmail]/Trash")
            typ, _ = client.uid("COPY", uid, trash_folder)
            if typ != "OK":
                raise HTTPException(status_code=400, detail=f"Failed to copy email to trash folder: {trash_folder}")
            typ, _ = client.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
            if typ != "OK":
                raise HTTPException(status_code=400, detail="Moved copy but failed to delete original.")
            client.expunge()
            return {"success": True, "message": f"Email moved to trash ({trash_folder}).", "uid": uid}
        raise HTTPException(status_code=400, detail="Unsupported action.")
    finally:
        try:
            client.logout()
        except Exception:
            pass


# ════════════════════════════════════════════
# PASSWORD HASH
# ════════════════════════════════════════════
def hash_password(password: str):
    return hashlib.sha256(password.encode()).hexdigest()


# ════════════════════════════════════════════
# AUTH ENDPOINTS (from AI_Email-shravani)
# ════════════════════════════════════════════
@app.post("/api/register")
def register(data: dict):
    name = data.get("name", "").strip()
    email = data.get("email", "").strip()
    phone = data.get("phone", "").strip()
    password = data.get("password", "")
    role = data.get("role", "individual")

    if len(name) < 3:
        raise HTTPException(400, "Name must be at least 3 characters")
    if not re.match(r"^[\w\.-]+@[\w\.-]+\.\w+$", email):
        raise HTTPException(400, "Invalid email format")
    if not phone.isdigit() or len(phone) != 10:
        raise HTTPException(400, "Phone must be 10 digits")
    if len(password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")

    success = create_user(name, email, phone, password, role)
    if success:
        return {"message": "User registered successfully"}
    else:
        raise HTTPException(400, "Email already exists")


@app.post("/api/login")
def login(data: dict):
    email = data.get("email", "").strip()
    password = data.get("password", "")

    user = get_user_by_email(email)
    if not user:
        raise HTTPException(400, "User not found")
    if hash_password(password) != user["password"]:
        raise HTTPException(400, "Invalid password")

    return {
        "user_id": user["id"],
        "name": user["name"],
        "email": user["email"],
        "role": user["role"],
    }


# ════════════════════════════════════════════
# SENDER MANAGEMENT ENDPOINTS (from AI_Email-shravani)
# ════════════════════════════════════════════
@app.post("/api/senders/add")
def api_add_sender(data: dict):
    user_id = data.get("user_id")
    name = data.get("name")
    org = data.get("organization_name")
    email = data.get("email")
    password = data.get("password")

    if not all([user_id, name, org, email, password]):
        raise HTTPException(400, "All fields required")
    if not re.match(r"^[\w\.-]+@[\w\.-]+\.\w+$", email):
        raise HTTPException(400, "Invalid email format")

    add_sender(user_id, name, org, email, password)
    return {"message": "Sender added"}


@app.get("/api/senders/{user_id}")
def api_get_senders(user_id: int):
    return {"senders": get_senders(user_id)}


@app.post("/api/senders/select")
def select_sender(data: dict):
    sender_id = data.get("sender_id")
    sender = get_sender_by_id(sender_id)
    if not sender:
        raise HTTPException(404, "Sender not found")
    state["active_sender"] = sender
    return {"message": "Sender selected", "active_email": sender["email"]}


# ════════════════════════════════════════════
# IN-MEMORY STATE (from main1.py)
# ════════════════════════════════════════════
state: dict[str, object] = {
    "rows": [],
    "first_name_column": None,
    "email_column": None,
    "stop_requested": False,
    "attachments": [],
    "active_sender": None,
    "send_stats": {
        "total_attempts": 0,
        "delivered": 0,
        "failed": 0,
        "skipped": 0,
    },
    "last_batch": None,
    "send_in_progress": False,
    "send_progress": {
        "total": 0,
        "processed": 0,
        "delivered": 0,
        "failed": 0,
        "skipped": 0,
        "bounced": 0,
        "current_email": None,
        "results": [],
    },
}


# ════════════════════════════════════════════
# ROOT
# ════════════════════════════════════════════
@app.get("/")
async def root() -> dict[str, object]:
    return {
        "service": "AI Email Automation Agent",
        "docs": "/docs",
        "frontend": "streamlit run streamlit_app.py",
    }


# ════════════════════════════════════════════
# FILE UPLOAD
# ════════════════════════════════════════════
@app.post("/api/upload-excel")
async def upload_excel(file: UploadFile = File(...)) -> dict[str, object]:
    if not file.filename.lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="Upload a valid Excel file (.xlsx or .xls).")
    content = await file.read()
    rows = parse_excel(content)
    first_name_column = detect_first_name_column(rows)
    email_column = detect_email_column(rows)
    state["rows"] = rows
    state["first_name_column"] = first_name_column
    state["email_column"] = email_column
    return {
        "success": True,
        "rows_count": len(rows),
        "columns": list(rows[0].keys()) if rows else [],
        "first_name_column": first_name_column,
        "email_column": email_column,
    }


@app.post("/api/upload-attachments")
async def upload_attachments(files: List[UploadFile] = File(...)):
    attachments = []
    for f in files:
        content = await f.read()
        attachments.append({"filename": f.filename, "content": content})
    state["attachments"] = attachments
    return {"attachments": [a["filename"] for a in attachments]}


# ════════════════════════════════════════════
# MESSAGE GENERATION / ENHANCEMENT
# ════════════════════════════════════════════
@app.post("/api/generate-message")
def generate_message(data: dict):
    objective = data.get("objective", "")
    msg = f"Hi {{first_name}},\n\n{objective}\n\nRegards,\nTeam"
    return {"message": msg}


@app.post("/api/enhance-message")
def enhance_message(data: dict):
    text = data.get("message", "")
    return {"message": enhance_email(text)}


@app.post("/api/preview")
async def preview_messages(payload: PreviewRequest) -> dict[str, object]:
    rows = state.get("rows", [])
    if not rows:
        raise HTTPException(status_code=400, detail="Upload Excel before preview.")
    first_name_column = state.get("first_name_column")
    previews = []
    for row in rows[: payload.limit]:
        previews.append(
            {
                "recipient": row,
                "message": personalize_message(payload.message_template, row, first_name_column),
            }
        )
    return {"success": True, "count": len(previews), "previews": previews}


# ════════════════════════════════════════════
# BOUNCE DETECTION
# ════════════════════════════════════════════
@app.get("/api/bounces")
def get_bounces():
    imap_host = os.getenv("IMAP_HOST")
    user = os.getenv("SMTP_USER")
    password = os.getenv("SMTP_PASSWORD")
    if not imap_host or not user or not password:
        return {"error": "IMAP config missing"}
    results = check_bounces(imap_host, user, password)
    return {"success": True, "count": len(results), "bounces": results}


def _record_send_result(stats: dict[str, int], status: str) -> None:
    stats["total_attempts"] += 1
    if status == "delivered":
        stats["delivered"] += 1
    elif status == "bounced" or status == "failed":
        stats["failed"] += 1
    else:
        stats["skipped"] += 1


# ════════════════════════════════════════════
# BACKGROUND SEND WORKER (from main1.py)
# ════════════════════════════════════════════
def _send_worker(subject: str, message_template: str) -> None:
    rows = state.get("rows", [])
    first_name_column = state.get("first_name_column")
    email_column = state.get("email_column")
    attachments = state.get("attachments", [])

    # Use active_sender if set (org user), else fallback to .env SMTP
    active = state.get("active_sender")
    if active:
        from app.email_service import SMTPSettings
        smtp = SMTPSettings(
            host="smtp.gmail.com",
            port=587,
            user=active["email"],
            password=active["password"],
            from_addr=active["email"],
            use_tls=True,
        )
    else:
        smtp = load_smtp_settings()

    stats: dict[str, int] = state["send_stats"]
    progress = state["send_progress"]
    progress.update({
        "total": len(rows),
        "processed": 0,
        "delivered": 0,
        "failed": 0,
        "skipped": 0,
        "bounced": 0,
        "current_email": None,
        "results": [],
    })
    state["send_in_progress"] = True
    state["stop_requested"] = False

    results: list[dict[str, Any]] = []

    for row in rows:
        if state.get("stop_requested"):
            print("🛑 STOP TRIGGERED")
            break

        if not email_column:
            entry = {"email": None, "status": "skipped", "detail": "No email column detected."}
            results.append(entry)
            progress["results"].append(entry)
            progress["skipped"] += 1
            progress["processed"] += 1
            _record_send_result(stats, "skipped")
            continue

        to_addr = str(row.get(email_column, "")).strip()
        if not to_addr:
            entry = {"email": None, "status": "skipped", "detail": "Empty email cell"}
            results.append(entry)
            progress["results"].append(entry)
            progress["skipped"] += 1
            progress["processed"] += 1
            _record_send_result(stats, "skipped")
            continue

        progress["current_email"] = to_addr
        body = personalize_message(message_template, row, first_name_column)

        if smtp:
            try:
                send_email_smtp(to_addr, subject, body, smtp, attachments)
                entry = {"email": to_addr, "status": "delivered", "detail": "Accepted by SMTP server"}
                _record_send_result(stats, "delivered")
                progress["delivered"] += 1
            except Exception as exc:
                entry = {"email": to_addr, "status": "failed", "detail": str(exc)}
                _record_send_result(stats, "failed")
                progress["failed"] += 1
        else:
            entry = {
                "email": to_addr,
                "status": "delivered",
                "detail": "Simulated (set SMTP_HOST and SMTP_FROM for real send)",
            }
            _record_send_result(stats, "delivered")
            progress["delivered"] += 1

        results.append(entry)
        progress["results"].append(entry)
        progress["processed"] += 1
        time.sleep(1)

    # Bounce check after all sends
    try:
        bounces = check_bounces()
        bounced_emails = {b["email"] for b in bounces if b.get("email")}
        for r in results:
            if r["email"] in bounced_emails:
                r["status"] = "bounced"
                r["detail"] = "Email bounced (invalid or rejected)"
                progress["bounced"] += 1
    except Exception:
        bounced_emails = set()

    bounce_count = sum(1 for r in results if r["status"] == "bounced")
    delivered_count = sum(1 for r in results if r["status"] == "delivered")
    failed_count = sum(1 for r in results if r["status"] == "failed")
    skipped_count = sum(1 for r in results if r["status"] == "skipped")

    state["last_batch"] = {
        "at": datetime.now(timezone.utc).isoformat(),
        "subject": subject,
        "mode": "smtp" if smtp else "demo",
        "total": len(results),
        "delivered": delivered_count,
        "failed": failed_count,
        "skipped": skipped_count,
        "bounced": bounce_count,
        "bounced_emails": list(bounced_emails) if "bounced_emails" in dir() else [],
        "results": results,
    }

    progress["current_email"] = None
    state["send_in_progress"] = False
    print("✅ Send worker finished.")


# ════════════════════════════════════════════
# /api/send — returns immediately, runs in background
# ════════════════════════════════════════════
@app.post("/api/send")
async def send_messages(payload: SendRequest) -> dict[str, object]:
    rows = state.get("rows", [])
    if not rows:
        raise HTTPException(status_code=400, detail="Upload Excel before send.")
    if state.get("send_in_progress"):
        raise HTTPException(status_code=409, detail="A send job is already running. Stop it first.")

    thread = threading.Thread(
        target=_send_worker,
        args=(payload.subject, payload.message_template),
        daemon=True,
    )
    thread.start()

    return {
        "success": True,
        "message": f"Send job started for {len(rows)} recipients. Poll /api/send-status for live updates.",
        "total_recipients": len(rows),
        "subject": payload.subject,
    }


# ════════════════════════════════════════════
# EMERGENCY STOP
# ════════════════════════════════════════════
@app.post("/api/stop")
def emergency_stop():
    state["stop_requested"] = True
    return {"message": "🛑 Emergency stop activated — will halt after the current email."}


@app.post("/api/stop/reset")
def reset_stop():
    state["stop_requested"] = False
    return {"message": "✅ Stop reset"}


# ════════════════════════════════════════════
# SEND STATUS (live progress)
# ════════════════════════════════════════════
@app.get("/api/send-status")
async def send_status() -> dict[str, object]:
    stats = state.get("send_stats", {})
    smtp = load_smtp_settings()
    progress = state.get("send_progress", {})
    in_progress = state.get("send_in_progress", False)

    return {
        "success": True,
        "send_in_progress": in_progress,
        "stop_requested": state.get("stop_requested", False),
        "progress": progress,
        "last_batch": state.get("last_batch"),
        "smtp_configured": smtp is not None,
        "delivery_note": (
            "SMTP success means your server accepted the message for delivery."
            if smtp
            else "Demo mode: set SMTP_* env vars for real sending.",
        ),
    }


# ════════════════════════════════════════════
# MANUAL MODE (from main1.py with browse support)
# ════════════════════════════════════════════
def _extend_sender(sender) -> None:
    if not hasattr(sender, "peek_at"):
        def _peek_at(self, index: int) -> dict:
            if not self.emails:
                return {"message": "No emails loaded"}
            idx = max(0, min(index, len(self.emails) - 1))
            e = self.emails[idx]
            sent_set = getattr(self, "_sent_indices", set())
            skip_set = getattr(self, "_skipped_indices", set())
            return {
                "index": idx,
                "total": len(self.emails),
                "to": e["to"],
                "subject": e["subject"],
                "body": e["body"],
                "status": "sent" if idx in sent_set else "skipped" if idx in skip_set else "pending",
            }
        sender.peek_at = _types.MethodType(_peek_at, sender)

    if not hasattr(sender, "go_prev"):
        def _go_prev(self) -> dict:
            if not hasattr(self, "current_index"):
                self.current_index = 0
            if self.current_index > 0:
                self.current_index -= 1
            return self.peek_at(self.current_index)
        sender.go_prev = _types.MethodType(_go_prev, sender)

    if not hasattr(sender, "go_next"):
        def _go_next(self) -> dict:
            if not hasattr(self, "current_index"):
                self.current_index = 0
            if self.current_index < len(self.emails) - 1:
                self.current_index += 1
            return self.peek_at(self.current_index)
        sender.go_next = _types.MethodType(_go_next, sender)

    if not hasattr(sender, "list_all"):
        def _list_all(self) -> dict:
            sent_set = getattr(self, "_sent_indices", set())
            skip_set = getattr(self, "_skipped_indices", set())
            current = getattr(self, "current_index", 0)
            return {
                "current_index": current,
                "total": len(self.emails),
                "contacts": [
                    {
                        "index": i,
                        "to": e["to"],
                        "status": "sent" if i in sent_set else "skipped" if i in skip_set else "pending",
                        "is_current": i == current,
                    }
                    for i, e in enumerate(self.emails)
                ],
            }
        sender.list_all = _types.MethodType(_list_all, sender)


def init_manual_sender(subject: str, message_template: str):
    rows = state.get("rows", [])
    first_name_column = state.get("first_name_column")
    email_column = state.get("email_column")
    attachments = state.get("attachments", [])

    # Use active_sender if set, else fallback to .env SMTP
    active = state.get("active_sender")
    if active:
        from app.email_service import SMTPSettings
        smtp = SMTPSettings(
            host="smtp.gmail.com",
            port=587,
            user=active["email"],
            password=active["password"],
            from_addr=active["email"],
            use_tls=True,
        )
    else:
        smtp = load_smtp_settings()

    emails = []
    for row in rows:
        if not email_column:
            continue
        to_addr = str(row.get(email_column, "")).strip()
        if not to_addr:
            continue
        body = personalize_message(message_template, row, first_name_column)
        emails.append({"to": to_addr, "subject": subject, "body": body, "attachments": attachments})
    sender = ManualEmailSender(emails, smtp, state)
    sender.current_index = 0
    _extend_sender(sender)
    state["manual_sender"] = sender


@app.post("/api/manual/init")
def manual_init(payload: SendRequest):
    init_manual_sender(payload.subject, payload.message_template)
    sender = state["manual_sender"]
    return {"success": True, "total": len(sender.emails)}


@app.post("/api/manual/preview")
def manual_preview():
    sender = state.get("manual_sender")
    if not sender:
        raise HTTPException(status_code=400, detail="Manual mode not initialized")
    email = sender.preview_next()
    if not email:
        return {"message": "No emails left"}
    return email


@app.post("/api/manual/send")
def manual_send(payload: SendRequest):
    if not state.get("manual_sender"):
        init_manual_sender(payload.subject, payload.message_template)
    sender = state["manual_sender"]
    result = sender.send_next()

    status_data = sender.status()
    stats = state["send_stats"]
    stats["total_attempts"] = status_data.get("sent", 0) + status_data.get("skipped", 0)
    stats["delivered"] = status_data.get("sent", 0)
    stats["skipped"] = status_data.get("skipped", 0)

    contacts = getattr(sender, "emails", [])
    sent_set = getattr(sender, "_sent_indices", set())
    skip_set = getattr(sender, "_skipped_indices", set())
    results = []
    for i, e in enumerate(contacts):
        s = "delivered" if i in sent_set else "skipped" if i in skip_set else "pending"
        results.append({"email": e["to"], "status": s, "detail": "Manual send"})

    state["last_batch"] = {
        "at": datetime.now(timezone.utc).isoformat(),
        "subject": payload.subject,
        "mode": "manual",
        "total": len(contacts),
        "delivered": len(sent_set),
        "failed": 0,
        "skipped": len(skip_set),
        "bounced": 0,
        "bounced_emails": [],
        "results": results,
    }
    return result


@app.post("/api/manual/skip")
def manual_skip():
    sender = state.get("manual_sender")
    if not sender:
        raise HTTPException(status_code=400, detail="Manual mode not initialized")
    return sender.skip_next()


@app.get("/api/manual/status")
def manual_status():
    sender = state.get("manual_sender")
    if not sender:
        return {"message": "Manual sender not started"}
    return sender.status()


@app.get("/api/manual/peek")
def manual_peek(index: int | None = None):
    sender = state.get("manual_sender")
    if not sender:
        raise HTTPException(status_code=400, detail="Manual mode not initialized")
    if index is None:
        index = getattr(sender, "current_index", 0)
    return sender.peek_at(index)


@app.post("/api/manual/go-prev")
def manual_go_prev():
    sender = state.get("manual_sender")
    if not sender:
        raise HTTPException(status_code=400, detail="Manual mode not initialized")
    return sender.go_prev()


@app.post("/api/manual/go-next")
def manual_go_next():
    sender = state.get("manual_sender")
    if not sender:
        raise HTTPException(status_code=400, detail="Manual mode not initialized")
    return sender.go_next()


@app.get("/api/manual/list")
def manual_list_all():
    sender = state.get("manual_sender")
    if not sender:
        raise HTTPException(status_code=400, detail="Manual mode not initialized")
    return sender.list_all()

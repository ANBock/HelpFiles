#!/usr/bin/env python3
"""
Outlook AI Email Responder
Reads unread Outlook emails and saves AI-drafted replies as Drafts
on a user-configured daily schedule.

Requirements: pip install -r requirements.txt
Platform:     Windows (requires Outlook desktop app + pywin32)
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime

import schedule
import requests
from gooey import Gooey, GooeyParser

try:
    import win32com.client
    OUTLOOK_AVAILABLE = True
except ImportError:
    OUTLOOK_AVAILABLE = False

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(_BASE_DIR, "config.json")
LOG_FILE = os.path.join(_BASE_DIR, "responder.log")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------


def load_config() -> dict:
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    return {}


def save_config(cfg: dict) -> None:
    with open(CONFIG_FILE, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)


# ---------------------------------------------------------------------------
# Outlook helpers
# ---------------------------------------------------------------------------


def _require_outlook():
    if not OUTLOOK_AVAILABLE:
        raise RuntimeError(
            "pywin32 is not installed or Outlook is unavailable.\n"
            "Run:  pip install pywin32\n"
            "Then re-run:  python -m win32com.client.makepy"
        )


def get_unread_emails(folder_name: str = "Inbox", max_count: int = 10) -> list:
    """Return up to *max_count* unread emails from the specified Outlook folder."""
    _require_outlook()

    outlook = win32com.client.Dispatch("Outlook.Application")
    ns = outlook.GetNamespace("MAPI")
    inbox = ns.GetDefaultFolder(6)  # 6 = olFolderInbox

    # Resolve a non-Inbox folder by walking siblings of Inbox
    if folder_name.strip().lower() != "inbox":
        target = None
        for folder in inbox.Parent.Folders:
            if folder.Name.lower() == folder_name.strip().lower():
                target = folder
                break
        if target is None:
            logger.warning("Folder '%s' not found — falling back to Inbox.", folder_name)
        else:
            inbox = target

    items = inbox.Items
    items.Sort("[ReceivedTime]", True)  # newest first

    emails = []
    for msg in items:
        if len(emails) >= max_count:
            break
        try:
            if msg.UnRead:
                emails.append(
                    {
                        "subject": msg.Subject,
                        "sender": msg.SenderEmailAddress,
                        "sender_name": msg.SenderName,
                        "body": msg.Body,
                        "received": str(msg.ReceivedTime),
                        "_msg": msg,  # COM object kept for Reply() call
                    }
                )
        except Exception:
            # Skip items that raise COM errors (calendar events, etc.)
            continue

    return emails


def create_draft_reply(original_msg, ai_text: str) -> bool:
    """Create a Reply, prepend the AI draft, and save it to Drafts."""
    try:
        reply = original_msg.Reply()
        # Prepend AI text; original quoted content is preserved below
        reply.Body = ai_text + "\n\n" + reply.Body
        reply.Save()
        return True
    except Exception as exc:
        logger.error("Failed to save draft: %s", exc)
        return False


# ---------------------------------------------------------------------------
# AI helper
# ---------------------------------------------------------------------------


def generate_response(
    email: dict,
    api_key: str,
    endpoint: str,
    model: str,
    system_prompt: str,
) -> str | None:
    """POST to the AI endpoint and return the drafted reply text, or None on failure."""
    user_content = (
        f"From: {email['sender_name']} <{email['sender']}>\n"
        f"Subject: {email['subject']}\n"
        f"Received: {email['received']}\n\n"
        f"{email['body']}"
    )

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": f"Draft a reply to this email:\n\n{user_content}",
            },
        ],
        "max_tokens": 1000,
        "temperature": 0.7,
    }

    try:
        resp = requests.post(endpoint, headers=headers, json=payload, timeout=30)
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]
    except requests.RequestException as exc:
        logger.error("API request error: %s", exc)
    except (KeyError, IndexError, ValueError) as exc:
        logger.error("Unexpected API response structure: %s", exc)

    return None


# ---------------------------------------------------------------------------
# Core job
# ---------------------------------------------------------------------------


def run_job(cfg: dict) -> None:
    """Read unread emails and save AI draft replies — this is the scheduled task."""
    logger.info("=== Job started at %s ===", datetime.now().strftime("%Y-%m-%d %H:%M"))

    try:
        emails = get_unread_emails(cfg["folder"], cfg["max_emails"])
    except RuntimeError as exc:
        logger.error("Cannot access Outlook: %s", exc)
        return

    logger.info("Found %d unread email(s).", len(emails))

    for email in emails:
        logger.info("Processing: %s", email["subject"])

        reply_text = generate_response(
            email,
            cfg["api_key"],
            cfg["endpoint"],
            cfg["model"],
            cfg["system_prompt"],
        )

        if reply_text:
            ok = create_draft_reply(email["_msg"], reply_text)
            logger.info(
                "Draft %s for: %s",
                "saved" if ok else "FAILED to save",
                email["subject"],
            )
        else:
            logger.warning("No AI response generated for: %s", email["subject"])

    logger.info("=== Job finished ===")


# ---------------------------------------------------------------------------
# Scheduler loop (blocks forever — runs in the main thread after GUI submit)
# ---------------------------------------------------------------------------


def scheduler_loop(cfg: dict, run_time: str, run_now: bool) -> None:
    if run_now:
        logger.info("Running job immediately (run-now flag set).")
        run_job(cfg)

    logger.info("Scheduler armed — will fire daily at %s.", run_time)
    schedule.every().day.at(run_time).do(run_job, cfg=cfg)

    while True:
        schedule.run_pending()
        time.sleep(30)  # poll every 30 s; low CPU, still reacts within half a minute


# ---------------------------------------------------------------------------
# Gooey GUI
# ---------------------------------------------------------------------------


@Gooey(
    program_name="Outlook AI Email Responder",
    program_description=(
        "Reads your unread Outlook emails and saves AI-drafted replies "
        "as Drafts on a configurable daily schedule."
    ),
    default_size=(760, 700),
    navigation="TABBED",
    show_success_modal=False,
    show_failure_modal=True,
    header_bg_color="#0078D4",  # Microsoft/Outlook blue
    body_bg_color="#F3F2F1",
    footer_bg_color="#E8E8E8",
    required_cols=1,
    optional_cols=1,
    terminal_font_family="Courier New",
    terminal_font_size=10,
)
def main() -> None:
    saved = load_config()

    parser = GooeyParser()

    # ── API Configuration ────────────────────────────────────────
    api_grp = parser.add_argument_group(
        "API Configuration",
        "Connection details for your AI service",
    )
    api_grp.add_argument(
        "--api-key",
        metavar="API Key",
        help="Your AI service API key (stored locally in config.json)",
        default=saved.get("api_key", ""),
        required=True,
        widget="PasswordField",
    )
    api_grp.add_argument(
        "--endpoint",
        metavar="API Endpoint URL",
        help="Full URL of the chat completions endpoint",
        default=saved.get("endpoint", "https://api.openai.com/v1/chat/completions"),
        required=True,
    )
    api_grp.add_argument(
        "--model",
        metavar="Model",
        help="Model identifier, e.g. gpt-4o, gpt-4, claude-sonnet-4-6",
        default=saved.get("model", "gpt-4o"),
    )

    # ── Schedule ─────────────────────────────────────────────────
    sched_grp = parser.add_argument_group(
        "Schedule",
        "When should the responder run?",
    )
    sched_grp.add_argument(
        "--schedule-time",
        metavar="Daily Run Time  (HH:MM — 24-hour)",
        help="Time the job fires every day",
        default=saved.get("schedule_time", "08:00"),
    )
    sched_grp.add_argument(
        "--run-now",
        metavar="Also run immediately on start",
        help="Process emails right away in addition to the scheduled time",
        action="store_true",
        default=saved.get("run_now", False),
        widget="CheckBox",
    )

    # ── Email Settings ───────────────────────────────────────────
    email_grp = parser.add_argument_group(
        "Email Settings",
        "Which emails should be processed?",
    )
    email_grp.add_argument(
        "--folder",
        metavar="Outlook Folder",
        help="Name of the Outlook folder to read (default: Inbox)",
        default=saved.get("folder", "Inbox"),
    )
    email_grp.add_argument(
        "--max-emails",
        metavar="Max Emails per Run",
        help="Maximum number of unread emails to process each run (1 – 50)",
        type=int,
        default=saved.get("max_emails", 10),
        widget="Slider",
        gooey_options={"min": 1, "max": 50},
    )

    # ── AI Prompt ────────────────────────────────────────────────
    prompt_grp = parser.add_argument_group(
        "AI Prompt",
        "Customise how the AI writes its replies",
    )
    prompt_grp.add_argument(
        "--system-prompt",
        metavar="System Prompt",
        help="Instructions that shape every AI reply",
        default=saved.get(
            "system_prompt",
            (
                "You are a professional email assistant. "
                "Draft clear, concise, and polite replies that match the tone "
                "of the original message. Do not invent facts. "
                "End with 'Best regards,' followed by a blank line."
            ),
        ),
        widget="Textarea",
    )

    args = parser.parse_args()

    cfg = {
        "api_key": args.api_key,
        "endpoint": args.endpoint,
        "model": args.model,
        "schedule_time": args.schedule_time,
        "run_now": args.run_now,
        "folder": args.folder,
        "max_emails": args.max_emails,
        "system_prompt": args.system_prompt,
    }
    save_config(cfg)

    logger.info(
        "Outlook AI Email Responder started. Scheduled daily at %s.",
        args.schedule_time,
    )

    scheduler_loop(cfg, args.schedule_time, args.run_now)


if __name__ == "__main__":
    main()

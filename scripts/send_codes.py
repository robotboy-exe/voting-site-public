#!/usr/bin/env python3
"""Gmail SMTP batch sender for voting codes (T040).

Real-batch activation stays blocked until SENDER_ALLOW_REAL_BATCH=1 is set after
the T134 prebatch gate is written. This script never logs codes, HMACs, email
bodies, or recipient addresses.
"""

from __future__ import annotations

import base64
import os
import random
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Callable, Mapping, Optional
from zoneinfo import ZoneInfo

import psycopg

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.prebatch import validate_prebatch_gate
from app.security import compute_code_hmac, normalize_voting_code

PACE_MIN_SECONDS = 2.0
PACE_MAX_SECONDS = 5.0
DEFAULT_BATCH_LIMIT = 50
MAX_BATCH_LIMIT = 100
MOST_RECENT_SENTENCE = "If you received more than one email, use the most recent code."
DEFAULT_HELPDESK_CONTACT = (
    "Contact the election help desk using the arrangement announced by the commission."
)


@dataclass(frozen=True)
class SenderSettings:
    admin_url: str
    hmac_key: bytes
    gmail_address: str
    gmail_app_password: str
    official_url: str
    timezone: str = "Africa/Lagos"
    helpdesk_contact: str = DEFAULT_HELPDESK_CONTACT
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_security: str = "starttls"
    smtp_timeout: float = 30.0
    allow_real_batch: bool = False
    batch_limit: int = DEFAULT_BATCH_LIMIT


def _parse_hmac_key(raw: str) -> bytes:
    try:
        decoded = base64.b64decode(raw, validate=True)
        if len(decoded) >= 32:
            return decoded
    except Exception:
        pass
    key = raw.encode("utf-8")
    if len(key) < 32:
        raise ValueError("VOTING_CODE_HMAC_KEY must be at least 32 bytes")
    return key


def load_sender_settings(env: Optional[Mapping[str, str]] = None) -> SenderSettings:
    env = os.environ if env is None else env

    def required(name: str) -> str:
        value = (env.get(name) or "").strip()
        if not value:
            raise ValueError(f"{name} is required")
        return value

    admin_url = required("DATABASE_URL_ADMIN")
    hmac_key = _parse_hmac_key(required("VOTING_CODE_HMAC_KEY"))
    gmail_address = required("GMAIL_ADDRESS")
    gmail_app_password = required("GMAIL_APP_PASSWORD")
    official_url = required("VOTING_URL")
    if not official_url.startswith("https://"):
        raise ValueError("VOTING_URL must be an https:// URL")

    timezone_name = (env.get("ELECTION_TIMEZONE") or "Africa/Lagos").strip() or "Africa/Lagos"
    try:
        ZoneInfo(timezone_name)
    except Exception as exc:
        raise ValueError(f"Invalid ELECTION_TIMEZONE: {timezone_name}") from exc

    smtp_security = (env.get("SMTP_SECURITY") or "starttls").strip().lower()
    if smtp_security not in ("starttls", "ssl"):
        raise ValueError("SMTP_SECURITY must be starttls or ssl")

    try:
        smtp_port = int(env.get("SMTP_PORT") or "587")
        smtp_timeout = float(env.get("SMTP_TIMEOUT") or "30")
        batch_limit = int(env.get("SENDER_BATCH_LIMIT") or str(DEFAULT_BATCH_LIMIT))
    except ValueError as exc:
        raise ValueError("SMTP_PORT, SMTP_TIMEOUT and SENDER_BATCH_LIMIT must be numeric") from exc

    if not 1 <= batch_limit <= MAX_BATCH_LIMIT:
        raise ValueError(f"SENDER_BATCH_LIMIT must be between 1 and {MAX_BATCH_LIMIT}")

    return SenderSettings(
        admin_url=admin_url,
        hmac_key=hmac_key,
        gmail_address=gmail_address,
        gmail_app_password=gmail_app_password,
        official_url=official_url,
        timezone=timezone_name,
        helpdesk_contact=(env.get("HELPDESK_CONTACT") or DEFAULT_HELPDESK_CONTACT).strip()
        or DEFAULT_HELPDESK_CONTACT,
        smtp_host=(env.get("SMTP_HOST") or "smtp.gmail.com").strip() or "smtp.gmail.com",
        smtp_port=smtp_port,
        smtp_security=smtp_security,
        smtp_timeout=smtp_timeout,
        allow_real_batch=(env.get("SENDER_ALLOW_REAL_BATCH") or "").strip() == "1",
        batch_limit=batch_limit,
    )


def group_code(code: str) -> str:
    normalized = normalize_voting_code(code)
    return "-".join(normalized[index : index + 4] for index in range(0, len(normalized), 4))


def format_local_time(value: datetime, timezone_name: str) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ZoneInfo(timezone_name)).strftime("%Y-%m-%d %H:%M %Z")


def build_email_body(
    code: str,
    official_url: str,
    scheduled_closes_at: datetime,
    timezone_name: str,
    helpdesk_contact: str,
) -> str:
    return (
        f"Your voting code is: {group_code(code)}\n\n"
        f"Official site: {official_url}\n\n"
        f"The election is scheduled to close at "
        f"{format_local_time(scheduled_closes_at, timezone_name)}.\n\n"
        "Enter your code only directly on the official site, never through a link.\n\n"
        f"{helpdesk_contact}\n\n"
        f"{MOST_RECENT_SENTENCE}\n"
    )


def _smtp_message_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def is_quota_error(exc: BaseException) -> bool:
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        for code, message in exc.recipients.values():
            if code == 550 and "5.4.5" in _smtp_message_text(message):
                return True
    code = getattr(exc, "smtp_code", None)
    message = getattr(exc, "smtp_error", "")
    return code == 550 and "5.4.5" in _smtp_message_text(message)


def safe_failure_note(exc: BaseException) -> str:
    code = getattr(exc, "smtp_code", None)
    if code is not None:
        return f"smtp_{code}"
    return type(exc).__name__


def _open_smtp(
    settings: SenderSettings,
    factory: Optional[Callable[[SenderSettings], object]] = None,
):
    if factory is not None:
        smtp = factory(settings)
    else:
        context = ssl.create_default_context()
        if settings.smtp_security == "ssl":
            smtp = smtplib.SMTP_SSL(
                settings.smtp_host,
                settings.smtp_port,
                timeout=settings.smtp_timeout,
                context=context,
            )
        else:
            smtp = smtplib.SMTP(
                settings.smtp_host,
                settings.smtp_port,
                timeout=settings.smtp_timeout,
            )

    if settings.smtp_security == "starttls":
        smtp.ehlo()
        smtp.starttls(context=ssl.create_default_context())
        smtp.ehlo()
    smtp.login(settings.gmail_address, settings.gmail_app_password)
    return smtp


def run(
    settings: SenderSettings,
    *,
    smtp_factory: Optional[Callable[[SenderSettings], object]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    rng: Optional[random.Random] = None,
    connect: Callable[..., object] = psycopg.connect,
    gate_path: Optional[Path] = None,
    skip_gate_check: bool = False,
) -> int:
    if not settings.allow_real_batch:
        print(
            "Real-batch sending is blocked: set SENDER_ALLOW_REAL_BATCH=1 only after "
            "the T134 prebatch gate is written.",
            file=sys.stderr,
        )
        return 3

    if not skip_gate_check:
        actual_gate = gate_path or Path("/etc/voting/prebatch-gate")
        valid, reason = validate_prebatch_gate(
            gate_path=actual_gate,
            repo_root=REPO_ROOT,
            enforce_ownership=(os.geteuid() == 0 or actual_gate == Path("/etc/voting/prebatch-gate")),
            check_worktree=True,
        )
        if not valid:
            print(f"Pre-batch gate validation failed: {reason}", file=sys.stderr)
            return 5

    rng = rng or random.Random()

    with connect(settings.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            quota = cur.execute("SELECT sender_quota_status();").fetchone()[0]
            if quota["remaining"] <= 0:
                print(
                    "Quota window not reset: "
                    f"sent_last_24h={quota['sent_last_24h']} cap={quota['cap']} remaining=0.",
                    file=sys.stderr,
                )
                return 4

            limit = min(settings.batch_limit, quota["remaining"])
            started = cur.execute("SELECT sender_start_batch(%s);", (limit,)).fetchone()[0]
            if started["status"] != "ok":
                print(f"Batch not started: {started['status']}.", file=sys.stderr)
                return 1

            batch_id = started["batch_id"]
            voters = started["voters"]
            if not voters:
                cur.execute(
                    "SELECT sender_finish_batch(%s, %s, %s);",
                    (batch_id, "completed", "no_eligible_voters"),
                )
                print("Batch completed: no eligible voters.")
                return 0

            sched = cur.execute("SELECT sender_get_schedule();").fetchone()[0]
            if sched.get("status") != "ok":
                cur.execute(
                    "SELECT sender_finish_batch(%s, %s, %s);",
                    (batch_id, "failed", f"schedule_{sched.get('status')}"),
                )
                print(f"Batch failed: schedule_{sched.get('status')}.", file=sys.stderr)
                return 1

            scheduled_opens_at = datetime.fromisoformat(str(sched["scheduled_opens_at"]))
            scheduled_closes_at = scheduled_opens_at + timedelta(minutes=sched["window_minutes"])

            sent = 0
            failed = 0
            skipped = 0

            try:
                smtp = _open_smtp(settings, smtp_factory)
            except Exception as exc:
                cur.execute(
                    "SELECT sender_finish_batch(%s, %s, %s);",
                    (batch_id, "failed", f"smtp_connect_{type(exc).__name__}"),
                )
                print("SMTP connection failed; batch failed.", file=sys.stderr)
                return 1

            try:
                for index, voter in enumerate(voters):
                    code = cur.execute("SELECT generate_voting_code();").fetchone()[0]
                    code_hmac = compute_code_hmac(
                        normalize_voting_code(code), settings.hmac_key
                    )
                    issued = cur.execute(
                        "SELECT sender_issue_code(%s, %s, %s);",
                        (batch_id, voter["voter_id"], code_hmac),
                    ).fetchone()[0]

                    if issued["status"] == "quota_exceeded":
                        cur.execute(
                            "SELECT sender_finish_batch(%s, %s, %s);",
                            (batch_id, "stopped_quota", "quota_exceeded"),
                        )
                        print(
                            "Quota exhausted during issuance; batch stopped.",
                            file=sys.stderr,
                        )
                        return 2
                    if issued["status"] == "already_voted":
                        skipped += 1
                        continue
                    if issued["status"] != "ok":
                        cur.execute(
                            "SELECT sender_finish_batch(%s, %s, %s);",
                            (batch_id, "failed", f"issue_{issued['status']}"),
                        )
                        print(
                            f"Batch failed: issue_{issued['status']}.",
                            file=sys.stderr,
                        )
                        return 1

                    code_id = issued["code_id"]
                    body = build_email_body(
                        code,
                        settings.official_url,
                        scheduled_closes_at,
                        settings.timezone,
                        settings.helpdesk_contact,
                    )
                    message = EmailMessage()
                    message["From"] = settings.gmail_address
                    message["To"] = voter["email"]
                    message["Subject"] = "Your voting code for the student election"
                    message.set_content(body)

                    try:
                        refused = smtp.sendmail(
                            settings.gmail_address,
                            [voter["email"]],
                            message.as_string(),
                        )
                        if refused:
                            raise smtplib.SMTPRecipientsRefused(refused)
                    except Exception as exc:
                        if is_quota_error(exc):
                            cur.execute(
                                "SELECT sender_finish_batch(%s, %s, %s);",
                                (batch_id, "stopped_quota", "quota_exceeded"),
                            )
                            print(
                                "SMTP quota response; batch stopped. "
                                "Resume after the window resets.",
                                file=sys.stderr,
                            )
                            return 2
                        cur.execute(
                            "SELECT sender_mark_failed(%s, %s, %s);",
                            (batch_id, code_id, safe_failure_note(exc)),
                        )
                        failed += 1
                    else:
                        cur.execute(
                            "SELECT sender_mark_sent(%s, %s);", (batch_id, code_id)
                        )
                        sent += 1

                    if index < len(voters) - 1:
                        sleep_fn(rng.uniform(PACE_MIN_SECONDS, PACE_MAX_SECONDS))
            finally:
                try:
                    smtp.quit()
                except Exception:
                    pass

            note = f"sent={sent} failed={failed} skipped={skipped}"
            cur.execute(
                "SELECT sender_finish_batch(%s, %s, %s);",
                (batch_id, "completed", note),
            )
            print(f"Batch completed: {note}.")
            return 0


def main(argv: Optional[list[str]] = None) -> int:
    try:
        settings = load_sender_settings()
    except ValueError as exc:
        print(f"Sender configuration error: {exc}", file=sys.stderr)
        return 1
    return run(settings)


if __name__ == "__main__":
    raise SystemExit(main())

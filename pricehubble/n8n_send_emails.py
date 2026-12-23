#!/usr/bin/env python3
"""
Loop through a CSV/TSV data set and POST {email, subject, message} to an n8n
webhook, which sends the email.

Every send is recorded in a log file (default: <dataset>.email-log.tsv), so
the script can be restarted at any time without emailing anyone twice:
  - addresses already logged as "sent" are skipped
  - "failed" rows are retried
  - a row logged as "pending" with no result (the script died mid-request) is
    "uncertain": n8n may or may not have sent it, so it is skipped unless you
    pass --retry-uncertain

The script runs under a supervisor that restarts it automatically if it
crashes. Ctrl-C stops it for good; rerun the same command to resume.

Message and subject are templates; {Column Name} is replaced with that row's
value, and {first_name} / {last_name} are derived from a Name column if
missing.

Usage:
  python3 n8n_send_emails.py data/leads.csv --webhook URL --subject "Your home page" \\
      --message-file message.txt --dry-run
  python3 n8n_send_emails.py data/leads.csv --webhook URL --message "Hi {first_name}, ..." --limit 5
  N8N_EMAIL_WEBHOOK=URL python3 n8n_send_emails.py data/leads.csv --message-file message.txt
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import string
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

CHILD_ENV = "N8N_SEND_EMAILS_CHILD"
LOG_HEADER = ["time", "email", "status", "http", "notes"]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
EMAIL_COLUMNS = ("email", "borr email", "e-mail", "email address")
EXIT_CONFIG = 3
SECRET_HEADER = "X-Webhook-Secret"


class ConfigError(Exception):
    pass


def clean(v: Any) -> str:
    return "" if v is None else str(v).strip()


def load_rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        sample = f.read(4096)
        f.seek(0)
        delimiter = "\t" if path.suffix.lower() == ".tsv" or sample.count("\t") > sample.count(",") else ","
        return [
            {clean(k): clean(v) for k, v in row.items() if k is not None}
            for row in csv.DictReader(f, delimiter=delimiter)
        ]


def pick_email_column(headers: list[str], preferred: Optional[str]) -> str:
    lower = {h.lower(): h for h in headers}
    if preferred:
        if preferred.lower() in lower:
            return lower[preferred.lower()]
        raise ConfigError(f"--email-column {preferred!r} not found. Headers: {headers}")
    for name in EMAIL_COLUMNS:
        if name in lower:
            return lower[name]
    raise ConfigError(f"Could not find an email column; pass --email-column. Headers: {headers}")


def template_fields(row: dict[str, str]) -> dict[str, str]:
    fields = dict(row)
    lower = {k.lower(): v for k, v in row.items()}
    name = lower.get("name", "")
    parts = name.split()
    fields.setdefault(
        "first_name",
        lower.get("first name") or lower.get("borrower first name") or (parts[0] if parts else ""),
    )
    fields.setdefault(
        "last_name",
        lower.get("last name") or lower.get("borrower last name") or " ".join(parts[1:]),
    )
    return fields


def check_template(template: str, headers: list[str]) -> None:
    available = set(template_fields({h: "" for h in headers}))
    missing = [
        field for _, field, _, _ in string.Formatter().parse(template)
        if field and field not in available
    ]
    if missing:
        raise ConfigError(f"Template uses unknown columns {missing}. Available: {sorted(available)}")


def load_log(path: Path) -> dict[str, str]:
    """Latest status per email address."""
    status: dict[str, str] = {}
    if not path.is_file():
        return status
    with path.open(newline="", encoding="utf-8") as f:
        for rec in csv.DictReader(f, delimiter="\t"):
            email = clean(rec.get("email")).lower()
            if email:
                status[email] = clean(rec.get("status"))
    return status


class Log:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.is_file() or path.stat().st_size == 0
        self.f = path.open("a", encoding="utf-8")
        if new:
            self.write_raw(LOG_HEADER)

    def write_raw(self, fields: list[str]) -> None:
        self.f.write("\t".join(f.replace("\t", " ").replace("\n", " ") for f in fields) + "\n")
        self.f.flush()
        os.fsync(self.f.fileno())

    def record(self, email: str, status: str, http: str = "", notes: str = "") -> None:
        self.write_raw([datetime.now().isoformat(timespec="seconds"), email, status, http, notes[:300]])


def post_json(
    url: str, payload: dict, timeout: float, secret: str = "", secret_header: str = SECRET_HEADER
) -> tuple[int, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if secret:
        headers[secret_header] = secret
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")
    except Exception as e:
        return 0, str(e)


def load_suppressions(paths: list[Path]) -> set[str]:
    """Email addresses found anywhere in the given files (one per line, CSV, pasted text...)."""
    emails: set[str] = set()
    for path in paths:
        if not path.is_file():
            raise ConfigError(f"--suppress file not found: {path}")
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        emails.update(m.lower() for m in re.findall(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[^@\s,;<>\"']+", text))
    return emails


def confirmed_sent(body: str) -> bool:
    """The Mailgun workflow's success response is {"status": "sent", ...}."""
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return False
    if isinstance(data, list) and data:
        data = data[0]
    return isinstance(data, dict) and data.get("status") == "sent"


def run(args: argparse.Namespace) -> int:
    rows = load_rows(args.dataset)
    if not rows:
        raise ConfigError("data set is empty")
    headers = list(rows[0])
    email_col = pick_email_column(headers, args.email_column)

    message = args.message
    if args.message_file:
        message = args.message_file.read_text(encoding="utf-8")
    if not message:
        raise ConfigError("pass --message or --message-file")
    check_template(message, headers)
    check_template(args.subject, headers)

    log_path: Path = args.log or args.dataset.with_name(args.dataset.stem + ".email-log.tsv")
    status = load_log(log_path)

    todo: list[tuple[int, str, dict]] = []
    seen: set[str] = set()
    suppressed = load_suppressions(args.suppress)
    counts = {"sent": 0, "uncertain": 0, "invalid": 0, "duplicate": 0, "opted out": 0}
    for i, row in enumerate(rows, 1):
        email = row.get(email_col, "")
        key = email.lower()
        if not EMAIL_RE.match(email):
            counts["invalid"] += 1
            print(f"[row {i}] SKIP invalid email: {email!r}", file=sys.stderr)
            continue
        if key in seen:
            counts["duplicate"] += 1
            continue
        seen.add(key)
        if key in suppressed:
            counts["opted out"] += 1
            continue
        prev = status.get(key)
        if prev == "sent":
            counts["sent"] += 1
            continue
        if prev in ("pending", "unconfirmed") and not args.retry_uncertain:
            counts["uncertain"] += 1
            print(f"[row {i}] SKIP uncertain ({prev} last run): {email}", file=sys.stderr)
            continue
        if args.limit and len(todo) >= args.limit:
            continue
        fields = template_fields(row)
        payload = {
            "email": email,
            "subject": args.subject.format_map(fields),
            "message": message.format_map(fields),
        }
        todo.append((i, email, payload))

    print(
        f"{len(rows)} rows: {counts['sent']} already sent, {counts['uncertain']} uncertain, "
        f"{counts['invalid']} invalid email, {counts['duplicate']} duplicate email, "
        f"{counts['opted out']} opted out, "
        f"{len(todo)} to send (log: {log_path})",
        file=sys.stderr,
    )

    if args.dry_run:
        for i, email, payload in todo[:3]:
            print(f"--- row {i}\n{json.dumps(payload, indent=2)}", file=sys.stderr)
        if len(todo) > 3:
            print(f"... and {len(todo) - 3} more", file=sys.stderr)
        return 0

    if not args.webhook:
        raise ConfigError("pass --webhook or set N8N_EMAIL_WEBHOOK")

    log = Log(log_path)
    failed = 0
    for n, (i, email, payload) in enumerate(todo, 1):
        log.record(email, "pending")
        for attempt in range(args.retries + 1):
            code, body = post_json(args.webhook, payload, args.timeout, args.secret, args.secret_header)
            if 200 <= code < 300 or (code != 0 and code < 500):
                break
            if attempt < args.retries:
                time.sleep(2 * (attempt + 1))
        if code in (401, 403, 404):
            log.record(email, "failed", str(code), body)
            sent = (
                f"sent header {args.secret_header!r} ({len(args.secret)} chars)"
                if args.secret
                else f"no secret sent: N8N_EMAIL_SECRET is not set in this terminal and --secret was not passed"
            )
            raise ConfigError(f"webhook returned {code}: {body[:200]} ({sent})")
        if 200 <= code < 300:
            if not confirmed_sent(body):
                log.record(email, "unconfirmed", str(code), body)
                raise ConfigError(
                    f"webhook returned {code} but not {{\"status\": \"sent\"}} (body: {body[:200]!r}). "
                    "Check the URL points at the Mailgun workflow and its Webhook node responds "
                    "'Using Respond to Webhook node'. This row is marked unconfirmed and skipped "
                    "unless you pass --retry-uncertain."
                )
            log.record(email, "sent", str(code), body)
            print(f"[{n}/{len(todo)}] row {i} {email}: sent {body[:80]}", file=sys.stderr)
        else:
            failed += 1
            log.record(email, "failed", str(code), body)
            print(f"[{n}/{len(todo)}] row {i} {email}: FAILED {code} {body[:120]}", file=sys.stderr)
        if args.sleep > 0:
            time.sleep(args.sleep)

    print(f"Done: {len(todo) - failed} sent, {failed} failed this run", file=sys.stderr)
    return 2 if failed else 0


def supervise(max_restarts: int, delay: float) -> int:
    """Re-run this script as a child process until it finishes or is stopped."""
    env = dict(os.environ, **{CHILD_ENV: "1"})
    restarts = 0
    while True:
        try:
            rc = subprocess.call([sys.executable, os.path.abspath(__file__), *sys.argv[1:]], env=env)
        except KeyboardInterrupt:
            print("\nStopped. Rerun the same command to resume.", file=sys.stderr)
            return 130
        if rc in (0, 2, EXIT_CONFIG):
            return rc
        if rc in (130, -2):
            print("\nStopped. Rerun the same command to resume.", file=sys.stderr)
            return 130
        if restarts >= max_restarts:
            print(f"Giving up after {restarts} restarts (exit code {rc})", file=sys.stderr)
            return rc
        restarts += 1
        print(
            f"Script exited with code {rc}; restarting in {delay:g}s "
            f"({restarts}/{max_restarts})...",
            file=sys.stderr,
        )
        try:
            time.sleep(delay)
        except KeyboardInterrupt:
            return 130


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("dataset", type=Path, help="CSV or TSV with an email column")
    ap.add_argument("--webhook", default=os.environ.get("N8N_EMAIL_WEBHOOK"), help="n8n webhook URL (or env N8N_EMAIL_WEBHOOK)")
    ap.add_argument("--secret", default=os.environ.get("N8N_EMAIL_SECRET", ""), help="Webhook Header Auth value (or env N8N_EMAIL_SECRET)")
    ap.add_argument(
        "--secret-header",
        default=os.environ.get("N8N_EMAIL_SECRET_HEADER", SECRET_HEADER),
        help=f"Header name from the n8n Header Auth credential (default {SECRET_HEADER}, or env N8N_EMAIL_SECRET_HEADER)",
    )
    ap.add_argument("--message", default="", help="Message template, e.g. 'Hi {first_name}'")
    ap.add_argument("--message-file", type=Path, default=None, help="Read the message template from a file")
    ap.add_argument("--subject", default="", help="Subject template")
    ap.add_argument("--email-column", default=None, help="Column with the email address (auto-detected)")
    ap.add_argument(
        "--suppress",
        type=Path,
        action="append",
        default=[],
        help="File of opted-out email addresses to skip (repeatable; any format, addresses are found by pattern)",
    )
    ap.add_argument("--log", type=Path, default=None, help="Send log (default: <dataset>.email-log.tsv)")
    ap.add_argument("--dry-run", action="store_true", help="Show payloads; send nothing")
    ap.add_argument("--limit", type=int, default=0, help="Max emails to send this run (0 = all)")
    ap.add_argument("--sleep", type=float, default=1.0, help="Seconds between sends")
    ap.add_argument("--retries", type=int, default=2, help="Retries on network/5xx errors")
    ap.add_argument("--timeout", type=float, default=60.0, help="Per-request timeout seconds")
    ap.add_argument("--retry-uncertain", action="store_true", help="Resend rows that died mid-send (may duplicate)")
    ap.add_argument("--max-restarts", type=int, default=20, help="Auto-restarts after a crash")
    ap.add_argument("--restart-delay", type=float, default=10.0, help="Seconds before restarting")
    ap.add_argument("--no-supervise", action="store_true", help="Run once without auto-restart")
    args = ap.parse_args()

    if not args.dataset.is_file():
        print(f"ERROR: file not found: {args.dataset}", file=sys.stderr)
        return EXIT_CONFIG

    if os.environ.get(CHILD_ENV) or args.no_supervise or args.dry_run:
        try:
            return run(args)
        except ConfigError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return EXIT_CONFIG
        except KeyboardInterrupt:
            return 130
    return supervise(args.max_restarts, args.restart_delay)


if __name__ == "__main__":
    raise SystemExit(main())

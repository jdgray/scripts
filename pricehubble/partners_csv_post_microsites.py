#!/usr/bin/env python3
"""
Read a Partners loan CSV, POST each row to n8n, write TSV for Sheets paste.

Columns out: Name, Street, Site, Result, Notes

Results are appended to the outfile as each row finishes, so a rerun with the
same outfile resumes: rows that already have a Site are skipped, failed rows
are retried. Outfile defaults to data/import-12.7.csv -> data/12.7/results.tsv.

Usage:
  python3 partners_csv_post_microsites.py data/import-12.7.csv
  python3 partners_csv_post_microsites.py data/import-12.7.csv --dry-run
  python3 partners_csv_post_microsites.py data/import-12.7.csv --limit 3
  python3 partners_csv_post_microsites.py data/import-12.7.csv --workers 4
  python3 partners_csv_post_microsites.py data/import-12.7.csv --outfile results.tsv

Example CSV row (header optional):
  Bryan Lynch,Joel Morgan,43971,386000,Conventional,3.375,520000,74.231,Refinancing,
  19315 MAHOGANY DR,Oregon City,OR,97045,1 Unit,Mary,Lynch,mlynch052798@gmail.com,
  831-776-2081,831-776-2081,...,520000,OwnerOccupied
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

DEFAULT_WEBHOOK = "https://pricehubble.app.n8n.cloud/webhook/22df6627-6f77-4a98-8e33-bdbe57a763ad"

# CSV header label (lower) -> canonical key
HEADER_ALIASES = {
    "name": "name",
    "loan officer": "loan_officer",
    "funded date": "funded_date",
    "total loan amt (w/ mip/ff)": "loan_amt",
    "total loan amt": "loan_amt",
    "loan type": "loan_type",
    "note rate": "note_rate",
    "property value": "property_value",
    "ltv": "ltv",
    "loan purpose": "loan_purpose",
    "subject property address": "street",
    "subject property city": "city",
    "subject property state": "state",
    "subject property zip": "post_code",
    "subject property type": "property_type_raw",
    "borrower first name": "first_name",
    "borrower last name": "last_name",
    "borr email": "email",
    "borr cell": "cell",
    "borr home phone": "home_phone",
    "appraised value": "appraised_value",
    "occupancy type": "occupancy",
}

# Positional fallback when no header
POS = {
    "name": 0,
    "loan_officer": 1,
    "funded_date": 2,
    "loan_amt": 3,
    "loan_type": 4,
    "note_rate": 5,
    "property_value": 6,
    "ltv": 7,
    "loan_purpose": 8,
    "street": 9,
    "city": 10,
    "state": 11,
    "post_code": 12,
    "property_type_raw": 13,
    "first_name": 14,
    "last_name": 15,
    "email": 16,
    "cell": 17,
    "home_phone": 18,
    "appraised_value": 29,
}


def clean(v: Any) -> str:
    if v is None:
        return ""
    s = str(v).strip()
    if s in ("-", "N/A", "n/a", "null", "None"):
        return ""
    return s


def to_num(v: Any) -> Optional[float]:
    s = clean(v).replace(",", "").replace("$", "")
    if not s:
        return None
    try:
        n = float(s)
    except ValueError:
        return None
    if n == 0:
        return None
    return int(n) if n == int(n) else n


def excel_serial_to_iso(v: Any) -> Optional[str]:
    s = clean(v)
    if not s or s == "0":
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s
    try:
        n = int(float(s))
    except ValueError:
        return None
    if n <= 0:
        return None
    return (date(1899, 12, 30) + timedelta(days=n)).isoformat()


def phone_e164(v: Any) -> Optional[str]:
    s = clean(v)
    if not s:
        return None
    digits = re.sub(r"\D", "", s)
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    return "+" + digits if digits else None


def map_property_type(raw: Any) -> str:
    t = clean(raw).lower()
    if "condo" in t or "apartment" in t:
        return "apartment"
    return "house"


def looks_like_header(row: list[str]) -> bool:
    joined = " ".join(clean(c).lower() for c in row[:16])
    return (
        "borrower" in joined
        or "subject property" in joined
        or (clean(row[0]).lower() == "name" and "loan" in joined)
    )


def row_to_dict(row: list[str], header_map: Optional[dict[str, int]]) -> dict[str, str]:
    out: dict[str, str] = {}
    if header_map:
        for key, idx in header_map.items():
            if idx < len(row):
                out[key] = clean(row[idx])
        return out
    for key, idx in POS.items():
        out[key] = clean(row[idx]) if idx < len(row) else ""
    return out


def build_payload(r: dict[str, str]) -> Optional[dict[str, Any]]:
    street = r.get("street", "")
    city = r.get("city", "")
    state = r.get("state", "")
    post = r.get("post_code", "")
    if "-" in post:
        post = post.split("-")[0]
    if len(post) > 5:
        post = post[:5]

    if not street or street.upper() == "TBD":
        return None
    if not city or not state or not post:
        return None

    purchase = to_num(r.get("property_value")) or to_num(r.get("appraised_value"))
    principal = to_num(r.get("loan_amt"))
    rate = to_num(r.get("note_rate"))
    anchor = excel_serial_to_iso(r.get("funded_date"))

    prop: dict[str, Any] = {
        "propertyType": map_property_type(r.get("property_type_raw")),
    }
    if purchase is not None:
        prop["purchasePrice"] = purchase
    if anchor:
        prop["anchorSale"] = anchor

    mort: dict[str, Any] = {}
    if principal is not None:
        mort["outstandingPrincipal"] = principal
    if rate is not None:
        mort["interestRatePct"] = rate

    payload: dict[str, Any] = {
        "street": street,
        "city": city,
        "state": state,
        "postCode": post,
        "firstName": r.get("first_name", ""),
        "lastName": r.get("last_name", ""),
        "email": r.get("email", ""),
        "phoneNumber": phone_e164(r.get("cell") or r.get("home_phone")),
        "property": prop,
    }
    if mort:
        payload["mortgage"] = mort
    return payload


def post_json(url: str, payload: dict, timeout: float = 180.0) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(body)
            except json.JSONDecodeError:
                return resp.status, {"raw": body}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"raw": body}
        return e.code, parsed
    except Exception as e:
        return 0, {"error": str(e)}


def extract_site(resp: Any) -> str:
    if not isinstance(resp, dict):
        return ""
    for key in (
        "micrositeUrl",
        "microsite_url",
        "pageUrl",
        "page_url",
        "url",
        "site",
    ):
        v = resp.get(key)
        if v:
            return str(v)
    for nest in ("data", "result", "body"):
        inner = resp.get(nest)
        if isinstance(inner, dict):
            s = extract_site(inner)
            if s:
                return s
    return ""


def extract_result(status: int, resp: Any) -> str:
    if isinstance(resp, dict):
        st = resp.get("status")
        if st:
            return str(st)
        if resp.get("error"):
            return "error"
    if 200 <= status < 300:
        return "ok"
    if status == 0:
        return "error"
    return f"http_{status}"


def extract_notes(status: int, resp: Any) -> str:
    if isinstance(resp, dict):
        err = resp.get("error") or resp.get("message")
        if err:
            return str(err)[:200]
        if resp.get("status") == "error" and resp.get("step"):
            return f"step={resp.get('step')}"
    return ""


def tsv_escape(s: str) -> str:
    return (s or "").replace("\t", " ").replace("\n", " ").replace("\r", "")


OUT_HEADER = ["Name", "Street", "Site", "Result", "Notes"]


def row_key(name: str, street: str) -> tuple[str, str]:
    norm = lambda s: re.sub(r"\s+", " ", s).strip().lower()
    return norm(name), norm(street)


def default_outfile(csv_path: Path) -> Path:
    stem = csv_path.stem
    if stem.startswith("import-"):
        stem = stem[len("import-"):]
    return csv_path.parent / stem / "results.tsv"


def load_results(path: Path) -> dict[tuple[str, str], list[str]]:
    """Existing outfile rows keyed by (name, street); later lines win."""
    results: dict[tuple[str, str], list[str]] = {}
    if not path.is_file():
        return results
    with path.open(newline="", encoding="utf-8") as f:
        for fields in csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE):
            if not fields or fields[:2] == OUT_HEADER[:2]:
                continue
            fields = (fields + [""] * len(OUT_HEADER))[: len(OUT_HEADER)]
            results[row_key(fields[0], fields[1])] = fields
    return results


def write_compacted(
    path: Path,
    order: list[tuple[str, str]],
    results: dict[tuple[str, str], list[str]],
) -> None:
    """Rewrite outfile with one line per row, in input order."""
    seen = set()
    lines = ["\t".join(OUT_HEADER)]
    for key in order + list(results):
        if key in seen or key not in results:
            continue
        seen.add(key)
        lines.append("\t".join(tsv_escape(x) for x in results[key]))
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)


def post_with_retries(
    url: str, payload: dict, retries: int, timeout: float
) -> tuple[int, Any]:
    for attempt in range(retries + 1):
        status, resp = post_json(url, payload, timeout=timeout)
        if status != 0 and status < 500:
            break
        if attempt < retries:
            time.sleep(2 * (attempt + 1))
    return status, resp


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("csv_path", type=Path, help="Path to loan CSV")
    ap.add_argument("--webhook", default=DEFAULT_WEBHOOK, help="n8n webhook URL")
    ap.add_argument("--dry-run", action="store_true", help="Do not POST or write outfile")
    ap.add_argument("--limit", type=int, default=0, help="Max rows to POST this run (0 = all)")
    ap.add_argument("--sleep", type=float, default=0.5, help="Delay after each POST, per worker")
    ap.add_argument("--workers", type=int, default=1, help="Parallel POSTs (default 1)")
    ap.add_argument("--retries", type=int, default=2, help="Retries on network/5xx errors")
    ap.add_argument("--timeout", type=float, default=180.0, help="Per-request timeout seconds")
    ap.add_argument(
        "--outfile",
        type=Path,
        default=None,
        help="Results TSV, also used to resume (default: <dir>/<date>/results.tsv)",
    )
    ap.add_argument("--force", action="store_true", help="POST rows even if they already have a Site")
    ap.add_argument("--payloads-out", type=Path, default=None, help="Write JSON payloads")
    args = ap.parse_args()

    if not args.csv_path.exists():
        print(f"ERROR: file not found: {args.csv_path}", file=sys.stderr)
        return 1

    with args.csv_path.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    if not rows:
        print("ERROR: empty CSV", file=sys.stderr)
        return 1

    header_map: Optional[dict[str, int]] = None
    start = 0
    if looks_like_header(rows[0]):
        header_map = {}
        for i, col in enumerate(rows[0]):
            key = HEADER_ALIASES.get(clean(col).lower())
            if key:
                header_map[key] = i
        start = 1

    outfile: Path = args.outfile or default_outfile(args.csv_path)
    results = load_results(outfile)
    if results:
        print(f"Resuming from {outfile} ({len(results)} rows recorded)", file=sys.stderr)

    order: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    todo: list[tuple[int, tuple[str, str], str, str, dict]] = []
    payloads_dump: list[dict] = []
    n_existing = n_skipped = 0

    for row in rows[start:]:
        if not row or not any(clean(c) for c in row):
            continue

        r = row_to_dict(row, header_map)
        name = (
            f"{r.get('first_name', '')} {r.get('last_name', '')}".strip()
            or r.get("name", "")
        )
        street_disp = ", ".join(
            p
            for p in [
                r.get("street", ""),
                r.get("city", ""),
                f"{r.get('state', '')} {r.get('post_code', '')}".strip(),
            ]
            if p
        )
        key = row_key(name, street_disp)
        if key in seen:
            continue
        seen.add(key)
        order.append(key)
        n = len(order)

        payload = build_payload(r)
        if payload is None:
            n_skipped += 1
            results[key] = [name, street_disp, "", "skipped", "no address"]
            print(f"[{n}] SKIP (no address): {name}", file=sys.stderr)
            continue

        prev = results.get(key)
        if prev and prev[2] and not args.force:
            n_existing += 1
            continue

        if args.limit and len(todo) >= args.limit:
            continue
        todo.append((n, key, name, street_disp, payload))
        payloads_dump.append(payload)

    print(
        f"{len(order)} rows: {n_existing} already have a site, "
        f"{n_skipped} skipped (no address), {len(todo)} to post",
        file=sys.stderr,
    )

    if args.dry_run:
        for n, _, name, _, payload in todo:
            print(f"[{n}] DRY-RUN: {name} -> {payload['street']}", file=sys.stderr)
        print(f"(dry run: would write {outfile})", file=sys.stderr)
    elif todo:
        outfile.parent.mkdir(parents=True, exist_ok=True)
        new_file = not outfile.is_file() or outfile.stat().st_size == 0
        lock = threading.Lock()
        done = 0

        def work(task: tuple) -> list[str]:
            _, _, name, street_disp, payload = task
            status, resp = post_with_retries(
                args.webhook, payload, args.retries, args.timeout
            )
            if args.sleep > 0:
                time.sleep(args.sleep)
            return [
                name,
                street_disp,
                extract_site(resp),
                extract_result(status, resp),
                extract_notes(status, resp),
            ]

        with outfile.open("a", encoding="utf-8") as out:
            if new_file:
                out.write("\t".join(OUT_HEADER) + "\n")
            def record(fut) -> None:
                nonlocal done
                n, key, name, _, _ = futures[fut]
                fields = fut.result()
                with lock:
                    results[key] = fields
                    out.write("\t".join(tsv_escape(x) for x in fields) + "\n")
                    out.flush()
                    done += 1
                print(
                    f"[{done}/{len(todo)}] row {n} {name}: {fields[3]} {fields[2]}",
                    file=sys.stderr,
                )

            pool = ThreadPoolExecutor(max_workers=max(1, args.workers))
            futures = {pool.submit(work, t): t for t in todo}
            interrupted = False
            try:
                for fut in as_completed(futures):
                    record(fut)
            except KeyboardInterrupt:
                interrupted = True
                for fut in futures:
                    fut.cancel()
                in_flight = [f for f in futures if not f.cancelled() and not f.done()]
                print(
                    f"\nInterrupted; waiting for {len(in_flight)} in-flight POSTs "
                    "so they are recorded (Ctrl-C again to abort)...",
                    file=sys.stderr,
                )
                for fut in as_completed(in_flight):
                    record(fut)
            pool.shutdown()
        if interrupted:
            write_compacted(outfile, order, results)
            print(f"Saved progress to {outfile}. Rerun the same command to resume.", file=sys.stderr)
            return 130

    if not args.dry_run and outfile.is_file():
        write_compacted(outfile, order, results)
        print(f"Wrote {outfile}", file=sys.stderr)

    missing = [
        k for k in order
        if results.get(k, OUT_HEADER)[3] != "skipped" and not results.get(k, [""] * 3)[2]
    ]
    if not args.dry_run:
        n_ok = len(order) - len(missing) - n_skipped
        print(f"{n_ok} rows have a site, {len(missing)} still missing", file=sys.stderr)

    if args.payloads_out:
        args.payloads_out.parent.mkdir(parents=True, exist_ok=True)
        args.payloads_out.write_text(
            json.dumps(payloads_dump, indent=2), encoding="utf-8"
        )
        print(
            f"Wrote {len(payloads_dump)} payloads -> {args.payloads_out}",
            file=sys.stderr,
        )
    return 0 if args.dry_run or not missing else 2


if __name__ == "__main__":
    raise SystemExit(main())

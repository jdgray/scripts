#!/usr/bin/env python3
"""
Join microsite results (Name, Street, Site) with the import CSV (names, emails)
into an email list for n8n_send_emails.py. Only rows with a Site are included.

Usage:
  python3 build_email_list.py data/import-12.7.csv data/12.7/results.tsv
  python3 build_email_list.py data/import-12.7.csv data/12.7/results.tsv --outfile data/12.7/email-list.csv
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

from partners_csv_post_microsites import (
    HEADER_ALIASES,
    clean,
    load_results,
    looks_like_header,
    row_key,
    row_to_dict,
)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("import_csv", type=Path, help="CSV that was imported (has emails)")
    ap.add_argument("results_tsv", type=Path, help="Results from partners_csv_post_microsites.py")
    ap.add_argument("--outfile", type=Path, default=None, help="Default: <results dir>/email-list.csv")
    args = ap.parse_args()

    results = load_results(args.results_tsv)
    with args.import_csv.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    if not rows or not looks_like_header(rows[0]):
        print("ERROR: import CSV needs a header row", file=sys.stderr)
        return 1
    header_map = {
        HEADER_ALIASES[clean(c).lower()]: i
        for i, c in enumerate(rows[0])
        if clean(c).lower() in HEADER_ALIASES
    }

    outfile = args.outfile or args.results_tsv.with_name("email-list.csv")
    written = no_site = no_email = 0
    with outfile.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["first_name", "last_name", "Email", "Street", "Site"])
        for row in rows[1:]:
            if not any(clean(c) for c in row):
                continue
            r = row_to_dict(row, header_map)
            name = f"{r.get('first_name', '')} {r.get('last_name', '')}".strip()
            street = ", ".join(
                p for p in [
                    r.get("street", ""),
                    r.get("city", ""),
                    f"{r.get('state', '')} {r.get('post_code', '')}".strip(),
                ] if p
            )
            res = results.get(row_key(name, street))
            if not res or not res[2]:
                no_site += 1
                continue
            if not r.get("email"):
                no_email += 1
                continue
            first, last = (n.title() if n.isupper() else n for n in (r.get("first_name", ""), r.get("last_name", "")))
            w.writerow([first, last, r["email"], street, res[2]])
            written += 1

    print(f"Wrote {written} rows to {outfile} ({no_site} without a site, {no_email} without an email)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

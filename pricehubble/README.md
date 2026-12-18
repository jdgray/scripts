# PriceHubble scripts

Scripts for turning a lender's loan/lead list into PriceHubble microsites and then sending those leads to CiNDIE. They use only the Python 3 standard library.

The usual flow is:

1. `partners_csv_post_microsites.py` creates a microsite for each row of a loan CSV and outputs a TSV containing the site URLs.
2. `partners_microsite_urls_to_dossier_ids.py` looks up the PriceHubble dossier id for each microsite URL.
3. `partners_csv_post_cindie_leads.py` posts each lead (name, phone, microsite, dossier id) to the CiNDIE webhook.

Every script accepts `--limit N`, so you can try a few rows first. The scripts that POST data also have `--dry-run`.

## 1. Create microsites

`partners_csv_post_microsites.py` reads a loan CSV, POSTs each row to the n8n webhook, and writes a results TSV (`Name, Street, Site, Result, Notes`) you can paste into Sheets.

By default the results go to a folder named after the input file: `data/import-12.7.csv` writes `data/12.7/results.tsv`. The folder is created if it doesn't exist.

Runs can be resumed:

- Each result is appended to the results file as soon as its row finishes, so a crash or Ctrl-C doesn't lose finished rows. After Ctrl-C, the script waits for in-flight requests and records them before exiting.
- When you rerun the same command, rows that already have a `Site` in the results file are skipped. Rows that failed or haven't been posted yet are sent. Rows are matched by name plus address.
- At the end, the results file is rewritten in input order with one line per row.
- Network errors and HTTP 5xx responses are retried (`--retries`, default 2).
- The script exits with `0` when every row has a site and `2` when some are still missing. Rerun until it returns `0`.

Input is a CSV laid out like `data/import-9.30.csv`:

```
Funded Date,Total Loan Amt (w/ MIP/FF),Loan Type,Interest Rate,Subject Property Address,Subject Property City,Subject Property State,Subject Property Zip,Borrower First Name,Borrower Last Name,Borr Email,Borr Cell
12/19/23,"$373,450.00",Conventional,7.625,2465 Northgate Ave NE,Salem,OR,97301,Emily,Sitton,sitton10@gmail.com,503-880-2123
```

A header row is optional. Without one, the script uses the raw Partners export column order (see the `POS` map in the script). Rows that have no street, city, state or zip are skipped.

```sh
# Preview without posting
python3 partners_csv_post_microsites.py data/import-12.7.csv --dry-run

# Post 3 rows that don't have a site yet
python3 partners_csv_post_microsites.py data/import-12.7.csv --limit 3

# Post everything (results go to data/12.7/results.tsv). Rerun the same command to resume.
python3 partners_csv_post_microsites.py data/import-12.7.csv

# Post 4 rows at a time
python3 partners_csv_post_microsites.py data/import-12.7.csv --workers 4

# Use a different results file
python3 partners_csv_post_microsites.py data/import-12.7.csv --outfile data/12.7/results-b.tsv

# Also save the JSON payloads that were sent
python3 partners_csv_post_microsites.py data/import-12.7.csv --payloads-out data/12.7/payloads.json
```

Options:

| Option | Default | Description |
| --- | --- | --- |
| `--dry-run` | off | Show what would be posted, without POSTing or writing the results file |
| `--limit N` | `0` (all) | Max rows to POST this run (rows that already have a site don't count) |
| `--workers N` | `1` | Number of POSTs to run in parallel |
| `--sleep S` | `0.5` | Seconds each worker waits after a POST |
| `--retries N` | `2` | Retries on network errors or HTTP 5xx |
| `--timeout S` | `180` | Per-request timeout |
| `--outfile PATH` | `<dir>/<date>/results.tsv` | Results TSV, also read when resuming |
| `--force` | off | POST rows again even if they already have a site |
| `--payloads-out PATH` | none | Write the JSON payloads to a file |
| `--webhook URL` | n8n webhook | Override the target webhook |

Parallel posting: each n8n request takes a few seconds, so `--workers 4` is roughly 4x faster. n8n Cloud plans cap how many executions run at once, and requests over the cap queue up or fail, which can cause timeouts. Start with `--workers 3` or `4` on a small `--limit`, and check that the results come back `ok` before raising the number. Failed rows are retried the next time you run the command.

## 2. Resolve microsite URLs to dossier ids

`partners_microsite_urls_to_dossier_ids.py` reads a CSV with a microsite URL column (e.g. `https://dash.pricehubble.com/pb/<slug>`), asks PriceHubble for each page's JWT, and adds the columns `dossier_id`, `dossier_urn`, `pb_slug` and `resolve_status`.

The script finds the URL column automatically when it's named something like `Site`, `URL` or `microsite_url`. Otherwise, pass `--url-column`. The usual input is step 1's results saved as CSV.

```sh
# Writes sites_with_dossier_ids.csv next to the input
python3 partners_microsite_urls_to_dossier_ids.py sites.csv

# Choose the output file
python3 partners_microsite_urls_to_dossier_ids.py sites.csv --outfile with_dossiers.csv

# Specify the URL column and only process 5 rows
python3 partners_microsite_urls_to_dossier_ids.py sites.csv --url-column Site --limit 5

# Wait longer between API calls
python3 partners_microsite_urls_to_dossier_ids.py sites.csv --delay 0.2
```

Options:

| Option | Default | Description |
| --- | --- | --- |
| `--outfile PATH` | `<input>_with_dossier_ids.csv` | Output CSV |
| `--url-column NAME` | auto-detect | Column containing the microsite URL |
| `--limit N` | `0` (all) | Only process the first N rows |
| `--delay S` | `0.15` | Seconds between API calls |
| `--timeout S` | `30` | Per-request timeout |

The script exits with code `2` if any row failed to resolve.

## 3. Send leads to CiNDIE

`partners_csv_post_cindie_leads.py` reads an export CSV and POSTs each row to the CiNDIE webhook, with an intro message that includes the person's microsite link. It prints a results TSV.

Input needs the columns `Name`, `Street`, `Site`, `dossier_id` and `cell` (or `Borr Cell` / `phone`). An example is `data/export-9.30.csv`, which is step 2's output with a `cell` column added:

```
Name,Street,Site,Result,dossier_id,dossier_urn,pb_slug,resolve_status,cell
Emily Sitton,"2465 Northgate Ave NE, Salem, OR 97301",https://dash.pricehubble.com/pb/EnMKCgszQDcbIPmeZWR3o6So,ok,a4fe54ba-...,urn:phi:dossier:a4fe54ba-...,EnMKCgszQDcbIPmeZWR3o6So,ok,503-880-2123
```

Rows without a dossier id, phone, microsite URL or first name are skipped.

```sh
# Preview without posting
python3 partners_csv_post_cindie_leads.py --csv data/export-9.30.csv --dry-run

# Post the first 3 rows
python3 partners_csv_post_cindie_leads.py --csv data/export-9.30.csv --limit 3

# Post everything and save the results (the CSV can also be passed positionally)
python3 partners_csv_post_cindie_leads.py data/export-9.30.csv --outfile results.tsv

# Save the payloads as JSON lines during a dry run
python3 partners_csv_post_cindie_leads.py data/export-9.30.csv --dry-run --dump-json payloads.jsonl

# Use a different webhook secret
CINDIE_WEBHOOK_SECRET=cwhsec_... python3 partners_csv_post_cindie_leads.py data/export-9.30.csv
```

Options:

| Option | Default | Description |
| --- | --- | --- |
| `--csv PATH` / positional | `DEFAULT_CSV` in script | Export CSV |
| `--dry-run` | off | Build payloads without POSTing |
| `--limit N` | `0` (all) | Max rows to process |
| `--sleep S` | `0.35` | Seconds between POSTs |
| `--outfile PATH` | none | Write the results TSV |
| `--dump-json PATH` | none | Write each payload as JSON lines |
| `--webhook URL` | CiNDIE webhook | Override the target webhook |
| `--secret SECRET` | `$CINDIE_WEBHOOK_SECRET` or built-in | Webhook secret header |

## Send emails through n8n

`n8n_send_emails.py` loops through a CSV or TSV and POSTs `{"email", "subject", "message"}` to an n8n webhook, and the n8n workflow sends the email. In the subject and message, `{Column Name}` is replaced with that row's value. If there's a `Name` column, `{first_name}` and `{last_name}` are also available.

- **No double sends:** every send is written to `<dataset>.email-log.tsv`. When you rerun the same command, addresses already marked `sent` are skipped and `failed` ones are retried.
- **Uncertain rows:** if the script died during a request, n8n may or may not have sent that email. Those rows are skipped unless you pass `--retry-uncertain`.
- **Auto-restart:** if the script crashes or is killed, it restarts itself up to `--max-restarts` times (default 20). Ctrl-C stops it for good.
- **Duplicates and bad addresses:** an address that appears twice is only emailed once, and invalid addresses are skipped.

```sh
# Preview the first 3 emails; nothing is sent
python3 n8n_send_emails.py data/leads.csv --subject "Your home page, {first_name}" \
  --message-file message.txt --dry-run

# Send 5, then everything (rerun the same command to resume)
export N8N_EMAIL_WEBHOOK=https://<your-n8n>/webhook/<id>
python3 n8n_send_emails.py data/leads.csv --subject "Your home page" --message-file message.txt --limit 5
python3 n8n_send_emails.py data/leads.csv --subject "Your home page" --message-file message.txt
```

### n8n workflow (Mailgun)

Import `n8n/send-email-mailgun.json` in n8n (**Workflows → Import from File**), then do the following:

1. **Webhook** node: create a **Header Auth** credential named `X-Webhook-Secret` with a long random value (for example from `openssl rand -hex 24`).
2. **Mailgun** node: choose your Mailgun credential, and change **From** to an address on your Mailgun sending domain.
3. Activate the workflow, then copy the **Production URL** from the Webhook node.

```sh
export N8N_EMAIL_WEBHOOK=https://<your-n8n>/webhook/send-email
export N8N_EMAIL_SECRET=<the header auth value>
```

The workflow responds `200` when Mailgun accepts the email, `502` when Mailgun rejects it (the script records it as `failed` and retries on the next run), and `400` when the email or message is missing. If the secret is wrong, n8n returns `403` and the script stops right away. It sends a plain-text email plus an HTML version with clickable links.

## Data layout

- `data/raw/`: original spreadsheets from lenders (e.g. `.xlsx`)
- `data/import-<date>.csv`: input for step 1
- `data/<date>/results*.tsv`: output from step 1
- `data/export-<date>.csv`: input for step 3

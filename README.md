# Slip Watch

Slip Watch reads vendor emails and flags late shipments before they become a problem.

It checks what each vendor says ("delayed", "revised date 21 Dec", "dispatched 180 of 300") against your purchase orders. Then it tells you which orders are **Late**, **At risk** or on **Watch**, gives the reason, and quotes the sentence the vendor wrote.

```
Vendor email ─► parse ─► extract (AI) ─► match to PO ─► risk rules ─► alert + dashboard
                                                         ▲
                              daily check (catches silent vendors and overdue POs)
```

## What it detects

| Signal | Example | Level |
|---|---|---|
| Overdue | Need-by date has passed and nothing was delivered | Late |
| ETA after need-by | "Revised delivery 21 Dec", need-by 17 Dec | At risk |
| Delay pushes past need-by | "late by 4 days" with 3 days left | At risk |
| Partial shipment | "dispatched 180 of 300" | At risk |
| Cancelled / on hold | "unable to supply", "payment pending" | At risk |
| Not dispatched close to need-by | No dispatch with ≤ 4 days left | At risk |
| Silence | No reply 3+ days after the PO was placed | Watch (At risk if ≤ 7 days left) |
| Vague reply | "trying our best", "subject to availability" | Watch |
| Thin buffer | ETA within 2 days of need-by | Watch |

You get an instant alert when a PO gets worse, or when a new kind of problem appears. A daily digest lists everything that needs attention. Emails the system can't confidently link to a PO go to a **Review queue**. Every flag has 👍/👎 buttons, and the ratings feed a live **flag precision** score.

## Features

- **Overview**: personal greeting and briefing, most urgent order, email-phase donut, order health, 8-week delay trend, orders due this week, who to call first, and a live vendor feed
- **New orders, automatically**: BCC your Slip Watch address when you email a PO to a vendor (or forward the sent PO later). Slip Watch reads the PO number, vendor, items and delivery date from the email body or the attached PDF and creates the order. If something essential is missing, it asks you in the Review queue with a pre-filled form. It learns your company's email domain from your first PO
- **Chase vendor**: one click drafts a follow-up email for an at-risk order (written by AI when an API key is set, otherwise from smart templates). It opens in your email app, and the chase is logged automatically
- **Notes & calls**: log what a vendor promised on the phone, against the order
- **Vendor scorecards**: on-time %, average days late, first-reply time, delays reported, and a 0–100 reliability score
- **Calendar**: every order's need-by date, plus the vendor's promised date, by month
- **Search (Ctrl+K)**: jump to any order, vendor or email
- **Weekly PDF report**: a one-page summary to share with the owner or manager
- **Alerts** by email, Slack or WhatsApp

## Run it locally (5 minutes)

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m scripts.seed_demo --files --owner "Your Name"  # demo org + 8 weeks of history; prints the API key
uvicorn app.main:app --reload
```

Open http://localhost:8000 and paste the API key. The demo has 8 POs and 9 vendor emails, dated relative to today, so every risk type appears. `--files` also writes `sample_data/purchase_orders.csv` and `sample_data/emails/*.eml`, which you can use to try uploads.

Run the tests with `pytest`.

## Turn on the AI

Without a key, the app runs in **rules mode**, using regex and keyword extraction. That works offline and handles the common phrasings. For real vendor mail (Hinglish, odd date formats, PDFs, long threads), turn on Claude:

```bash
export ANTHROPIC_API_KEY=sk-ant-...
export ANTHROPIC_MODEL=claude-haiku-5-5   # cheap and fast; use a larger model for harder mail
```

The LLM gets the email plus that vendor's open POs and must return strict JSON. That output is validated against a schema (`app/extractor.py → ShipmentExtraction`). If the JSON is invalid, the call is retried once; if the API fails, the app falls back to rules. **The risk decision itself is always made by deterministic rules** (`app/risk.py`), never by the LLM, so every flag can be explained and tested.

## Onboard a real customer

1. **Create their org**
   ```bash
   curl -X POST https://YOUR-APP/admin/orgs -H "X-Admin-Token: $ADMIN_TOKEN" \
        -H "Content-Type: application/json" -d '{"name":"Sharma Industries","alert_emails":["purchase@sharma.in"]}'
   ```
   Send them the `api_key` from the response.
2. **Upload their POs.** In the dashboard, go to Setup and upload a CSV. Headers like `PO No, Supplier, Due Date, Qty` are recognised automatically.
3. **Forward vendor mail.** Each org gets an inbound address, `<token>@INBOUND_DOMAIN`. They add a Gmail/Outlook filter that forwards mail from their vendors' domains to it. You never get access to their whole inbox, and no Google OAuth security review is needed.

### Inbound email setup (one-time)

Point any inbound-email service at `POST https://YOUR-APP/inbound/{token}`:

- **Postmark Inbound** (simplest): set the inbound webhook URL. JSON is parsed natively.
- **SendGrid Inbound Parse**: works in both default and "raw" modes.
- **AWS SES**: a receipt rule stores mail to S3, then a small Lambda POSTs the raw message to the webhook (`Content-Type: message/rfc822`).

Add an MX record for `INBOUND_DOMAIN` as your provider instructs, and use a catch-all route so every `<token>@` address is delivered.

### WhatsApp alerts (optional)

Uses Meta's WhatsApp Cloud API. In Meta for Developers, create a WhatsApp Business app and get a phone number ID and an access token. Then create a message template named `slipwatch_alert` (category: Utility) with the body `Slip Watch alert: {{1}}`, and wait for it to be approved. Set `WA_TOKEN`, `WA_PHONE_NUMBER_ID` and `WA_TEMPLATE`, and add the buyer's number in Setup. Instant alerts (At risk / Late) are then sent on WhatsApp too.

## Live demo on Render (free)

1. Push this repo to GitHub.
2. On render.com: **New → Blueprint**, pick this repo. `render.yaml` sets everything up.
3. When asked for `ANTHROPIC_API_KEY`, paste your key, or leave it empty for rules mode.
4. Open the `…onrender.com` link and click **View live demo**.

Demo mode rebuilds the demo company whenever the service starts. That matters because Render's free plan wipes local files when the service sleeps. Anyone with the link can click into the demo, so don't put real customer data on a demo deployment.

## Deploy

Any Docker host works (Render, Railway, Fly.io, AWS ECS/App Runner):

1. Create a Postgres database and set `DATABASE_URL=postgresql+psycopg://...`
2. Set `ADMIN_TOKEN`, `ANTHROPIC_API_KEY`, the SMTP settings and `ENABLE_SCHEDULER=true` (see `.env.example`).
3. Deploy the Dockerfile. Tables are created on first start.

If you run more than one instance, set `ENABLE_SCHEDULER=false`. Instead, call `POST /api/jobs/daily` for each org from an external cron job.

## API overview

All `/api/*` routes need the `X-API-Key` header. Interactive docs are at `/docs`.

| Method | Path | What it does |
|---|---|---|
| POST | `/api/pos/upload` | Upload or update POs from a CSV |
| GET | `/api/pos?level=at_risk` | List open POs, worst first |
| GET | `/api/pos/{id}` | PO detail, with vendor email timeline and flags |
| PATCH | `/api/pos/{id}` | Mark delivered or cancelled, change need-by |
| POST | `/api/emails` | Analyse one email (JSON) |
| POST | `/api/emails/eml` | Upload .eml files |
| GET | `/api/emails?status=needs_review` | Review queue |
| POST | `/api/emails/{id}/assign` | Link a review-queue email to a PO |
| POST | `/api/risk-events/{id}/feedback` | Rate a flag `correct` / `wrong` |
| POST | `/api/jobs/daily` | Re-score all POs and send the digest |
| DELETE | `/api/org/data` | Delete all of this org's data |
| POST | `/inbound/{token}` | Inbound-email webhook (no API key; the token is the secret) |

## Project layout

```
app/
  main.py          HTTP API + serves the dashboard
  pipeline.py      email → extract → match → re-score → alert; daily job
  extractor.py     Claude extractor + rule-based fallback (same JSON schema)
  matcher.py       links emails to POs (PO number → vendor's only PO → vendor + item)
  risk.py          pure rule engine, fully unit-tested
  email_parser.py  .eml / Postmark / SendGrid parsing, quote stripping, PDF text
  alerts.py        email (SMTP) and Slack delivery
  models.py        tables; every row is scoped to an organisation
  static/index.html  the dashboard
scripts/seed_demo.py  demo org with realistic data
tests/                19 tests: extraction, risk rules, full API flow, tenant isolation
```

## Privacy and data handling

- Each org's data is isolated by `org_id` on every query (covered by a test).
- Customers forward only vendor mail. Email bodies are deleted after `RETENTION_DAYS`.
- One API call deletes everything (`DELETE /api/org/data`).
- Before taking paying users, publish a privacy policy that covers India's DPDP Act, and confirm your LLM provider's data-use terms.

## Next steps (v2)

- Run the LLM extractor on 200+ labelled real emails and track field accuracy and flag precision per prompt change
- Outlook / Microsoft Graph webhook sync, then Gmail OAuth once the security assessment makes sense
- WhatsApp alerts, and ingesting vendor WhatsApp messages
- Vendor reliability score (on-time rate per vendor)
- AI-drafted follow-up email to a vendor about an at-risk PO
- Tally / Zoho Inventory PO sync instead of CSV

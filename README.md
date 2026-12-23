# PET HUB

PET HUB is a Flask application for pet-care information, customer pet profiles,
clinic and grooming requests, boarding reservations, and a SQLite-backed shop.
It includes a separate administrator area for managing bookings, service
catalogs, inventory, and orders.
It uses server-rendered Jinja templates, vanilla CSS/JavaScript, SQLite, and
Werkzeug password hashing.

## Local setup

Use Python 3.11 or newer:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

Visit `http://127.0.0.1:5000`. The local SQLite database is
`database/pet_hub.db` by default. It is created when the Flask app starts;
tables use `CREATE TABLE IF NOT EXISTS`, and sample products are inserted only
when the products table is empty. Existing rows are not deleted by startup.

Set `DATABASE_PATH` to choose another writable SQLite file for local
development. When `DATABASE_URL` is set, the app uses PostgreSQL instead.
Local development generates an ephemeral session key if `SECRET_KEY` is not
set; sessions expire when the app process restarts.

Create the first administrator locally with:

```powershell
$env:FLASK_ENV = "development"
flask --app app provision-admin
```

The command prompts for the administrator email, name, and a confirmed
12-character minimum password; it does not create an account with default
credentials. Customer accounts are stored separately and cannot grant
themselves administrator access. Keep the provisioned database and production
session key private.

## Environment variables

Copy `.env.example` to `.env` for local use. Never commit `.env` or real keys.

- `SECRET_KEY`: long random session key. Required in production.
- `DATABASE_URL`: pooled Neon PostgreSQL connection string. Required on Vercel.
- `DATABASE_PATH`: optional local SQLite file path for development.
- `BLOB_READ_WRITE_TOKEN`: Vercel Blob token for persistent image uploads.
- `MAIL_SERVER`, `MAIL_PORT`, `MAIL_USE_TLS`, `MAIL_USERNAME`, `MAIL_PASSWORD`,
  `MAIL_DEFAULT_SENDER`, `MAIL_SUPPRESS_SEND`: optional SMTP email delivery.
  When SMTP is not configured, emails are logged and reported as not sent.
- `ADMIN_EMAIL`: optional recipient for administrator notifications.
- `CRON_SECRET`: shared secret for the scheduled reminders endpoint
  (`POST /tasks/reminders`). The endpoint returns 503 when empty and 401 when
  the header is wrong. Send `X-Cron-Secret` or `Authorization: Bearer <value>`.
- `ANALYTICS_SITE_ID`: optional Plausible analytics site ID. Empty disables the
  analytics script and keeps it out of the Content Security Policy.
- `TEST_DATABASE_URL`: optional disposable PostgreSQL database for integration
  tests. Never point it at production.
- `DB_POOL_MIN_SIZE`, `DB_POOL_MAX_SIZE`, `DB_POOL_TIMEOUT`: optional PostgreSQL
  pool tuning.

## Database connection check

After setting `DATABASE_URL` (or locally with SQLite), run:

```powershell
flask --app app check-database
```

The command tests the connection and prints only the backend, host and database
name. It never prints the username, password or full connection string.

## Administrator account and password reset

Administrators can change their password at `/admin/account`. A password change
increments the session version, clears the current session and ends all other
administrator sessions. Passwords must be 12-128 characters with uppercase,
lowercase, a number and a special character.

If an administrator cannot sign in, reset the password locally:

```powershell
flask --app app reset-admin-password --email admin@example.com
```

The command asks for a new password twice and does not print it. The reset also
invalidates existing administrator sessions and writes an audit log entry.

## Scheduled reminders

`POST /tasks/reminders` creates in-app reminders and optional emails for
vaccinations due within 7 days, and clinic, grooming or boarding bookings due
tomorrow. Each reminder is logged in `reminder_log`, so repeated calls for the
same item and due date do not send duplicates. Reminder dates use the business
time zone set in Business Settings.

Configure a daily scheduler to call the endpoint with the `CRON_SECRET` header,
for example:

```bash
curl -X POST https://your-site.example/tasks/reminders -H "X-Cron-Secret: $CRON_SECRET"
```

No scheduler is added to this repository automatically. Configure it in your
hosting or external cron service.

## Database backup and migrations

- Back up the Neon database before schema changes (for example with
  `pg_dump "$DATABASE_URL" --format=custom --file=pet_hub_backup.dump`).
- Restore a PostgreSQL backup to a new database with
  `pg_restore --dbname "$NEW_DATABASE_URL" --clean --if-exists pet_hub_backup.dump`.
  Test the restore before pointing production at it.
- Back up the local SQLite file by copying `database/pet_hub.db` while the app
  is stopped. Restore by copying the backup file back while the app is stopped.
- Keep at least one recent backup outside the hosting account. Record the date,
  database target and who verified the restore.
- Production uploads live in Vercel Blob when `BLOB_READ_WRITE_TOKEN` is set.
  A database backup does not include uploaded images. Keep any required copies
  of uploads separately.
- On startup the app creates missing tables and applies additive columns and
  indexes. It does not drop tables or delete records. Back up first anyway.
- The schema initializer does not import old SQLite rows into PostgreSQL.
  Plan any data import separately before switching production.
- Pending schema work is listed in `schema_migrations`. New steps must be
  additive and safe to run more than once.

## Tests

Install the test tools and run the isolated tests with:

```powershell
pip install -r requirements-dev.txt
python -m pytest -v
```

Tests use temporary databases and do not write to the local development
database. `pip check` verifies installed package metadata; `requirements.txt`
lists Flask, Werkzeug, the PostgreSQL driver and pool, and `requirements-dev.txt`
adds pytest and the optional Playwright package.

To run the browser check and capture screenshots at mobile and desktop widths:

```powershell
$env:PYTHONPATH = "."
playwright install chromium   # once, or use an installed Chrome
python tools/browser_check.py
```

The script uses temporary data, saves screenshots and a JSON report under
`artifacts/`, and finds Chrome in common Windows, macOS and Linux locations or
uses `CHROME_PATH`. `artifacts/` is not committed.

PostgreSQL integration tests run only when `TEST_DATABASE_URL` is set:

```powershell
$env:TEST_DATABASE_URL = "postgresql://user:pass@localhost/test_db"
python -m pytest tests/test_postgres_integration.py -v
```

GitHub Actions runs the full test suite, compile check, `pip check`,
`node --check` on every JavaScript file and `git diff --check` in
`.github/workflows/ci.yml`. A separate CI job runs the PostgreSQL integration
test against a temporary PostgreSQL service on pull requests.

## Production and Vercel limitations

Set `FLASK_ENV=production`, a long random `SECRET_KEY`, and a Neon PostgreSQL
connection string in `DATABASE_URL` in the deployment environment. Use Neon’s
pooled connection string for Vercel serverless functions. The app fails startup
on Vercel if `SECRET_KEY` or `DATABASE_URL` is absent; it will not silently
fall back to temporary SQLite storage.

The app creates missing PostgreSQL tables and applies additive schema updates.
It does not copy records from an existing SQLite database; keep SQLite records
intact and plan any required data import separately before switching production
traffic.

Vercel's serverless filesystem is ephemeral and may be read-only outside `/tmp`.
The app disables file uploads when the `VERCEL` environment variable is set;
committed static images remain available. Production uploads still require
durable object storage. PostgreSQL support is implemented, but this code has
not been connected to or integration-tested against the live Neon database.

The schema initializer applies additive SQLite or PostgreSQL column/index
changes and keeps the existing `boarding_reservations` table.
`boarding_bookings` is a compatibility view over that table; no existing
booking table is replaced. Always back up the local database before manual
schema work.

## Current scope and known missing features

Implemented: public information pages with SEO metadata, sitemap and robots
rules, breed profiles, breed finder and care articles, customer
registration/login/logout, profile updates, pet create/edit/delete, clinic
doctor schedules and double-booking prevention, configurable clinic/grooming
services, boarding facility capacity, per-night estimates and real vaccination
record checks, product categories, SKU, discounts, gallery photos and inventory,
cart with quantity and stock limits, order requests with customer cancellation
before processing, linked product/clinic/grooming/boarding reviews with
moderation, wishlist, reminders, business settings (currency, time zone, logo,
policy notes), administrator management, audit log and account password reset.

Seeded product records and service-page prices are demonstration data. Checkout
does not process a payment and no payment gateway is connected. Email delivery
requires SMTP settings; without them messages are suppressed and logged in
`email_log` without full recipient addresses. Optional analytics require
`ANALYTICS_SITE_ID`.

Legal pages are working templates and need review by a qualified legal
professional. Production database (Neon PostgreSQL), Vercel Blob storage, SMTP
and real business data still need to be configured and checked with real
credentials.

Local product and private pet-profile images are validated and uploaded under
the configured local upload paths. Pet photos are served only to their owner.
Uploads are disabled on Vercel until durable object storage is configured.
Checkout records an order request only and does not process payments.

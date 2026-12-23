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
- `DB_POOL_MIN_SIZE`, `DB_POOL_MAX_SIZE`, `DB_POOL_TIMEOUT`: optional PostgreSQL
  pool tuning.

## Database connection check

After setting `DATABASE_URL` (or locally with SQLite), run:

```powershell
flask --app app check-database
```

The command tests the connection and prints only the backend, host and database
name. It never prints the username, password or full connection string.

## Database backup and migrations

- Back up the Neon database before schema changes (for example with
  `pg_dump "$DATABASE_URL" --format=custom --file=pet_hub_backup.dump`).
- Back up the local SQLite file by copying `database/pet_hub.db` while the app
  is stopped.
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
`artifacts/`, and needs a local Chrome install. `artifacts/` is not committed.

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

Implemented: public information pages, breed profiles and care articles,
customer registration/login/logout,
profile updates, pet create/edit/delete, clinic doctor schedules and
double-booking prevention, configurable clinic/grooming services, boarding
facility capacity and per-night estimates, product categories and inventory,
cart, cash-on-delivery or pickup order requests, and administrator management.

Seeded product records and service-page prices are demonstration data. Checkout
does not process a payment, contact messages do not trigger email notifications,
and business contact details have not been configured.

Local product and private pet-profile images are validated and uploaded under
the configured local upload paths. Pet photos are served only to their owner.
Uploads are disabled on Vercel until durable object storage is configured.
Checkout records an order request only and does not process payments.

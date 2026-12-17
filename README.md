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

## Tests

Install the test tools and run the isolated tests with:

```powershell
pip install -r requirements-dev.txt
python -m pytest -v
```

Tests use temporary databases and do not write to the local development
database. `pip check` verifies installed package metadata; `requirements.txt`
lists Flask, Werkzeug, and the PostgreSQL driver.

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

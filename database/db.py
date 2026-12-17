"""SQLite database connection and initialization helpers for PET HUB."""

import os
import sqlite3
from flask import current_app, g


def get_db_connection(db_path=None):
    """Create and return a new SQLite connection with foreign keys enabled.

    Args:
        db_path: Optional path to the SQLite file. Uses Flask config if omitted.

    Returns:
        sqlite3.Connection configured with Row factory and foreign keys ON.
    """
    if db_path is None:
        db_path = current_app.config["DATABASE_PATH"]

    parent_dir = os.path.dirname(db_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    conn = sqlite3.connect(db_path)
    # Return rows as dictionary-like objects (row["column_name"])
    conn.row_factory = sqlite3.Row
    # SQLite disables foreign keys per connection by default; enable them here
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def get_db():
    """Get a request-scoped SQLite connection stored on Flask's `g` object."""
    if "db" not in g:
        g.db = get_db_connection()
    return g.db


def close_db(exception=None):
    """Close the request-scoped SQLite connection at the end of a request."""
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(db_path):
    """Initialize the SQLite database and application tables."""
    conn = get_db_connection(db_path)
    try:
        fk_status = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        if fk_status != 1:
            raise RuntimeError("Failed to enable SQLite foreign key support.")

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS admins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                full_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS login_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                login_type TEXT NOT NULL,
                email TEXT NOT NULL,
                remote_addr TEXT NOT NULL,
                succeeded INTEGER NOT NULL DEFAULT 0,
                attempted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS doctors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                phone TEXT NOT NULL,
                specialty TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS doctor_availability (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doctor_id INTEGER NOT NULL,
                weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
                opens_at TEXT NOT NULL,
                closes_at TEXT NOT NULL,
                slot_minutes INTEGER NOT NULL DEFAULT 30 CHECK (slot_minutes BETWEEN 10 AND 240),
                is_active INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY (doctor_id) REFERENCES doctors(id) ON DELETE CASCADE,
                UNIQUE (doctor_id, weekday, opens_at, closes_at)
            );

            CREATE TABLE IF NOT EXISTS clinic_services (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                consultation_fee REAL NOT NULL CHECK (consultation_fee >= 0),
                is_active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS grooming_services (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                price REAL NOT NULL CHECK (price >= 0),
                duration_minutes INTEGER NOT NULL DEFAULT 60 CHECK (duration_minutes BETWEEN 10 AND 600),
                is_active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS boarding_facilities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                accommodation_type TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                daily_rate REAL NOT NULL CHECK (daily_rate >= 0),
                capacity INTEGER NOT NULL CHECK (capacity > 0),
                is_active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS product_categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                is_active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                phone TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS pets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                species TEXT NOT NULL,
                breed TEXT,
                age_years INTEGER,
                weight_kg REAL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS appointments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                pet_id INTEGER,
                service_type TEXT NOT NULL,
                appointment_date TEXT NOT NULL,
                appointment_time TEXT NOT NULL,
                notes TEXT,
                status TEXT NOT NULL DEFAULT 'Pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (pet_id) REFERENCES pets(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS grooming_bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                pet_id INTEGER,
                package TEXT NOT NULL,
                booking_date TEXT NOT NULL,
                booking_time TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (pet_id) REFERENCES pets(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS boarding_reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                pet_id INTEGER,
                room_type TEXT NOT NULL,
                check_in TEXT NOT NULL,
                check_out TEXT NOT NULL,
                special_notes TEXT,
                status TEXT NOT NULL DEFAULT 'Pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (pet_id) REFERENCES pets(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                description TEXT,
                price REAL NOT NULL CHECK (price >= 0),
                image_url TEXT,
                stock INTEGER NOT NULL DEFAULT 0 CHECK (stock >= 0),
                is_featured INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS cart_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL DEFAULT 1 CHECK (quantity > 0),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
                UNIQUE(user_id, product_id)
            );

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                total REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'Confirmed',
                delivery_address TEXT NOT NULL,
                payment_method TEXT NOT NULL DEFAULT 'Cash on Delivery',
                inventory_restocked INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                product_id INTEGER,
                product_name TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                unit_price REAL NOT NULL CHECK (unit_price >= 0),
                FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS contact_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL,
                phone TEXT,
                subject TEXT,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS business_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                business_name TEXT NOT NULL DEFAULT 'PET HUB',
                business_address TEXT,
                contact_phone TEXT,
                business_email TEXT,
                working_days TEXT NOT NULL DEFAULT 'Monday-Friday',
                opening_hours TEXT NOT NULL DEFAULT '09:00',
                closing_hours TEXT NOT NULL DEFAULT '18:00',
                business_description TEXT,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )

        additive_columns = {
            "appointments": {
                "doctor_id": "INTEGER REFERENCES doctors(id) ON DELETE SET NULL",
                "clinic_service_id": "INTEGER REFERENCES clinic_services(id) ON DELETE SET NULL",
                "fee_at_booking": "REAL",
            },
            "grooming_bookings": {
                "grooming_service_id": "INTEGER REFERENCES grooming_services(id) ON DELETE SET NULL",
                "price_at_booking": "REAL",
            },
            "boarding_reservations": {
                "facility_id": "INTEGER REFERENCES boarding_facilities(id) ON DELETE SET NULL",
                "estimated_charge": "REAL",
                "actual_check_in": "TEXT",
                "actual_check_out": "TEXT",
            },
            "products": {
                "category_id": "INTEGER REFERENCES product_categories(id) ON DELETE SET NULL",
                "low_stock_threshold": "INTEGER NOT NULL DEFAULT 5",
                "is_active": "INTEGER NOT NULL DEFAULT 1",
            },
            "pets": {
                "gender": "TEXT NOT NULL DEFAULT ''",
                "date_of_birth": "TEXT",
                "color": "TEXT NOT NULL DEFAULT ''",
                "profile_image": "TEXT",
                "vaccination_info": "TEXT NOT NULL DEFAULT ''",
                "medical_notes": "TEXT NOT NULL DEFAULT ''",
            },
            "orders": {
                "payment_method": "TEXT NOT NULL DEFAULT 'Cash on Delivery'",
                "inventory_restocked": "INTEGER NOT NULL DEFAULT 0",
            },
            "order_items": {
                "product_id": "INTEGER REFERENCES products(id) ON DELETE SET NULL",
            },
        }
        for table, columns in additive_columns.items():
            present = {
                row["name"] for row in conn.execute(f"PRAGMA table_info({table})")
            }
            for column, definition in columns.items():
                if column not in present:
                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                    )

        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_login_attempts_recent
                ON login_attempts(login_type, email, remote_addr, attempted_at);
            CREATE INDEX IF NOT EXISTS idx_appointments_doctor_slot
                ON appointments(doctor_id, appointment_date, appointment_time);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_appointments_unique_doctor_slot
                ON appointments(doctor_id, appointment_date, appointment_time)
                WHERE doctor_id IS NOT NULL AND status != 'Cancelled';
            CREATE INDEX IF NOT EXISTS idx_boarding_reservation_dates
                ON boarding_reservations(facility_id, check_in, check_out, status);
            CREATE INDEX IF NOT EXISTS idx_products_category ON products(category_id);
            CREATE INDEX IF NOT EXISTS idx_orders_user_status ON orders(user_id, status);
            CREATE INDEX IF NOT EXISTS idx_orders_created_at ON orders(created_at);
            CREATE INDEX IF NOT EXISTS idx_cart_items_user ON cart_items(user_id);
            CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id);
            CREATE INDEX IF NOT EXISTS idx_pets_user ON pets(user_id);
            CREATE INDEX IF NOT EXISTS idx_appointments_user ON appointments(user_id);
            CREATE INDEX IF NOT EXISTS idx_grooming_bookings_user ON grooming_bookings(user_id);
            CREATE INDEX IF NOT EXISTS idx_boarding_reservations_user ON boarding_reservations(user_id);
            """
        )

        existing_names = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            )
        }
        if "boarding_bookings" not in existing_names:
            conn.execute(
                """
                CREATE VIEW boarding_bookings AS
                SELECT id, user_id, pet_id, facility_id, room_type, check_in,
                       check_out, estimated_charge, actual_check_in,
                       actual_check_out, special_notes, status, created_at
                FROM boarding_reservations
                """
            )

        for category in conn.execute(
            "SELECT DISTINCT TRIM(category) AS name FROM products WHERE TRIM(category) != ''"
        ).fetchall():
            conn.execute(
                "INSERT OR IGNORE INTO product_categories (name) VALUES (?)",
                (category["name"],),
            )
        conn.execute(
            """
            UPDATE products
            SET category_id = (
                SELECT id FROM product_categories
                WHERE product_categories.name = TRIM(products.category)
            )
            WHERE category_id IS NULL
            """
        )

        if conn.execute("SELECT COUNT(*) FROM clinic_services").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO clinic_services (name, description, consultation_fee) VALUES (?, ?, ?)",
                [
                    ("Wellness exam", "Routine nose-to-tail wellness consultation.", 599.0),
                    ("Vaccination", "Vaccination visit and preventive care review.", 799.0),
                    ("Skin or allergy concern", "Consultation for skin or allergy concerns.", 799.0),
                    ("Senior pet care", "Wellness consultation for senior pets.", 899.0),
                    ("General consultation", "General veterinary consultation.", 699.0),
                ],
            )
        if conn.execute("SELECT COUNT(*) FROM grooming_services").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO grooming_services (name, description, price, duration_minutes) VALUES (?, ?, ?, ?)",
                [
                    ("Essential bath", "Bath, dry, nail trim and basic ear clean.", 699.0, 60),
                    ("Full groom", "Bath, haircut and hygiene care.", 1499.0, 90),
                    ("Deshedding care", "Coat treatment for seasonal shedding.", 999.0, 60),
                ],
            )

        if conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO products (name, category, description, price, stock, is_featured) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("Complete Adult Dog Food", "Food", "Balanced everyday nutrition for adult dogs.", 899.00, 25, 1),
                    ("Premium Cat Kibble", "Food", "Protein-rich dry food for active adult cats.", 749.00, 20, 1),
                    ("Natural Training Treats", "Treats", "Small, wholesome treats for positive training.", 299.00, 40, 1),
                    ("Adjustable Comfort Collar", "Accessories", "Soft, durable and easy-to-adjust everyday collar.", 349.00, 30, 1),
                    ("Interactive Puzzle Toy", "Toys", "Mental enrichment toy for curious dogs and cats.", 499.00, 18, 1),
                    ("Cozy Washable Bed", "Accessories", "Supportive padded bed for restful sleep.", 1299.00, 12, 1),
                ],
            )

        for category in conn.execute(
            "SELECT DISTINCT TRIM(category) AS name FROM products WHERE TRIM(category) != ''"
        ).fetchall():
            conn.execute(
                "INSERT OR IGNORE INTO product_categories (name) VALUES (?)",
                (category["name"],),
            )
        conn.execute(
            """
            UPDATE products
            SET category_id = (
                SELECT id FROM product_categories
                WHERE product_categories.name = TRIM(products.category)
            )
            WHERE category_id IS NULL
            """
        )

        if conn.execute("SELECT COUNT(*) FROM business_settings").fetchone()[0] == 0:
            conn.execute(
                """
                INSERT INTO business_settings (id, business_name, business_address, contact_phone, business_email, working_days, opening_hours, closing_hours, business_description)
                VALUES (1, 'PET HUB', '', '', '', 'Monday-Friday', '09:00', '18:00', '')
                """
            )
        conn.commit()
    finally:
        conn.close()


def init_app(app):
    """Register database teardown and initialize the database on app setup."""
    app.teardown_appcontext(close_db)
    init_db(app.config["DATABASE_PATH"])

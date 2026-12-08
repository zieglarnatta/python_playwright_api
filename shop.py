"""
shop.py — Shop Test Lab v4.3

New in v4.3:
  - /register shows a modal if a signed-in user lands on it (Cancel vs Logout+Register)
  - GET /api/username-available for live duplicate check
  - Register page shows inline availability feedback before submit
  - Duplicate registration returns 409 (already enforced by UNIQUE constraint)

Pages:
  /            — Shop
  /login       — Dedicated login
  /register    — Registration (with modal for signed-in visitors)
  /profile     — Editable profile (auth required)
  /checkout    — Checkout (guest or customer)
"""

import os
import re
import sqlite3
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import bcrypt
import uvicorn
from fastapi import (
    Cookie,
    Depends,
    FastAPI,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from pydantic import BaseModel, Field

try:
    from fastapi_mcp import FastApiMCP
    _MCP_AVAILABLE = True
except Exception:
    _MCP_AVAILABLE = False

try:
    import psycopg2
    from psycopg2.extras import DictCursor, DictRow
except ImportError:
    psycopg2 = None
    DictCursor = None
    DictRow = None

# ----------------------------- CONFIG ---------------------------------------
DB_PATH = Path(__file__).parent / "shop.db"
DATABASE_URL = os.getenv("DATABASE_URL")
DOCKER_DATABASE_URL = "postgresql://shop:shop_dev_password@localhost:5432/shop"
ACTIVE_DATABASE_URL: Optional[str] = None
DATABASE_SELECTED = False
SECRET_KEY = "test-secret-do-not-use-in-prod"
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60
GUEST_COOKIE = "guest_id"
GUEST_COOKIE_MAX_AGE = 60 * 60 * 24 * 30
DEMO_CUSTOMER_USERNAME = "customer"
DEMO_CUSTOMER_PASSWORD = "customer1234"

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/login", auto_error=False)
INTEGRITY_ERRORS = [sqlite3.IntegrityError]
if psycopg2 is not None:
    INTEGRITY_ERRORS.append(psycopg2.IntegrityError)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def utcnow_iso() -> str:
    return utcnow().isoformat()


def hash_password(p: str) -> str:
    return bcrypt.hashpw(p.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))


# ----------------------------- DATABASE -------------------------------------
def select_database():
    global ACTIVE_DATABASE_URL, DATABASE_SELECTED
    if DATABASE_SELECTED:
        return
    DATABASE_SELECTED = True
    if DATABASE_URL:
        ACTIVE_DATABASE_URL = DATABASE_URL
        return
    if psycopg2 is None:
        print("[database] psycopg2 missing; using SQLite.")
        return
    try:
        probe = psycopg2.connect(DOCKER_DATABASE_URL, connect_timeout=2)
    except psycopg2.OperationalError as error:
        print(f"[database] Docker Postgres unavailable ({error}); using SQLite.")
        return
    probe.close()
    ACTIVE_DATABASE_URL = DOCKER_DATABASE_URL
    print("[database] Docker PostgreSQL detected.")


class DatabaseConnection:
    def __init__(self, connection, is_postgres=False):
        self.connection = connection
        self.is_postgres = is_postgres

    def execute(self, query, parameters=()):
        cursor = self.cursor()
        if (
            self.is_postgres
            and query.strip().upper() == "BEGIN"
            and self.connection.get_transaction_status()
            == psycopg2.extensions.TRANSACTION_STATUS_INTRANS
        ):
            return cursor
        cursor.execute(self._adapt_query(query), parameters)
        return cursor

    def executemany(self, query, parameters):
        cursor = self.cursor()
        cursor.executemany(self._adapt_query(query), parameters)
        return cursor

    def executescript(self, script):
        if not self.is_postgres:
            return self.connection.executescript(script)
        cursor = self.cursor()
        for statement in script.split(";"):
            if statement.strip():
                cursor.execute(statement)

    def cursor(self):
        if self.is_postgres:
            return self.connection.cursor(cursor_factory=DictCursor)
        return self.connection.cursor()

    def _adapt_query(self, query):
        return query.replace("?", "%s") if self.is_postgres else query

    def row_to_dict(self, row):
        if row is None:
            return None
        if self.is_postgres and DictRow is not None and isinstance(row, DictRow):
            return dict(row)
        return dict(row)

    def __getattr__(self, name):
        return getattr(self.connection, name)


def connect_db():
    select_database()
    if ACTIVE_DATABASE_URL:
        if psycopg2 is None:
            raise RuntimeError("DATABASE_URL set but psycopg2 missing.")
        return DatabaseConnection(psycopg2.connect(ACTIVE_DATABASE_URL), is_postgres=True)
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return DatabaseConnection(connection)


def database_description():
    select_database()
    return "PostgreSQL" if ACTIVE_DATABASE_URL else str(DB_PATH)


def get_db():
    conn = connect_db()
    try:
        yield conn
    finally:
        conn.close()


PROFILE_COLUMNS = [
    ("first_name", "TEXT"), ("last_name", "TEXT"),
    ("address1", "TEXT"), ("address2", "TEXT"),
    ("city", "TEXT"), ("state", "TEXT"),
    ("country", "TEXT"), ("phone", "TEXT"),
    ("card_last4", "TEXT"), ("card_expiry", "TEXT"), ("card_brand", "TEXT"),
]

ORDER_EXTRA_COLUMNS = [
    ("ship_first_name", "TEXT"), ("ship_last_name", "TEXT"),
    ("ship_address1", "TEXT"), ("ship_address2", "TEXT"),
    ("ship_city", "TEXT"), ("ship_state", "TEXT"),
    ("ship_country", "TEXT"), ("ship_phone", "TEXT"),
    ("card_last4", "TEXT"), ("card_brand", "TEXT"), ("card_expiry", "TEXT"),
]


def init_db():
    conn = connect_db()
    schema = """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'customer',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT,
            price REAL NOT NULL,
            stock INTEGER NOT NULL DEFAULT 0,
            created_at TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS carts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            guest_id TEXT,
            product_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL DEFAULT 1,
            UNIQUE(user_id, product_id),
            UNIQUE(guest_id, product_id),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY,
            user_id INTEGER,
            guest_id TEXT,
            total REAL NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            ship_first_name TEXT, ship_last_name TEXT,
            ship_address1 TEXT, ship_address2 TEXT,
            ship_city TEXT, ship_state TEXT, ship_country TEXT, ship_phone TEXT,
            card_last4 TEXT, card_brand TEXT, card_expiry TEXT,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS order_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            product_id INTEGER NOT NULL,
            product_name TEXT NOT NULL,
            price REAL NOT NULL,
            quantity INTEGER NOT NULL,
            FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
        );
        """
    if ACTIVE_DATABASE_URL:
        schema = schema.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
    conn.executescript(schema)
    conn.commit()

    if conn.is_postgres:
        for col, coltype in PROFILE_COLUMNS:
            conn.execute(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {col} {coltype}")
        conn.commit()
        conn.execute("ALTER TABLE orders ALTER COLUMN user_id DROP NOT NULL")
        conn.commit()
        for col, coltype in ORDER_EXTRA_COLUMNS:
            conn.execute(f"ALTER TABLE orders ADD COLUMN IF NOT EXISTS {col} {coltype}")
        conn.commit()
    else:
        user_cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        for col, coltype in PROFILE_COLUMNS:
            if col not in user_cols:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} {coltype}")
        order_cols = {row["name"] for row in conn.execute("PRAGMA table_info(orders)")}
        for col, coltype in ORDER_EXTRA_COLUMNS:
            if col not in order_cols:
                conn.execute(f"ALTER TABLE orders ADD COLUMN {col} {coltype}")
        conn.commit()

        order_meta = {
            row["name"]: {"notnull": row["notnull"]}
            for row in conn.execute("PRAGMA table_info(orders)")
        }
        needs_migration = (
            order_meta.get("user_id", {}).get("notnull", 0) == 1
            or "guest_id" not in order_meta
        )
        if needs_migration:
            conn.execute("PRAGMA foreign_keys = OFF")
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """CREATE TABLE orders_new (
                        id TEXT PRIMARY KEY, user_id INTEGER, guest_id TEXT,
                        total REAL NOT NULL, status TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        ship_first_name TEXT, ship_last_name TEXT,
                        ship_address1 TEXT, ship_address2 TEXT,
                        ship_city TEXT, ship_state TEXT, ship_country TEXT, ship_phone TEXT,
                        card_last4 TEXT, card_brand TEXT, card_expiry TEXT,
                        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                    )"""
                )
                gcol = "guest_id" if "guest_id" in order_meta else "NULL"
                conn.execute(
                    f"""INSERT INTO orders_new (id, user_id, guest_id, total, status, created_at)
                        SELECT id, user_id, {gcol}, total, status, created_at FROM orders"""
                )
                conn.execute("DROP TABLE orders")
                conn.execute("ALTER TABLE orders_new RENAME TO orders")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.execute("PRAGMA foreign_keys = ON")

    if conn.execute("SELECT id FROM users WHERE username = 'admin'").fetchone() is None:
        conn.execute(
            "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
            ("admin", hash_password("admin1234"), "admin", utcnow_iso()),
        )
    if conn.execute(
        "SELECT id FROM users WHERE username = ?", (DEMO_CUSTOMER_USERNAME,)
    ).fetchone() is None:
        conn.execute(
            "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
            (DEMO_CUSTOMER_USERNAME, hash_password(DEMO_CUSTOMER_PASSWORD),
             "customer", utcnow_iso()),
        )

    if conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
        now = utcnow_iso()
        conn.executemany(
            "INSERT INTO products (name, description, price, stock, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("Mechanical Keyboard", "RGB, brown switches", 89.99, 25, now, now),
                ("Wireless Mouse", "Ergonomic, silent click", 24.50, 100, now, now),
                ("USB-C Hub", "7-in-1, 4K HDMI", 39.99, 40, now, now),
                ("Laptop Stand", "Aluminum, adjustable", 29.95, 60, now, now),
                ("Noise-Cancel Headphones", "Over-ear, 30h battery", 199.00, 15, now, now),
            ],
        )
    conn.commit()
    conn.close()


# ----------------------------- SCHEMAS --------------------------------------
class RegisterIn(BaseModel):
    username: str
    password: str
    first_name: str = ""
    last_name: str = ""
    address1: str = ""
    address2: str = ""
    city: str = ""
    state: str = ""
    country: str = ""
    phone: str = ""
    card_number: Optional[str] = None
    card_expiry: Optional[str] = None
    card_cvv: Optional[str] = None


class ProfileIn(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    address1: Optional[str] = None
    address2: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    country: Optional[str] = None
    phone: Optional[str] = None
    card_number: Optional[str] = None
    card_expiry: Optional[str] = None
    card_cvv: Optional[str] = None


class LoginIn(BaseModel):
    username: str
    password: str


class CartItemIn(BaseModel):
    product_id: int
    quantity: int = 1


class CheckoutIn(BaseModel):
    ship_first_name: str = ""
    ship_last_name: str = ""
    ship_address1: str = ""
    ship_address2: str = ""
    ship_city: str = ""
    ship_state: str = ""
    ship_country: str = ""
    ship_phone: str = ""
    card_number: Optional[str] = None
    card_expiry: Optional[str] = None
    card_cvv: Optional[str] = None


class ProductReplaceIn(BaseModel):
    name: str = Field(..., min_length=1)
    description: str = ""
    price: float = Field(..., gt=0)
    stock: int = Field(..., ge=0)


class ProductPatchIn(BaseModel):
    name: Optional[str] = Field(None, min_length=1)
    description: Optional[str] = None
    price: Optional[float] = Field(None, gt=0)
    stock: Optional[int] = Field(None, ge=0)


# ----------------------------- CARD HELPERS ---------------------------------
def detect_brand(card_number: str) -> str:
    n = re.sub(r"\D", "", card_number or "")
    if re.fullmatch(r"4\d{12}(\d{3})?", n): return "Visa"
    if re.fullmatch(r"(5[1-5]\d{14}|2(2[2-9]\d{12}|[3-6]\d{13}|7[01]\d{12}|720\d{12}))", n): return "Mastercard"
    if re.fullmatch(r"3[47]\d{13}", n): return "Amex"
    if re.fullmatch(r"6(?:011|5\d{2})\d{12}", n): return "Discover"
    return "Card"


def card_metadata(card_number: Optional[str], card_expiry: Optional[str]):
    if not card_number:
        return None, None, None
    digits = re.sub(r"\D", "", card_number)
    if len(digits) < 12:
        raise HTTPException(400, "Card number looks invalid")
    return digits[-4:], card_expiry, detect_brand(card_number)


# ----------------------------- AUTH HELPERS ---------------------------------
def create_token(user_id: int, username: str, role: str) -> str:
    expire = utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    return jwt.encode(
        {"sub": str(user_id), "username": username, "role": role, "exp": expire},
        SECRET_KEY, algorithm=ALGORITHM,
    )


def get_current_user(
    token: Optional[str] = Depends(oauth2_scheme),
    db: DatabaseConnection = Depends(get_db),
):
    cred_exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not token:
        raise cred_exc
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = int(payload.get("sub"))
    except (JWTError, TypeError, ValueError):
        raise cred_exc
    row = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        raise cred_exc
    return db.row_to_dict(row)


def require_admin(user=Depends(get_current_user)):
    if user.get("role") != "admin":
        raise HTTPException(403, "Admin privileges required")
    return user


def get_cart_owner(
    request: Request,
    response: Response,
    token: Optional[str] = Depends(oauth2_scheme),
    guest_id: Optional[str] = Cookie(None),
    db: DatabaseConnection = Depends(get_db),
):
    user = None
    if token:
        try:
            payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
            row = db.execute("SELECT * FROM users WHERE id = ?", (int(payload.get("sub")),)).fetchone()
            if row:
                user = db.row_to_dict(row)
        except (JWTError, TypeError, ValueError):
            user = None

    if user:
        return {"user_id": user["id"], "guest_id": guest_id, "user": user}

    if not guest_id:
        guest_id = str(uuid.uuid4())
        response.set_cookie(
            GUEST_COOKIE, guest_id, max_age=GUEST_COOKIE_MAX_AGE,
            httponly=True, samesite="lax",
        )
    return {"user_id": None, "guest_id": guest_id, "user": None}


def cart_owner_column(owner) -> tuple[str, tuple]:
    if owner["user_id"] is not None:
        return "user_id", (owner["user_id"],)
    return "guest_id", (owner["guest_id"],)


def order_owner_filter(owner) -> tuple[str, tuple]:
    if owner["user_id"] is not None:
        if owner["guest_id"]:
            return "(user_id = ? OR guest_id = ?)", (owner["user_id"], owner["guest_id"])
        return "user_id = ?", (owner["user_id"],)
    return "guest_id = ?", (owner["guest_id"],)


# ----------------------------- LIFESPAN -------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    app.state.started_at = utcnow()
    print(f"[startup] DB ready: {database_description()}")
    yield
    print("[shutdown] bye")


# ----------------------------- APP ------------------------------------------
app = FastAPI(title="Shop Test Lab", version="4.3.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


# ---------- Meta ----------
FAVICON_PATH = Path(__file__).parent / "favicon.ico"


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    if FAVICON_PATH.exists():
        return FileResponse(FAVICON_PATH)
    raise HTTPException(404)


@app.get("/health")
def health(request: Request):
    started = getattr(request.app.state, "started_at", None)
    uptime = (utcnow() - started).total_seconds() if started else None
    return {"status": "ok", "uptime_seconds": round(uptime, 2) if uptime is not None else None}


@app.options("/api/products")
def options_products(response: Response):
    response.headers["Allow"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS, HEAD"
    return {}


# ---------- Auth / Registration ----------
@app.get("/api/username-available")
def username_available(username: str, db: DatabaseConnection = Depends(get_db)):
    """
    Live pre-check for the register page. Returns {available: bool, reason: str|None}.
    Never raises — a DB blip returns 503 so the caller can fall back to the
    POST /api/register check (which is the authoritative one, backed by UNIQUE).
    """
    u = (username or "").strip()
    if len(u) < 3:
        return {"available": False, "reason": "Username must be at least 3 characters"}
    try:
        row = db.execute(
            "SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (u,)
        ).fetchone()
    except Exception:
        raise HTTPException(503, "Availability check temporarily unavailable")
    return {"available": row is None, "reason": None if row is None else "Username already taken"}


@app.post("/api/register", status_code=201)
def register(body: RegisterIn, db: DatabaseConnection = Depends(get_db)):
    username = body.username.strip()
    if len(username) < 3 or len(body.password) < 4:
        raise HTTPException(400, "Username >=3 chars, password >=4 chars")

    # Case-insensitive duplicate guard (belt + suspenders on top of UNIQUE)
    existing = db.execute(
        "SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (username,)
    ).fetchone()
    if existing:
        raise HTTPException(409, "Username already exists")

    last4, expiry, brand = card_metadata(body.card_number, body.card_expiry)
    try:
        db.execute(
            """INSERT INTO users
               (username, password_hash, role, created_at,
                first_name, last_name, address1, address2, city, state, country, phone,
                card_last4, card_expiry, card_brand)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                username, hash_password(body.password), "customer", utcnow_iso(),
                body.first_name, body.last_name, body.address1, body.address2,
                body.city, body.state, body.country, body.phone,
                last4, expiry, brand,
            ),
        )
        db.commit()
    except tuple(INTEGRITY_ERRORS):
        raise HTTPException(409, "Username already exists")
    row = db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    return {"id": row[0], "username": username, "role": "customer"}


@app.post("/api/login")
def login(body: LoginIn, db: DatabaseConnection = Depends(get_db)):
    row = db.execute("SELECT * FROM users WHERE username = ?", (body.username,)).fetchone()
    if not row or not verify_password(body.password, row["password_hash"]):
        raise HTTPException(401, "Invalid credentials")
    token = create_token(row["id"], row["username"], row["role"])
    return {
        "access_token": token, "token_type": "bearer",
        "user_id": row["id"], "role": row["role"],
    }


@app.get("/api/me")
def me(user=Depends(get_current_user)):
    return {"id": user["id"], "username": user["username"], "role": user["role"]}


# ---------- Profile ----------
def _profile_dict(db: DatabaseConnection, row) -> dict:
    d = db.row_to_dict(row)
    return {
        "id": d["id"], "username": d["username"], "role": d["role"],
        "first_name": d.get("first_name") or "",
        "last_name": d.get("last_name") or "",
        "address1": d.get("address1") or "",
        "address2": d.get("address2") or "",
        "city": d.get("city") or "",
        "state": d.get("state") or "",
        "country": d.get("country") or "",
        "phone": d.get("phone") or "",
        "card_last4": d.get("card_last4") or None,
        "card_expiry": d.get("card_expiry") or None,
        "card_brand": d.get("card_brand") or None,
    }


@app.get("/api/profile")
def get_profile(user=Depends(get_current_user), db: DatabaseConnection = Depends(get_db)):
    row = db.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
    return _profile_dict(db, row)


@app.put("/api/profile")
def update_profile(
    body: ProfileIn,
    user=Depends(get_current_user),
    db: DatabaseConnection = Depends(get_db),
):
    fields = body.model_dump(exclude_unset=True)
    card_number = fields.pop("card_number", None)
    fields.pop("card_cvv", None)
    card_expiry = fields.get("card_expiry")

    if card_number:
        last4, expiry, brand = card_metadata(card_number, card_expiry)
        fields["card_last4"] = last4
        fields["card_expiry"] = expiry
        fields["card_brand"] = brand

    allowed = {
        "first_name", "last_name", "address1", "address2", "city", "state",
        "country", "phone", "card_last4", "card_expiry", "card_brand",
    }
    update = {k: v for k, v in fields.items() if k in allowed}
    if not update:
        raise HTTPException(400, "No updatable fields provided")

    sets = ", ".join(f"{k} = ?" for k in update)
    values = list(update.values()) + [user["id"]]
    db.execute(f"UPDATE users SET {sets} WHERE id = ?", values)
    db.commit()
    row = db.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
    return _profile_dict(db, row)


# ---------- Products ----------
@app.get("/api/products")
def list_products(db: DatabaseConnection = Depends(get_db)):
    rows = db.execute("SELECT * FROM products ORDER BY id").fetchall()
    return [db.row_to_dict(r) for r in rows]


@app.get("/api/products/{product_id}")
def get_product(product_id: int, db: DatabaseConnection = Depends(get_db)):
    row = db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Product not found")
    return db.row_to_dict(row)

@app.head("/api/products/{product_id}", include_in_schema=False)
def head_product(product_id: int, db: DatabaseConnection = Depends(get_db)):
    row = db.execute("SELECT id FROM products WHERE id = ?", (product_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Product not found")
    return Response(status_code=200)

@app.post("/api/products", status_code=201)
def create_product(
    body: ProductReplaceIn, admin=Depends(require_admin),
    db: DatabaseConnection = Depends(get_db),
):
    now = utcnow_iso()
    db.execute(
        "INSERT INTO products (name, description, price, stock, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (body.name, body.description, body.price, body.stock, now, now),
    )
    db.commit()
    row = db.execute(
        "SELECT * FROM products WHERE name = ? AND created_at = ?",
        (body.name, now),
    ).fetchone()
    return db.row_to_dict(row)


@app.put("/api/products/{product_id}")
def replace_product(
    product_id: int, body: ProductReplaceIn,
    admin=Depends(require_admin), db: DatabaseConnection = Depends(get_db),
):
    if not db.execute("SELECT id FROM products WHERE id = ?", (product_id,)).fetchone():
        raise HTTPException(404, "Product not found")
    db.execute(
        "UPDATE products SET name = ?, description = ?, price = ?, stock = ?, updated_at = ? WHERE id = ?",
        (body.name, body.description, body.price, body.stock, utcnow_iso(), product_id),
    )
    db.commit()
    return db.row_to_dict(db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone())


@app.patch("/api/products/{product_id}")
def patch_product(
    product_id: int, body: ProductPatchIn,
    admin=Depends(require_admin), db: DatabaseConnection = Depends(get_db),
):
    if not db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone():
        raise HTTPException(404, "Product not found")
    data = body.model_dump(exclude_unset=True)
    allowed = {"name", "description", "price", "stock"}
    fields = [k for k in data if k in allowed]
    if not fields:
        raise HTTPException(400, "No updatable fields provided")
    sets = ", ".join(f"{f} = ?" for f in fields) + ", updated_at = ?"
    values = [data[f] for f in fields] + [utcnow_iso(), product_id]
    db.execute(f"UPDATE products SET {sets} WHERE id = ?", values)
    db.commit()
    return db.row_to_dict(db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone())


@app.delete("/api/products/{product_id}", status_code=204)
def delete_product(
    product_id: int, admin=Depends(require_admin),
    db: DatabaseConnection = Depends(get_db),
):
    if not db.execute("SELECT id FROM products WHERE id = ?", (product_id,)).fetchone():
        raise HTTPException(404, "Product not found")
    db.execute("DELETE FROM products WHERE id = ?", (product_id,))
    db.commit()
    return Response(status_code=204)


# ---------- Cart ----------
@app.post("/api/cart/add")
def cart_add(
    body: CartItemIn, owner=Depends(get_cart_owner),
    db: DatabaseConnection = Depends(get_db),
):
    if body.quantity < 1:
        raise HTTPException(400, "quantity must be >= 1")
    prod = db.execute("SELECT * FROM products WHERE id = ?", (body.product_id,)).fetchone()
    if not prod:
        raise HTTPException(404, "Product not found")
    if prod["stock"] < body.quantity:
        raise HTTPException(400, f"Only {prod['stock']} in stock")
    if owner["user_id"] is not None:
        db.execute(
            """INSERT INTO carts (user_id, product_id, quantity) VALUES (?, ?, ?)
               ON CONFLICT(user_id, product_id)
               DO UPDATE SET quantity = carts.quantity + excluded.quantity""",
            (owner["user_id"], body.product_id, body.quantity),
        )
    else:
        db.execute(
            """INSERT INTO carts (guest_id, product_id, quantity) VALUES (?, ?, ?)
               ON CONFLICT(guest_id, product_id)
               DO UPDATE SET quantity = carts.quantity + excluded.quantity""",
            (owner["guest_id"], body.product_id, body.quantity),
        )
    db.commit()
    return {"status": "ok"}


@app.get("/api/cart")
def cart_view(owner=Depends(get_cart_owner), db: DatabaseConnection = Depends(get_db)):
    col, params = cart_owner_column(owner)
    rows = db.execute(
        f"""SELECT c.product_id, p.name, p.price, c.quantity
            FROM carts c JOIN products p ON p.id = c.product_id
            WHERE c.{col} = ?""", params,
    ).fetchall()
    items = [db.row_to_dict(r) for r in rows]
    total = round(sum(i["price"] * i["quantity"] for i in items), 2)
    return {"items": items, "total": total}


@app.put("/api/cart/item/{product_id}")
def cart_set_quantity(
    product_id: int, body: CartItemIn,
    owner=Depends(get_cart_owner), db: DatabaseConnection = Depends(get_db),
):
    if body.quantity < 1:
        raise HTTPException(400, "quantity must be >= 1")
    prod = db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if not prod:
        raise HTTPException(404, "Product not found")
    if prod["stock"] < body.quantity:
        raise HTTPException(400, f"Only {prod['stock']} in stock")
    col, params = cart_owner_column(owner)
    cur = db.execute(
        f"UPDATE carts SET quantity = ? WHERE {col} = ? AND product_id = ?",
        (body.quantity, *params, product_id),
    )
    db.commit()
    if cur.rowcount == 0:
        raise HTTPException(404, "Item not in cart")
    return {"status": "ok", "product_id": product_id, "quantity": body.quantity}


@app.delete("/api/cart/item/{product_id}", status_code=204)
def cart_delete_item(
    product_id: int, owner=Depends(get_cart_owner),
    db: DatabaseConnection = Depends(get_db),
):
    col, params = cart_owner_column(owner)
    cur = db.execute(f"DELETE FROM carts WHERE {col} = ? AND product_id = ?", (*params, product_id))
    db.commit()
    if cur.rowcount == 0:
        raise HTTPException(404, "Item not in cart")
    return Response(status_code=204)


@app.delete("/api/cart", status_code=204)
def cart_clear(owner=Depends(get_cart_owner), db: DatabaseConnection = Depends(get_db)):
    col, params = cart_owner_column(owner)
    db.execute(f"DELETE FROM carts WHERE {col} = ?", params)
    db.commit()
    return Response(status_code=204)


@app.post("/api/cart/merge")
def cart_merge(
    guest_id: Optional[str] = Cookie(None),
    user=Depends(get_current_user),
    db: DatabaseConnection = Depends(get_db),
):
    if not guest_id:
        return {"merged": 0}
    rows = db.execute("SELECT product_id, quantity FROM carts WHERE guest_id = ?", (guest_id,)).fetchall()
    for r in rows:
        db.execute(
            """INSERT INTO carts (user_id, product_id, quantity) VALUES (?, ?, ?)
               ON CONFLICT(user_id, product_id)
               DO UPDATE SET quantity = carts.quantity + excluded.quantity""",
            (user["id"], r["product_id"], r["quantity"]),
        )
    db.execute("DELETE FROM carts WHERE guest_id = ?", (guest_id,))
    db.commit()
    return {"merged": len(rows)}


# ---------- Checkout ----------
def _do_checkout(owner, ship: CheckoutIn, db: DatabaseConnection):
    col, params = cart_owner_column(owner)
    try:
        db.execute("BEGIN")
        items = db.execute(
            f"""SELECT c.product_id, p.name, p.price, p.stock, c.quantity
                FROM carts c JOIN products p ON p.id = c.product_id
                WHERE c.{col} = ?""", params,
        ).fetchall()
        if not items:
            raise HTTPException(400, "Cart is empty")
        for it in items:
            if it["stock"] < it["quantity"]:
                raise HTTPException(400, f"Insufficient stock for {it['name']}")

        total = round(sum(it["price"] * it["quantity"] for it in items), 2)
        order_id = str(uuid.uuid4())
        now = utcnow_iso()

        last4, expiry, brand = (None, None, None)
        if ship.card_number:
            last4, expiry, brand = card_metadata(ship.card_number, ship.card_expiry)

        db.execute(
            """INSERT INTO orders
               (id, user_id, guest_id, total, status, created_at,
                ship_first_name, ship_last_name, ship_address1, ship_address2,
                ship_city, ship_state, ship_country, ship_phone,
                card_last4, card_brand, card_expiry)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                order_id, owner["user_id"],
                owner["guest_id"] if owner["user_id"] is None else None,
                total, "PAID", now,
                ship.ship_first_name, ship.ship_last_name,
                ship.ship_address1, ship.ship_address2,
                ship.ship_city, ship.ship_state, ship.ship_country, ship.ship_phone,
                last4, brand, expiry,
            ),
        )
        for it in items:
            db.execute(
                "INSERT INTO order_items (order_id, product_id, product_name, price, quantity) VALUES (?, ?, ?, ?, ?)",
                (order_id, it["product_id"], it["name"], it["price"], it["quantity"]),
            )
            updated = db.execute(
                "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?",
                (it["quantity"], it["product_id"], it["quantity"]),
            )
            if updated.rowcount != 1:
                raise HTTPException(400, f"Insufficient stock for {it['name']}")
        db.execute(f"DELETE FROM carts WHERE {col} = ?", params)
        db.commit()
        return {"order_id": order_id, "total": total, "status": "PAID"}
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(500, "Checkout failed")


@app.post("/api/checkout")
def checkout(
    body: Optional[CheckoutIn] = None,
    owner=Depends(get_cart_owner), db: DatabaseConnection = Depends(get_db),
):
    return _do_checkout(owner, body or CheckoutIn(), db)


@app.post("/api/checkout/guest")
def checkout_guest(
    body: CheckoutIn, owner=Depends(get_cart_owner),
    db: DatabaseConnection = Depends(get_db),
):
    return _do_checkout(owner, body, db)


@app.post("/api/checkout/customer")
def checkout_customer(
    body: CheckoutIn, user=Depends(get_current_user),
    guest_id: Optional[str] = Cookie(None),
    db: DatabaseConnection = Depends(get_db),
):
    owner = {"user_id": user["id"], "guest_id": guest_id, "user": user}
    return _do_checkout(owner, body, db)


# ---------- Orders ----------
@app.get("/api/orders")
def list_orders(owner=Depends(get_cart_owner), db: DatabaseConnection = Depends(get_db)):
    owner_filter, params = order_owner_filter(owner)
    rows = db.execute(f"SELECT * FROM orders WHERE {owner_filter} ORDER BY created_at DESC", params).fetchall()
    orders = []
    for o in rows:
        items = db.execute(
            "SELECT product_id, product_name, price, quantity FROM order_items WHERE order_id = ?",
            (o["id"],),
        ).fetchall()
        d = db.row_to_dict(o)
        d["items"] = [db.row_to_dict(i) for i in items]
        orders.append(d)
    return orders


@app.get("/api/admin/orders")
def list_all_orders(admin=Depends(require_admin), db: DatabaseConnection = Depends(get_db)):
    rows = db.execute("SELECT * FROM orders ORDER BY created_at DESC").fetchall()
    orders = []
    for o in rows:
        items = db.execute(
            "SELECT product_id, product_name, price, quantity FROM order_items WHERE order_id = ?",
            (o["id"],),
        ).fetchall()
        d = db.row_to_dict(o)
        d["items"] = [db.row_to_dict(i) for i in items]
        orders.append(d)
    return orders


@app.get("/api/orders/{order_id}")
def get_order(
    order_id: str, owner=Depends(get_cart_owner),
    db: DatabaseConnection = Depends(get_db),
):
    o = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    is_owner = o and (
        (owner["user_id"] is not None and o["user_id"] == owner["user_id"])
        or (owner["guest_id"] is not None and o["guest_id"] == owner["guest_id"])
    )
    if not o or (not is_owner and not (owner["user"] and owner["user"]["role"] == "admin")):
        raise HTTPException(404, "Order not found")
    items = db.execute(
        "SELECT product_id, product_name, price, quantity FROM order_items WHERE order_id = ?",
        (order_id,),
    ).fetchall()
    d = db.row_to_dict(o)
    d["items"] = [db.row_to_dict(i) for i in items]
    return d


@app.delete("/api/orders/{order_id}", status_code=204)
def delete_order(
    order_id: str, owner=Depends(get_cart_owner),
    db: DatabaseConnection = Depends(get_db),
):
    o = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    is_owner = o and (
        (owner["user_id"] is not None and o["user_id"] == owner["user_id"])
        or (owner["guest_id"] is not None and o["guest_id"] == owner["guest_id"])
    )
    if not o or (not is_owner and not (owner["user"] and owner["user"]["role"] == "admin")):
        raise HTTPException(404, "Order not found")
    try:
        db.execute("BEGIN")
        items = db.execute("SELECT product_id, quantity FROM order_items WHERE order_id = ?", (order_id,)).fetchall()
        for it in items:
            db.execute("UPDATE products SET stock = stock + ? WHERE id = ?", (it["quantity"], it["product_id"]))
        db.execute("DELETE FROM orders WHERE id = ?", (order_id,))
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(500, "Cancel failed")
    return Response(status_code=204)


# ---------- MCP (optional) ----------
if _MCP_AVAILABLE:
    mcp = FastApiMCP(app)
    mcp.mount_http(mount_path="/mcp", title="Shop MCP", description="Admin interface for Shop Test Lab")


# ============================================================================
# FRONTEND
# ============================================================================

SHARED_CSS = """
  * { box-sizing: border-box; }
  body { font-family: system-ui, sans-serif; margin: 0; background: #f4f6f8; color: #222; }
  header { background: #1f2937; color: white; padding: 12px 24px;
           display: flex; justify-content: space-between; align-items: center; }
  header h1 { margin: 0; font-size: 20px; }
  header .user { font-size: 14px; display: flex; align-items: center; gap: 10px; }
  .badge { background: #2563eb; padding: 2px 8px; border-radius: 10px;
           font-size: 12px; font-weight: 600; }
  .badge.admin { background: #dc2626; }
  .badge.guest { background: #6b7280; }
  .nav-btn { background: #2563eb; color: white; border: none; padding: 6px 14px;
             border-radius: 6px; cursor: pointer; font-weight: 600; font-size: 13px;
             text-decoration: none; display: inline-block; }
  .nav-btn:hover { background: #1d4ed8; }
  .nav-btn.secondary { background: transparent; border: 1px solid #6b7280; }
  .nav-btn.secondary:hover { background: #374151; }
  .container { max-width: 1080px; margin: 24px auto; padding: 0 16px; }
  .card { background: white; border-radius: 8px; padding: 16px;
          box-shadow: 0 1px 3px rgba(0,0,0,.08); margin-bottom: 20px; }
  button { background: #2563eb; color: white; border: none; padding: 8px 14px;
           border-radius: 6px; cursor: pointer; font-weight: 600; }
  button:hover { background: #1d4ed8; }
  button.secondary { background: #6b7280; }
  button.secondary:hover { background: #4b5563; }
  button.danger { background: #dc2626; }
  button.danger:hover { background: #b91c1c; }
  button.small { padding: 4px 10px; font-size: 13px; }
  input, textarea, select { padding: 8px 10px; border: 1px solid #ccc;
           border-radius: 6px; width: 100%; margin-bottom: 8px; font-family: inherit; }
  textarea { resize: vertical; min-height: 48px; }
  .row { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .row3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 8px; }
  .hidden { display: none !important; }
  .msg { padding: 8px; border-radius: 6px; margin-top: 8px; font-size: 14px; }
  .msg.ok { background: #d1fae5; color: #065f46; }
  .msg.err { background: #fee2e2; color: #991b1b; }
  .muted { color: #6b7280; font-size: 13px; }
  footer { background: #1f2937; color: #e5e7eb; text-align: center;
           padding: 16px; margin-top: 40px; font-size: 13px; }
  footer a { color: #93c5fd; text-decoration: none; margin: 0 10px; }
  footer a:hover { text-decoration: underline; }
  .cart-item { display: flex; justify-content: space-between; padding: 8px 0;
               border-bottom: 1px dashed #ddd; font-size: 14px; }
  .cart-total { font-weight: bold; margin-top: 10px; text-align: right; }

  /* Modal */
  .modal-overlay {
    position: fixed; inset: 0; background: rgba(0,0,0,0.5);
    display: flex; align-items: center; justify-content: center;
    z-index: 1000; padding: 16px;
  }
  .modal-box {
    background: white; border-radius: 10px; max-width: 460px; width: 100%;
    padding: 24px; box-shadow: 0 10px 30px rgba(0,0,0,.3);
  }
  .modal-box h2 { margin: 0 0 12px 0; font-size: 18px; }
  .modal-box p  { margin: 0 0 16px 0; line-height: 1.5; color: #374151; }
  .modal-actions { display: flex; gap: 10px; justify-content: flex-end; }
"""


def footer_html(is_logged_in: bool) -> str:
    profile_link = (
        '<a href="/profile" data-testid="footer-profile">Profile</a>'
        if is_logged_in else ""
    )
    return f"""
    <footer data-testid="app-footer">
      <a href="/" data-testid="footer-home">Home</a>
      <a href="/register" data-testid="footer-register">Register</a>
      <a href="/checkout" data-testid="footer-checkout">Checkout</a>
      {profile_link}
    </footer>
    """


USER_BOX_HTML = """
  <div class="user" id="userBox" data-testid="user-box" data-session-state="guest">
    <span class="badge guest" data-testid="role-badge" data-role="guest">guest</span>
    <a href="/login" class="nav-btn" data-testid="header-login-btn">Login</a>
    <a href="/register" class="nav-btn secondary" data-testid="header-register-btn">Register</a>
  </div>
"""


SHARED_JS = """
const API = "";
let token = localStorage.getItem("token") || null;
let user  = null;

function authHeaders(extra = {}) {
  const h = { ...extra };
  if (token) h["Authorization"] = "Bearer " + token;
  return h;
}
function jsonHeaders() { return authHeaders({ "Content-Type": "application/json" }); }

function setMsg(elId, text, ok = true) {
  document.getElementById(elId).innerHTML =
    `<div class="msg ${ok?'ok':'err'}" data-testid="${elId}-${ok?'ok':'err'}">${text}</div>`;
}

function isAdmin()    { return user && user.role === "admin"; }
function isLoggedIn() { return !!user; }

function renderUserBox() {
  const box = document.getElementById("userBox");
  if (!box) return;
  if (user) {
    const cls = user.role === "admin" ? "badge admin" : "badge";
    box.dataset.sessionState = user.role;
    box.innerHTML = `
      <span data-testid="session-username">${user.username}</span>
      <span class="${cls}" data-testid="role-badge" data-role="${user.role}">${user.role}</span>
      <button class="secondary" data-testid="logout-btn" onclick="logout()">Logout</button>
    `;
  } else {
    box.dataset.sessionState = "guest";
    box.innerHTML = `
      <span class="badge guest" data-testid="role-badge" data-role="guest">guest</span>
      <a href="/login" class="nav-btn" data-testid="header-login-btn">Login</a>
      <a href="/register" class="nav-btn secondary" data-testid="header-register-btn">Register</a>
    `;
  }
}

async function loadMe() {
  if (!token) { user = null; renderUserBox(); return; }
  const r = await fetch("/api/me", { headers: authHeaders() });
  if (!r.ok) { user = null; token = null; localStorage.removeItem("token"); }
  else user = await r.json();
  renderUserBox();
}

function logout() {
  token = null; user = null; localStorage.removeItem("token");
  renderUserBox();
  if (typeof onLogout === "function") onLogout();
  else window.location.reload();
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
"""


# ----------------------------- PAGE: HOME -----------------------------------
INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<link rel="icon" type="image/x-icon" href="/favicon.ico" />
<title>Shop Test Lab v4.3 — Home</title>
<style>__SHARED_CSS__</style>
</head>
<body data-testid="app-root">
<header data-testid="app-header">
  <h1 data-testid="app-title">🛒 Shop Test Lab v4.3</h1>
  __USER_BOX__
</header>
<div class="container">
  <div class="card" data-testid="products-card">
    <h2 id="productsHeading" data-testid="products-heading">Products</h2>
    <div id="adminPanel" class="card hidden" style="background:#fff7ed;border:1px solid #fed7aa;" data-testid="admin-panel" data-visible="false">
      <h3 style="margin-top:0;color:#9a3412;">➕ Add New Product (Admin)</h3>
      <input id="npName" data-testid="admin-new-product-name" placeholder="Product name (required)" />
      <textarea id="npDesc" data-testid="admin-new-product-description" placeholder="Description (optional)"></textarea>
      <div class="row">
        <input id="npPrice" data-testid="admin-new-product-price" type="number" step="0.01" min="0.01" placeholder="Price" />
        <input id="npStock" data-testid="admin-new-product-stock" type="number" min="0" step="1" placeholder="Stock" />
      </div>
      <button data-testid="admin-create-product-btn" onclick="createProduct()">Create Product</button>
      <button class="secondary" onclick="clearProductForm()">Clear</button>
      <div id="npMsg" data-testid="admin-create-msg"></div>
    </div>
    <div id="products" data-testid="product-list"></div>
  </div>
  <div class="card" data-testid="cart-card" data-visible="true">
    <h2>Cart</h2>
    <div id="cartItems" data-testid="cart-items"></div>
    <div class="cart-total" id="cartTotal" data-testid="cart-total">Total: $0.00</div>
    <button id="checkoutBtn" data-testid="checkout-btn" style="margin-top:10px;width:100%;"
            onclick="window.location='/checkout'">Go to Checkout</button>
  </div>
</div>
__FOOTER__
<script>
__SHARED_JS__

function applyRoleUI() {
  const admin = isAdmin();
  document.getElementById("adminPanel").classList.toggle("hidden", !admin);
  document.getElementById("adminPanel").dataset.visible = String(admin);
  document.getElementById("productsHeading").textContent =
    admin ? "Inventory (Admin)" : "Products";
}

async function loadProducts() {
  const r = await fetch("/api/products");
  const items = await r.json();
  const admin = isAdmin();
  const c = document.getElementById("products");
  if (!items.length) { c.innerHTML = "<div class='muted'>No products.</div>"; return; }
  c.innerHTML = items.map(p => {
    if (admin) {
      return `<div class="card" style="margin:8px 0;padding:10px;" data-testid="product-row-${p.id}">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;">
          <div><strong data-testid="product-name-${p.id}">${escapeHtml(p.name)}</strong>
            <div class="muted">${escapeHtml(p.description||'')} — $${p.price.toFixed(2)} — stock: ${p.stock}</div>
          </div>
          <div>
            <button class="danger small" data-testid="delete-product-${p.id}" onclick="deleteProduct(${p.id})">Delete</button>
          </div>
        </div>
      </div>`;
    }
    return `<div class="card" style="margin:8px 0;padding:10px;" data-testid="product-row-${p.id}">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;">
        <div><strong data-testid="product-name-${p.id}">${escapeHtml(p.name)}</strong>
          <div class="muted">${escapeHtml(p.description||'')} — $${p.price.toFixed(2)} — stock: ${p.stock}</div>
        </div>
        <button data-testid="add-to-cart-${p.id}" onclick="addToCart(${p.id})">Add to Cart</button>
      </div>
    </div>`;
  }).join("");
}

async function addToCart(id) {
  const r = await fetch("/api/cart/add", {
    method: "POST", headers: jsonHeaders(),
    body: JSON.stringify({ product_id: id, quantity: 1 })
  });
  if (!r.ok) { alert((await r.json()).detail || "Error"); return; }
  loadCart();
}
async function deleteProduct(id) {
  if (!confirm("Delete?")) return;
  const r = await fetch("/api/products/" + id, { method: "DELETE", headers: authHeaders() });
  if (r.status === 204) loadProducts(); else alert("Delete failed");
}
async function loadCart() {
  const r = await fetch("/api/cart", { headers: authHeaders() });
  const j = await r.json();
  document.getElementById("cartItems").innerHTML = j.items.length
    ? j.items.map(i => `<div class="cart-item">
        <span>${escapeHtml(i.name)} × ${i.quantity}</span>
        <span>$${(i.price*i.quantity).toFixed(2)}
          <button class="secondary small" style="margin-left:6px;" onclick="removeItem(${i.product_id})">✕</button>
        </span>
      </div>`).join("")
    : "<div class='muted'>Empty</div>";
  document.getElementById("cartTotal").textContent = "Total: $" + j.total.toFixed(2);
}
async function removeItem(id) {
  await fetch("/api/cart/item/" + id, { method: "DELETE", headers: authHeaders() });
  loadCart();
}

(async function init() {
  await loadMe();
  applyRoleUI();
  await loadProducts();
  await loadCart();
})();
</script>
</body>
</html>
"""


# ----------------------------- PAGE: LOGIN ----------------------------------
LOGIN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<link rel="icon" type="image/x-icon" href="/favicon.ico" />
<title>Shop Test Lab v4.3 — Login</title>
<style>__SHARED_CSS__</style>
</head>
<body data-testid="login-root">
<header data-testid="app-header">
  <h1 data-testid="app-title">🛒 Sign In</h1>
  __USER_BOX__
</header>
<div class="container" style="max-width:480px;">
  <div class="card">
    <h2>Sign in to your account</h2>
    <p class="muted">Use your username and password.</p>
    <input id="loginUser" data-testid="login-username" placeholder="Username" autocomplete="username" />
    <input id="loginPass" data-testid="login-password" type="password" placeholder="Password" autocomplete="current-password" />
    <button data-testid="login-submit-btn" onclick="submitLogin()" style="width:100%;margin-top:8px;">Sign In</button>
    <div id="loginMsg" data-testid="login-msg"></div>
    <p class="muted" style="margin-top:16px;">
      Don't have an account?
      <a href="/register" data-testid="login-goto-register">Create one</a>
    </p>
  </div>
</div>
__FOOTER__
<script>
__SHARED_JS__

async function submitLogin() {
  const username = document.getElementById("loginUser").value.trim();
  const password = document.getElementById("loginPass").value;
  if (!username || !password) {
    setMsg("loginMsg", "Username and password are required", false);
    return;
  }
  const r = await fetch("/api/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password })
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) { setMsg("loginMsg", j.detail || "Login failed", false); return; }
  token = j.access_token;
  localStorage.setItem("token", token);
  await fetch("/api/cart/merge", { method: "POST", headers: authHeaders() });
  await loadMe();
  setMsg("loginMsg", "Logged in ✔  Redirecting…", true);
  setTimeout(() => window.location = "/", 600);
}

(async function init() {
  await loadMe();
  if (user) window.location = "/";
})();
</script>
</body>
</html>
"""


# ----------------------------- PAGE: REGISTER -------------------------------
REGISTER_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<link rel="icon" type="image/x-icon" href="/favicon.ico" />
<title>Shop Test Lab v4.3 — Register</title>
<style>__SHARED_CSS__</style>
</head>
<body data-testid="register-root">
<header data-testid="app-header">
  <h1 data-testid="app-title">🛒 Register</h1>
  __USER_BOX__
</header>

<!-- Modal shown to already-signed-in users -->
<div class="modal-overlay hidden" id="alreadySignedInModal" data-testid="register-signed-in-modal">
  <div class="modal-box">
    <h2>You're already signed in</h2>
    <p>
      You are currently signed in as <strong id="modalUsername">(user)</strong>.
      To register a new account, we need to log you out first.
    </p>
    <p>Do you want to log out and open the registration form?</p>
    <div class="modal-actions">
      <button class="secondary" data-testid="register-modal-cancel-btn" onclick="cancelModal()">Cancel</button>
      <button data-testid="register-modal-confirm-btn" onclick="confirmRegister()">Registration</button>
    </div>
  </div>
</div>

<div class="container">
  <div class="card">
    <h2>Create Your Account</h2>
    <p class="muted">Card info is optional and only the last 4 digits are stored.</p>

    <h3>Login credentials</h3>
    <input id="regUser" data-testid="register-username" placeholder="Username *"
           oninput="debouncedCheckUsername()" />
    <div id="userAvailMsg" data-testid="register-username-availability"></div>
    <input id="regPass" data-testid="register-password" type="password" placeholder="Password * (min 4 chars)" />

    <h3>Personal information</h3>
    <div class="row">
      <input id="regFirstName" data-testid="register-first-name" placeholder="First name" />
      <input id="regLastName" data-testid="register-last-name" placeholder="Last name" />
    </div>
    <input id="regAddress1" data-testid="register-address1" placeholder="Address line 1" />
    <input id="regAddress2" data-testid="register-address2" placeholder="Address line 2 (optional)" />
    <div class="row">
      <input id="regCity" data-testid="register-city" placeholder="City" />
      <input id="regState" data-testid="register-state" placeholder="State / Province" />
    </div>
    <div class="row">
      <input id="regCountry" data-testid="register-country" placeholder="Country" />
      <input id="regPhone" data-testid="register-phone" placeholder="Phone" />
    </div>

    <h3>Payment method (optional)</h3>
    <input id="regCardNumber" data-testid="register-card-number" placeholder="Card number (digits only)" maxlength="19" />
    <div class="row3">
      <input id="regCardExpiry" data-testid="register-card-expiry" placeholder="MM/YY" maxlength="5" />
      <input id="regCardCvv" data-testid="register-card-cvv" placeholder="CVV" maxlength="4" type="password" />
      <div></div>
    </div>
    <p class="muted">Card number and CVV are never stored — only brand, last 4, and expiry.</p>

    <button data-testid="register-submit-btn" onclick="submitRegistration()" style="width:100%;margin-top:12px;">
      Create Account
    </button>
    <div id="regMsg" data-testid="register-msg"></div>

    <p class="muted" style="margin-top:16px;">
      Already have an account?
      <a href="/login" data-testid="register-goto-login">Log in</a>.
    </p>
  </div>
</div>
__FOOTER__
<script>
__SHARED_JS__

// ---- Modal for signed-in users -----------------------------------------
function showSignedInModal() {
  document.getElementById("modalUsername").textContent = user.username;
  document.getElementById("alreadySignedInModal").classList.remove("hidden");
}
function cancelModal() {
  // Send the user back to the shop
  window.location = "/";
}
function confirmRegister() {
  // Log out (clears localStorage token + in-memory user) then reload /register
  token = null;
  user = null;
  localStorage.removeItem("token");
  window.location = "/register";
}

// ---- Username availability check ---------------------------------------
let usernameCheckTimer = null;

function debouncedCheckUsername() {
  clearTimeout(usernameCheckTimer);
  usernameCheckTimer = setTimeout(checkUsername, 350);
}

async function checkUsername() {
  const el = document.getElementById("regUser");
  const msg = document.getElementById("userAvailMsg");
  const u = el.value.trim();
  if (!u) { msg.innerHTML = ""; return; }
  if (u.length < 3) {
    msg.innerHTML = `<div class="msg err" data-testid="username-too-short">Username must be at least 3 characters</div>`;
    return;
  }
  try {
    const r = await fetch("/api/username-available?username=" + encodeURIComponent(u));
    const j = await r.json();
    if (!r.ok) { msg.innerHTML = ""; return; }
    if (j.available) {
      msg.innerHTML = `<div class="msg ok" data-testid="username-available-msg">"${escapeHtml(u)}" is available ✔</div>`;
    } else {
      msg.innerHTML = `<div class="msg err" data-testid="username-taken-msg">${escapeHtml(j.reason || "Username already taken")}</div>`;
    }
  } catch {
    msg.innerHTML = "";  // network issue — fall back to server-side 409 on submit
  }
}

// ---- Registration submit -----------------------------------------------
async function submitRegistration() {
  const username = document.getElementById("regUser").value.trim();
  const password = document.getElementById("regPass").value;
  if (!username || !password) {
    setMsg("regMsg", "Username and password are required", false);
    return;
  }
  if (username.length < 3 || password.length < 4) {
    setMsg("regMsg", "Username must be ≥3 chars and password ≥4 chars", false);
    return;
  }

  // Client-side duplicate pre-check (server re-checks anyway)
  const avail = await fetch("/api/username-available?username=" + encodeURIComponent(username));
  if (avail.ok) {
    const aj = await avail.json();
    if (!aj.available) {
      setMsg("regMsg", aj.reason || "Username already taken", false);
      return;
    }
  }

  const payload = {
    username, password,
    first_name: document.getElementById("regFirstName").value.trim(),
    last_name: document.getElementById("regLastName").value.trim(),
    address1: document.getElementById("regAddress1").value.trim(),
    address2: document.getElementById("regAddress2").value.trim(),
    city: document.getElementById("regCity").value.trim(),
    state: document.getElementById("regState").value.trim(),
    country: document.getElementById("regCountry").value.trim(),
    phone: document.getElementById("regPhone").value.trim(),
    card_number: document.getElementById("regCardNumber").value.trim() || null,
    card_expiry: document.getElementById("regCardExpiry").value.trim() || null,
    card_cvv: document.getElementById("regCardCvv").value.trim() || null,
  };

  const r = await fetch("/api/register", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload)
  });
  const j = await r.json().catch(() => ({}));

  if (r.status === 409) {
    setMsg("regMsg", "That username is already taken. Please choose another.", false);
    return;
  }
  if (!r.ok) {
    setMsg("regMsg", j.detail || "Registration failed", false);
    return;
  }

  setMsg("regMsg", `Account "${j.username}" created! Logging you in…`, true);

  const login = await fetch("/api/login", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password })
  });
  if (login.ok) {
    const lj = await login.json();
    token = lj.access_token;
    localStorage.setItem("token", token);
    setTimeout(() => window.location = "/profile", 800);
  }
}

// ---- Init ---------------------------------------------------------------
(async function init() {
  await loadMe();
  // If already signed in → show the modal instead of letting them register blindly
  if (user) showSignedInModal();
})();
</script>
</body>
</html>
"""


# ----------------------------- PAGE: PROFILE --------------------------------
PROFILE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<link rel="icon" type="image/x-icon" href="/favicon.ico" />
<title>Shop Test Lab v4.3 — My Profile</title>
<style>__SHARED_CSS__</style>
</head>
<body data-testid="profile-root">
<header data-testid="app-header">
  <h1 data-testid="app-title">🛒 My Profile</h1>
  __USER_BOX__
</header>
<div class="container">
  <div class="card" id="authGuard" data-testid="profile-auth-guard" style="display:none;">
    <h2>Please sign in</h2>
    <p>This page is only available to registered, signed-in users.</p>
    <p>
      <a href="/login" class="nav-btn" data-testid="profile-goto-login">Log in</a>
      &nbsp;
      <a href="/register" class="nav-btn secondary" data-testid="profile-goto-register">Register</a>
    </p>
  </div>

  <div class="card hidden" id="profileFormCard" data-testid="profile-card">
    <h2>Edit Your Profile</h2>

    <h3>Login (read-only)</h3>
    <input id="pUser" data-testid="profile-username" readonly />
    <input id="pRole" data-testid="profile-role" readonly />

    <h3>Personal information</h3>
    <div class="row">
      <input id="pFirstName" data-testid="profile-first-name" placeholder="First name" />
      <input id="pLastName" data-testid="profile-last-name" placeholder="Last name" />
    </div>
    <input id="pAddress1" data-testid="profile-address1" placeholder="Address line 1" />
    <input id="pAddress2" data-testid="profile-address2" placeholder="Address line 2" />
    <div class="row">
      <input id="pCity" data-testid="profile-city" placeholder="City" />
      <input id="pState" data-testid="profile-state" placeholder="State" />
    </div>
    <div class="row">
      <input id="pCountry" data-testid="profile-country" placeholder="Country" />
      <input id="pPhone" data-testid="profile-phone" placeholder="Phone" />
    </div>

    <h3>Payment method</h3>
    <div id="cardOnFile" data-testid="profile-card-on-file" class="muted" style="margin-bottom:8px;"></div>
    <input id="pCardNumber" data-testid="profile-card-number"
           placeholder="New card number (leave blank to keep current)" maxlength="19" />
    <div class="row3">
      <input id="pCardExpiry" data-testid="profile-card-expiry" placeholder="MM/YY" maxlength="5" />
      <input id="pCardCvv" data-testid="profile-card-cvv" placeholder="CVV" maxlength="4" type="password" />
      <div></div>
    </div>

    <button data-testid="profile-save-btn" onclick="saveProfile()" style="width:100%;margin-top:12px;">
      Save Changes
    </button>
    <div id="profMsg" data-testid="profile-msg"></div>
  </div>
</div>
__FOOTER__
<script>
__SHARED_JS__

function fill(id, value) { document.getElementById(id).value = value || ""; }

async function loadProfile() {
  if (!token) {
    document.getElementById("authGuard").style.display = "block";
    return;
  }
  const r = await fetch("/api/profile", { headers: authHeaders() });
  if (r.status === 401) {
    document.getElementById("authGuard").style.display = "block";
    return;
  }
  const p = await r.json();
  document.getElementById("authGuard").style.display = "none";
  document.getElementById("profileFormCard").classList.remove("hidden");

  fill("pUser", p.username);
  fill("pRole", p.role);
  fill("pFirstName", p.first_name);
  fill("pLastName", p.last_name);
  fill("pAddress1", p.address1);
  fill("pAddress2", p.address2);
  fill("pCity", p.city);
  fill("pState", p.state);
  fill("pCountry", p.country);
  fill("pPhone", p.phone);
  fill("pCardExpiry", p.card_expiry);
  const cardLine = document.getElementById("cardOnFile");
  cardLine.textContent = p.card_last4
    ? `Card on file: ${p.card_brand} •••• ${p.card_last4} (exp ${p.card_expiry})`
    : "No card on file.";
}

async function saveProfile() {
  const payload = {
    first_name: document.getElementById("pFirstName").value.trim(),
    last_name: document.getElementById("pLastName").value.trim(),
    address1: document.getElementById("pAddress1").value.trim(),
    address2: document.getElementById("pAddress2").value.trim(),
    city: document.getElementById("pCity").value.trim(),
    state: document.getElementById("pState").value.trim(),
    country: document.getElementById("pCountry").value.trim(),
    phone: document.getElementById("pPhone").value.trim(),
    card_expiry: document.getElementById("pCardExpiry").value.trim() || null,
    card_number: document.getElementById("pCardNumber").value.trim() || null,
    card_cvv: document.getElementById("pCardCvv").value.trim() || null,
  };
  const r = await fetch("/api/profile", {
    method: "PUT", headers: jsonHeaders(), body: JSON.stringify(payload)
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) { setMsg("profMsg", j.detail || "Save failed", false); return; }
  setMsg("profMsg", "Profile saved ✔", true);
  loadProfile();
}

(async function init() {
  await loadMe();
  await loadProfile();
})();
</script>
</body>
</html>
"""


# ----------------------------- PAGE: CHECKOUT -------------------------------
CHECKOUT_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<link rel="icon" type="image/x-icon" href="/favicon.ico" />
<title>Shop Test Lab v4.3 — Checkout</title>
<style>__SHARED_CSS__</style>
</head>
<body data-testid="checkout-root">
<header data-testid="app-header">
  <h1 data-testid="app-title">🛒 Checkout</h1>
  __USER_BOX__
</header>
<div class="container">
  <div class="card" data-testid="checkout-cart-summary">
    <h2>Order Summary</h2>
    <div id="summaryItems" data-testid="checkout-items"></div>
    <div class="cart-total" id="summaryTotal" data-testid="checkout-total">Total: $0.00</div>
  </div>

  <div class="card" data-testid="checkout-address-card">
    <h2>Shipping Address</h2>
    <div class="row">
      <input id="shipFirstName" data-testid="checkout-ship-first-name" placeholder="First name" />
      <input id="shipLastName" data-testid="checkout-ship-last-name" placeholder="Last name" />
    </div>
    <input id="shipAddress1" data-testid="checkout-ship-address1" placeholder="Address line 1" />
    <input id="shipAddress2" data-testid="checkout-ship-address2" placeholder="Address line 2" />
    <div class="row">
      <input id="shipCity" data-testid="checkout-ship-city" placeholder="City" />
      <input id="shipState" data-testid="checkout-ship-state" placeholder="State" />
    </div>
    <div class="row">
      <input id="shipCountry" data-testid="checkout-ship-country" placeholder="Country" />
      <input id="shipPhone" data-testid="checkout-ship-phone" placeholder="Phone" />
    </div>
  </div>

  <div class="card" data-testid="checkout-payment-card">
    <h2>Payment (optional)</h2>
    <p class="muted">Card number and CVV are never stored — only brand, last 4, and expiry.</p>
    <input id="payCardNumber" data-testid="checkout-card-number" placeholder="Card number" maxlength="19" />
    <div class="row3">
      <input id="payCardExpiry" data-testid="checkout-card-expiry" placeholder="MM/YY" maxlength="5" />
      <input id="payCardCvv" data-testid="checkout-card-cvv" placeholder="CVV" maxlength="4" type="password" />
      <div></div>
    </div>
  </div>

  <button data-testid="checkout-place-order-btn" onclick="placeOrder()" style="width:100%;">
    Place Order
  </button>
  <div id="checkoutMsg" data-testid="checkout-msg"></div>

  <div class="card hidden" id="confirmation" data-testid="checkout-confirmation" style="margin-top:16px;">
    <h2>Order Confirmed</h2>
    <p>Order ID: <strong id="confirmOrderId"></strong></p>
    <p>Total: <strong id="confirmTotal"></strong></p>
    <p><a href="/" data-testid="checkout-back-home">Back to Home</a></p>
  </div>
</div>
__FOOTER__
<script>
__SHARED_JS__

function fill(id, value) { document.getElementById(id).value = value || ""; }

async function loadSummary() {
  const r = await fetch("/api/cart", { headers: authHeaders() });
  const j = await r.json();
  document.getElementById("summaryItems").innerHTML = j.items.length
    ? j.items.map(i => `<div class="cart-item">
        <span>${escapeHtml(i.name)} × ${i.quantity}</span>
        <span>$${(i.price*i.quantity).toFixed(2)}</span>
      </div>`).join("")
    : "<div class='muted'>Cart is empty — add items from the Home page.</div>";
  document.getElementById("summaryTotal").textContent = "Total: $" + j.total.toFixed(2);

  if (user) {
    const p = await fetch("/api/profile", { headers: authHeaders() })
      .then(r => r.json()).catch(() => ({}));
    if (p && p.first_name !== undefined) {
      fill("shipFirstName", p.first_name); fill("shipLastName", p.last_name);
      fill("shipAddress1", p.address1); fill("shipAddress2", p.address2);
      fill("shipCity", p.city); fill("shipState", p.state);
      fill("shipCountry", p.country); fill("shipPhone", p.phone);
      fill("payCardExpiry", p.card_expiry);
    }
  }
}

async function placeOrder() {
  const payload = {
    ship_first_name: document.getElementById("shipFirstName").value.trim(),
    ship_last_name: document.getElementById("shipLastName").value.trim(),
    ship_address1: document.getElementById("shipAddress1").value.trim(),
    ship_address2: document.getElementById("shipAddress2").value.trim(),
    ship_city: document.getElementById("shipCity").value.trim(),
    ship_state: document.getElementById("shipState").value.trim(),
    ship_country: document.getElementById("shipCountry").value.trim(),
    ship_phone: document.getElementById("shipPhone").value.trim(),
    card_number: document.getElementById("payCardNumber").value.trim() || null,
    card_expiry: document.getElementById("payCardExpiry").value.trim() || null,
    card_cvv: document.getElementById("payCardCvv").value.trim() || null,
  };
  const url = user ? "/api/checkout/customer" : "/api/checkout/guest";
  const r = await fetch(url, {
    method: "POST", headers: jsonHeaders(), body: JSON.stringify(payload)
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) { setMsg("checkoutMsg", j.detail || "Checkout failed", false); return; }
  setMsg("checkoutMsg", `Order placed for $${j.total}`, true);
  document.getElementById("confirmOrderId").textContent = j.order_id;
  document.getElementById("confirmTotal").textContent = `$${j.total.toFixed(2)}`;
  document.getElementById("confirmation").classList.remove("hidden");
  loadSummary();
}

(async function init() {
  await loadMe();
  await loadSummary();
})();
</script>
</body>
</html>
"""


# ----------------------------- PAGE ROUTES ----------------------------------
def _page(html: str) -> HTMLResponse:
    rendered = (
        html
        .replace("__SHARED_CSS__", SHARED_CSS)
        .replace("__SHARED_JS__", SHARED_JS)
        .replace("__USER_BOX__", USER_BOX_HTML)
        .replace("__FOOTER__", footer_html(True))
    )
    return HTMLResponse(rendered)


@app.get("/", response_class=HTMLResponse)
def page_home(request: Request):
    return _page(INDEX_HTML)


@app.get("/login", response_class=HTMLResponse)
def page_login(request: Request):
    return _page(LOGIN_HTML)


@app.get("/register", response_class=HTMLResponse)
def page_register():
    return _page(REGISTER_HTML)


@app.get("/profile", response_class=HTMLResponse)
def page_profile(request: Request):
    return _page(PROFILE_HTML)


@app.get("/checkout", response_class=HTMLResponse)
def page_checkout():
    return _page(CHECKOUT_HTML)


# ----------------------------- ENTRYPOINT -----------------------------------
if __name__ == "__main__":
    print(f"Database: {database_description()}")
    print("Pages:")
    print("  http://localhost:8000/          — Shop")
    print("  http://localhost:8000/login     — Login")
    print("  http://localhost:8000/register  — Registration")
    print("  http://localhost:8000/profile   — Profile (auth required)")
    print("  http://localhost:8000/checkout  — Checkout")
    print("API docs: http://localhost:8000/docs")
    uvicorn.run(app, host="0.0.0.0", port=8000)
"""Target-owned transactions. No dependency on TraceCase or its assertions."""

from contextlib import contextmanager
from datetime import UTC, datetime
import hashlib
import json
import re
import secrets
import sqlite3

import bcrypt
from fastapi import HTTPException

SCHEMA = "order-schema-v1"
SEED = "order-seed-v1"
RULES = "order-domain-draft-v1"
PERMISSIONS = {
    "sales": ["read", "create", "edit", "confirm", "cancel", "complete"],
    "warehouse": ["read", "ship"],
    "admin": ["read", "create", "edit", "confirm", "cancel", "ship", "complete", "maintain"],
}
DDL = """
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE users(id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, password BLOB NOT NULL,
 role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE sessions(token TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
 expires REAL NOT NULL);
CREATE TABLE customers(id TEXT PRIMARY KEY, namespace TEXT NOT NULL, name TEXT NOT NULL,
 active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE products(id TEXT PRIMARY KEY, namespace TEXT NOT NULL, name TEXT NOT NULL,
 price INTEGER NOT NULL CHECK(price>=0), on_hand INTEGER NOT NULL CHECK(on_hand>=0),
 reserved INTEGER NOT NULL DEFAULT 0 CHECK(reserved>=0 AND reserved<=on_hand),
 active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE orders(id TEXT PRIMARY KEY, number TEXT UNIQUE NOT NULL, namespace TEXT NOT NULL,
 customer_id TEXT NOT NULL REFERENCES customers(id), state TEXT NOT NULL, revision INTEGER NOT NULL,
 total INTEGER NOT NULL, carrier TEXT, tracking TEXT, created_at TEXT NOT NULL);
CREATE TABLE lines(order_id TEXT NOT NULL REFERENCES orders(id), product_id TEXT NOT NULL
 REFERENCES products(id), quantity INTEGER NOT NULL, price INTEGER NOT NULL,
 PRIMARY KEY(order_id,product_id));
CREATE TABLE audit(id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL REFERENCES orders(id),
 actor TEXT NOT NULL, action TEXT NOT NULL, before_state TEXT, after_state TEXT NOT NULL,
 at TEXT NOT NULL, origin TEXT NOT NULL, request_key TEXT NOT NULL, build_id TEXT NOT NULL);
CREATE TABLE requests(actor TEXT NOT NULL, key TEXT NOT NULL, digest TEXT NOT NULL,
 response TEXT NOT NULL, PRIMARY KEY(actor,key));
CREATE INDEX order_namespace ON orders(namespace,created_at);
CREATE TABLE execution_trace(correlation TEXT PRIMARY KEY, namespace TEXT NOT NULL,
 group_id TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TRIGGER execution_trace_no_update BEFORE UPDATE ON execution_trace BEGIN SELECT RAISE(ABORT,'PROTECTED_TRACE'); END;
CREATE TRIGGER execution_trace_no_delete BEFORE DELETE ON execution_trace BEGIN SELECT RAISE(ABORT,'PROTECTED_TRACE'); END;
"""


def now():
    return datetime.now(UTC).isoformat()


def fail(code, status=409):
    raise HTTPException(status, detail=code)


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@contextmanager
def transaction(path, *, readonly=False):
    db = sqlite3.connect(f"file:{path}?mode={'ro' if readonly else 'rw'}", uri=True, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        db.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def initialize(path, accounts):
    if path.exists():
        raise ValueError("DATABASE_ALREADY_EXISTS")
    db = sqlite3.connect(path)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(DDL)
        db.executemany(
            "INSERT INTO metadata VALUES (?,?)",
            [("schema", SCHEMA), ("seed", SEED), ("rules", RULES), ("generation", "1")],
        )
        for user in accounts:
            db.execute(
                "INSERT INTO users(id,username,password,role) VALUES (?,?,?,?)",
                (
                    user["username"],
                    user["username"],
                    bcrypt.hashpw(user["password"].encode(), bcrypt.gensalt(rounds=10)),
                    user["role"],
                ),
            )
        seed(db, "demo")
        db.commit()
    finally:
        db.close()


def seed(db, namespace):
    customer = "cus-" + secrets.token_hex(8)
    db.execute(
        "INSERT INTO customers(id,namespace,name) VALUES (?,?,?)",
        (customer, namespace, "华东演示客户"),
    )
    products = []
    for name, price, stock in (
        ("无线扫描枪", 12900, 20),
        ("热敏标签纸", 2500, 100),
        ("桌面标签打印机", 39900, 8),
    ):
        product = "prd-" + secrets.token_hex(8)
        db.execute(
            "INSERT INTO products(id,namespace,name,price,on_hand) VALUES (?,?,?,?,?)",
            (product, namespace, name, price, stock),
        )
        products.append(product)
    return customer, products


def get_order(db, oid):
    row = db.execute(
        "SELECT o.*,c.name customer_name FROM orders o JOIN customers c "
        "ON c.id=o.customer_id WHERE o.id=?",
        (oid,),
    ).fetchone()
    if row is None:
        fail("ORDER_NOT_FOUND", 404)
    value = dict(row)
    value["lines"] = [
        dict(r)
        for r in db.execute(
            "SELECT l.*,p.name product_name FROM lines l JOIN products p ON p.id=l.product_id "
            "WHERE order_id=? ORDER BY product_id",
            (oid,),
        )
    ]
    value["audit"] = [
        dict(r) for r in db.execute("SELECT * FROM audit WHERE order_id=? ORDER BY id", (oid,))
    ]
    return value


def permitted(config, user, action, db=None):
    if db is not None:
        current = db.execute(
            "SELECT id,username,role FROM users WHERE id=? AND active=1", (user["id"],)
        ).fetchone()
        if current is None:
            fail("AUTHENTICATION_REQUIRED", 401)
        user = dict(current)
    permissions = config["roles"].get(user["role"], [])
    if action not in permissions:
        if not (config["behavior"] == "access-variant" and action == "create"):
            fail("FORBIDDEN", 403)


def idempotent(db, actor, key, payload, operation):
    signature = digest(payload)
    prior = db.execute("SELECT * FROM requests WHERE actor=? AND key=?", (actor, key)).fetchone()
    if prior:
        if prior["digest"] != signature:
            fail("IDEMPOTENCY_KEY_REUSED")
        return json.loads(prior["response"])
    value = operation()
    db.execute("INSERT INTO requests VALUES (?,?,?,?)", (actor, key, signature, json.dumps(value)))
    return value


def valid_lines(db, namespace, customer_id, lines, *, old=None):
    customer = db.execute(
        "SELECT * FROM customers WHERE id=? AND namespace=? AND active=1", (customer_id, namespace)
    ).fetchone()
    if not customer:
        fail("INVALID_CUSTOMER", 422)
    if not lines:
        fail("ITEM_REQUIRED", 422)
    result, seen = [], set()
    for line in lines:
        product = db.execute(
            "SELECT * FROM products WHERE id=? AND namespace=? AND active=1",
            (line["product_id"], namespace),
        ).fetchone()
        quantity = line["quantity"]
        if not product or type(quantity) is not int or not 1 <= quantity <= 999:
            fail("INVALID_ITEM", 422)
        if product["id"] in seen:
            fail("DUPLICATE_PRODUCT", 422)
        seen.add(product["id"])
        result.append((product["id"], quantity, (old or {}).get(product["id"], product["price"])))
    return result


def audit(db, config, oid, actor, action, before, after, key, origin):
    db.execute(
        "INSERT INTO audit(order_id,actor,action,before_state,after_state,at,origin,"
        "request_key,build_id) VALUES (?,?,?,?,?,?,?,?,?)",
        (oid, actor, action, before, after, now(), origin, key, config["build_id"]),
    )


def create_order(db, config, user, data, key, *, origin="business"):
    permitted(config, user, "create", db if origin == "business" else None)
    items = valid_lines(db, data["namespace"], data["customer_id"], data["lines"])
    oid = "ord-" + secrets.token_hex(12)
    total = sum(quantity * price for _, quantity, price in items)
    db.execute(
        "INSERT INTO orders(id,number,namespace,customer_id,state,revision,total,created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            oid,
            "DD-" + secrets.token_hex(8).upper(),
            data["namespace"],
            data["customer_id"],
            "draft",
            1,
            total,
            now(),
        ),
    )
    db.executemany("INSERT INTO lines VALUES (?,?,?,?)", [(oid, *item) for item in items])
    audit(db, config, oid, user["id"], "create", None, "draft", key, origin)
    return get_order(db, oid)


def edit_order(db, config, user, oid, data, key):
    permitted(config, user, "edit", db)
    order = get_order(db, oid)
    if order["revision"] != data["revision"]:
        fail("STALE_REVISION")
    if order["state"] != "draft":
        fail("DRAFT_REQUIRED")
    old = {line["product_id"]: line["price"] for line in order["lines"]}
    items = valid_lines(db, order["namespace"], data["customer_id"], data["lines"], old=old)
    db.execute("DELETE FROM lines WHERE order_id=?", (oid,))
    db.executemany("INSERT INTO lines VALUES (?,?,?,?)", [(oid, *item) for item in items])
    db.execute(
        "UPDATE orders SET customer_id=?,total=?,revision=revision+1 WHERE id=?",
        (data["customer_id"], sum(q * p for _, q, p in items), oid),
    )
    audit(db, config, oid, user["id"], "edit", "draft", "draft", key, "business")
    return get_order(db, oid)


def transition(db, config, user, oid, data, key, *, origin="business"):
    action = data["action"]
    permitted(config, user, action, db if origin == "business" else None)
    order = get_order(db, oid)
    if order["revision"] != data["revision"]:
        fail("STALE_REVISION")
    before = order["state"]
    variant = config["behavior"] if origin == "business" else "standard"
    allowed = {
        "confirm": {"draft": "confirmed"},
        "cancel": {"draft": "cancelled", "confirmed": "cancelled"},
        "ship": {"confirmed": "shipped"},
        "complete": {"shipped": "completed"},
    }
    after = allowed.get(action, {}).get(before)
    if after is None:
        fail("INVALID_TRANSITION")
    if action == "ship":
        carrier, tracking = (
            (data.get("carrier") or "").strip(),
            (data.get("tracking") or "").strip(),
        )
        if not carrier or not re.fullmatch(r"[A-Za-z0-9]{6,32}", tracking):
            fail("INVALID_SHIPPING", 422)
    if action == "confirm":
        valid_lines(db, order["namespace"], order["customer_id"], order["lines"])
        for line in order["lines"]:
            product = db.execute(
                "SELECT * FROM products WHERE id=?", (line["product_id"],)
            ).fetchone()
            if product["on_hand"] - product["reserved"] < line["quantity"]:
                fail("INSUFFICIENT_STOCK")
    for line in order["lines"]:
        q, pid = line["quantity"], line["product_id"]
        if action == "confirm" and config["behavior"] != "reservation-variant" and variant != "v01":
            db.execute("UPDATE products SET reserved=reserved+? WHERE id=?", (q, pid))
        elif action == "cancel" and before == "confirmed" and variant != "v07":
            db.execute("UPDATE products SET reserved=reserved-? WHERE id=?", (q, pid))
        elif action == "ship":
            db.execute(
                "UPDATE products SET on_hand=on_hand-?,reserved=reserved-? WHERE id=?",
                (0 if variant == "v06" else q, 0 if variant == "v05" else q, pid)
            )
    if action == "confirm" and variant == "v02":
        db.execute("UPDATE orders SET total=total+100 WHERE id=?", (oid,))
    if action == "confirm" and variant == "v03":
        db.execute("UPDATE lines SET quantity=quantity+1 WHERE order_id=?", (oid,))
    if action == "confirm" and variant == "v04":
        other_id = "cus-" + secrets.token_hex(8)
        db.execute("INSERT INTO customers(id,namespace,name) VALUES (?,?,?)",
            (other_id, order["namespace"], "另一客户"))
        db.execute("UPDATE orders SET customer_id=? WHERE id=?", (other_id, oid))
    if action == "complete" and variant == "v08":
        after = "shipped"
    db.execute(
        "UPDATE orders SET state=?,revision=revision+1,carrier=?,tracking=? WHERE id=?",
        (
            after,
            carrier if action == "ship" else order["carrier"],
            tracking if action == "ship" else order["tracking"],
            oid,
        ),
    )
    audit(db, config, oid, user["id"], action, before, after, key, origin)
    return get_order(db, oid)

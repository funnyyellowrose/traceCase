"""Independent HTTP target. Preparation and verification have distinct credentials."""

from contextlib import asynccontextmanager
import hashlib
import json
from importlib import metadata
import os
from pathlib import Path
import platform
import secrets
import sqlite3
import time
import re
from typing import Annotated, Literal

import bcrypt
from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from . import domain as d

Namespace = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Key = Annotated[str, Field(min_length=8, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")]
Quantity = Annotated[int, Field(strict=True, ge=1, le=999)]
Money = Annotated[int, Field(strict=True, ge=0, le=1_000_000_000)]
Stock = Annotated[int, Field(strict=True, ge=0, le=1_000_000_000)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Strict):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=72)


class Line(Strict):
    product_id: str = Field(min_length=1, max_length=80)
    quantity: Quantity


class NewOrder(Strict):
    namespace: Namespace = "demo"
    customer_id: str = Field(min_length=1, max_length=80)
    lines: list[Line] = Field(min_length=1, max_length=50)
    request_key: Key


class EditOrder(Strict):
    revision: int = Field(strict=True, ge=1)
    customer_id: str = Field(min_length=1, max_length=80)
    lines: list[Line] = Field(min_length=1, max_length=50)
    request_key: Key


class Action(Strict):
    revision: int = Field(strict=True, ge=1)
    action: Literal["confirm", "cancel", "ship", "complete"]
    carrier: str | None = Field(default=None, max_length=80)
    tracking: str | None = Field(default=None, max_length=64)
    request_key: Key


class ProductPatch(Strict):
    price: Money | None = None
    on_hand: Stock | None = None
    active: bool | None = None


class CustomerPatch(Strict):
    active: bool


class UserPatch(Strict):
    active: bool | None = None
    role: str | None = Field(default=None, max_length=64)


class Preparation(Strict):
    namespace: Namespace
    request_key: Key
    initial_state: Literal["catalog", "draft", "confirmed", "shipped", "completed", "cancelled"] = (
        "draft"
    )
    target_action: Literal["create", "edit", "confirm", "cancel", "ship", "complete"]
    quantity: Quantity = 2
    stock: Stock = 20
    line_quantities: list[Quantity] | None = Field(default=None, min_length=1, max_length=3)
    stock_per_product: list[Stock] | None = Field(default=None, min_length=3, max_length=3)
    prices: list[Money] | None = Field(default=None, min_length=3, max_length=3)
    order_count: int = Field(default=1, strict=True, ge=1, le=2)
    reserved_quantity: int = Field(default=0, strict=True, ge=0, le=999)
    product_active: bool = True
    customer_active: bool = True


def source_inventory(root):
    files = sorted([*root.glob("*.py"), *root.glob("*.txt"), *(root / "static").rglob("*")])
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in files
        if path.is_file()
    }


def runtime_versions():
    return {
        "python": platform.python_version(),
        **{
            name: metadata.version(name)
            for name in ("fastapi", "starlette", "pydantic", "uvicorn", "bcrypt")
        },
    }


def create_app(workspace):
    workspace = Path(workspace).resolve()
    config = json.loads((workspace / "config.json").read_text())
    root = Path(__file__).parent
    if config["source"] != source_inventory(root):
        raise RuntimeError("BUILD_SOURCE_DRIFT: start with the frozen release")
    public_config = {
        k: v
        for k, v in config.items()
        if k not in {"build_id", "port", "preparation_key", "verification_key"}
    }
    if d.digest(public_config) != config["build_id"]:
        raise RuntimeError("BUILD_CONFIGURATION_DRIFT")
    if config["runtime"] != runtime_versions():
        raise RuntimeError("BUILD_RUNTIME_DRIFT")
    database = workspace / "orders.sqlite"
    with d.transaction(database, readonly=True) as db:
        meta = dict(db.execute("SELECT key,value FROM metadata"))
        if (meta["schema"], meta["seed"]) != (d.SCHEMA, d.SEED):
            raise RuntimeError("DATA_VERSION_MISMATCH")

    @asynccontextmanager
    async def lifespan(_app):
        # Each server holds a process lock; CLI reset/backup cannot race a writer.
        import fcntl

        with (workspace / ".lifecycle.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            yield

    app = FastAPI(
        title="订单工作台", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )

    @app.middleware("http")
    async def headers(request: Request, call_next):
        received_ns = time.monotonic_ns()
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if origin and origin != str(request.base_url).rstrip("/"):
                return JSONResponse({"detail": "ORIGIN_REJECTED"}, status_code=403)
        correlation = request.headers.get("x-execution-request-id", "")
        trace_enabled = re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", correlation) is not None
        request_body = await request.body() if trace_enabled else b""
        result = await call_next(request)
        if trace_enabled:
            namespace = request.headers.get("x-execution-namespace", "")
            group_id = request.headers.get("x-execution-group-id", "")
            ended_ns = time.monotonic_ns()
            if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", namespace) and len(group_id) <= 200:
                try:
                    payload = json.loads(request_body)
                except ValueError:
                    payload = None
                with d.transaction(database) as db:
                    oid = request.url.path.split("/")[3] if request.url.path.startswith("/api/orders/") else None
                    record = db.execute("SELECT namespace FROM orders WHERE id=?", (oid,)).fetchone() if oid else None
                    valid_scope = bool(record and record["namespace"] == namespace) if oid else (
                        isinstance(payload, dict) and payload.get("namespace") == namespace and request.url.path == "/api/orders")
                    token = hashlib.sha256(request.cookies.get("order_session", "").encode()).hexdigest()
                    actual_identity = db.execute("SELECT u.id,u.username,u.role FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=?",
                        (token,)).fetchone()
                    trace = {"correlation": correlation, "namespace": namespace, "group_id": group_id,
                        "build_id": config["build_id"], "received_ns": received_ns, "ended_ns": ended_ns,
                        "status": result.status_code, "path": request.url.path, "method": request.method,
                        "payload_sha256": d.digest(payload), "scope_valid": valid_scope,
                        "identity": dict(actual_identity) if actual_identity else None}
                    db.execute("INSERT INTO execution_trace VALUES (?,?,?,?)",
                        (correlation, namespace, group_id, json.dumps(trace)))
        result.headers["Cache-Control"] = "no-store"
        result.headers["X-Content-Type-Options"] = "nosniff"
        result.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return result

    @app.exception_handler(sqlite3.IntegrityError)
    async def invalid_state(request, exc):
        return JSONResponse({"detail": "STATE_INTEGRITY_REJECTED"}, status_code=409)

    def user(request: Request):
        token = request.cookies.get("order_session", "")
        with d.transaction(database, readonly=True) as db:
            value = db.execute(
                "SELECT u.id,u.username,u.role FROM sessions s JOIN users u "
                "ON u.id=s.user_id WHERE s.token=? AND s.expires>? AND u.active=1",
                (hashlib.sha256(token.encode()).hexdigest(), time.time()),
            ).fetchone()
            if value is None:
                d.fail("AUTHENTICATION_REQUIRED", 401)
            result = dict(value)
            d.permitted(config, result, "read")
            result["permissions"] = config["roles"][result["role"]]
            return result

    def control(request: Request, kind):
        supplied = request.headers.get("X-" + kind.title() + "-Key", "")
        if not secrets.compare_digest(supplied, config[kind + "_key"]):
            d.fail("CONTROL_ACCESS_DENIED", 403)

    def prep_auth(request: Request):
        control(request, "preparation")

    def verify_auth(request: Request):
        control(request, "verification")

    @app.get("/health")
    def health():
        return {"status": "ok", "build_id": config["build_id"]}

    @app.get("/api/build")
    def build():
        with d.transaction(database, readonly=True) as db:
            generation = db.execute("SELECT value FROM metadata WHERE key='generation'").fetchone()[
                0
            ]
        return {
            "build_id": config["build_id"],
            "schema_version": d.SCHEMA,
            "seed_version": d.SEED,
            "data_generation": int(generation),
            "requirements_version": d.RULES,
            "requirements_status": "draft",
        }

    @app.post("/api/login")
    def login(data: Login, response: Response):
        password = data.password.encode()
        if len(password) > 72:
            d.fail("INVALID_CREDENTIALS", 401)
        with d.transaction(database) as db:
            value = db.execute(
                "SELECT * FROM users WHERE username=? AND active=1", (data.username,)
            ).fetchone()
            if value is None or not bcrypt.checkpw(password, value["password"]):
                d.fail("INVALID_CREDENTIALS", 401)
            token = secrets.token_urlsafe(32)
            db.execute("DELETE FROM sessions WHERE expires<=?", (time.time(),))
            db.execute(
                "INSERT INTO sessions VALUES (?,?,?)",
                (hashlib.sha256(token.encode()).hexdigest(), value["id"], time.time() + 28800),
            )
            response.set_cookie(
                "order_session", token, httponly=True, samesite="strict", max_age=28800
            )
            return {"username": value["username"], "role": value["role"]}

    @app.post("/api/logout")
    def logout(request: Request, response: Response):
        with d.transaction(database) as db:
            db.execute(
                "DELETE FROM sessions WHERE token=?",
                (hashlib.sha256(request.cookies.get("order_session", "").encode()).hexdigest(),),
            )
        response.delete_cookie("order_session")
        return {"ok": True}

    @app.get("/api/me")
    def me(identity=Depends(user)):
        return identity

    @app.get("/api/catalog")
    def catalog(namespace: Namespace = "demo", identity=Depends(user)):
        with d.transaction(database, readonly=True) as db:
            return {
                "customers": [
                    dict(r)
                    for r in db.execute("SELECT * FROM customers WHERE namespace=?", (namespace,))
                ],
                "products": [
                    dict(r) | {"available": r["on_hand"] - r["reserved"]}
                    for r in db.execute("SELECT * FROM products WHERE namespace=?", (namespace,))
                ],
            }

    @app.get("/api/orders")
    def orders(
        namespace: Namespace = "demo",
        number: str = "",
        state: str = "",
        customer: str = "",
        page: int = Query(1, ge=1),
        size: int = Query(20, ge=1, le=100),
        identity=Depends(user),
    ):
        where, values = ["o.namespace=?"], [namespace]
        for name, value in (("o.number", number), ("o.state", state), ("o.customer_id", customer)):
            if value:
                where.append(name + "=?")
                values.append(value)
        clause = " AND ".join(where)
        with d.transaction(database, readonly=True) as db:
            total = db.execute("SELECT COUNT(*) FROM orders o WHERE " + clause, values).fetchone()[
                0
            ]
            rows = db.execute(
                "SELECT o.*,c.name customer_name FROM orders o JOIN customers c "
                "ON c.id=o.customer_id WHERE " + clause + " ORDER BY o.created_at DESC,o.id "
                "LIMIT ? OFFSET ?",
                [*values, size, (page - 1) * size],
            )
            return {"items": [dict(r) for r in rows], "total": total, "page": page, "size": size}

    @app.get("/api/orders/{oid}")
    def detail(oid: str, identity=Depends(user)):
        with d.transaction(database, readonly=True) as db:
            return d.get_order(db, oid)

    @app.post("/api/orders")
    def create(data: NewOrder, identity=Depends(user)):
        with d.transaction(database) as db:
            d.permitted(config, identity, "create", db)
            return d.idempotent(
                db,
                identity["id"],
                data.request_key,
                data.model_dump(),
                lambda: d.create_order(db, config, identity, data.model_dump(), data.request_key),
            )

    @app.put("/api/orders/{oid}")
    def edit(oid: str, data: EditOrder, identity=Depends(user)):
        with d.transaction(database) as db:
            d.permitted(config, identity, "edit", db)
            return d.idempotent(
                db,
                identity["id"],
                data.request_key,
                {"oid": oid, **data.model_dump()},
                lambda: d.edit_order(
                    db, config, identity, oid, data.model_dump(), data.request_key
                ),
            )

    @app.post("/api/orders/{oid}/actions")
    def action(oid: str, data: Action, identity=Depends(user)):
        with d.transaction(database) as db:
            d.permitted(config, identity, data.action, db)
            return d.idempotent(
                db,
                identity["id"],
                data.request_key,
                {"oid": oid, **data.model_dump()},
                lambda: d.transition(
                    db, config, identity, oid, data.model_dump(), data.request_key
                ),
            )

    @app.patch("/api/products/{pid}")
    def product_patch(pid: str, data: ProductPatch, identity=Depends(user)):
        d.permitted(config, identity, "maintain")
        with d.transaction(database) as db:
            d.permitted(config, identity, "maintain", db)
            row = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
            if not row:
                d.fail("PRODUCT_NOT_FOUND", 404)
            values = data.model_dump(exclude_unset=True)
            if any(v is None for v in values.values()):
                d.fail("NULL_VALUE_REJECTED", 422)
            if values.get("on_hand", row["on_hand"]) < row["reserved"]:
                d.fail("STOCK_BELOW_RESERVED")
            for field, value in values.items():
                db.execute(f"UPDATE products SET {field}=? WHERE id=?", (value, pid))
        return {"ok": True}

    @app.patch("/api/customers/{cid}")
    def customer_patch(cid: str, data: CustomerPatch, identity=Depends(user)):
        d.permitted(config, identity, "maintain")
        with d.transaction(database) as db:
            d.permitted(config, identity, "maintain", db)
            if not db.execute(
                "UPDATE customers SET active=? WHERE id=?", (data.active, cid)
            ).rowcount:
                d.fail("CUSTOMER_NOT_FOUND", 404)
        return {"ok": True}

    @app.delete("/api/{collection}/{oid}")
    def delete(collection: Literal["customers", "products"], oid: str, identity=Depends(user)):
        d.permitted(config, identity, "maintain")
        table, column = (
            ("orders", "customer_id") if collection == "customers" else ("lines", "product_id")
        )
        with d.transaction(database) as db:
            d.permitted(config, identity, "maintain", db)
            if db.execute(f"SELECT 1 FROM {table} WHERE {column}=?", (oid,)).fetchone():
                d.fail("REFERENCED_OBJECT")
            if not db.execute(f"DELETE FROM {collection} WHERE id=?", (oid,)).rowcount:
                d.fail("OBJECT_NOT_FOUND", 404)
        return {"ok": True}

    @app.get("/api/users")
    def users(identity=Depends(user)):
        d.permitted(config, identity, "maintain")
        with d.transaction(database, readonly=True) as db:
            return [
                dict(r)
                for r in db.execute("SELECT id,username,role,active FROM users ORDER BY username")
            ]

    @app.get("/api/roles")
    def roles(identity=Depends(user)):
        d.permitted(config, identity, "maintain")
        return list(config["roles"])

    @app.patch("/api/users/{uid}")
    def user_patch(uid: str, data: UserPatch, identity=Depends(user)):
        d.permitted(config, identity, "maintain")
        values = data.model_dump(exclude_unset=True)
        if any(v is None for v in values.values()) or (
            data.role is not None and data.role not in config["roles"]
        ):
            d.fail("INVALID_USER_PATCH", 422)
        with d.transaction(database) as db:
            d.permitted(config, identity, "maintain", db)
            if not db.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
                d.fail("USER_NOT_FOUND", 404)
            for field, value in values.items():
                db.execute(f"UPDATE users SET {field}=? WHERE id=?", (value, uid))
            db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        return {"ok": True}

    @app.post("/control/prepare", dependencies=[Depends(prep_auth)])
    def prepare(data: Preparation):
        # Only prerequisite states; never perform the requested test action.
        used = {
            "catalog": set(),
            "draft": {"create"},
            "confirmed": {"create", "confirm"},
            "shipped": {"create", "confirm", "ship"},
            "completed": {"create", "confirm", "ship", "complete"},
            "cancelled": {"create", "cancel"},
        }[data.initial_state]
        if data.target_action in used:
            d.fail("PREPARATION_WOULD_PERFORM_TARGET_ACTION", 422)
        with d.transaction(database) as db:

            def operation():
                if db.execute(
                    "SELECT 1 FROM customers WHERE namespace=?", (data.namespace,)
                ).fetchone():
                    d.fail("NAMESPACE_ALREADY_EXISTS")
                cid, products = d.seed(db, data.namespace)
                db.execute(
                    "UPDATE products SET on_hand=? WHERE namespace=?", (data.stock, data.namespace)
                )
                for index, product_id in enumerate(products):
                    if data.stock_per_product:
                        db.execute(
                            "UPDATE products SET on_hand=? WHERE id=?",
                            (data.stock_per_product[index], product_id),
                        )
                    if data.prices:
                        db.execute(
                            "UPDATE products SET price=? WHERE id=?",
                            (data.prices[index], product_id),
                        )
                actor = {"id": "@preparation", "role": config["preparation_role"]}
                order = None
                prepared_orders = []
                if data.reserved_quantity:
                    occupied = d.create_order(
                        db,
                        config,
                        actor,
                        {
                            "namespace": data.namespace,
                            "customer_id": cid,
                            "lines": [
                                {"product_id": products[0], "quantity": data.reserved_quantity}
                            ],
                        },
                        data.request_key,
                        origin="preparation",
                    )
                    d.transition(
                        db,
                        config,
                        actor,
                        occupied["id"],
                        {"revision": occupied["revision"], "action": "confirm"},
                        data.request_key,
                        origin="preparation",
                    )
                if data.initial_state != "catalog":
                    for _ in range(data.order_count):
                        order = d.create_order(
                            db,
                            config,
                            actor,
                            {
                                "namespace": data.namespace,
                                "customer_id": cid,
                                "lines": [
                                    {"product_id": products[index], "quantity": quantity}
                                    for index, quantity in enumerate(
                                        data.line_quantities or [data.quantity]
                                    )
                                ],
                            },
                            data.request_key,
                            origin="preparation",
                        )
                        prepared_orders.append(order)
                actions = {
                    "catalog": [],
                    "draft": [],
                    "confirmed": ["confirm"],
                    "shipped": ["confirm", "ship"],
                    "completed": ["confirm", "ship", "complete"],
                    "cancelled": ["cancel"],
                }[data.initial_state]
                for index, prepared in enumerate(prepared_orders):
                    order = prepared
                    for name in actions:
                        order = d.transition(
                            db,
                            config,
                            actor,
                            order["id"],
                            {
                                "revision": order["revision"],
                                "action": name,
                                "carrier": "演示物流",
                                "tracking": "PREP000001",
                            },
                            data.request_key,
                            origin="preparation",
                        )
                    prepared_orders[index] = order
                if not data.product_active:
                    db.execute("UPDATE products SET active=0 WHERE namespace=?", (data.namespace,))
                if not data.customer_active:
                    db.execute("UPDATE customers SET active=0 WHERE id=?", (cid,))
                return {
                    "namespace": data.namespace,
                    "order": order,
                    "order_ids": [order["id"] for order in prepared_orders],
                    "customer_id": cid,
                    "product_ids": products,
                    "prepared_at": d.now(),
                    "build_id": config["build_id"],
                    "seed_version": d.SEED,
                    "data_generation": int(
                        db.execute("SELECT value FROM metadata WHERE key='generation'").fetchone()[
                            0
                        ]
                    ),
                }

            return d.idempotent(db, "@preparation", data.request_key, data.model_dump(), operation)

    @app.get("/control/verify", dependencies=[Depends(verify_auth)])
    def verify(namespace: Namespace, oid: str | None = None):
        with d.transaction(database, readonly=True) as db:
            orders = list(
                db.execute(
                    "SELECT id FROM orders WHERE namespace=? ORDER BY id LIMIT 301", (namespace,)
                )
            )
            if len(orders) > 300:
                d.fail("VERIFICATION_SCOPE_TOO_LARGE", 422)
            if oid:
                selected = d.get_order(db, oid)
                if selected["namespace"] != namespace:
                    d.fail("OBJECT_SCOPE_MISMATCH", 403)
                values = [selected]
            else:
                values = [d.get_order(db, row["id"]) for row in orders]
            return {
                "build_id": config["build_id"],
                "schema_version": d.SCHEMA,
                "seed_version": d.SEED,
                "data_generation": int(
                    db.execute("SELECT value FROM metadata WHERE key='generation'").fetchone()[0]
                ),
                "captured_at": d.now(),
                "namespace": namespace,
                "orders": values,
                "customers": [
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM customers WHERE namespace=? ORDER BY id", (namespace,)
                    )
                ],
                "products": [
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM products WHERE namespace=? ORDER BY id", (namespace,)
                    )
                ],
            }

    @app.get("/control/accounts", dependencies=[Depends(verify_auth)])
    def account_facts():
        with d.transaction(database, readonly=True) as db:
            return {
                "build_id": config["build_id"],
                "accounts": [
                    dict(row)
                    for row in db.execute("SELECT id,username,role,active FROM users ORDER BY id")
                ],
            }

    @app.get("/control/execution-trace", dependencies=[Depends(verify_auth)])
    def execution_trace(namespace: Namespace, group_id: str = Query(min_length=1, max_length=200)):
        with d.transaction(database, readonly=True) as db:
            rows = db.execute("SELECT payload FROM execution_trace WHERE namespace=? AND group_id=? LIMIT 101", (namespace, group_id)).fetchall()
            if len(rows) > 100:
                d.fail("TRACE_SCOPE_TOO_LARGE", 422)
            return {"build_id": config["build_id"], "namespace": namespace, "group_id": group_id,
                "traces": [json.loads(row[0]) for row in rows]}

    app.mount("/static", StaticFiles(directory=root / "static"), name="static")

    @app.get("/")
    def index():
        return FileResponse(root / "static" / "index.html")

    return app


def app_factory():
    return create_app(os.environ["ORDER_SITE_WORKSPACE"])

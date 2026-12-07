"""Independent SQLite ticket rules, sessions, idempotency and scoped readback."""
from contextlib import contextmanager
from datetime import UTC, datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)


class Prepare(Input):
    namespace: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    request_key: str = Field(min_length=8, max_length=100)
    initial_state: str = Field(pattern="^assigned$")
    target_action: str = Field(pattern="^resolve$")


class Action(Input):
    action: str = Field(pattern="^resolve$")
    revision: int = Field(ge=1, strict=True)
    request_key: str = Field(min_length=8, max_length=100)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def password(value, salt):
    return hashlib.pbkdf2_hmac("sha256", value.encode(), salt.encode(), 160000).hex()


@contextmanager
def connection(root):
    db = sqlite3.connect(root / "tickets.sqlite", timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def fail(code, status=409):
    raise HTTPException(status, detail={"code": code})


def object_value(db, tid):
    row = db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    if row is None:
        fail("TICKET_NOT_FOUND", 404)
    value = dict(row)
    value["audit"] = [dict(r) for r in db.execute("SELECT * FROM audit WHERE ticket_id=? ORDER BY id", (tid,))]
    return value


def once(db, actor, key, payload, operation):
    fingerprint = digest(payload)
    old = db.execute("SELECT * FROM receipts WHERE actor=? AND request_key=?", (actor, key)).fetchone()
    if old:
        if old["fingerprint"] != fingerprint:
            fail("IDEMPOTENCY_KEY_REUSED")
        return json.loads(old["response"])
    value = operation()
    db.execute("INSERT INTO receipts VALUES (?,?,?,?)", (actor, key, fingerprint, json.dumps(value)))
    return value


def create_app(workspace):
    root = Path(workspace)
    config = json.loads((root / "config.json").read_text())
    inventory = {str(p.relative_to(Path(__file__).parent)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in Path(__file__).parent.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
    if inventory != config["source"]:
        raise RuntimeError("TICKET_SOURCE_CHANGED_REQUIRES_NEW_BUILD")
    app = FastAPI(title="Ticket desk technical target")
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

    def identity(request, db):
        token = request.cookies.get("ticket_session", "")
        row = db.execute("SELECT u.username,u.role FROM sessions s JOIN users u ON u.username=s.username "
            "WHERE s.token_hash=? AND s.expires>?", (hashlib.sha256(token.encode()).hexdigest(), time.time())).fetchone()
        if row is None:
            fail("LOGIN_REQUIRED", 401)
        return dict(row)

    def control(request, kind):
        if not hmac.compare_digest(request.headers.get("X-" + kind.title() + "-Key", ""), config[kind + "_key"]):
            fail("CONTROL_KEY_REQUIRED", 403)

    @app.middleware("http")
    async def secure(request, call_next):
        if request.method not in {"GET", "HEAD"} and request.headers.get("origin") not in {None, f"http://127.0.0.1:{config['port']}"}:
            return JSONResponse({"detail": {"code": "ORIGIN_NOT_GRANTED"}}, status_code=403)
        response = await call_next(request)
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'"})
        return response

    @app.get("/")
    def index():
        return FileResponse(Path(__file__).parent / "static/index.html")

    @app.get("/api/build")
    def build():
        return {"build_id": config["build_id"], "data_generation": 1, "schema_version": "ticket-v1"}

    @app.post("/api/login")
    def login(data: Login):
        with connection(root) as db:
            row = db.execute("SELECT * FROM users WHERE username=?", (data.username,)).fetchone()
            if row is None or not hmac.compare_digest(row["password_hash"], password(data.password, row["salt"])):
                fail("BAD_CREDENTIALS", 401)
            token = secrets.token_urlsafe(32)
            db.execute("INSERT INTO sessions VALUES (?,?,?)", (hashlib.sha256(token.encode()).hexdigest(), row["username"], time.time() + 3600))
        response = JSONResponse({"username": row["username"], "role": row["role"]})
        response.set_cookie("ticket_session", token, httponly=True, samesite="strict", max_age=3600)
        return response

    @app.get("/api/me")
    def me(request: Request):
        with connection(root) as db:
            return identity(request, db)

    @app.post("/api/logout")
    def logout(request: Request):
        with connection(root) as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(request.cookies.get("ticket_session", "").encode()).hexdigest(),))
        response = JSONResponse({"logged_out": True})
        response.delete_cookie("ticket_session")
        return response

    @app.get("/api/tickets")
    def tickets(request: Request, namespace: str = "demo"):
        with connection(root) as db:
            identity(request, db)
            return {"items": [object_value(db, r[0]) for r in db.execute("SELECT id FROM tickets WHERE namespace=? ORDER BY id", (namespace,))]}

    @app.get("/api/tickets/{tid}")
    def ticket(request: Request, tid: str):
        with connection(root) as db:
            identity(request, db)
            return object_value(db, tid)

    @app.post("/api/tickets/{tid}/actions")
    def action(request: Request, tid: str, data: Action):
        with connection(root) as db:
            user = identity(request, db)
            if user["role"] != "agent":
                fail("RESOLVE_FORBIDDEN", 403)
            def operation():
                value = object_value(db, tid)
                if value["revision"] != data.revision:
                    fail("REVISION_CONFLICT")
                if value["state"] != "assigned":
                    fail("ASSIGNED_TICKET_REQUIRED")
                if value["assignee"] != user["username"]:
                    fail("ASSIGNEE_REQUIRED", 403)
                db.execute("UPDATE tickets SET state='resolved',revision=revision+1 WHERE id=?", (tid,))
                if config.get("behavior") == "v09":
                    db.execute("UPDATE tickets SET state='assigned' WHERE id=?", (tid,))
                if config.get("behavior") == "v10":
                    db.execute("UPDATE tickets SET priority='urgent' WHERE id=?", (tid,))
                db.execute("INSERT INTO audit(ticket_id,actor,action,at,origin,request_key) VALUES (?,?,?,?,?,?)",
                    (tid, user["username"], "resolve", datetime.now(UTC).isoformat(), "business", data.request_key))
                return object_value(db, tid)
            return once(db, user["username"], data.request_key, {"ticket_id": tid, **data.model_dump()}, operation)

    @app.post("/control/prepare")
    def prepare(request: Request, data: Prepare):
        control(request, "preparation")
        with connection(root) as db:
            def operation():
                tid = "ticket-" + secrets.token_hex(12)
                assignee = db.execute("SELECT username FROM users WHERE role='agent'").fetchone()[0]
                db.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?)", (tid, data.namespace, "Synthetic support request", "assigned", assignee, "normal", 1))
                db.execute("INSERT INTO audit(ticket_id,actor,action,at,origin,request_key) VALUES (?,?,?,?,?,?)",
                    (tid, "@preparation", "assign", datetime.now(UTC).isoformat(), "preparation", data.request_key))
                return {**build(), "namespace": data.namespace, "ticket": object_value(db, tid)}
            return once(db, "@preparation", data.request_key, data.model_dump(), operation)

    @app.get("/control/verify")
    def verify(request: Request, namespace: str, object_id: str | None = None):
        control(request, "verification")
        with connection(root) as db:
            rows = db.execute("SELECT id FROM tickets WHERE namespace=? AND (? IS NULL OR id=?) ORDER BY id", (namespace, object_id, object_id))
            return {**build(), "namespace": namespace, "captured_at": datetime.now(UTC).isoformat(),
                "tickets": [object_value(db, r[0]) for r in rows]}
    return app


def factory():
    return create_app(os.environ["TICKET_SITE_WORKSPACE"])

"""Private standalone ticket workspace lifecycle; source platform is untouched."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request

import psutil

from app.local_queue import replace_json
from .service import password, digest


def initialize(root, port, behavior="standard"):
    assert not root.exists() and 1024 <= port <= 65535
    root.mkdir(mode=0o700, parents=True)
    source = Path(__file__).parent
    config = {"source": {str(p.relative_to(source)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in source.rglob("*") if p.is_file() and "__pycache__" not in p.parts}, "schema": "ticket-v1", "port": port,
        "behavior": behavior}
    assert behavior in {"standard", "v09", "v10"}
    config["build_id"] = digest(config)
    config.update(preparation_key=secrets.token_urlsafe(24), verification_key=secrets.token_urlsafe(24))
    accounts = [{"role": role, "username": "ticket_" + role, "password": secrets.token_urlsafe(18)} for role in ("agent", "reviewer")]
    replace_json(root / "config.json", config)
    replace_json(root / "accounts.json", accounts)
    with sqlite3.connect(root / "tickets.sqlite") as db:
        db.executescript("""
        CREATE TABLE users(username TEXT PRIMARY KEY,role TEXT NOT NULL,salt TEXT NOT NULL,password_hash TEXT NOT NULL);
        CREATE TABLE sessions(token_hash TEXT PRIMARY KEY,username TEXT NOT NULL REFERENCES users(username),expires REAL NOT NULL);
        CREATE TABLE tickets(id TEXT PRIMARY KEY,namespace TEXT NOT NULL,title TEXT NOT NULL,state TEXT NOT NULL,
          assignee TEXT NOT NULL REFERENCES users(username),priority TEXT NOT NULL,revision INTEGER NOT NULL);
        CREATE TABLE audit(id INTEGER PRIMARY KEY AUTOINCREMENT,ticket_id TEXT NOT NULL REFERENCES tickets(id),actor TEXT NOT NULL,
          action TEXT NOT NULL,at TEXT NOT NULL,origin TEXT NOT NULL,request_key TEXT NOT NULL);
        CREATE TABLE receipts(actor TEXT NOT NULL,request_key TEXT NOT NULL,fingerprint TEXT NOT NULL,response TEXT NOT NULL,
          PRIMARY KEY(actor,request_key));
        """)
        for account in accounts:
            salt = secrets.token_hex(16)
            db.execute("INSERT INTO users VALUES (?,?,?,?)", (account["username"], account["role"], salt, password(account["password"], salt)))
    os.chmod(root / "tickets.sqlite", 0o600)


def start(root):
    assert not (root / "process.json").exists()
    config = json.loads((root / "config.json").read_text())
    env = {**os.environ, "TICKET_SITE_WORKSPACE": str(root)}
    with (root / "server.log").open("ab") as log:
        os.chmod(root / "server.log", 0o600)
        process = subprocess.Popen([sys.executable, "-m", "uvicorn", "targets.ticket_site.service:factory", "--factory",
            "--host", "127.0.0.1", "--port", str(config["port"])], env=env, stdout=log, stderr=log, start_new_session=True)
    replace_json(root / "process.json", {"pid": process.pid, "started_at": psutil.Process(process.pid).create_time()})
    for _ in range(100):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{config['port']}/api/build", timeout=1) as response:
                assert json.load(response)["build_id"] == config["build_id"]
                return
        except OSError:
            assert process.poll() is None, "TICKET_SERVER_FAILED"
            time.sleep(.1)
    raise RuntimeError("TICKET_SERVER_START_TIMEOUT")


def stop(root):
    record = json.loads((root / "process.json").read_text())
    process = psutil.Process(record["pid"])
    assert abs(process.create_time() - record["started_at"]) < .01
    assert "targets.ticket_site.service:factory" in process.cmdline()
    os.killpg(process.pid, signal.SIGTERM)
    for _ in range(100):
        if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
            (root / "process.json").unlink()
            return
        time.sleep(.1)
    raise RuntimeError("TICKET_SERVER_STOP_UNCONFIRMED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("initialize", "start", "stop"))
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8204)
    args = parser.parse_args()
    root = args.workspace.resolve()
    if args.command == "initialize":
        initialize(root, args.port)
    elif args.command == "start":
        start(root)
    else:
        stop(root)
    print(json.dumps({"status": "ok", "command": args.command, "workspace": str(root)}))

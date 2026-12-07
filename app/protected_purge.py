"""Offline, explicitly enabled sandbox purge with a verified recovery snapshot."""
from datetime import UTC, datetime
import argparse
import json
import os
from pathlib import Path

from sqlalchemy import create_engine, select

from app import maintenance as m, operations as ops
from app.models import Base


def policy(workspace):
    path = Path(workspace) / "operations/purge-policy.json"
    return ops.read(path) if path.exists() else {"enabled": False, "projects": []}


def enable(workspace, projects, restore_name, *, actor, reason):
    workspace = Path(workspace).resolve()
    with ops.lock(workspace):
        profile = ops.read(workspace / "settings.json")
        m.require(profile.get("local_workflow_only") is True and projects and reason.strip(), "SANDBOX_PURGE_ONLY")
        cfg = ops.configuration(workspace)
        restored = Path(cfg["root"]) / "restores" / ops.name(restore_name)
        state = ops.read(restored / "restore-state.json")
        manifest = ops.verify(Path(cfg["root"]) / "snapshots" / ops.name(state["snapshot"]))
        m.require(state["state"] == "verified" and state["paused"] is True
            and manifest["source_workspace"] == str(workspace), "VERIFIED_SOURCE_RESTORE_REQUIRED")
        value = {"enabled": True, "projects": sorted(set(projects)), "actor": actor, "reason": reason,
            "restore": restore_name, "snapshot": state["snapshot"], "at": ops.now(), "sandbox_only": True}
        ops.write(workspace / "operations/purge-policy.json", value)
        return value


def inspect_record(connection, row, workspace=None):
    tables = Base.metadata.tables
    kinds = {"asset": ("product_asset", "id"), "case": ("test_case", "id"),
        "document": ("knowledge_document", "id"), "run": ("run", "id"), "upload": ("material_upload", "id")}
    item = {k: v.isoformat() if isinstance(v, datetime) else v for k, v in row.items()}
    blockers, owned = [], {}
    if row["state"] != "deleted":
        blockers.append("NOT_IN_RECYCLE_BIN")
    if datetime.fromisoformat(str(row["retain_until"])).replace(tzinfo=UTC) > datetime.now(UTC):
        blockers.append("RETENTION_NOT_EXPIRED")
    if row["kind"] == "artifact" and workspace is not None:
        from app.artifacts import valid_key
        key = valid_key(row["object_key"])
        files = m.safe_tree(workspace / "artifacts")
        state = m.inspect_db(f"sqlite+aiosqlite:///{workspace / 'testpilot.sqlite'}")
        if key not in files:
            blockers.append("ARTIFACT_MISSING")
        if key in state["artifact_references"] or state["unresolved_artifact_references"]:
            blockers.append("SHARED_OR_RETAINED_ARTIFACT")
        return {"record": item, "blockers": blockers, "owned": {}, "file": key, "file_state": files.get(key)}
    if row["kind"] not in kinds:
        blockers.append("RETAINED_FILE_PROVENANCE")
        return {"record": item, "blockers": blockers, "owned": owned}
    table_name, key = kinds[row["kind"]]
    m.require(table_name in tables, "PURGE_MODEL_NOT_AVAILABLE")
    table = tables[table_name]
    value = int(row["object_key"]) if row["kind"] in {"case", "run"} else row["object_key"]
    target = connection.execute(select(table).where(table.c[key] == value)).mappings().first()
    if target is None or target["project_id"] != row["project_id"]:
        blockers.append("TARGET_MISSING_OR_OUTSIDE_PROJECT")
        return {"record": item, "blockers": blockers, "owned": owned}
    owned[table_name] = {key: [value]}
    if row["kind"] == "asset":
        versions = list(connection.execute(select(tables["product_version"].c.id).where(
            tables["product_version"].c.asset_id == value)).scalars())
        owned["product_version"] = {"id": versions}
        owned["product_review"] = {"version_id": versions}
        owned["product_review"]["id"] = list(connection.execute(select(tables["product_review"].c.id).where(
            tables["product_review"].c.version_id.in_(versions))).scalars())
        owned["product_dependency"] = {"version_id": versions}
    if row["kind"] == "document":
        owned["knowledge_chunk"] = {"document_id": [value]}
    triggers = connection.exec_driver_sql(
        "SELECT tbl_name, sql FROM sqlite_master WHERE type='trigger'").all()
    for name, sql in triggers:
        if name in owned and "IMMUTABLE_RECORD" in (sql or "") and "DELETE" in (sql or "").upper():
            table = tables[name]
            if any(connection.execute(select(table).where(table.c[column].in_(values))).first()
                   for column, values in owned[name].items() if values):
                blockers.append("IMMUTABLE_HISTORY:" + name)
    for child in tables.values():
        for foreign in child.foreign_keys:
            parent = foreign.column
            values = owned.get(parent.table.name, {}).get(parent.name)
            if not values:
                continue
            query = select(child).where(foreign.parent.in_(values))
            for linked in connection.execute(query).mappings():
                own = owned.get(child.name)
                if own and all(linked[column] in keys for column, keys in own.items()):
                    continue
                blockers.append("REFERENCE:" + child.name + "." + foreign.parent.name)
    ids = {str(value) for columns in owned.values() for values in columns.values() for value in values}

    def contains(value):
        if isinstance(value, dict):
            return any(contains(k) or contains(v) for k, v in value.items())
        if isinstance(value, list):
            return any(contains(v) for v in value)
        return type(value) in {str, int} and str(value) in ids

    for table in tables.values():
        if table.name == "retention_record":
            continue
        columns = [c for c in table.columns if c.type.__class__.__name__ == "JSON"]
        query = select(*columns)
        if table.name in owned:
            from sqlalchemy import and_, not_
            query = query.where(not_(and_(*(table.c[column].in_(values)
                for column, values in owned[table.name].items()))))
        for values in connection.execute(query) if columns else []:
            if any(contains(value) for value in values):
                blockers.append("JSON_REFERENCE:" + table.name)
    return {"record": item, "blockers": sorted(set(blockers)), "owned": owned}


def preview(workspace, record_ids):
    workspace = Path(workspace).resolve()
    m.require(record_ids and len(record_ids) <= 100 and len(set(record_ids)) == len(record_ids), "PURGE_RECORDS_INVALID")
    cfg = policy(workspace)
    engine = create_engine(f"sqlite:///{workspace / 'testpilot.sqlite'}")
    try:
        with engine.connect() as connection:
            table = Base.metadata.tables["retention_record"]
            rows = list(connection.execute(select(table).where(table.c.id.in_(record_ids))).mappings())
            m.require(len(rows) == len(record_ids), "PURGE_RECORD_MISSING")
            items = [inspect_record(connection, row, workspace) for row in sorted(rows, key=lambda r: r["id"])]
            unknown = connection.exec_driver_sql("SELECT count(*) FROM workflow_action WHERE protected=1").scalar()
            blockers = (["PERMANENT_DELETION_DISABLED"] if not cfg["enabled"] else [])
            if any(ops.read(path).get("state") == "intent" for path in (workspace / "operations").glob("purge-*.json")):
                blockers.append("PURGE_OUTCOME_UNKNOWN_RECONCILIATION_REQUIRED")
            if unknown:
                blockers.append("UNKNOWN_ACTIONS_RETAINED")
            if any(row["project_id"] not in cfg["projects"] for row in rows):
                blockers.append("PROJECT_NOT_AUTHORIZED")
            for item in items:
                blockers.extend(item["blockers"])
            payload = {"policy": cfg, "items": items, "blockers": sorted(set(blockers))}
            from app.product_assets import digest
            # Database/config/file drift invalidates the whole preview, including newly added references.
            payload["database"] = m.inspect_db(f"sqlite+aiosqlite:///{workspace / 'testpilot.sqlite'}")
            payload["artifacts"] = m.safe_tree(workspace / "artifacts")
            return {**payload, "fingerprint": digest(payload)}
    finally:
        engine.dispose()


def purge(workspace, record_ids, fingerprint, *, actor, reason):
    workspace = Path(workspace).resolve()
    initial = preview(workspace, record_ids)
    m.require(initial["fingerprint"] == fingerprint, "PURGE_PREVIEW_CHANGED")
    m.require(not initial["blockers"] and reason.strip(), "PURGE_PROTECTED")
    # Require an explicit offline window. Existing API/timers cannot invoke this operation.
    m.require(not (workspace / "process.json").exists() and not (workspace / "queue-processes.json").exists(), "PURGE_REQUIRES_OFFLINE")
    snapshot = ops.backup(workspace, reason="protected purge: " + reason)
    cfg = ops.configuration(workspace)
    restored = "purge-proof-" + snapshot["snapshot"]
    ops.restore(workspace, snapshot["snapshot"], restored)
    with ops.lock(workspace):
        current = preview(workspace, record_ids)
        # Backup updates the queue gate revision; compare all actual candidate rows/references/files too.
        m.require(current["items"] == initial["items"] and current["policy"] == initial["policy"]
            and current["artifacts"] == initial["artifacts"] and not current["blockers"], "PURGE_PREVIEW_CHANGED")
        ops.verify(Path(cfg["root"]) / "snapshots" / snapshot["snapshot"])
        record = workspace / "operations" / ("purge-" + snapshot["snapshot"] + ".json")
        ops.write(record, {"state": "intent", "snapshot": snapshot["snapshot"], "records": record_ids,
            "fingerprint": fingerprint, "actor": actor, "reason": reason, "at": ops.now()})
        engine = create_engine(f"sqlite:///{workspace / 'testpilot.sqlite'}")
        moved, committed = [], False
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql("PRAGMA foreign_keys=ON")
                for item in reversed(current["items"]):
                    fresh = inspect_record(connection, item["record"], workspace)
                    m.require(fresh == item and not fresh["blockers"], "PURGE_PREVIEW_CHANGED")
                    if item.get("file"):
                        source = workspace / "artifacts" / item["file"]
                        quarantine = workspace / "operations/purge-quarantine" / snapshot["snapshot"] / item["file"]
                        quarantine.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        os.replace(source, quarantine)
                        moved.append((source, quarantine))
                    for table_name, columns in reversed(list(item["owned"].items())):
                        table = Base.metadata.tables[table_name]
                        for column, values in columns.items():
                            connection.execute(table.delete().where(table.c[column].in_(values)))
                    table = Base.metadata.tables["retention_record"]
                    old = item["record"]
                    history = [*old["history"], {"action": "purge", "actor": actor, "reason": reason,
                        "snapshot": snapshot["snapshot"], "at": ops.now()}]
                    connection.execute(table.update().where(table.c.id == old["id"]).values(state="purged",
                        revision=old["revision"] + 1, history=history))
            committed = True
            for _, quarantine in moved:
                quarantine.unlink()
            ops.write(record, {**ops.read(record), "state": "completed", "finished_at": ops.now()})
        finally:
            if not committed:
                for source, quarantine in reversed(moved):
                    if quarantine.exists() and not source.exists():
                        os.replace(quarantine, source)
            engine.dispose()
    return {"purged": record_ids, "snapshot": snapshot["snapshot"], "restore_proof": restored, "audit": str(record)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("enable", "disable", "preview", "purge"))
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--project", type=int, action="append", default=[])
    parser.add_argument("--record", action="append", default=[])
    parser.add_argument("--restore")
    parser.add_argument("--fingerprint")
    parser.add_argument("--actor", required=True)
    parser.add_argument("--reason", required=True)
    args = parser.parse_args()
    if args.command == "enable":
        result = enable(args.workspace, args.project, args.restore, actor=args.actor, reason=args.reason)
    elif args.command == "disable":
        with ops.lock(args.workspace):
            result = {**policy(args.workspace), "enabled": False, "actor": args.actor, "reason": args.reason, "at": ops.now()}
            ops.write(args.workspace / "operations/purge-policy.json", result)
    elif args.command == "preview":
        result = preview(args.workspace, args.record)
    else:
        result = purge(args.workspace, args.record, args.fingerprint, actor=args.actor, reason=args.reason)
    print(json.dumps(result, default=str))


if __name__ == "__main__":
    main()

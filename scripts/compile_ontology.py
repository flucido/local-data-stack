#!/usr/bin/env python3
"""
compile_ontology.py — Compile Apache Ossie YAML into the ontology bundle artifacts.

Reads a hand-authored Ossie-shaped ontology YAML and emits the two runtime
artifacts consumed downstream (concept packer, SQL guards, eval harness):
  - ontology_bundle.json: git-diffable canonical bundle (human review, evals)
  - ontology_bundle.db:   zero-parse SQLite + FTS5 runtime target

Restricted-PII columns are stripped at compile time, blocked schemas are
excluded entirely (and joins referencing them dropped), metrics without
genui_archetypes fall back to DEFAULT_ARCHETYPES by unit, and both
artifacts are written atomically (tmp file + os.replace).

Usage:
    uv run scripts/compile_ontology.py \
        --input schema/ossie_export.yaml \
        --json-out schema/ontology_bundle.json \
        --db-out data/ontology_bundle.db
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

DEFAULT_ARCHETYPES: dict[str, list[str]] = {
    "rate_0_1": ["KPIGrid", "CategoryBarChart", "TimeSeriesChart"],
    "pct_0_100": ["KPIGrid", "CategoryBarChart", "TimeSeriesChart"],
    "count": ["KPIGrid", "CategoryBarChart", "DataTable"],
    "score": ["KPIGrid", "TimeSeriesChart", "CategoryBarChart"],
    "currency": ["KPIGrid", "BudgetVarianceChart", "DataTable"],
}

DEFAULT_BLOCKED_SCHEMAS = ["main_privacy_sensitive"]

MAX_ANCHORS_PER_COL = 8


def estimate_tokens(text: str) -> int:
    """Fast, deterministic token estimate (~3.8 chars/token for SQL + identifiers)."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 3.8))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_pii(col: dict[str, Any]) -> tuple[str, bool]:
    """Map Ossie PII/sensitivity tags to ('none'|'hashed'|'restricted', select_ok)."""
    raw_pii = str(col.get("pii") or col.get("sensitivity") or "none").lower()
    name = str(col.get("name", "")).lower()

    if raw_pii in {"restricted", "direct", "high", "true"} or name in {
        "student_name",
        "first_name",
        "last_name",
        "dob",
        "date_of_birth",
        "address",
        "phone",
        "email",
        "ssn",
        "student_id",
        "student_id_raw",
    }:
        return "restricted", False

    if raw_pii in {"hashed", "pseudonymized"} or name.endswith("_hash") or name == "student_key":
        return "hashed", False

    return "none", bool(col.get("select_ok", True))


def compile_tables(raw: dict[str, Any], blocked_schemas: set[str]) -> dict[str, dict[str, Any]]:
    datasets = raw.get("datasets") or raw.get("tables") or []
    tables: dict[str, dict[str, Any]] = {}

    for ds in datasets:
        name = str(ds.get("name") or ds.get("table") or "").strip()
        if not name:
            continue

        schema = name.split(".", 1)[0] if "." in name else "main"
        if schema in blocked_schemas:
            continue

        alias = str(ds.get("alias") or name.split(".")[-1][:4])
        grain = str(ds.get("grain") or "row")

        compiled_cols: list[dict[str, Any]] = []
        table_token_est = estimate_tokens(f"- {name} ({alias}):\n")

        for col in ds.get("columns") or ds.get("fields") or []:
            col_name = str(col.get("name", "")).strip()
            if not col_name:
                continue

            pii, select_ok = normalize_pii(col)
            if pii == "restricted":
                continue

            col_type = str(col.get("type") or col.get("data_type") or "VARCHAR").upper()
            role = str(col.get("role") or "dim").lower()
            raw_anchors = col.get("anchors") or col.get("sample_values") or []
            anchors = [str(v) for v in raw_anchors[:MAX_ANCHORS_PER_COL]]

            anchor_str = f"; values: {','.join(repr(a) for a in anchors)}" if anchors else ""
            col_token_est = estimate_tokens(f"{col_name} ({col_type}{anchor_str}), ")

            compiled_cols.append(
                {
                    "name": col_name,
                    "type": col_type,
                    "role": role,
                    "pii": pii,
                    "select_ok": select_ok,
                    "anchors": anchors,
                    "token_est": col_token_est,
                }
            )
            if select_ok:
                table_token_est += col_token_est

        tables[name] = {
            "alias": alias,
            "grain": grain,
            "columns": compiled_cols,
            "token_est": table_token_est,
        }

    return tables


def compile_concepts(raw: dict[str, Any], valid_tables: set[str]) -> list[dict[str, Any]]:
    raw_concepts = raw.get("metrics") or raw.get("concepts") or []
    concepts: list[dict[str, Any]] = []

    for item in raw_concepts:
        cid = str(item.get("id") or item.get("name") or "").strip()
        label = str(item.get("label") or item.get("display_name") or cid).strip()
        sql_expr = str(item.get("sql_expr") or item.get("expression") or "").strip()
        if not cid or not sql_expr:
            continue

        kind = str(item.get("kind") or "metric").lower()
        synonyms = [
            str(s).strip()
            for s in (item.get("synonyms") or item.get("aliases") or [])
            if str(s).strip()
        ]
        req_tables = [
            str(t)
            for t in (item.get("required_tables") or item.get("datasets") or [])
            if str(t) in valid_tables
        ]
        req_filters = [
            str(f).strip()
            for f in (item.get("required_filters") or item.get("filters") or [])
            if str(f).strip()
        ]
        unit = str(item.get("unit") or "count").lower()
        requires_k = bool(item.get("requires_k_suppression", True))
        archetypes = item.get("genui_archetypes") or DEFAULT_ARCHETYPES.get(
            unit, ["KPIGrid", "DataTable"]
        )

        prompt_preview = f"- {label} (unit: {unit}):\n" f"  SQL: {sql_expr}\n" + (
            f"  REQUIRED FILTER: {' AND '.join(req_filters)}\n" if req_filters else ""
        )

        concepts.append(
            {
                "id": cid,
                "kind": kind,
                "label": label,
                "synonyms": synonyms,
                "sql_expr": sql_expr,
                "required_tables": req_tables,
                "required_filters": req_filters,
                "unit": unit,
                "requires_k_suppression": requires_k,
                "genui_archetypes": list(archetypes),
                "token_est": estimate_tokens(prompt_preview),
            }
        )

    return concepts


def compile_joins(raw: dict[str, Any], valid_tables: set[str]) -> list[dict[str, Any]]:
    raw_joins = raw.get("relationships") or raw.get("joins") or []
    joins: list[dict[str, Any]] = []

    for rel in raw_joins:
        left = str(rel.get("left") or rel.get("from_dataset") or "").strip()
        right = str(rel.get("right") or rel.get("to_dataset") or "").strip()
        sql = str(rel.get("sql") or rel.get("join_sql") or "").strip()

        if not (left and right and sql):
            continue
        if left not in valid_tables or right not in valid_tables:
            continue

        joins.append(
            {
                "left": left,
                "right": right,
                "sql": sql,
                "cardinality": str(rel.get("cardinality") or "many_to_one"),
                "token_est": estimate_tokens(f"- {sql}\n"),
            }
        )

    return joins


def write_sqlite_bundle(bundle: dict[str, Any], db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = db_path.with_suffix(f".db.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    conn = sqlite3.connect(tmp_path)
    try:
        conn.executescript(
            """
            PRAGMA journal_mode = OFF;
            PRAGMA synchronous = OFF;

            CREATE TABLE meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE concepts (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                label TEXT NOT NULL,
                sql_expr TEXT NOT NULL,
                required_tables_json TEXT NOT NULL,
                required_filters_json TEXT NOT NULL,
                unit TEXT,
                requires_k_suppression INTEGER NOT NULL DEFAULT 1,
                genui_archetypes_json TEXT NOT NULL,
                token_est INTEGER NOT NULL
            );

            CREATE VIRTUAL TABLE concepts_fts USING fts5(
                concept_id UNINDEXED,
                label,
                synonyms,
                tokenize = 'porter unicode61'
            );

            CREATE TABLE columns (
                table_name TEXT NOT NULL,
                table_alias TEXT NOT NULL,
                col_name TEXT NOT NULL,
                col_type TEXT NOT NULL,
                role TEXT NOT NULL,
                pii TEXT NOT NULL,
                select_ok INTEGER NOT NULL,
                anchors_json TEXT,
                token_est INTEGER NOT NULL,
                PRIMARY KEY (table_name, col_name)
            );

            CREATE TABLE joins (
                left_table TEXT NOT NULL,
                right_table TEXT NOT NULL,
                join_sql TEXT NOT NULL,
                cardinality TEXT NOT NULL,
                token_est INTEGER NOT NULL,
                PRIMARY KEY (left_table, right_table)
            );
            """
        )

        meta_rows = [
            ("bundle_version", bundle["bundle_version"]),
            ("source_sha256", bundle["source_sha256"]),
            ("compiled_at_utc", bundle["compiled_at_utc"]),
            ("k_anonymity_min", str(bundle["global_rules"]["k_anonymity_min"])),
            ("blocked_schemas_json", json.dumps(bundle["global_rules"]["blocked_schemas"])),
        ]
        conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", meta_rows)

        for c in bundle["concepts"]:
            conn.execute(
                """
                INSERT INTO concepts (
                    id, kind, label, sql_expr, required_tables_json,
                    required_filters_json, unit, requires_k_suppression,
                    genui_archetypes_json, token_est
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    c["id"],
                    c["kind"],
                    c["label"],
                    c["sql_expr"],
                    json.dumps(c["required_tables"]),
                    json.dumps(c["required_filters"]),
                    c["unit"],
                    1 if c["requires_k_suppression"] else 0,
                    json.dumps(c["genui_archetypes"]),
                    c["token_est"],
                ),
            )
            conn.execute(
                "INSERT INTO concepts_fts (concept_id, label, synonyms) VALUES (?, ?, ?)",
                (c["id"], c["label"], " ".join(c["synonyms"])),
            )

        for table_name, tdata in bundle["tables"].items():
            alias = tdata["alias"]
            for col in tdata["columns"]:
                conn.execute(
                    """
                    INSERT INTO columns (
                        table_name, table_alias, col_name, col_type, role,
                        pii, select_ok, anchors_json, token_est
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        table_name,
                        alias,
                        col["name"],
                        col["type"],
                        col["role"],
                        col["pii"],
                        1 if col["select_ok"] else 0,
                        json.dumps(col["anchors"]) if col["anchors"] else None,
                        col["token_est"],
                    ),
                )

        for j in bundle["joins"]:
            conn.execute(
                """
                INSERT INTO joins (left_table, right_table, join_sql, cardinality, token_est)
                VALUES (?, ?, ?, ?, ?)
                """,
                (j["left"], j["right"], j["sql"], j["cardinality"], j["token_est"]),
            )

        conn.execute("INSERT INTO concepts_fts(concepts_fts) VALUES('optimize')")
        conn.commit()
        conn.execute("VACUUM")
    except BaseException:
        conn.close()
        tmp_path.unlink(missing_ok=True)
        raise
    else:
        conn.close()

    os.replace(tmp_path, db_path)


def compile_bundle(
    input: Path,
    json_out: Path,
    db_out: Path,
    k_min: int = 5,
    blocked_schemas: list[str] | None = None,
    version: str | None = None,
) -> dict[str, Any]:
    """Compile an Ossie YAML export into the JSON + SQLite bundle artifacts.

    Writes json_out and db_out atomically (tmp file + os.replace) and returns
    the bundle dict (identical to the JSON artifact's contents).
    ``blocked_schemas=None`` applies the default blocklist
    (DEFAULT_BLOCKED_SCHEMAS); ``version=None`` falls back to the YAML
    ``version`` key, then a dated default.
    """
    if not input.exists():
        raise FileNotFoundError(f"input file not found: {input}")

    with input.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    blocked = set(blocked_schemas if blocked_schemas is not None else DEFAULT_BLOCKED_SCHEMAS)
    tables = compile_tables(raw, blocked)
    valid_tables = set(tables.keys())
    concepts = compile_concepts(raw, valid_tables)
    joins = compile_joins(raw, valid_tables)

    now_utc = datetime.now(UTC)
    bundle_version = version or str(raw.get("version") or now_utc.strftime("%Y.%m.%d-ossie"))

    bundle = {
        "bundle_version": bundle_version,
        "source_sha256": sha256_file(input),
        "compiled_at_utc": now_utc.isoformat(),
        "global_rules": {
            "k_anonymity_min": k_min,
            "blocked_schemas": sorted(blocked),
        },
        "concepts": concepts,
        "tables": tables,
        "joins": joins,
    }

    json_out.parent.mkdir(parents=True, exist_ok=True)
    tmp_json = json_out.with_suffix(f".json.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp_json.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_json, json_out)
    except BaseException:
        tmp_json.unlink(missing_ok=True)
        raise

    write_sqlite_bundle(bundle, db_out)
    return bundle


def main() -> int:
    parser = argparse.ArgumentParser(description="Compile Ossie YAML to JSON + SQLite FTS5 bundle.")
    parser.add_argument(
        "--input", "-i", type=Path, required=True, help="Path to Apache Ossie YAML export"
    )
    parser.add_argument("--json-out", type=Path, default=Path("schema/ontology_bundle.json"))
    parser.add_argument("--db-out", type=Path, default=Path("schema/ontology_bundle.db"))
    parser.add_argument("--version", type=str, default=None, help="Override bundle_version string")
    parser.add_argument("--k-min", type=int, default=5, help="Minimum cohort size for k-anonymity")
    parser.add_argument(
        "--blocked-schema",
        action="append",
        default=list(DEFAULT_BLOCKED_SCHEMAS),
        help="Schemas excluded from the compiled bundle (repeatable)",
    )
    args = parser.parse_args()

    try:
        bundle = compile_bundle(
            input=args.input,
            json_out=args.json_out,
            db_out=args.db_out,
            k_min=args.k_min,
            blocked_schemas=args.blocked_schema,
            version=args.version,
        )
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(
        f"Compiled {len(bundle['concepts'])} concepts, {len(bundle['tables'])} tables, "
        f"{len(bundle['joins'])} joins -> {args.json_out} & {args.db_out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

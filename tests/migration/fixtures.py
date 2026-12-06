"""Synthetic full/v1 trees sharing the accepted pilot's scientific rows."""

import base64
import hashlib
import json
from datetime import date

import pyarrow.parquet as pq

from odinapi.migration.reader import SCHEMA_VERSION


def bounds(table):
    result = {"min": {}, "max": {}}
    for field in ("stw", "calstw", "scanid", "date"):
        if field not in table.column_names:
            continue
        values = [value.isoformat() if isinstance(value, date) else value
                  for value in table[field].to_pylist() if value is not None]
        if values:
            result["min"][field], result["max"][field] = min(values), max(values)
    return result


def merge(refs):
    result = {"min": {}, "max": {}, "rows": sum(ref["rows"] for ref in refs)}
    for edge, operation in (("min", min), ("max", max)):
        for ref in refs:
            for field, value in ref[edge].items():
                result[edge][field] = operation(result[edge].get(field, value), value)
    return result


def write_json(root, key, value, summary=None):
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value, sort_keys=True).encode()
    path.write_bytes(raw)
    return {"key": key, "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw), **(summary or {})}


def write_full(root, tables, coverage=None, unit_rows=1, fanout=2):
    manifest = {
        "schema_version": SCHEMA_VERSION, "release_id": "fixture-full", "status": "validated",
        "scope": {"whole_mission": True}, "exclusions": ["public.pg_stat_statements_bkp_20230922"],
        "coverage": coverage or {"date_start": "2001-01-01", "date_end": "2026-01-01",
                                 "backends": ["AC1", "AC2", "AOS"], "freqmodes": [1, 2, 5],
                                 "versions": [1, 8, 9], "whole_mission": True},
        "tables": {},
    }
    for name, table in tables.items():
        public = "public." + name
        identity = {"schema_version": SCHEMA_VERSION, "release_id": manifest["release_id"], "table": public}
        refs = []
        for index, start in enumerate(range(0, max(table.num_rows, 1), unit_rows)):
            chunk = table.slice(start, unit_rows)
            files = []
            if chunk.num_rows:
                key = f"tables/{name}/part-{index:06d}.parquet"
                path = root / key
                path.parent.mkdir(parents=True, exist_ok=True)
                pq.write_table(chunk, path, row_group_size=1)
                raw = path.read_bytes()
                files = [{"key": key, "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw),
                          "rows": chunk.num_rows, **bounds(chunk),
                          "row_groups": [{"index": i, "rows": 1, **bounds(chunk.slice(i, 1))}
                                         for i in range(chunk.num_rows)]}]
            unit = {**identity, "unit": {"id": str(index)}, "rows": chunk.num_rows, "files": files,
                    "validation": {"status": "passed"}, **bounds(chunk)}
            refs.append(write_json(root, f"units/{name}/{index}/commit.json", unit,
                                   {"rows": chunk.num_rows, **bounds(chunk)}))
        level = 0
        while True:
            next_refs = []
            for index, start in enumerate(range(0, len(refs), fanout)):
                children = refs[start:start + fanout]
                node = {**identity, "kind": "leaf" if level == 0 else "branch",
                        "units" if level == 0 else "children": children}
                next_refs.append(write_json(root, f"catalogs/{name}/{level}/{index}.json", node, merge(children)))
            refs = next_refs
            if len(refs) == 1:
                break
            level += 1
        manifest["tables"][public] = {
            "schema": {"arrow_schema_base64": base64.b64encode(table.schema.serialize()).decode()},
            "locator_columns": [field for field in ("stw", "calstw", "scanid", "date") if field in table.column_names],
            "rows": table.num_rows, **bounds(table), "validation": {"status": "passed"}, "index": refs[0],
        }
    write_json(root, "manifest.json", manifest)
    return manifest

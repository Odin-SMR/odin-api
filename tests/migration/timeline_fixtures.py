"""Synthetic accepted-root and timeline sidecar with exact integer aggregates."""

import hashlib
from collections import defaultdict
from datetime import date

import pyarrow as pa

from odinapi.migration.reader import FullStore
from odinapi.migration.timeline import PROOF, SCHEMA_VERSION, TABLE, TimelineStore, canonical_json
from tests.migration.fixtures import write_full
from tests.pilot.test_pilot import cache_tables


def sample_rows():
    entries = [
        (date(2001, 1, 1), 1, -3, "AC1"), (date(2001, 1, 1), 1, -3, "AC1"),
        (date(2001, 1, 2), 1, 6, "AC2"), (date(2001, 2, 10), 1, None, "AC2"),
        (date(2001, 3, 8), 42, None, "FB "), (date(2001, 4, 7), None, -8, "AC1"),
        (date(2001, 5, 13), -77, 4, "AC1"), (date(2004, 2, 29), 1, 7, "AC2"),
        (date(2026, 7, 4), 7, (1 << 63) - 1, "AC2"),
        (date(2026, 7, 4), 7, (1 << 63) - 1, "AC2"),
        (date(1800, 1, 3), 900, -1, "FB "), (date(9999, 12, 31), 901, 12, "AC1"),
        (None, None, 9, "AC1"), (None, 3, None, "AC2"),
        (date(2025, 1, 1), 2, None, "AC1"), (date(2027, 6, 1), 88, 2, "AC2"),
    ]
    return [{"date": day, "freqmode": mode, "nscans": count, "backend": backend}
            for day, mode, count, backend in entries]


def write_bytes(path, value):
    raw = canonical_json(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return {"sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)}


def write_sidecar(directory, rows=None):
    rows = sample_rows() if rows is None else rows
    source = directory / "source"
    output = directory / "sidecar"
    source.mkdir(parents=True, exist_ok=True)
    output.mkdir()
    table = pa.Table.from_pylist(rows, schema=pa.schema([
        ("date", pa.date32()), ("freqmode", pa.int64()), ("nscans", pa.int64()), ("backend", pa.string()),
    ]))
    names = ["ac_cal_level1b", "ac_cal_level1c", "ac_level0", "ac_level1a", "ac_level1b",
             "ac_level1b_average", "attitude_level0", "attitude_level1", "collocations", "fba_level0",
             "in_process", "level0_files", "level0_files_imported", "level0_files_in_process",
             "measurements_cache", "process", "processed", "scans_cache", "shk_level0", "shk_level1"]
    tables = {name: pa.table({"stw": pa.array([], type=pa.int64())}) for name in names}
    tables.update(measurements_cache=table, scans_cache=cache_tables()["scans_cache"])
    dated = [row for row in rows if row["date"] is not None]
    days = [row["date"].isoformat() for row in dated]
    full = write_full(source, tables, coverage={
        "date_start": min(days) if days else None, "date_end": max(days) if days else None,
        "backends": sorted({row["backend"] for row in rows}),
        "freqmodes": sorted({row["freqmode"] for row in rows if row["freqmode"] is not None}),
        "versions": [8], "whole_mission": True,
    })
    entry = full["tables"][TABLE]
    entry["schema"]["columns"] = [{"name": name, "postgres_type": typ, "nullable": True}
                                  for name, typ in (("date", "date"), ("freqmode", "bigint"),
                                                    ("nscans", "bigint"), ("backend", "character(3)"))]
    total = sum(int.from_bytes(hashlib.sha512(canonical_json(dict(row, date=row["date"].isoformat() if row["date"] else None))).digest())
                for row in rows) % (1 << 512)
    digest = {"algorithm": "sha512-row-multiset-sum512/v1", "rows": len(rows), "sum_hex": f"{total:0128x}"}
    entry["source_digest"] = entry["parquet_digest"] = digest
    full_pin = write_bytes(source / "manifest.json", full)
    pin = {"release_id": full["release_id"], "manifest": {"key": "manifest.json", **full_pin},
           "table": TABLE, "cache_index": entry["index"], "accepted_table_digest": digest,
           "schema_sha256": hashlib.sha256(canonical_json(entry["schema"])).hexdigest()}
    accounting = {
        "input_rows": len(rows), "dated_rows": len(dated), "null_date_rows": len(rows) - len(dated),
        "nonnull_dated_nscans_rows": sum(row["nscans"] is not None for row in dated),
        "nonnull_null_date_nscans_rows": sum(row["date"] is None and row["nscans"] is not None for row in rows),
        "null_mode_dated_rows": sum(row["freqmode"] is None for row in dated),
        "input_parquet_objects": len(rows), "input_parquet_bytes": 0,
        "catalogue_metadata_objects": len(rows) * 2, "unit_count": len(rows),
        "parquet_references_sha256": "0" * 64, "table_digest": digest,
        "date_min": min(days) if days else None, "date_max": max(days) if days else None,
    }
    members = {"annual": [], "monthly": []}
    root = {"schema_version": SCHEMA_VERSION, "status": "validated", "source": pin,
            "accounting": accounting, **members,
            "limits": {"max_metadata_bytes": 8 * 1024**2, "request_metadata_bytes": 16 * 1024**2,
                       "request_max_references": 1024},
            "validation": {"status": "passed", "source_passes": 2, "independent_aggregation": PROOF},
            "provenance": {"synthetic_fixture": True}}
    for kind, references in members.items():
        groups = defaultdict(list)
        for row in dated:
            key = (row["date"].year, row["date"].month if kind == "monthly" else None, row["freqmode"])
            groups[key].append(row["nscans"])
        yearly = defaultdict(list)
        for (year, month, mode), values in groups.items():
            valid = [value for value in values if value is not None]
            group = {"year": year, "freqmode": mode, "row_count": len(values),
                     "nonnull_nscans_count": len(valid), "sum_decimal": str(sum(valid)) if valid else None}
            if month is not None:
                group["month"] = month
            yearly[year].append(group)
        for year, records in sorted(yearly.items()):
            key = f"{kind}/{year}.json"
            member = {"schema_version": SCHEMA_VERSION, "source_manifest_sha256": full_pin["sha256"],
                      "source_release_id": full["release_id"], "year": year, "groups": records}
            references.append({"year": year, "key": key, "group_count": len(records),
                               **write_bytes(output / key, member)})
    configured = write_bytes(output / "manifest.json", root)
    source_store = FullStore(str(source / "manifest.json"), directory / "cache")
    timeline_store = TimelineStore(source_store, str(output / "manifest.json"), **configured)
    return {"full": full, "root": root, "source_store": source_store,
            "timeline_store": timeline_store, "source": source, "output": output, "rows": rows}


def repin_root(fixture):
    configured = write_bytes(fixture["output"] / "manifest.json", fixture["root"])
    fixture["timeline_store"] = TimelineStore(fixture["source_store"], str(fixture["output"] / "manifest.json"), **configured)

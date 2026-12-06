"""Bounded mission lookup, complete joins and failure behavior without AWS/PG."""

import json
from datetime import date, datetime
from urllib.parse import parse_qs, urlsplit

import pyarrow as pa
import pytest

from odinapi.migration.app import PREFIX, create_app
from odinapi.migration.reader import FullRelease, FullStore, SCHEMA_VERSION
from odinapi.pilot.app import create_app as create_pilot_app, PREFIX as PILOT_PREFIX
from odinapi.pilot.reader import ObjectStore, PilotUnavailable, QueryExecutor
from odinapi.views.level1b_scandata_exporter_v2 import ScandataExporter
from tests.pilot.test_pilot import cache_tables, median_table, science_tables, write_release

from tests.migration.fixtures import write_full


def reader(root, tables, **kwargs):
    manifest = write_full(root, tables, **kwargs)
    store = FullStore(str(root / "manifest.json"), root / "cache")
    return FullRelease(store, manifest), store


def epochs():
    original = cache_tables()["scans_cache"].to_pylist()[0]
    rows = [dict(original, date=day, scanid=scan, backend=backend, freqmode=mode,
                 datetime=datetime.combine(day, datetime.min.time()))
            for day, scan, backend, mode in [(date(2001, 1, 1), 100, "AC1", 2),
                                             (date(2015, 1, 11), 1000, "AC2", 1),
                                             (date(2026, 1, 1), 9000, "AOS", 5),
                                             (date(2015, 1, 11), 1001, "AC1", 1)]]
    return {"scans_cache": pa.Table.from_pylist(rows),
            "measurements_cache": pa.Table.from_pylist([
                {"date": row["date"], "backend": row["backend"], "freqmode": row["freqmode"], "nscans": 488 + i}
                for i, row in enumerate(rows)])}


def test_mission_calendar_date_all_backends_and_pinned_anonymous_download(tmp_path):
    _, store = reader(tmp_path, epochs())
    client = create_app(store=store).test_client()
    status = client.get(PREFIX + "/status")
    assert status.json["ready"] and status.json["coverage"]["whole_mission"]
    assert status.json["coverage"]["versions"] == [1, 8, 9]
    assert "scan_ids" not in status.json["coverage"]
    for year, scan in [(2001, 100), (2015, 1000), (2026, 9000)]:
        day = 11 if year == 2015 else 1
        response = client.get(PREFIX + f"/period_info/{year}/1/{day}/?length=1&release_id=fixture-full")
        assert response.status_code == 200
        entries = response.json["Data"]
        assert {entry["NumScan"] for entry in entries} == ({489, 491} if year == 2015 else {488 if year == 2001 else 490})
        scans = client.get(next(entry["URL"] for entry in entries if entry["Backend"] != "AC1" or year == 2001))
        assert scans.json["Count"] == 1
        log = client.get(scans.json["Data"][0]["URLS"]["URL-log"])
        assert log.status_code == 200 and log.json["Data"]["ScanID"] == scan
        assert log.json["Count"] is None
        assert log.headers["X-Odin-Source"] == "s3-parquet-migration"
        assert log.headers["X-Odin-Release"] == "fixture-full"
        assert log.headers["X-Odin-Coverage"] == "mission"
    day = client.get(PREFIX + "/freqmode_info/2015-01-11/")
    assert day.json["Count"] == 2
    alternate = client.get(PREFIX + "/freqmode_info/2015-01-11/1/?backend=AC1")
    assert alternate.json["Data"][0]["ScanID"] == 1001


def test_scanid_locator_does_not_fetch_unrelated_epochs_or_ids(tmp_path):
    release, store = reader(tmp_path, epochs())
    # A pruned required object in an unrelated epoch need not be downloaded.
    for key in ("units/scans_cache/0/commit.json", "units/scans_cache/2/commit.json",
                "tables/scans_cache/part-000000.parquet", "tables/scans_cache/part-000002.parquet"):
        (tmp_path / key).unlink()
    executor = QueryExecutor(release)
    try:
        rows = executor("select * from scans_cache where scanid=:s and backend=:b and freqmode=:f",
                        {"s": 1000, "b": "AC2", "f": 1})
        assert len(rows) == 1 and rows[0].scanid == 1000
        assert len(store._files) == 1
    finally:
        executor.close()
    assert release.read_table("scans_cache", {"scanid": (20000, 20000)}).num_rows == 0


@pytest.mark.parametrize("coverage_backends", [["FB "], ["FB"], ["FB ", "FB"]])
def test_character_backend_catalogue_routes_to_varchar_scan_and_log(tmp_path, coverage_backends):
    original = cache_tables()["scans_cache"].to_pylist()[0]
    tables = {
        "scans_cache": pa.Table.from_pylist([dict(original, backend="FB", freqmode=20)]),
        "measurements_cache": pa.Table.from_pylist([{
            "date": date(2015, 1, 11), "backend": "FB ", "freqmode": 20, "nscans": 1,
        }]),
    }
    release, store = reader(tmp_path, tables, coverage={
        "date_start": "2015-01-11", "date_end": "2015-01-11", "freqmodes": [20],
        "backends": coverage_backends, "versions": [8], "whole_mission": True,
    })
    for name, postgres_type in (("measurements_cache", "character(3)"),
                                ("scans_cache", "character varying(3)")):
        release.tables["public." + name]["schema"]["columns"] = [
            {"name": "backend", "postgres_type": postgres_type, "nullable": True}]
    (tmp_path / "manifest.json").write_text(json.dumps(release.manifest))
    client = create_app(store=store).test_client()
    assert client.get(PREFIX + "/status").json["coverage"]["backends"] == coverage_backends
    for route in ("/period_info/2015/1/11/?length=1", "/freqmode_info/2015-01-11/"):
        catalogue = client.get(PREFIX + route)
        assert catalogue.status_code == 200
        entry = catalogue.json["Data"][0]
        assert entry["Backend"] == "FB " and entry["NumScan"] == 1
        assert parse_qs(urlsplit(entry["URL"]).query) == {"backend": ["FB"], "release_id": ["fixture-full"]}
        scans = client.get(entry["URL"])
        assert scans.status_code == 200 and scans.json["Count"] == 1
        log_url = scans.json["Data"][0]["URLS"]["URL-log"]
        assert parse_qs(urlsplit(log_url).query) == {"backend": ["FB"], "release_id": ["fixture-full"]}
        log = client.get(log_url)
        assert log.status_code == 200 and log.json["Data"]["ScanID"] == 1000
        assert log.json["Count"] is None
        assert log.headers["X-Odin-Release"] == "fixture-full"
    direct = client.get(PREFIX + "/freqmode_info/2015-01-11/20/?backend=FB%20&release_id=fixture-full")
    assert direct.json == scans.json
    padded_log = client.get(PREFIX + "/level1/20/1000/Log/?backend=FB%20&release_id=fixture-full")
    assert padded_log.json == log.json
    assert client.get(PREFIX + "/level1/20/1000/L1b/?backend=FB%20").status_code == 404
    for unknown in ("%20FB", "FB%09", "FBX"):
        assert client.get(PREFIX + "/freqmode_info/2015-01-11/20/?backend=" + unknown).status_code == 404
    assert release.read_table("measurements_cache")["backend"].to_pylist() == ["FB "]
    assert release.read_table("scans_cache")["backend"].to_pylist() == ["FB"]


@pytest.mark.parametrize("backend,fallback", [("AC2", 0), ("AC2", 1), ("AC2", 2), ("AC1", 0)])
def test_cross_tree_reference_halos_full_joins_and_source_uncached_scan(tmp_path, backend, fallback):
    tables = science_tables(backend, fallback)
    tables["scans_cache"] = cache_tables()["scans_cache"].slice(0, 0)
    tables["ac_cal_level1c"] = median_table()
    release, store = reader(tmp_path, tables)
    executor = QueryExecutor(release)
    fm = 1 if backend == "AC2" else 2
    try:
        exporter = ScandataExporter(backend, execute=executor)
        assert exporter.get_db_data(fm, 1000) == 1
        assert [row["stw"] for row in exporter.specdata if "calstw" in row] == [1100, 1100]
        assert isinstance(exporter.refdata, list)
        assert [row["stw"] for row in exporter.refdata] == [900, 1110, 1300]
        assert {row["backend"] for row in exporter.refdata} == {"AC1", "AC2"}
        ids = executor("select distinct(stw) from ac_cal_level1b where stw between :s1 and :s2 "
                       "and backend=:b and freqmode=:f order by stw",
                       {"s1": 950, "s2": 1050, "b": backend, "f": fm})
        assert [row.stw for row in ids] == [1000]
    finally:
        executor.close()
    # Direct source lookup succeeds even with an explicitly empty scan cache.
    client = create_app(store=store).test_client()
    response = client.get(PREFIX + f"/level1/{fm}/1000/Log/")
    assert response.status_code == 200
    if fallback == 2:
        assert response.json["Data"] == {}  # Original assembly has no calibration MJD.
    else:
        assert response.json["Data"]["ScanID"] == 1000
    spectrum = client.get(PREFIX + f"/level1/{fm}/1000/L1b/?debug=true")
    # Exact legacy assembly comparison across both storage contracts, including
    # all arrays, units, quality, nonfinite JSON nulls and spectrum ordering.
    pilot = tmp_path / "pilot"
    pilot.mkdir()
    write_release(pilot, tables)
    pilot_store = ObjectStore(str(pilot / "manifest.json"), pilot / "cache")
    baseline = create_pilot_app(store=pilot_store).test_client().get(PILOT_PREFIX + f"/level1/{fm}/1000/L1b/?debug=true")
    if fallback == 2:
        # Preserve the original numerical assembly's invalid-input failure; do
        # not fabricate spectra or alter missing attitude inputs to force parity.
        assert spectrum.status_code == baseline.status_code == 503
    else:
        assert spectrum.status_code == baseline.status_code == 200
        assert spectrum.json["Count"] is None
        assert spectrum.json == baseline.json


def test_null_locators_preserved_but_nonnull_lookup_prunes_null_unit(tmp_path):
    table = pa.table({"stw": pa.array([None, 10], type=pa.int64()), "value": ["null-key", "valid-key"]})
    release, _ = reader(tmp_path, {"example": table})
    (tmp_path / "units/example/0/commit.json").unlink()
    (tmp_path / "tables/example/part-000000.parquet").unlink()
    assert release.read_table("example", {"stw": (10, 10)}).to_pylist() == [{"stw": 10, "value": "valid-key"}]


def test_unfiltered_read_retains_nulls_and_unknown_missing_bounds_are_conservative(tmp_path):
    table = pa.table({"stw": pa.array([None, 10], type=pa.int64()), "backend": [None, "AC1"]})
    release, _ = reader(tmp_path, {"example": table})
    assert release.read_table("example").to_pylist() == table.to_pylist()
    assert release.read_table("example", {"backend": ("AC1", "AC1")}).to_pylist() == [{"stw": 10, "backend": "AC1"}]


def test_missing_required_unit_is_503_true_absence_is_empty(tmp_path):
    release, store = reader(tmp_path, epochs())
    (tmp_path / "units/scans_cache/1/commit.json").unlink()
    client = create_app(store=store).test_client()
    assert client.get(PREFIX + "/level1/1/1000/Log/").status_code == 503
    assert release.read_table("scans_cache", {"scanid": (99999, 99999)}).num_rows == 0


def test_metadata_hash_failure_and_request_caps_fail_closed(tmp_path, monkeypatch):
    release, _ = reader(tmp_path, epochs())
    key = release.tables["public.scans_cache"]["index"]["key"]
    (tmp_path / key).write_bytes(b"{}")
    with pytest.raises(PilotUnavailable, match="integrity"):
        release.read_table("scans_cache")
    monkeypatch.setenv("ODIN_MIGRATION_MAX_METADATA_OBJECTS", "1")
    release, _ = reader(tmp_path, epochs())
    with pytest.raises(PilotUnavailable, match="catalogue limit"):
        release.read_table("scans_cache", {"scanid": (1000, 1000)})
    monkeypatch.setenv("ODIN_MIGRATION_MAX_METADATA_OBJECTS", "1024")
    monkeypatch.setenv("ODIN_MIGRATION_MAX_REQUEST_FILE_BYTES", "1")
    release, _ = reader(tmp_path, epochs())
    with pytest.raises(PilotUnavailable, match="file limit"):
        release.read_table("scans_cache", {"scanid": (1000, 1000)})


def test_warm_metadata_rejects_wrong_reference_length_before_serving(tmp_path):
    release, store = reader(tmp_path, epochs())
    reference = release.tables["public.scans_cache"]["index"]
    expected_size = reference["size_bytes"]
    assert expected_size > 1
    store.read_reference(reference, release.release_id, "public.scans_cache")
    metadata_bytes = store._metadata_bytes
    with pytest.raises(PilotUnavailable, match="catalogue length mismatch"):
        store.read_reference(dict(reference, size_bytes=1), release.release_id, "public.scans_cache")
    assert store._metadata_bytes == metadata_bytes
    assert store._metadata[reference["sha256"]][1] == expected_size
    reference["size_bytes"] = 1
    (tmp_path / "manifest.json").write_text(json.dumps(release.manifest))
    response = create_app(store=store).test_client().get(PREFIX + "/level1/1/1000/Log/")
    assert response.status_code == 503
    assert response.json["detail"] == "Migration catalogue length mismatch"


def test_empty_index_needs_no_fetch_and_storage_integrity_includes_warm_cache(tmp_path):
    tables = epochs()
    tables["measurements_cache"] = tables["measurements_cache"].slice(0, 0)
    release, store = reader(tmp_path, tables)
    (tmp_path / release.tables["public.measurements_cache"]["index"]["key"]).unlink()
    assert release.read_table("measurements_cache").num_rows == 0
    release.read_table("scans_cache", {"scanid": (1000, 1000)})
    cached = next(iter(store._files))
    raw = cached.read_bytes()
    cached.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(PilotUnavailable, match="integrity"):
        release.read_table("scans_cache", {"scanid": (1000, 1000)})


def test_lru_eviction_does_not_remove_leased_file(tmp_path):
    release, store = reader(tmp_path, epochs())
    descriptors = [json.loads((tmp_path / f"units/scans_cache/{i}/commit.json").read_text())["files"][0] for i in range(2)]
    store.max_cache_bytes = max(file["size_bytes"] for file in descriptors)
    with store.parquet(descriptors[0]):
        with pytest.raises(PilotUnavailable, match="active readers"):
            with store.parquet(descriptors[1]):
                pass
    with store.parquet(descriptors[1]) as parquet:
        assert parquet.metadata.num_rows == 1
    assert not (store.cache / (descriptors[0]["sha256"] + ".parquet")).exists()
    assert len(store._files) == 1


def test_pending_progress_health_release_errors_and_no_data(tmp_path):
    _, store = reader(tmp_path, epochs())
    manifest_path = tmp_path / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["status"] = "exporting"
    manifest_path.write_text(json.dumps(manifest))
    (tmp_path / "progress.json").write_text(json.dumps({"schema_version": SCHEMA_VERSION, "release_id": "fixture-full",
        "status": "validating", "coverage": {"whole_mission": True}, "current_unit": "source-null-edge",
        "counters": {"export_rows": 900}}))
    client = create_app(store=store).test_client()
    status = client.get(PREFIX + "/status")
    assert status.status_code == 200 and not status.json["ready"]
    assert status.json["current_unit"] == "source-null-edge"
    assert client.get(PREFIX + "/level1/1/1000/Log/").status_code == 503
    (tmp_path / "progress.json").write_text(json.dumps({"schema_version": SCHEMA_VERSION,
        "release_id": "fixture-full", "status": "waiting_for_source", "waiting_phase": "validating",
        "waiting_writer_count": 0, "writer_wait_seconds": 35}))
    waiting = client.get(PREFIX + "/status")
    assert waiting.status_code == 200 and not waiting.json["ready"]
    assert waiting.json["status"] == "waiting_for_source"
    assert waiting.json["waiting_phase"] == "validating"
    assert waiting.json["waiting_writer_count"] == 0
    assert waiting.json["writer_wait_seconds"] == 35
    assert client.get(PREFIX + "/level1/1/1000/Log/").status_code == 503
    manifest_path.write_bytes(b"not json")
    assert client.get(PREFIX + "/health").status_code == 200
    manifest["status"] = "validated"
    manifest_path.write_text(json.dumps(manifest))
    assert client.get(PREFIX + "/freqmode_info/2015-01-11/1/?release_id=old").status_code == 409
    assert client.get(PREFIX + "/freqmode_info/1999-01-01/1/").status_code == 404
    assert client.get(PREFIX + "/period_info/2015/1/11/?length=0").status_code == 400
    assert client.get(PREFIX + "/level1/1/1000/L1b/?debug=invalid").status_code == 400
    assert client.get(PREFIX + "/level1/5/9000/L1b/").status_code == 404
    empty = client.get(PREFIX + "/freqmode_info/2010-01-01/1/")
    assert empty.status_code == 200 and empty.json["Data"] == []


def test_full_environment_and_default_cache_are_separate_from_pilot(tmp_path, monkeypatch):
    monkeypatch.setenv("ODIN_PILOT_MAX_CACHE_BYTES", "1")
    monkeypatch.setenv("ODIN_MIGRATION_MAX_CACHE_BYTES", "12345")
    _, store = reader(tmp_path, epochs())
    assert store.max_cache_bytes == 12345

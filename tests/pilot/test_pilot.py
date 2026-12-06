"""Offline acceptance of the archive boundary and unchanged legacy SQL joins."""

import base64
import hashlib
import json
import math
import struct
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from odinapi.pilot.app import PREFIX, create_app
from odinapi.pilot.reader import ObjectStore, QueryExecutor, Release, SCHEMA_VERSION, postgres_float32
from odinapi.views.level1b_scandata_exporter_v2 import ScandataExporter, get_scan_data_v2, scan2dictlist_v4, CalibrationStep2


def write_release(root, tables, coverage=None):
    manifest = {
        "schema_version": SCHEMA_VERSION, "release_id": "fixture-2015", "status": "validated",
        "scope": {"date": "2015-01-11", "whole_mission": False},
        "coverage": coverage or {"dates": ["2015-01-11"], "freqmodes": [1, 2],
                                 "scan_ids": [1000], "whole_mission": False},
        "exclusions": ["public.pg_stat_statements_bkp_20230922"], "tables": {},
    }
    for name, table in tables.items():
        descriptor = None
        if table.num_rows:
            key = f"tables/{name}/part-000000.parquet"
            path = root / key
            path.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(table, path, row_group_size=1)
            data = path.read_bytes()
            groups = []
            for i in range(table.num_rows):
                row = table.slice(i, 1).to_pylist()[0]
                stats = {k: (v.isoformat() if isinstance(v, date) else v) for k, v in row.items()
                         if k in ("stw", "calstw", "date") and v is not None}
                groups.append({"index": i, "rows": 1, "min": stats, "max": stats})
            descriptor = {"key": key, "sha256": hashlib.sha256(data).hexdigest(),
                          "size_bytes": len(data), "rows": table.num_rows,
                          "row_groups": groups, "min": {}, "max": {}}
        manifest["tables"][f"public.{name}"] = {
            "schema": {"arrow_schema_base64": base64.b64encode(table.schema.serialize()).decode()},
            "rows": table.num_rows, "validation": {"status": "passed"},
            "files": [descriptor] if descriptor else [],
        }
    (root / "manifest.json").write_text(json.dumps(manifest))
    return manifest


def cache_tables():
    scans = pa.Table.from_pylist([{
        "date": date(2015, 1, 11), "backend": "AC2", "freqmode": 1, "scanid": 1000,
        "altend": 60000., "altstart": 20000., "latend": 40., "latstart": 30.,
        "lonend": 200., "lonstart": 190., "mjdend": 57033.5, "mjdstart": 57033.4,
        "numspec": 30, "sunzd": 80., "datetime": datetime(2015, 1, 11, 12),
        "quality": 32,
    }])
    measurements = pa.Table.from_pylist([{
        "date": date(2015, 1, 11), "backend": "AC2", "freqmode": 1, "nscans": 488,
    }])
    return {"scans_cache": scans, "measurements_cache": measurements}


@pytest.fixture
def cache_app(tmp_path):
    manifest = write_release(tmp_path, cache_tables())
    store = ObjectStore(str(tmp_path / "manifest.json"), tmp_path / "cache")
    app = create_app(store=store)
    return app, store, manifest


def test_calendar_scan_log_journey_and_original_counts(cache_app):
    app, _, _ = cache_app
    with app.test_client() as client:
        status = client.get(PREFIX + "/status")
        assert status.json["ready"]
        assert status.headers["X-Odin-Release"] == "fixture-2015"
        response = client.get(PREFIX + "/period_info/2015/1/1/?length=31&release_id=fixture-2015")
        assert response.status_code == 200
        assert response.json["Data"][0]["NumScan"] == 488
        scans = client.get(response.json["Data"][0]["URL"])
        assert scans.json["Count"] == 1
        log = client.get(scans.json["Data"][0]["URLS"]["URL-log"])
        assert log.json["Count"] is None
        assert log.json["Data"]["NumSpec"] == 30
        assert log.json["Data"]["Quality"] == 32
        assert log.json["Data"]["DateTime"] == "2015-01-11T12:00:00"
        assert "/pilot/v1/" in log.json["Data"]["URLS"]["URL-spectra"]
        assert "URL-ptz" not in log.json["Data"]["URLS"]


def test_release_coverage_empty_and_invalid_cases(cache_app):
    app, _, _ = cache_app
    client = app.test_client()
    assert client.get(PREFIX + "/period_info/2015/1/11/?release_id=old").status_code == 409
    assert client.get(PREFIX + "/period_info/2014/1/11/?length=1").status_code == 404
    assert client.get(PREFIX + "/period_info/2015/1/11/?length=0").status_code == 400
    assert client.get(PREFIX + "/freqmode_info/not-a-date/1/").status_code == 404
    assert client.get(PREFIX + "/freqmode_info/2015-01-11/2/").json["Data"] == []
    assert client.get(PREFIX + "/level1/1/9999/Log/").status_code == 404
    assert client.get(PREFIX + "/level1/999/1000/Log/").status_code == 404
    assert client.get(PREFIX + "/level1/1/1000/L1b/?debug=invalid").status_code == 400


def test_incomplete_progress_and_corruption_never_fall_back_to_pg(tmp_path, cache_app):
    app, store, manifest = cache_app
    manifest["status"] = "exporting"
    (store.root / "manifest.json").write_text(json.dumps(manifest))
    progress = {"schema_version": SCHEMA_VERSION, "release_id": "fixture-2015",
                "status": "validating", "scope": {"date": "2015-01-11"},
                "counters": {"source_read_rows": 99}}
    (store.root / "progress.json").write_text(json.dumps(progress))
    client = app.test_client()
    assert client.get(PREFIX + "/status").json["status"] == "validating"
    assert not client.get(PREFIX + "/status").json["ready"]
    assert client.get(PREFIX + "/level1/1/1000/Log/").status_code == 503
    manifest["status"] = "validated"
    descriptor = manifest["tables"]["public.scans_cache"]["files"][0]
    (store.root / descriptor["key"]).write_bytes(b"corrupt")
    (store.root / "manifest.json").write_text(json.dumps(manifest))
    response = client.get(PREFIX + "/level1/1/1000/Log/")
    assert response.status_code == 503
    assert "integrity" in response.json["detail"] or "length" in response.json["detail"]


def test_empty_table_schema_and_missing_object_are_distinct(tmp_path):
    tables = cache_tables()
    tables["scans_cache"] = tables["scans_cache"].slice(0, 0)
    write_release(tmp_path, tables)
    store = ObjectStore(str(tmp_path / "manifest.json"), tmp_path / "cache")
    release = Release(store, store.load_metadata()[0])
    assert release.read_table("scans_cache").num_rows == 0
    app = create_app(store=store)
    assert app.test_client().get(PREFIX + "/freqmode_info/2015-01-11/1/").json["Data"] == []
    entry = release.manifest["tables"]["public.measurements_cache"]["files"][0]
    (tmp_path / entry["key"]).unlink()
    assert app.test_client().get(PREFIX + "/period_info/2015/1/11/?length=1").status_code == 503


def science_tables(backend="AC2", fallback=0):
    fm = 1 if backend == "AC2" else 2
    def spectrum(stw):
        return {
            "stw": stw, "backend": backend, "frontend": "495", "version": 8,
            "intmode": 511, "channels": 896, "spectra": np.ones(896, dtype="float64").tobytes(),
            "skyfreq": 501e9, "lofreq": 498e9, "restfreq": 501e9,
            "maxsuppression": 0., "sourcemode": "STRAT", "freqmode": fm,
            "sbpath": 0., "soda": 20,
        }
    targets = [dict(spectrum(stw), calstw=1000, tsys=3000., efftime=1.)
               for stw in (750, 1100, 1250)]
    calibration = [dict(spectrum(1000), spectype=kind, tspill=8.) for kind in ("CAL", "SSB")]
    def attitude(stw, instrument=backend):
        return {
            "stw": stw, "backend": instrument, "orbit": 100., "mjd": 57033.,
            "lst": 0., "latitude": 30., "longitude": 200., "altitude": 50000.,
            "skybeamhit": 0, "ra2000": 0., "dec2000": 0., "vsource": 0.,
            "qtarget": [1., 0., 0., 0.], "qachieved": [1., 0., 0., 0.],
            "qerror": [0., 0., 0., 0.], "gpspos": [1., 2., 3.], "gpsvel": [1., 2., 3.],
            "sunpos": [1., 2., 3.], "moonpos": [1., 2., 3.],
            "sunzd": 80., "vgeo": 0., "vlsr": 0.,
        }
    atts = [attitude(s) for s in (750, 1000, 1100, 800, 900, 1300)]
    atts.append(dict(attitude(1100), latitude=31.))  # Preserve join multiplicity.
    atts.append(attitude(1110, "AC1" if backend == "AC2" else "AC2"))
    if fallback == 2:
        atts = [r for r in atts if r["stw"] != 1000]
    ac0 = [{"stw": s, "backend": backend, "frontend": "495", "mode": 0, "alevel": 0,
            "inttime": 1., "sig_type": "SIG", "cc": np.ones(768).tobytes()}
           for s in (750, 1000, 1100, 1250)]
    references = [(800, backend), (900, backend), (1300, backend),
                  (1110, "AC1" if backend == "AC2" else "AC2")]
    for stw, instrument in references:
        ac0.append({"stw": stw, "backend": instrument, "frontend": "495", "mode": 0, "alevel": 0,
                    "inttime": 1., "sig_type": "REF", "cc": np.ones(768).tobytes()})
    shk = [{"stw": s, "backend": backend, "frontendsplit": "572" if s == 1000 and fallback else "495",
            "hotloada": 285., "hotloadb": 285., "imageloada": 285., "imageloadb": 285.,
            "lo": 0., "ssb_fq": [1., 2., 3., 4.]} for s in (1000, 1100, 1250)]
    offset = -1 if backend == "AC1" else 0
    fba = [{"stw": stw + offset, "mech_type": "SK1"} for stw, _ in references]
    return {name: pa.Table.from_pylist(rows) for name, rows in {
        "ac_level1b": targets, "ac_cal_level1b": calibration,
        "attitude_level1": atts, "ac_level0": ac0, "shk_level1": shk, "fba_level0": fba,
    }.items()}


@pytest.mark.parametrize("backend,fallback", [("AC2", 0), ("AC2", 1), ("AC2", 2), ("AC1", 0)])
def test_legacy_full_joins_fallbacks_postjoin_bounds_and_both_backends(tmp_path, backend, fallback):
    write_release(tmp_path, science_tables(backend, fallback))
    store = ObjectStore(str(tmp_path / "manifest.json"), tmp_path / "cache")
    executor = QueryExecutor(Release(store, store.load_metadata()[0]))
    try:
        exporter = ScandataExporter(backend, execute=executor)
        assert exporter.get_db_data(1 if backend == "AC2" else 2, 1000) == 1
        targets = [r for r in exporter.specdata if "calstw" in r]
        assert [r["stw"] for r in targets] == [1100, 1100]
        assert [r["spectype"] for r in exporter.specdata[:2]] == ["CAL", "SSB"]
        assert isinstance(exporter.refdata, list)
        assert [r["stw"] for r in exporter.refdata] == [900, 1110, 1300]
        assert {r["backend"] for r in exporter.refdata} == {"AC1", "AC2"}
        if fallback == 2:
            assert exporter.specdata[0]["mjd"] is None
    finally:
        executor.close()


def test_requests_have_independent_connections(cache_app):
    app, _, _ = cache_app
    def lookup(_):
        with app.test_client() as client:
            result = client.get(PREFIX + "/level1/1/1000/Log/")
            return result.status_code, result.json["Data"]["ScanID"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(lookup, range(6))) == [(200, 1000)] * 6


def median_table(rows=None):
    schema = pa.schema([
        ("freqmode", pa.int32()), ("version", pa.int32()), ("intmode", pa.int32()),
        ("ssb_fq", pa.list_(pa.float32())), ("altitude_range", pa.list_(pa.int32())),
        ("hotload_range", pa.list_(pa.int32())), ("channels", pa.int32()),
        ("median_fit", pa.binary()),
        ("_pg_ssb_fq_lower_bounds", pa.list_(pa.int32())),
        ("_pg_ssb_fq_dimensions", pa.list_(pa.int32())),
    ])
    return pa.Table.from_pylist(rows or [], schema=schema)


def test_median_fit_original_array_coercion_and_bounds(tmp_path):
    rows = [{
        "freqmode": 1, "version": 8, "intmode": 511, "ssb_fq": [1., 2., 3., 4.],
        "altitude_range": [70000, 120000], "hotload_range": [285, 286],
        "channels": 896, "median_fit": np.full(896, 3., dtype="float64").tobytes(),
        "_pg_ssb_fq_lower_bounds": [1], "_pg_ssb_fq_dimensions": [4],
    }]
    # Equal values with different PG lower bounds must not match the literal.
    rows.insert(0, dict(rows[0], median_fit=np.full(896, 99., dtype="float64").tobytes(),
                        _pg_ssb_fq_lower_bounds=[0]))
    write_release(tmp_path, {"ac_cal_level1c": median_table(rows)})
    store = ObjectStore(str(tmp_path / "manifest.json"), tmp_path / "cache")
    executor = QueryExecutor(Release(store, store.load_metadata()[0]))
    try:
        cal = CalibrationStep2(1, 8, execute=executor)
        cal.get_altitude_range()
        np.testing.assert_array_equal(cal.get_medianfit(511, [1., 2., 3., 4.], 285.), np.full(896, 3.))
    finally:
        executor.close()


def test_actual_numerical_assembly_and_anonymous_spectrum_route(tmp_path):
    tables = science_tables()
    tables.update(cache_tables())
    tables["ac_cal_level1c"] = median_table()
    write_release(tmp_path, tables)
    store = ObjectStore(str(tmp_path / "manifest.json"), tmp_path / "cache")
    executor = QueryExecutor(Release(store, store.load_metadata()[0]))
    try:
        expected = scan2dictlist_v4(get_scan_data_v2("AC2", 1, 1000, execute=executor))
    finally:
        executor.close()
    app = create_app(store=store)
    response = app.test_client().get(PREFIX + "/level1/1/1000/L1b/?release_id=fixture-2015")
    assert response.status_code == 200
    # Compare through the unchanged JSON provider, including NaN -> null.
    assert response.json["Data"] == json.loads(app.json.dumps(expected))
    assert len(response.json["Data"]["Spectrum"]) == 2
    assert response.json["Data"]["Version"] == [8, 8]
    assert response.json["Data"]["ScanID"] == [1000, 1000]
    assert response.headers["X-Odin-Source"] == "s3-parquet-pilot"
    assert response.json["Count"] is None


def test_public_origin_is_explicit_trusted_configuration(cache_app):
    app, _, _ = cache_app
    app.config["PILOT_PUBLIC_BASE_URL"] = "https://odin-smr.org"
    response = app.test_client().get(PREFIX + "/level1/1/1000/Log/")
    assert response.json["Data"]["URLS"]["URL-log"].startswith("https://odin-smr.org/rest_api/pilot/v1/")


def test_warm_cache_valid_parquet_replacement_is_rejected(cache_app):
    app, store, manifest = cache_app
    client = app.test_client()
    assert client.get(PREFIX + "/level1/1/1000/Log/").status_code == 200
    descriptor = manifest["tables"]["public.scans_cache"]["files"][0]
    path = store.cache / (descriptor["sha256"] + ".parquet")
    original = pq.read_table(path)
    replacement = original.set_column(original.schema.get_field_index("quality"),
                                      "quality", pa.array([64], type=original["quality"].type))
    pq.write_table(replacement, path, row_group_size=1)
    assert pq.read_table(path).schema == original.schema
    response = client.get(PREFIX + "/level1/1/1000/Log/")
    assert response.status_code == 503
    assert "integrity" in response.json["detail"] or "length" in response.json["detail"]


def test_health_is_independent_of_archive_and_production_config():
    class FailedStore:
        def load_metadata(self):
            raise AssertionError("Health must not read S3")
    app = create_app(store=FailedStore())
    response = app.test_client().get(PREFIX + "/health")
    assert response.status_code == 200


FLOAT4_CASES = json.loads((Path(__file__).parent / "fixtures/pg15_float4_text.json").read_text())["cases"]


@pytest.mark.parametrize("case", FLOAT4_CASES, ids=lambda case: case["bits"])
def test_postgres15_captured_float4_text_transport(case):
    native = struct.unpack("!f", bytes.fromhex(case["bits"]))[0]
    expected = float(case["pg_text"])
    actual = postgres_float32(native)
    if math.isnan(expected):
        assert math.isnan(actual)
    else:
        assert actual == expected
        assert math.copysign(1, actual) == math.copysign(1, expected)


def test_float4_scalar_arrays_adapt_after_sql_without_changing_native_predicates(tmp_path):
    table = pa.Table.from_pylist([{"scalar": 22275.2, "samples": [69.28955, None, 0.1],
                                  "wide": float(np.float32(22275.2))}], schema=pa.schema([
                                      ("scalar", pa.float32()), ("samples", pa.list_(pa.float32())),
                                      ("wide", pa.float64())]))
    write_release(tmp_path, {"transport_fixture": table})
    store = ObjectStore(str(tmp_path / "manifest.json"), tmp_path / "cache")
    executor = QueryExecutor(Release(store, store.load_metadata()[0]))
    try:
        row = executor("select * from transport_fixture where scalar = CAST(:value AS FLOAT)",
                       {"value": float(np.float32(22275.2))})[0]
        assert row.scalar == 22275.2
        assert row.samples == [69.28955, None, 0.1]
        assert row.wide == 22275.19921875
    finally:
        executor.close()

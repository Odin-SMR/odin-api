import hashlib
from datetime import date
import io
import json

import pyarrow as pa
import pytest

from odinapi.migration.public_api import create_app
from odinapi.migration.public_calendar import PublicCalendar
from odinapi.migration.reader import FullStore
from odinapi.pilot.app import create_app as pilot_app
from odinapi.pilot.reader import ObjectStore
from tests.migration.fixtures import write_full
from tests.migration.test_migration import epochs
from tests.pilot.test_pilot import (
    cache_tables,
    median_table,
    science_tables,
    write_release,
)


@pytest.fixture
def pilot(tmp_path):
    tables = science_tables() | cache_tables() | {"ac_cal_level1c": median_table()}
    write_release(tmp_path, tables)
    store = ObjectStore(str(tmp_path / "manifest.json"), tmp_path / "cache")
    app = create_app(store=store, full=False)
    assert "sqlalchemy" not in app.extensions
    return app.test_client(), pilot_app(store=store).test_client()


def test_pilot_science_compatibility(pilot):
    client, oracle = pilot
    calendar = client.get(
        "/rest_api/v5/period_info/2015/1/11/?length=1",
        headers={"Host": "invalid.local"},
    )
    assert (
        calendar.status_code == 200 and calendar.headers["X-Odin-Coverage"] == "pilot"
    )
    assert (
        calendar.json["Data"][0]["URL"]
        == "https://odin-smr.org/rest_api/v5/freqmode_info/2015-01-11/1/"
    )
    day = client.get(calendar.json["Data"][0]["URL"])
    info = day.json["Data"][0]
    assert info["NumSpec"] == 30
    assert client.get(info["URLS"]["URL-log"]).json["Data"] == info
    baseline = oracle.get("/rest_api/pilot/v1/level1/1/1000/L1b/").json
    assert client.get(info["URLS"]["URL-spectra"]).json == baseline
    assert client.get("/rest_api/v4/scan/AC2/1/1000/").json == baseline["Data"]
    assert (
        client.get("/rest_api/v4/l1_log/1/1000/").json["Info"]["Quality"]
        == info["Quality"]
    )
    assert (
        client.get("/rest_api/v4/period_info/2015/1/11/?length=1").json["Info"][0][
            "NumScan"
        ]
        == 488
    )
    assert (
        client.get("/rest_api/v5/level1/1/1000/L1b/?debug=nonsense").status_code == 400
    )
    assert (
        client.get("/rest_api/v5/level1/1/1000/L1b/?release_id=wrong").status_code
        == 409
    )


@pytest.mark.parametrize(
    "route",
    [
        "/v5/period_info/2015/1/11/?length=2",
        "/v5/period_info/2015/1/10/?length=2",
        "/v5/freqmode_info/2015-01-10/1/",
        "/v5/level1/1/1000/Log/?backend=AC1",
        "/v5/level1/1/1001/Log/",
        "/v4/scan/AC2/2/1000/",
        "/v5/level1/1/1000/collocations/",
        "/v5/freqmode_raw/2015-01-11/",
        "/v4/vds/",
        "/v5/file_info/",
    ],
)
def test_unavailable_mission_coverage(pilot, route):
    response = pilot[0].get("/rest_api" + route)
    assert (
        response.status_code == 503 and response.headers["Cache-Control"] == "no-store"
    )


def test_release_unpublished_and_documentation(tmp_path):
    store = FullStore(str(tmp_path / "manifest.json"), tmp_path / "cache")
    client = create_app(store=store, full=True).test_client()
    assert client.get("/rest_api/health_check").data == b"Odin API OK!"
    assert client.get("/rest_api/v5/spec").json["openapi"] == "3.0.3"
    assert client.get("/rest_api/v5/level1/1/1000/L1b/").status_code == 503


def test_full_legacy_routes_and_discovered_backend(tmp_path):
    tables = epochs()
    tables["collocations"] = pa.Table.from_pylist(
        [
            {
                "scanid": 1000,
                "backend": "AC2",
                "freqmode": 1,
                "date": date(2015, 1, 11),
                "file_index": 0,
                "instrument": "ace",
                "species": "O3",
                "file": "x",
            }
        ]
    )
    tables["level0_files_imported"] = pa.Table.from_pylist(
        [{"file": "prefix-ac1.data", "created": date(2002, 1, 1)}]
    )
    write_full(tmp_path, tables)
    app = create_app(
        store=FullStore(str(tmp_path / "manifest.json"), tmp_path / "cache"), full=True
    )
    client = app.test_client()
    calendar = client.get("/rest_api/v5/freqmode_info/2015-01-11/").json
    for row in calendar["Data"]:
        scans = client.get(row["URL"]).json["Data"]
        assert len(scans) == 1
        log = client.get(scans[0]["URLS"]["URL-log"]).json["Data"]
        assert log["ScanID"] == (1000 if row["Backend"] == "AC2" else 1001)
        assert "/ptz/" in log["URLS"]["URL-ptz"]
    assert client.get("/rest_api/v4/vds/").json["VDS"][0]["NumScan"] == 1
    assert client.get("/rest_api/v5/level1/1/1000/collocations/").json["Count"] == 1
    assert client.get("/rest_api/v5/file_info/").json["ac1"] == "2002-01-01"
    assert client.get("/rest_api/v5/statistics/freqmode/?year=2015").json["Data"] == [
        {"freqmode": 1, "sum": 980}
    ]


def test_ancillary_uses_archive_scan(pilot, monkeypatch):
    from odinapi.views import views
    import numpy as np

    monkeypatch.setattr(
        views,
        "get_ptz",
        lambda b, s, m, lat, lon: {"Altitude": [987.0], "Latitude": lat},
    )
    monkeypatch.setattr(
        views,
        "get_apriori",
        lambda *a, **k: {
            "altitude": np.array([50000.0]),
            "pressure": np.array([1.25]),
            "vmr": np.array([0.000002]),
            "species": "O3",
        },
    )
    client = pilot[0]
    log = client.get("/rest_api/v5/level1/1/1000/Log/").json["Data"]
    assert client.get(log["URLS"]["URL-ptz"]).json["Data"]["Altitude"] == [987.0]
    assert client.get(log["URLS"]["URL-apriori-O3"]).json["Data"]["VMR"] == [0.000002]


@pytest.fixture
def zpt_storage(mocker):
    from odinapi.views import read_ptz

    s3 = mocker.patch.object(read_ptz.s3fs, "S3FileSystem").return_value
    parquet = mocker.patch.object(read_ptz, "ds", wraps=read_ptz.ds).dataset
    parquet.side_effect = FileNotFoundError
    return s3.cat_file, parquet


def test_legacy_zpt_served_after_parquet_miss(pilot, zpt_storage, tmp_path):
    from netCDF4 import Dataset
    import numpy as np

    path = tmp_path / "synthetic.nc"
    with Dataset(path, "w") as file:
        file.geoloc_datetime = "2015-01-11T12:00:00"
        data = file.createGroup("Data")
        data.createDimension("level", 3)
        for name, units, values in [
            ("Z", "Km", [0.0, 1.0, 2.0]),
            ("P", "hPa", [952.125, 87.5, 0.0000001]),
            ("T", "K", [240.1254, -999.0, np.nan]),
        ]:
            var = data.createVariable(name, "f4", ("level",), fill_value=-999.0)
            var.units = units
            var[:] = values
        data.createVariable("latitude", "f4")[...] = -12.75
        data.createVariable("longitude", "f4")[...] = 314.125
    get_file, _ = zpt_storage
    get_file.return_value = path.read_bytes()
    expected = {
        "Altitude": [0.0, 1000.0, 2000.0],
        "Pressure": [95212.5, 8750.0, 0.00001],
        "Temperature": [240.125, None, None],
        "Latitude": -12.75,
        "Longitude": 314.125,
        "MJD": 57033.5,
    }

    client, _ = pilot
    v5 = client.get("/rest_api/v5/level1/1/1000/ptz/?backend=AC2")
    assert v5.status_code == 200 and v5.json == {
        "Type": "ptz",
        "Data": expected,
        "Count": None,
    }
    v4 = client.get("/rest_api/v4/ptz/2015-01-11/AC2/1/1000/")
    assert v4.status_code == 200 and v4.json == expected
    assert get_file.call_count == 2
    assert all(
        call.args == ("odin-zpt/2015/01/ZPT_1000.nc",)
        for call in get_file.call_args_list
    )


@pytest.mark.parametrize(
    "failure", ["NoSuchKey", "NoSuchBucket", "corrupt", "denied", "parquet error"]
)
def test_zpt_archive_errors(pilot, zpt_storage, failure):
    from botocore.exceptions import ClientError
    from s3fs.errors import translate_boto_error

    get_file, parquet = zpt_storage
    if failure == "parquet error":
        parquet.side_effect = OSError("parquet read failed")
    elif failure in {"NoSuchKey", "NoSuchBucket"}:
        get_file.side_effect = translate_boto_error(
            ClientError({"Error": {"Code": failure}}, "GetObject")
        )
    elif failure == "denied":
        get_file.side_effect = PermissionError
    else:
        get_file.return_value = b"invalid netcdf"

    response = pilot[0].get("/rest_api/v5/level1/1/1000/ptz/")
    if failure == "NoSuchKey":
        assert response.status_code == 200 and response.json["Data"] == {}
    else:
        assert response.status_code == 503
    if failure == "parquet error":
        get_file.assert_not_called()


class MemoryStore:
    def __init__(self, objects):
        self.objects = objects

    def get_object(self, **kw):
        assert kw["ExpectedBucketOwner"] == "991049544436"
        return {"Body": io.BytesIO(self.objects[kw["Key"]])}


@pytest.mark.parametrize("corrupt", [False, True])
def test_independent_calendar(corrupt):
    row = {"backend": "FB ", "freqmode": 20, "nscans": 3}
    data = json.dumps(
        {"2015-12-31": [row, row, dict(row, backend=None, nscans=None)]}
    ).encode()

    def digest(b):
        return hashlib.sha256(b).hexdigest()

    manifest = json.dumps(
        {
            "schema_version": "odin.l1-statistics-snapshot/v1",
            "release_id": "cal-v1",
            "calendar": {
                "2015": {
                    "key": "calendar/2015.json",
                    "size_bytes": len(data),
                    "sha256": digest(data),
                }
            },
        }
    ).encode()
    s3 = MemoryStore(
        {
            "p/manifest.json": manifest,
            "p/calendar/2015.json": data + b"x" if corrupt else data,
        }
    )
    c = PublicCalendar(s3, "example", "p", "cal-v1", digest(manifest))
    client = create_app(calendar=c, full=False).test_client()
    response = client.get("/rest_api/v5/period_info/2015/12/31/?length=2")
    if corrupt:
        assert response.status_code == 503
        return
    assert (
        response.status_code == 200
        and response.headers["X-Odin-Source"] == "s3-measurements-cache"
    )
    assert response.headers["X-Odin-Statistics-Manifest-SHA256"] == digest(manifest)
    assert [r["NumScan"] for r in response.json["Data"]] == [3, 3, None]
    assert response.json["Data"][-1]["URL"] is None
    assert client.get("/rest_api/v4/freqmode_info/2015-12-31/FB/").json["Info"] == [
        {
            "Backend": "FB ",
            "FreqMode": 20,
            "NumScan": 3,
            "URL": "https://odin-smr.org/rest_api/v4/freqmode_info/2015-12-31/FB/20/",
        }
    ]
    assert client.get("/rest_api/v5/freqmode_info/2017-01-01/").json["Count"] == 0
    assert (
        client.get(
            "/rest_api/v5/freqmode_info/2015-12-31/?release_id=wrong"
        ).status_code
        == 409
    )
    assert client.get("/rest_api/v5/freqmode_info/2015-12-31/20/").status_code == 503


def export_store(tmp_path):
    """Build distinct catalog and source trees using original pending unit receipts."""
    from odinapi.migration.public_export import ExportStore
    from odinapi.migration.timeline import RETAINED_TABLES
    from tests.migration.fixtures import write_json

    source = tmp_path / "source"
    catalog = tmp_path / "derived"
    source.mkdir()
    catalog.mkdir()
    tables = epochs() | science_tables() | {"ac_cal_level1c": median_table()}
    for name in RETAINED_TABLES:
        tables.setdefault(
            name.split(".")[1], pa.table({"empty": pa.array([], type=pa.int32())})
        )
    root = write_full(source, tables)
    root.update(
        schema_version="odin.pg-parquet-public-export/v1",
        status="exported",
        validation={"status": "pending"},
    )

    def convert_ref(ref):
        info = json.loads((source / ref["key"]).read_bytes())
        key = ref["key"]
        if "kind" in info:
            child_key = "children" if info["kind"] == "branch" else "units"
            info[child_key] = [convert_ref(c) for c in info[child_key]]
            store = catalog
        else:
            info["validation"] = {"status": "pending"}
            key = key.replace("commit.json", "export.json")
            store = source
        return write_json(store, key, info, {k: ref[k] for k in ("rows", "min", "max")})

    for entry in root["tables"].values():
        entry["index"] = convert_ref(entry["index"])
        entry["validation"] = {"status": "pending"}
    raw = json.dumps(root).encode()
    (catalog / "manifest.json").write_bytes(raw)
    return ExportStore(
        str(catalog / "manifest.json"),
        str(source / "manifest.json"),
        hashlib.sha256(raw).hexdigest(),
        tmp_path / "cache",
    )


def test_export_reads_distinct_catalog_and_unvalidated_receipts(tmp_path):
    store = export_store(tmp_path)
    client = create_app(store=store, full=True).test_client()
    raw = client.get("/rest_api/v5/period_info/2001/1/1/?length=1")
    assert raw.status_code == 200 and raw.json["Data"][0]["NumScan"] == 488
    assert (
        raw.headers["X-Odin-Source"] == "s3-parquet-export"
        and raw.headers["X-Odin-Coverage"] == "mission"
    )
    assert (
        raw.headers["X-Odin-Validation"] == "pending"
        and raw.headers["X-Odin-Manifest-SHA256"] == store.digest
    )
    alternate = client.get("/rest_api/v5/level1/1/1001/Log/?backend=AC1")
    assert alternate.json["Data"]["ScanID"] == 1001
    spectrum = client.get("/rest_api/v5/level1/1/1000/L1b/").json
    assert spectrum["Data"]["Version"] == [8, 8]
    # The validation job can replace progress and write its own file; the
    # source manifest is not consulted even if unusable.
    (tmp_path / "source" / "manifest.json").write_bytes(b"validator input unavailable")
    assert client.get("/rest_api/v5/level1/1/1000/L1b/").json == spectrum


def test_export_missing_corrupt_or_unexpected_identity_is_unavailable(tmp_path):
    store = export_store(tmp_path)
    path = tmp_path / "source" / "units" / "scans_cache" / "0" / "export.json"
    path.write_text("{}")
    client = create_app(store=store, full=True).test_client()
    assert client.get("/rest_api/v5/freqmode_info/2001-01-01/2/").status_code == 503
    from odinapi.migration.public_export import ExportStore

    bad = ExportStore(
        store.catalog.uri, store.source.uri, "0" * 64, tmp_path / "bad-cache"
    )
    assert (
        create_app(store=bad, full=True)
        .test_client()
        .get("/rest_api/v5/level1/1/1000/L1b/")
        .status_code
        == 503
    )


def test_missing_calibration_attitude_vectors_preserve_target_spectra(tmp_path):
    """Match the 2001 boundary scan: NULL calibration attitude with real targets."""
    from odinapi.views.level1b_scandata_exporter_v2 import ATTITUDE_VECTORS

    def serve(name, tables):
        root = tmp_path / name
        root.mkdir()
        write_release(root, tables)
        store = ObjectStore(str(root / "manifest.json"), root / "cache")
        response = (
            create_app(store=store, full=False)
            .test_client()
            .get("/rest_api/v5/level1/1/1000/L1b/")
        )
        assert response.status_code == 200
        return response.json["Data"]

    tables = science_tables() | cache_tables() | {"ac_cal_level1c": median_table()}
    complete = serve("baseline", tables)
    attitude = tables["attitude_level1"]
    values = attitude.to_pylist()
    for row in values:
        if row["stw"] == 1000:
            row.update(dict.fromkeys(ATTITUDE_VECTORS))
    tables["attitude_level1"] = pa.Table.from_pylist(values, schema=attitude.schema)
    assert serve("missing-calibration", tables) == complete

    for row in values:
        if row["stw"] == 1100 and row["latitude"] == 31.0:
            row["gpspos"] = None
    tables["attitude_level1"] = pa.Table.from_pylist(values, schema=attitude.schema)
    partial = serve("missing-target-vector", tables)
    assert partial["GPSpos"].count(None) == 1
    assert [v for v in partial["GPSpos"] if v is not None] == [[1.0, 2.0, 3.0]]
    assert {k: v for k, v in partial.items() if k != "GPSpos"} == {
        k: v for k, v in complete.items() if k != "GPSpos"
    }


@pytest.mark.parametrize("change", ["pending", "wrong-coverage", "wrong-schema"])
def test_full_reader_rejects_manifest_before_attaching_validated_provenance(
    tmp_path, change
):
    root = write_full(tmp_path, cache_tables())
    if change == "pending":
        root["status"] = "validating"
    elif change == "wrong-coverage":
        root["coverage"]["whole_mission"] = False
    else:
        root["schema_version"] = "unrecognized/v1"
    (tmp_path / "manifest.json").write_text(json.dumps(root))
    store = FullStore(str(tmp_path / "manifest.json"), tmp_path / "cache")
    response = (
        create_app(store=store, full=True)
        .test_client()
        .get("/rest_api/v5/level1/1/1000/Log/")
    )
    assert response.status_code == 503
    assert response.headers["X-Odin-Reader"] == "s3-public"
    assert "X-Odin-Validation" not in response.headers
    assert "X-Odin-Manifest-SHA256" not in response.headers

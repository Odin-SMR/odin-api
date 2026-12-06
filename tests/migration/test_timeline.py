"""Offline additive timeline compatibility and bounded failure cases."""

import json
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

import pytest

from odinapi.migration import timeline
from odinapi.migration.app import PREFIX, create_app
from odinapi.migration.timeline import Budget, PilotUnavailable, TimelineStore
from tests.migration.timeline_fixtures import repin_root, write_bytes, write_sidecar

ROUTE = PREFIX + timeline.PATH


@pytest.fixture
def sidecar(tmp_path, monkeypatch):
    monkeypatch.setattr(timeline, "utc_year", lambda: 2026)
    for key in ("URI", "SHA256", "SIZE_BYTES"):
        monkeypatch.delenv("ODIN_MIGRATION_TIMELINE_" + key, raising=False)
    return write_sidecar(tmp_path)


def client(fixture, configured=True):
    return create_app(store=fixture["source_store"],
                      timeline_store=fixture["timeline_store"] if configured else None).test_client()


def series(data, mode):
    return dict(data[str(mode)])


def test_annual_legacy_shape_exact_signed_sums_null_modes_and_intervals(sidecar):
    response = client(sidecar).get(ROUTE + "?release_id=fixture-full")
    assert response.status_code == 200
    assert set(response.json) == {"Data", "Years"}
    assert response.json["Years"] == list(range(2001, 2027))
    data = response.json["Data"]
    assert set(data) == {"-77", "1", "2", "7", "42", "null"}
    assert series(data, 1)[2001] == 0 and series(data, 1)[2004] == 7
    assert series(data, 42)[2001] is None and series(data, 42)[2002] == 0
    assert series(data, 2)[2025] is None
    assert series(data, "null")[2001] == -8
    assert series(data, -77)[2001] == 4
    assert series(data, 7)[2026] == (1 << 64) - 2
    assert type(series(data, 7)[2026]) is int
    assert response.headers["X-Odin-Release"] == "fixture-full"
    assert response.headers["X-Odin-Timeline-SHA256"] == sidecar["timeline_store"].reference["sha256"]
    assert response.headers["X-Odin-Source-Manifest-SHA256"] == sidecar["root"]["source"]["manifest"]["sha256"]
    assert "X-Odin-Timeline-SHA256" in response.headers["Access-Control-Expose-Headers"]
    assert client(sidecar).get(ROUTE + "?year=").json == response.json


def test_monthly_missing_zero_all_null_signed_unknown_and_leap_groups(sidecar):
    response = client(sidecar).get(ROUTE + "?year=2001")
    assert response.status_code == 200
    assert response.json["Months"] == list(range(1, 13)) and response.json["Year"] == 2001
    data = response.json["Data"]
    assert series(data, 1)[1] == 0
    assert series(data, 1)[2] is None
    assert series(data, 1)[3] == 0
    assert series(data, 42)[3] is None
    assert series(data, "null")[4] == -8
    assert series(data, -77)[5] == 4
    leap = client(sidecar).get(ROUTE + "?year=2004")
    assert series(leap.json["Data"], 1)[2] == 7


@pytest.mark.parametrize("year,mode,month,total", [(1800, 900, 1, -1), (2027, 88, 6, 2), (9999, 901, 12, 12)])
def test_explicit_pre_mission_future_and_year9999_months(sidecar, year, mode, month, total):
    response = client(sidecar).get(ROUTE + f"?year={year}")
    assert response.status_code == 200
    assert response.json["Year"] == year
    assert series(response.json["Data"], mode)[month] == total
    assert set(response.json["Data"]) == {str(mode)}


def test_empty_explicit_and_null_date_only_preserve_absence(tmp_path, monkeypatch, sidecar):
    response = client(sidecar).get(ROUTE + "?year=1900")
    assert response.json == {"Data": {}, "Months": list(range(1, 13)), "Year": 1900}
    empty = write_sidecar(tmp_path / "empty", [])
    assert client(empty).get(ROUTE).json == {"Data": {}, "Years": list(range(2001, 2027))}
    null_only = write_sidecar(tmp_path / "null-only", [{"date": None, "freqmode": 99, "nscans": -10, "backend": "AC1"}])
    assert client(null_only).get(ROUTE).json["Data"] == {}


@pytest.mark.parametrize("year", ["abc", "2015.0", "0", "10000", "-1", "null", "2001x", "+2015"])
def test_malformed_year400_even_without_archive_or_sidecar(year):
    response = create_app().test_client().get(ROUTE + "?year=" + year)
    assert response.status_code == 400
    assert "1 to 9999" in response.json["detail"]


def test_utc_clock_contract(monkeypatch):
    class Clock:
        @staticmethod
        def now(tz):
            assert tz is timezone.utc
            return datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(timeline, "datetime", Clock)
    assert timeline.utc_year() == 2026


def test_optional_absent_partial_and_invalid_configuration_only_disable_timeline(sidecar, monkeypatch):
    for values in ({}, {"URI": str(sidecar["output"] / "manifest.json")},
                   {"URI": str(sidecar["output"] / "manifest.json"), "SHA256": "bad", "SIZE_BYTES": "1"},
                   {"URI": str(sidecar["output"] / "manifest.json"), "SHA256": "0" * 64, "SIZE_BYTES": "bad"}):
        for key in ("URI", "SHA256", "SIZE_BYTES"):
            monkeypatch.delenv("ODIN_MIGRATION_TIMELINE_" + key, raising=False)
        for key, value in values.items():
            monkeypatch.setenv("ODIN_MIGRATION_TIMELINE_" + key, value)
        requester = client(sidecar, configured=False)
        assert requester.get(ROUTE).status_code == 503
        assert requester.get(PREFIX + "/health").status_code == 200
        assert requester.get(PREFIX + "/status").status_code == 200
        assert requester.get(PREFIX + "/period_info/2001/1/1/?length=1").status_code == 200
    reference = sidecar["timeline_store"].reference
    for key, value in (("URI", str(sidecar["output"] / "manifest.json")), ("SHA256", reference["sha256"]),
                       ("SIZE_BYTES", str(reference["size_bytes"]))):
        monkeypatch.setenv("ODIN_MIGRATION_TIMELINE_" + key, value)
    assert client(sidecar, configured=False).get(ROUTE).status_code == 200


def test_full_validation_release_pin_and_missing_summary_gate(sidecar):
    requester = client(sidecar)
    assert requester.get(ROUTE + "?release_id=old").status_code == 409
    source_path = sidecar["source"] / "manifest.json"
    full = deepcopy(sidecar["full"])
    full["status"] = "validating"
    write_bytes(source_path, full)
    assert requester.get(ROUTE).status_code == 503
    assert requester.get(ROUTE + "?year=invalid").status_code == 400
    write_bytes(source_path, sidecar["full"])
    (sidecar["output"] / "manifest.json").unlink()
    assert requester.get(ROUTE).status_code == 503


@pytest.mark.parametrize("change", ["missing", "extra", "pending"])
def test_exact_20_table_validation_before_sidecar_access(sidecar, monkeypatch, change):
    full = deepcopy(sidecar["full"])
    if change == "missing":
        del full["tables"]["public.ac_level0"]
    elif change == "extra":
        full["tables"]["public.extra"] = deepcopy(full["tables"]["public.ac_level0"])
    else:
        full["tables"]["public.ac_level0"]["validation"]["status"] = "pending"
    write_bytes(sidecar["source"] / "manifest.json", full)

    def forbidden(*args, **kwargs):
        raise AssertionError("An incomplete full root must not access the timeline sidecar")

    monkeypatch.setattr(sidecar["timeline_store"], "read", forbidden)
    response = client(sidecar).get(ROUTE)
    assert response.status_code == 503
    assert "20 retained tables" in response.json["detail"]


def test_annual_does_not_fetch_raw_parquet_monthlies_or_excluded_years(sidecar):
    for file in sidecar["source"].glob("tables/**/*.parquet"):
        file.unlink()
    for ref in sidecar["root"]["monthly"]:
        (sidecar["output"] / ref["key"]).unlink()
    for ref in sidecar["root"]["annual"]:
        if ref["year"] < 2001 or ref["year"] > 2026:
            (sidecar["output"] / ref["key"]).unlink()
    assert client(sidecar).get(ROUTE).status_code == 200
    assert client(sidecar).get(ROUTE + "?year=2001").status_code == 503


@pytest.mark.parametrize("change", ["release", "manifest", "index", "schema", "digest", "accounting", "proof", "membership", "unsorted", "limits"])
def test_changed_source_pins_root_accounting_proof_or_membership_fail503(sidecar, change):
    root = sidecar["root"]
    if change == "release":
        root["source"]["release_id"] = "different"
    elif change == "manifest":
        root["source"]["manifest"]["sha256"] = "0" * 64
    elif change == "index":
        root["source"]["cache_index"]["rows"] += 1
    elif change == "schema":
        root["source"]["schema_sha256"] = "0" * 64
    elif change == "digest":
        root["source"]["accepted_table_digest"]["sum_hex"] = "f" * 128
    elif change == "accounting":
        root["accounting"]["dated_rows"] += 1
    elif change == "proof":
        root["validation"]["source_passes"] = 1
    elif change == "membership":
        root["monthly"].pop()
    elif change == "unsorted":
        root["annual"].reverse()
    else:
        root["limits"]["request_metadata_bytes"] += 1
    repin_root(sidecar)
    assert client(sidecar).get(ROUTE).status_code == 503


@pytest.mark.parametrize("change", ["identity", "group_count", "month", "sum", "duplicate", "boolean", "missing_mode"])
def test_selected_member_identity_bounds_and_cross_aggregate_failure(sidecar, change):
    kind = "monthly" if change in ("month", "sum") else "annual"
    reference = next(ref for ref in sidecar["root"][kind] if ref["year"] == 2001)
    path = sidecar["output"] / reference["key"]
    member = json.loads(path.read_bytes())
    if change == "identity":
        member["source_release_id"] = "other"
    elif change == "group_count":
        reference["group_count"] += 1
    elif change == "month":
        member["groups"][0]["month"] = 13
    elif change == "sum":
        member["groups"][0]["sum_decimal"] = "1"
    elif change == "duplicate":
        member["groups"].append(deepcopy(member["groups"][0]))
        reference["group_count"] += 1
    elif change == "boolean":
        member["groups"][0]["row_count"] = True
    else:
        del member["groups"][0]["freqmode"]
    reference.update(write_bytes(path, member))
    repin_root(sidecar)
    assert client(sidecar).get(ROUTE + "?year=2001").status_code == 503


def test_missing_corrupt_and_warm_metadata_length_fail(sidecar):
    store = sidecar["timeline_store"]
    reference = store.reference
    store.read(reference, Budget())
    before = store.cache_bytes
    with pytest.raises(PilotUnavailable, match="cached object length"):
        store.read(dict(reference, size_bytes=1), Budget())
    assert store.cache_bytes == before
    ref = next(ref for ref in sidecar["root"]["annual"] if ref["year"] == 2001)
    (sidecar["output"] / ref["key"]).write_bytes(b"corrupt")
    assert client(sidecar).get(ROUTE).status_code == 503


def test_actual_source_manifest_bytes_are_rechecked_even_when_warm(sidecar):
    requester = client(sidecar)
    assert requester.get(ROUTE).status_code == 200
    path = sidecar["source"] / "manifest.json"
    path.write_bytes(path.read_bytes() + b"\n")  # Same decoded JSON, different accepted bytes.
    assert requester.get(ROUTE).status_code == 503


def test_fixed_request_bounds_and_duplicate_reference_lengths(sidecar):
    budget = Budget()
    ref = {"key": "one.json", "sha256": "1" * 64, "size_bytes": timeline.MAX_OBJECT_BYTES}
    budget.account("timeline", ref)
    budget.account("timeline", dict(ref, key="two.json"))
    with pytest.raises(PilotUnavailable, match="metadata limit"):
        budget.account("timeline", dict(ref, key="three.json", size_bytes=1))
    with pytest.raises(PilotUnavailable, match="integer"):
        Budget().account("timeline", dict(ref, size_bytes=timeline.MAX_OBJECT_BYTES + 1))
    one = Budget()
    one.account("timeline", dict(ref, size_bytes=1))
    with pytest.raises(PilotUnavailable, match="length changed"):
        one.account("timeline", dict(ref, size_bytes=2))
    sidecar["root"]["limits"]["request_max_references"] = 1
    repin_root(sidecar)
    assert client(sidecar).get(ROUTE).status_code == 503


@pytest.mark.parametrize("key", ["../escape.json", "/absolute.json", "a\\b.json", "./member.json", "a//b.json"])
def test_relative_member_escape_rejected(sidecar, key):
    with pytest.raises(PilotUnavailable, match="reference"):
        sidecar["timeline_store"].read({"key": key, "sha256": "0" * 64, "size_bytes": 1}, Budget())


def test_archive_restrictions_and_nonfinite_or_duplicate_json(sidecar):
    with pytest.raises(PilotUnavailable, match="archive bucket"):
        TimelineStore(sidecar["source_store"], "s3://other/manifest.json", "0" * 64, 1)
    for raw in (b'{"schema_version":"one","schema_version":"two"}', b'{"value":NaN}'):
        with pytest.raises(PilotUnavailable):
            timeline._json_object(raw)


def test_declared_year_membership_is_distinct_from_request_fetch_limit():
    references = [{"year": year, "key": f"annual/{year}.json", "sha256": f"{year:064x}",
                   "size_bytes": 1, "group_count": 1} for year in range(1000, 2025)]
    assert len(timeline.Timeline._members(references)) == 1025


def test_sparse_expansion_limit_is_checked_before_constructing_cells():
    class Periods(list):
        def __iter__(self):
            raise AssertionError("Expansion must be rejected before iterating periods")

    groups = {(2001, None, mode): (1, 1, 0) for mode in range(7700)}
    assert timeline.MAX_RESPONSE_CELLS == 200000
    with pytest.raises(PilotUnavailable, match="expansion limit"):
        timeline.Timeline._series(groups, Periods(range(2001, 2027)), monthly=False)


def test_serialized_response_byte_limit_uses_exact_wire_bytes(sidecar, monkeypatch):
    requester = client(sidecar)
    response = requester.get(ROUTE)
    assert response.status_code == 200
    assert timeline.MAX_RESPONSE_BYTES == 8 * 1024**2
    size = len(response.data)
    monkeypatch.setattr(timeline, "MAX_RESPONSE_BYTES", size)
    assert requester.get(ROUTE).status_code == 200
    monkeypatch.setattr(timeline, "MAX_RESPONSE_BYTES", size - 1)
    rejected = requester.get(ROUTE)
    assert rejected.status_code == 503
    assert rejected.json == {"detail": "Timeline serialized response exceeds byte limit"}
    assert "Data" not in rejected.json


def metadata_reads(monkeypatch, fixture):
    original = Path.open
    reads = []

    class Stream:
        def __init__(self, path, stream):
            self.path, self.stream = path, stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def read(self, size=-1):
            raw = self.stream.read(size)
            reads.append((self.path, len(raw)))
            return raw

    def traced(path, *args, **kwargs):
        stream = original(path, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        if mode == "rb" and (path.is_relative_to(fixture["source"]) or path.is_relative_to(fixture["output"])):
            return Stream(path, stream)
        return stream

    monkeypatch.setattr(Path, "open", traced)
    return reads


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("remaining", [0, -1])
def test_actual_io_budget_reuses_gate_bytes_and_denies_before_excess_member_read(sidecar, monkeypatch, warm, remaining):
    selected = [ref for ref in sidecar["root"]["annual"] if 2001 <= ref["year"] <= 2026]
    source_size = (sidecar["source"] / "manifest.json").stat().st_size
    for _ in range(5):
        limit = source_size + len(timeline.canonical_json(sidecar["root"])) + sum(ref["size_bytes"] for ref in selected) + remaining
        sidecar["root"]["limits"]["request_metadata_bytes"] = limit
    repin_root(sidecar)
    store = sidecar["timeline_store"]
    if warm:
        for ref in [store.reference, *selected]:
            store.read(ref, Budget())
    reads = metadata_reads(monkeypatch, sidecar)

    def forbidden():
        raise AssertionError("The timeline gate must not perform an uncharged load_metadata read")

    monkeypatch.setattr(sidecar["source_store"], "load_metadata", forbidden)
    response = client(sidecar).get(ROUTE)
    assert response.status_code == (200 if remaining == 0 else 503)
    if remaining:
        assert "metadata limit" in response.json["detail"]
    source_reads = [size for path, size in reads if path == sidecar["source"] / "manifest.json"]
    assert source_reads == [source_size]
    actual = sum(size for path, size in reads)
    assert actual <= limit
    if warm:
        assert actual == source_size
    elif not remaining:
        assert actual == limit
    else:
        assert len(reads) < 2 + len(selected)

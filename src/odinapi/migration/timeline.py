"""Bounded statistics from a verified sidecar pinned to an accepted archive."""

import hashlib
import json
import os
import re
from collections import OrderedDict
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from threading import RLock
from urllib.parse import urlparse

from flask import abort, g

from odinapi.pilot.reader import PilotUnavailable

SCHEMA_VERSION = "odin.pg-parquet-timeline/v1"
TABLE = "public.measurements_cache"
PATH = "/statistics/freqmode/timeline/"
MAX_OBJECT_BYTES = 8 * 1024**2
MAX_REQUEST_BYTES = 16 * 1024**2
MAX_REFERENCES = 1024
MAX_CACHE_BYTES = 64 * 1024**2
MAX_RESPONSE_BYTES = 8 * 1024**2
MAX_RESPONSE_CELLS = 200000
PROOF = "python-integer grouping / SQLite GROUP BY Decimal SUM"
RETAINED_TABLES = frozenset("public." + name for name in (
    "ac_level0", "attitude_level0", "fba_level0", "shk_level0", "ac_level1a",
    "ac_level1b", "ac_cal_level1b", "attitude_level1", "shk_level1", "ac_cal_level1c",
    "ac_level1b_average", "scans_cache", "measurements_cache", "collocations", "process",
    "processed", "in_process", "level0_files", "level0_files_imported", "level0_files_in_process",
))


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def _json_object(raw):
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise PilotUnavailable("Duplicate timeline JSON key")
            result[key] = value
        return result

    def invalid_constant(value):
        raise PilotUnavailable("Nonfinite timeline JSON value")

    result = json.loads(raw, object_pairs_hook=unique_pairs, parse_constant=invalid_constant)
    if not isinstance(result, dict):
        raise PilotUnavailable("Invalid timeline JSON object")
    return result


def _integer(value, minimum=0, maximum=None):
    if type(value) is not int or value < minimum or maximum is not None and value > maximum:
        raise PilotUnavailable("Invalid timeline integer or accounting")
    return value


def _digest(value, rows):
    if not isinstance(value, dict) or value.get("algorithm") != "sha512-row-multiset-sum512/v1" or value.get("rows") != rows:
        raise PilotUnavailable("Invalid timeline accepted table digest")
    _integer(value.get("rows"))
    if not isinstance(value.get("sum_hex"), str) or not re.fullmatch(r"[0-9a-f]{128}", value["sum_hex"]):
        raise PilotUnavailable("Invalid timeline table digest value")


def parse_year(raw):
    if raw is None or raw == "":
        return None
    if not re.fullmatch(r"[0-9]{1,4}", raw) or not 1 <= int(raw) <= 9999:
        abort(400, description="Timeline year must be an integer from 1 to 9999")
    return int(raw)


def utc_year():
    return datetime.now(timezone.utc).year


def load_source_manifest(store):
    """Retain the gate's exact bounded bytes for timeline pinning/accounting."""
    key = PurePosixPath(store.manifest_key).name
    if key != "manifest.json":
        raise PilotUnavailable("Timeline requires the configured full manifest.json")
    try:
        if store.s3:
            response = store.s3.get_object(Bucket=store.bucket, Key=store._remote(key),
                                           ExpectedBucketOwner=store.owner)
            with response["Body"] as stream:
                raw = stream.read(MAX_OBJECT_BYTES + 1)
        else:
            with store._local(key).open("rb") as stream:
                raw = stream.read(MAX_OBJECT_BYTES + 1)
    except FileNotFoundError:
        raise PilotUnavailable("Migration release has not completed validation") from None
    if len(raw) > MAX_OBJECT_BYTES:
        raise PilotUnavailable("Timeline source metadata exceeds object limit")
    return _json_object(raw), raw


class Budget:
    def __init__(self):
        self.references = {}
        self.bytes = 0
        self.max_bytes, self.max_references = MAX_REQUEST_BYTES, MAX_REFERENCES
        self.max_object_bytes = MAX_OBJECT_BYTES

    def restrict(self, limits):
        if not isinstance(limits, dict):
            raise PilotUnavailable("Timeline serving limits are missing")
        self.max_bytes = _integer(limits.get("request_metadata_bytes"), 1, MAX_REQUEST_BYTES)
        self.max_references = _integer(limits.get("request_max_references"), 1, MAX_REFERENCES)
        self.max_object_bytes = _integer(limits.get("max_metadata_bytes"), 1, MAX_OBJECT_BYTES)
        if self.bytes > self.max_bytes or len(self.references) > self.max_references or any(size > self.max_object_bytes for size in self.references.values()):
            raise PilotUnavailable("Timeline request exceeds metadata limit")

    def account(self, namespace, reference):
        size, digest = reference.get("size_bytes"), reference.get("sha256")
        _integer(size, 1, self.max_object_bytes)
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise PilotUnavailable("Invalid timeline object digest")
        identity = (namespace, reference.get("key"), digest)
        if identity in self.references:
            if self.references[identity] != size:
                raise PilotUnavailable("Timeline reference length changed within request")
            return
        self.references[identity] = size
        self.bytes += size
        if len(self.references) > self.max_references or self.bytes > self.max_bytes:
            raise PilotUnavailable("Timeline request exceeds metadata limit")


class TimelineStore:
    """Reuse the configured source's SDK/account; never list or scan Parquet."""

    def __init__(self, source_store, uri, sha256, size_bytes):
        self.source = source_store
        parsed = urlparse(uri)
        if parsed.scheme not in ("", "file", "s3"):
            raise PilotUnavailable("Unsupported timeline location")
        if parsed.scheme == "s3":
            if not source_store.bucket or parsed.netloc != source_store.bucket:
                raise PilotUnavailable("Timeline must use the configured archive bucket")
            self.prefix = str(PurePosixPath(parsed.path.lstrip("/")).parent)
            self.root = None
        else:
            if source_store.bucket:
                raise PilotUnavailable("Timeline must use the configured archive bucket")
            self.root = Path(parsed.path if parsed.scheme == "file" else uri).resolve().parent
            self.prefix = None
        key = PurePosixPath(parsed.path).name
        self.reference = {"key": key, "sha256": sha256, "size_bytes": size_bytes}
        self._key(key)
        Budget().account("timeline", self.reference)
        self.cache = OrderedDict()
        self.cache_bytes = 0
        self.lock = RLock()

    @classmethod
    def from_environment(cls, source_store):
        uri, sha256, size_bytes = (
            os.environ.get("ODIN_MIGRATION_TIMELINE_" + name) for name in ("URI", "SHA256", "SIZE_BYTES")
        )
        if uri is None and sha256 is None and size_bytes is None:
            raise PilotUnavailable("Timeline summary is not configured")
        if not uri or not sha256 or not size_bytes:
            raise PilotUnavailable("Timeline configuration requires URI, SHA256 and SIZE_BYTES")
        try:
            size = int(size_bytes)
        except ValueError:
            raise PilotUnavailable("Invalid timeline configured size") from None
        return cls(source_store, uri, sha256, size)

    @staticmethod
    def _key(key):
        if not isinstance(key, str):
            raise PilotUnavailable("Invalid timeline object reference")
        path = PurePosixPath(key)
        if path.is_absolute() or ":" in key or "\\" in key or len(key.encode()) > 1024 or any(part in ("", ".", "..") for part in key.split("/")):
            raise PilotUnavailable("Invalid timeline object reference")
        return str(path)

    def read(self, reference, budget, source=False):
        key = self._key(reference["key"])
        budget.account("source" if source else "timeline", reference)
        digest, size = reference["sha256"], reference["size_bytes"]
        with self.lock:
            # The full manifest is freshly read by the common request gate.
            # Verify its actual bytes again so a changed root cannot hide behind
            # semantically identical JSON or an old metadata cache entry.
            cached = self.cache.get(digest) if not source else None
            if cached:
                if cached[1] != size:
                    raise PilotUnavailable("Timeline cached object length mismatch")
                self.cache.move_to_end(digest)
                return cached[0]
            try:
                if self.source.s3:
                    assert self.prefix is not None  # Established by the S3 constructor.
                    remote = self.source._remote(key) if source else str(PurePosixPath(self.prefix) / key)
                    response = self.source.s3.get_object(Bucket=self.source.bucket, Key=remote,
                                                         ExpectedBucketOwner=self.source.owner)
                    with response["Body"] as stream:
                        raw = stream.read(size + 1)
                else:
                    path = self.source._local(key) if source else (self.root / key).resolve()
                    if not source and not path.is_relative_to(self.root):
                        raise PilotUnavailable("Timeline object escapes its root")
                    with path.open("rb") as stream:
                        raw = stream.read(size + 1)
            except FileNotFoundError:
                raise PilotUnavailable("Required timeline object is unavailable") from None
            if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
                raise PilotUnavailable("Timeline object integrity check failed")
            result = _json_object(raw)
            if not source:
                while self.cache and self.cache_bytes + size > MAX_CACHE_BYTES:
                    _, (_, removed) = self.cache.popitem(last=False)
                    self.cache_bytes -= removed
                self.cache[digest] = (result, size)
                self.cache_bytes += size
            return result


class Timeline:
    def __init__(self, store, release, source_raw=None):
        if (release.manifest.get("status") != "validated" or set(release.tables) != RETAINED_TABLES
                or any(not isinstance(table, dict) or table.get("validation", {}).get("status") != "passed"
                       for table in release.tables.values())):
            raise PilotUnavailable("Timeline requires all 20 retained tables to pass full-release validation")
        self.store, self.release = store, release
        self.budget = Budget()
        if source_raw is not None:
            self.budget.account("source", {"key": "manifest.json", "size_bytes": len(source_raw),
                                           "sha256": hashlib.sha256(source_raw).hexdigest()})
        self.root = store.read(store.reference, self.budget)
        root = self.root
        if root.get("schema_version") != SCHEMA_VERSION or root.get("status") != "validated":
            raise PilotUnavailable("Timeline summary has not passed validation")
        self.budget.restrict(root.get("limits"))
        proof = root.get("validation", {})
        if proof.get("status") != "passed" or proof.get("source_passes") != 2 or proof.get("independent_aggregation") != PROOF:
            raise PilotUnavailable("Timeline summary lacks independent validation proof")
        source = root.get("source", {})
        manifest = source.get("manifest", {})
        if source.get("table") != TABLE or source.get("release_id") != release.release_id or manifest.get("key") != "manifest.json":
            raise PilotUnavailable("Timeline source release mismatch")
        if source_raw is None:
            actual = store.read(manifest, self.budget, source=True)
        else:
            self.budget.account("source", manifest)
            if len(source_raw) != manifest.get("size_bytes") or hashlib.sha256(source_raw).hexdigest() != manifest.get("sha256"):
                raise PilotUnavailable("Timeline source manifest integrity check failed")
            actual = release.manifest
        if actual != release.manifest:
            raise PilotUnavailable("Timeline source manifest differs from pinned request")
        table = release.tables.get(TABLE, {})
        if table.get("validation", {}).get("status") != "passed" or canonical_json(source.get("cache_index")) != canonical_json(table.get("index")):
            raise PilotUnavailable("Timeline source catalogue mismatch")
        expected_schema = hashlib.sha256(canonical_json(table.get("schema"))).hexdigest()
        if source.get("schema_sha256") != expected_schema:
            raise PilotUnavailable("Timeline source schema mismatch")
        rows = _integer(table.get("rows"))
        accepted = source.get("accepted_table_digest")
        _digest(accepted, rows)
        if accepted != table.get("source_digest") or accepted != table.get("parquet_digest"):
            raise PilotUnavailable("Timeline accepted table digest mismatch")
        self.accounting = root.get("accounting", {})
        a = self.accounting
        if a.get("input_rows") != rows or a.get("table_digest") != accepted:
            raise PilotUnavailable("Timeline accounting differs from accepted table")
        for key in ("input_rows", "dated_rows", "null_date_rows", "nonnull_dated_nscans_rows",
                    "nonnull_null_date_nscans_rows", "null_mode_dated_rows", "input_parquet_objects",
                    "catalogue_metadata_objects", "unit_count"):
            _integer(a.get(key))
        if "input_parquet_bytes" in a:
            _integer(a["input_parquet_bytes"])
        if rows and not a["input_parquet_objects"]:
            raise PilotUnavailable("Timeline input object accounting is empty")
        if a["dated_rows"] + a["null_date_rows"] != rows or a["nonnull_dated_nscans_rows"] > a["dated_rows"] or a["nonnull_null_date_nscans_rows"] > a["null_date_rows"] or a["null_mode_dated_rows"] > a["dated_rows"]:
            raise PilotUnavailable("Timeline row accounting mismatch")
        if not isinstance(a.get("parquet_references_sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", a["parquet_references_sha256"]):
            raise PilotUnavailable("Timeline input object proof is missing")
        self.annual = self._members(root.get("annual"))
        self.monthly = self._members(root.get("monthly"))
        if self.annual.keys() != self.monthly.keys():
            raise PilotUnavailable("Timeline annual/monthly membership mismatch")
        if {ref["key"] for ref in self.annual.values()} & {ref["key"] for ref in self.monthly.values()}:
            raise PilotUnavailable("Timeline annual/monthly objects overlap")
        if sum(ref["group_count"] for ref in self.annual.values()) > a["dated_rows"] or sum(ref["group_count"] for ref in self.monthly.values()) > a["dated_rows"]:
            raise PilotUnavailable("Timeline declared groups exceed dated rows")
        if any(not ref["group_count"] <= self.monthly[year]["group_count"] <= ref["group_count"] * 12
               for year, ref in self.annual.items()):
            raise PilotUnavailable("Timeline monthly membership exceeds annual bounds")
        if a["dated_rows"]:
            try:
                lower, upper = date.fromisoformat(a["date_min"]), date.fromisoformat(a["date_max"])
            except (TypeError, ValueError, KeyError):
                raise PilotUnavailable("Timeline date accounting is invalid") from None
            if lower > upper or min(self.annual, default=0) != lower.year or max(self.annual, default=0) != upper.year:
                raise PilotUnavailable("Timeline year membership differs from date bounds")
            if a["date_min"] != table["index"].get("min", {}).get("date") or a["date_max"] != table["index"].get("max", {}).get("date"):
                raise PilotUnavailable("Timeline dates differ from source catalogue")
        elif self.annual or a.get("date_min") is not None or a.get("date_max") is not None:
            raise PilotUnavailable("Empty timeline has dated members")
        self.source_sha256 = manifest["sha256"]

    @staticmethod
    def _members(references):
        if not isinstance(references, list) or len(references) > 9999:
            raise PilotUnavailable("Timeline membership exceeds bounds")
        result, keys = {}, set()
        previous = 0
        for ref in references:
            if not isinstance(ref, dict):
                raise PilotUnavailable("Invalid timeline member")
            year = _integer(ref.get("year"), 1, 9999)
            _integer(ref.get("group_count"), 1)
            TimelineStore._key(ref.get("key"))
            Budget().account("timeline", ref)
            if year <= previous or ref["key"] in keys:
                raise PilotUnavailable("Duplicate or unsorted timeline member")
            result[year] = ref
            keys.add(ref["key"])
            previous = year
        return result

    def _groups(self, references, monthly=False):
        result = {}
        rows = nonnull = null_modes = 0
        for year, ref in references.items():
            obj = self.store.read(ref, self.budget)
            if obj.get("schema_version") != SCHEMA_VERSION or obj.get("source_manifest_sha256") != self.source_sha256 or obj.get("source_release_id") != self.release.release_id or _integer(obj.get("year"), 1, 9999) != year:
                raise PilotUnavailable("Timeline member identity mismatch")
            groups = obj.get("groups")
            if not isinstance(groups, list) or len(groups) != ref["group_count"]:
                raise PilotUnavailable("Timeline member group count mismatch")
            for group in groups:
                required = {"year", "freqmode", "row_count", "nonnull_nscans_count", "sum_decimal"}
                if not isinstance(group, dict) or not required <= group.keys() or _integer(group.get("year"), 1, 9999) != year or not monthly and "month" in group:
                    raise PilotUnavailable("Timeline group year mismatch")
                mode = group.get("freqmode")
                if mode is not None and (type(mode) is not int or not -(1 << 63) <= mode < (1 << 63)):
                    raise PilotUnavailable("Timeline frequency mode must be integer or NULL")
                month = _integer(group.get("month"), 1, 12) if monthly else None
                count = _integer(group.get("row_count"), 1, self.accounting["dated_rows"])
                valid = _integer(group.get("nonnull_nscans_count"), 0, count)
                text = group.get("sum_decimal")
                if valid:
                    if not isinstance(text, str) or not re.fullmatch(r"-?(0|[1-9][0-9]*)", text):
                        raise PilotUnavailable("Timeline SUM must be an exact signed decimal")
                    value = int(text)
                elif text is None:
                    value = None
                else:
                    raise PilotUnavailable("Timeline all-NULL SUM must be NULL")
                key = (year, month, mode)
                if key in result:
                    raise PilotUnavailable("Duplicate timeline group")
                result[key] = (count, valid, value)
                rows += count
                nonnull += valid
                null_modes += count if mode is None else 0
        if rows > self.accounting["dated_rows"] or nonnull > self.accounting["nonnull_dated_nscans_rows"] or null_modes > self.accounting["null_mode_dated_rows"]:
            raise PilotUnavailable("Timeline selected group accounting mismatch")
        return result

    def render(self, year=None):
        if year is None:
            periods = list(range(2001, utc_year() + 1))
            eligible = set(periods)
            selected = {year: ref for year, ref in self.annual.items() if year in eligible}
            groups = self._groups(selected)
            if selected.keys() == self.annual.keys():
                self._check_total(groups)
            data = self._series(groups, periods, monthly=False)
            return {"Data": data, "Years": periods}
        _integer(year, 1, 9999)
        annual = self._groups({year: self.annual[year]}) if year in self.annual else {}
        monthly = self._groups({year: self.monthly[year]}, monthly=True) if year in self.monthly else {}
        combined = {}
        for (y, month, mode), (rows, nonnull, value) in monthly.items():
            key = (y, None, mode)
            previous = combined.get(key, (0, 0, None))
            combined[key] = (previous[0] + rows, previous[1] + nonnull,
                             (previous[2] or 0) + (value or 0) if previous[1] + nonnull else None)
        if combined != annual:
            raise PilotUnavailable("Timeline monthly groups differ from annual summary")
        periods = list(range(1, 13))
        return {"Data": self._series(monthly, periods, monthly=True), "Months": periods, "Year": year}

    def _check_total(self, groups):
        rows = sum(value[0] for value in groups.values())
        nonnull = sum(value[1] for value in groups.values())
        null_modes = sum(value[0] for key, value in groups.items() if key[2] is None)
        if (rows, nonnull, null_modes) != (self.accounting["dated_rows"], self.accounting["nonnull_dated_nscans_rows"], self.accounting["null_mode_dated_rows"]):
            raise PilotUnavailable("Timeline complete annual accounting mismatch")

    @staticmethod
    def _series(groups, periods, monthly):
        modes = sorted({key[2] for key in groups}, key=lambda mode: (mode is None, mode or 0))
        if len(modes) * len(periods) > MAX_RESPONSE_CELLS:
            raise PilotUnavailable("Timeline response exceeds expansion limit")
        values = {(key[1 if monthly else 0], key[2]): value[2] for key, value in groups.items()}
        return {"null" if mode is None else str(mode):
                [[period, values.get((period, mode), 0)]
                 for period in periods] for mode in modes}


def register_route(app, prefix, source_store, timeline_store=None):
    state = {"store": timeline_store}

    @app.get(prefix + PATH)
    def timeline():
        if state["store"] is None:
            state["store"] = TimelineStore.from_environment(source_store)
        summary = Timeline(state["store"], g.release, source_raw=g.timeline_manifest_raw)
        body = app.json.dumps(summary.render(g.timeline_year)) + "\n"
        if len(body.encode("utf-8")) > MAX_RESPONSE_BYTES:
            raise PilotUnavailable("Timeline serialized response exceeds byte limit")
        response = app.response_class(body, mimetype="application/json")
        response.headers["X-Odin-Timeline-SHA256"] = state["store"].reference["sha256"]
        response.headers["X-Odin-Source-Manifest-SHA256"] = summary.source_sha256
        return response

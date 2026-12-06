"""Lazy authenticated catalogue traversal over the complete frozen archive."""

import base64
import hashlib
import json
import os
import re
from collections import OrderedDict
from contextlib import contextmanager
from threading import RLock

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from odinapi.pilot.reader import ObjectStore, PilotUnavailable, Release, _overlaps

SCHEMA_VERSION = "odin.pg-parquet-full/v1"
FANOUT = 64


class FullStore(ObjectStore):
    """The full release shares the bounded SDK but uses its own local caches."""

    def __init__(self, manifest_uri, cache_dir=None):
        cache_dir = cache_dir or os.environ.get("ODIN_MIGRATION_CACHE_DIR", "/tmp/odin-migration-cache")
        super().__init__(manifest_uri, cache_dir, config_prefix="ODIN_MIGRATION")
        self.lock = RLock()
        self.max_cache_files = int(os.environ.get("ODIN_MIGRATION_MAX_CACHE_FILES", 4096))
        self.max_metadata_bytes = int(os.environ.get("ODIN_MIGRATION_METADATA_CACHE_BYTES", 64 * 1024**2))
        self._metadata = OrderedDict()
        self._metadata_bytes = 0
        paths = list(self.cache.glob("*.parquet"))
        if len(paths) > self.max_cache_files:
            raise PilotUnavailable("Migration cache file capacity exceeded")
        self._files = OrderedDict((path, path.stat().st_size) for path in sorted(paths, key=lambda path: path.stat().st_mtime))
        self._file_bytes = sum(self._files.values())
        self._leases = {}

    def read_json(self, key, optional=False, schema_version=SCHEMA_VERSION):
        if schema_version != SCHEMA_VERSION:
            raise PilotUnavailable("Unsupported migration metadata schema")
        return super().read_json(key, optional, schema_version=schema_version)

    def read_reference(self, reference, release_id, table):
        key = self._key(reference["key"])
        expected, size = reference["sha256"], reference["size_bytes"]
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise PilotUnavailable("Invalid migration metadata digest")
        if not isinstance(size, int) or not 0 < size <= 8 * 1024**2:
            raise PilotUnavailable("Migration metadata exceeds object limit")
        with self.lock:
            cached = self._metadata.get(expected)
            if cached:
                if cached[1] != size:
                    raise PilotUnavailable("Migration catalogue length mismatch")
                self._metadata.move_to_end(expected)
                result = cached[0]
            else:
                try:
                    if self.s3:
                        response = self.s3.get_object(Bucket=self.bucket, Key=self._remote(key), ExpectedBucketOwner=self.owner)
                        with response["Body"] as stream:
                            raw = stream.read(size + 1)
                    else:
                        with self._local(key).open("rb") as stream:
                            raw = stream.read(size + 1)
                except FileNotFoundError:
                    raise PilotUnavailable("Required migration catalogue object is unavailable") from None
                if len(raw) != size or hashlib.sha256(raw).hexdigest() != expected:
                    raise PilotUnavailable("Migration catalogue integrity check failed")
                result = json.loads(raw)
                while self._metadata and self._metadata_bytes + size > self.max_metadata_bytes:
                    _, (_, removed) = self._metadata.popitem(last=False)
                    self._metadata_bytes -= removed
                if size <= self.max_metadata_bytes:
                    self._metadata[expected] = (result, size)
                    self._metadata_bytes += size
        if not isinstance(result, dict) or result.get("schema_version") != SCHEMA_VERSION or result.get("release_id") != release_id or result.get("table") != table:
            raise PilotUnavailable("Migration catalogue identity mismatch")
        return result

    @contextmanager
    def parquet(self, descriptor):
        if not re.fullmatch(r"[0-9a-f]{64}", descriptor["sha256"]) or not 0 <= descriptor["size_bytes"] <= self.max_file_bytes:
            raise PilotUnavailable("Invalid migration object digest or file size")
        path = self.cache / (descriptor["sha256"] + ".parquet")
        with self.lock:
            if not path.exists():
                while self._file_bytes + descriptor["size_bytes"] > self.max_cache_bytes or len(self._files) >= self.max_cache_files:
                    victim = next((candidate for candidate in self._files if not self._leases.get(candidate)), None)
                    if victim is None:
                        raise PilotUnavailable("Migration cache capacity exceeded by active readers")
                    self._file_bytes -= self._files.pop(victim)
                    victim.unlink(missing_ok=True)
            path = super().verified_file(descriptor)
            if path not in self._files:
                self._files[path] = descriptor["size_bytes"]
                self._file_bytes += descriptor["size_bytes"]
            self._files.move_to_end(path)
            self._leases[path] = self._leases.get(path, 0) + 1
        try:
            with pq.ParquetFile(path) as parquet:
                yield parquet
        finally:
            with self.lock:
                self._leases[path] -= 1
                if not self._leases[path]:
                    del self._leases[path]


class FullRelease(Release):
    def __init__(self, store, manifest):
        if manifest.get("schema_version") != SCHEMA_VERSION:
            raise PilotUnavailable("Unsupported full migration schema")
        super().__init__(store, manifest)
        self._set_request_limits()

    def _set_request_limits(self):
        self.decoded_bytes = 0
        self.max_read_bytes = int(os.environ.get("ODIN_MIGRATION_MAX_READ_BYTES", 512 * 1024**2))
        self.max_nodes = int(os.environ.get("ODIN_MIGRATION_MAX_METADATA_OBJECTS", 1024))
        self.max_metadata_bytes = int(os.environ.get("ODIN_MIGRATION_MAX_METADATA_BYTES", 16 * 1024**2))
        self.max_files = int(os.environ.get("ODIN_MIGRATION_MAX_REQUEST_FILES", 1024))
        self.max_file_bytes = int(os.environ.get("ODIN_MIGRATION_MAX_REQUEST_FILE_BYTES", 512 * 1024**2))
        self.visited = set()
        self.metadata_bytes = 0
        self.files_seen = set()
        self.file_bytes = 0

    def _check_entry(self, entry):
        if entry is None or entry.get("validation", {}).get("status") != "passed":
            raise PilotUnavailable("Required migration table is not validated")

    def _check_unit(self, unit):
        if unit.get("validation", {}).get("status") != "passed":
            raise PilotUnavailable("Migration unit has not passed validation")

    def _reference(self, ref, table):
        identity = ref["sha256"]
        if identity not in self.visited:
            self.visited.add(identity)
            self.metadata_bytes += ref["size_bytes"]
            if len(self.visited) > self.max_nodes or self.metadata_bytes > self.max_metadata_bytes:
                raise PilotUnavailable("Migration request exceeds catalogue limit")
        return self.store.read_reference(ref, self.release_id, table)

    @staticmethod
    def _matches(ref, filters, locator_columns):
        if ref.get("rows") == 0 or not _overlaps(ref, filters):
            return False
        # Full/v1 declares complete bounds for every stored nonnull locator.
        # Both bounds absent for a declared column means the subtree is all NULL.
        for column in set(filters) & set(locator_columns):
            low, high = ref.get("min", {}).get(column), ref.get("max", {}).get(column)
            if low is None and high is None:
                return False
            if low is None or high is None:
                raise PilotUnavailable("Incomplete migration locator bounds")
        return True

    def _units(self, ref, table, filters, locator_columns, ancestors=()):
        if not self._matches(ref, filters, locator_columns):
            return
        identity = ref["sha256"]
        if identity in ancestors or len(ancestors) > 16:
            raise PilotUnavailable("Migration catalogue cycle or depth limit")
        node = self._reference(ref, table)
        kind = node.get("kind")
        entries = node.get("children") if kind == "branch" else node.get("units") if kind == "leaf" else None
        if not isinstance(entries, list) or len(entries) > FANOUT:
            raise PilotUnavailable("Invalid migration catalogue fanout")
        if any(not isinstance(entry.get("rows"), int) or entry["rows"] < 0 for entry in entries) or sum(entry["rows"] for entry in entries) != ref.get("rows"):
            raise PilotUnavailable("Migration catalogue row coverage mismatch")
        if len({entry["sha256"] for entry in entries}) != len(entries):
            raise PilotUnavailable("Duplicate migration catalogue reference")
        for entry in entries:
            if not self._matches(entry, filters, locator_columns):
                continue
            if kind == "branch":
                yield from self._units(entry, table, filters, locator_columns, ancestors + (identity,))
            else:
                unit = self._reference(entry, table)
                self._check_unit(unit)
                if unit.get("rows") != entry["rows"]:
                    raise PilotUnavailable("Migration unit row coverage mismatch")
                if not isinstance(unit.get("files"), list) or sum(file["rows"] for file in unit["files"]) != unit.get("rows"):
                    raise PilotUnavailable("Migration unit file coverage mismatch")
                yield unit

    def read_table(self, name, filters=None):
        table_name = "public." + name
        entry = self.tables.get(table_name)
        self._check_entry(entry)
        encoded = entry.get("schema", {}).get("arrow_schema_base64")
        if not encoded or not entry.get("index"):
            raise PilotUnavailable("Migration table lacks schema or locator index")
        schema = pa.ipc.read_schema(pa.BufferReader(base64.b64decode(encoded)))
        locator_columns = entry.get("locator_columns")
        if not isinstance(locator_columns, list) or set(locator_columns) != set(schema.names) & {"stw", "calstw", "scanid", "date"}:
            raise PilotUnavailable("Migration table lacks complete locator declaration")
        filters = filters or {}
        pieces = []
        units_seen = set()
        if entry["rows"] != entry["index"].get("rows"):
            raise PilotUnavailable("Migration table index coverage mismatch")
        for unit in self._units(entry["index"], table_name, filters, locator_columns):
            unit_id = unit.get("unit", {}).get("id")
            if not isinstance(unit_id, str) or unit_id in units_seen:
                raise PilotUnavailable("Duplicate migration unit")
            units_seen.add(unit_id)
            for file in unit["files"]:
                if not self._matches(file, filters, locator_columns):
                    continue
                groups = file.get("row_groups")
                if not groups or sorted(group["index"] for group in groups) != list(range(len(groups))):
                    raise PilotUnavailable("Migration row-group manifest is incomplete")
                indices = [group["index"] for group in groups if self._matches(group, filters, locator_columns)]
                if not indices:
                    continue
                if file["sha256"] not in self.files_seen:
                    self.files_seen.add(file["sha256"])
                    self.file_bytes += file["size_bytes"]
                    if len(self.files_seen) > self.max_files or self.file_bytes > self.max_file_bytes:
                        raise PilotUnavailable("Migration request exceeds file limit")
                with self.store.parquet(file) as parquet:
                    if not parquet.schema_arrow.equals(schema, check_metadata=False):
                        raise PilotUnavailable("Migration object schema mismatch")
                    if len(groups) != parquet.num_row_groups or sum(group["rows"] for group in groups) != file["rows"]:
                        raise PilotUnavailable("Migration row-group manifest is incomplete")
                    self.decoded_bytes += sum(parquet.metadata.row_group(i).total_byte_size for i in indices)
                    if self.decoded_bytes > self.max_read_bytes:
                        raise PilotUnavailable("Migration request exceeds decoded-data limit")
                    if indices:
                        pieces.append(parquet.read_row_groups(indices))
        table = pa.concat_tables(pieces) if pieces else pa.Table.from_batches([], schema=schema)
        for field, (lower, upper) in filters.items():
            if field in table.column_names:
                # PyArrow registers these compute kernels at import time.
                table = table.filter(pc.and_(pc.greater_equal(table[field], lower), pc.less_equal(table[field], upper)))  # ty: ignore[unresolved-attribute]
        if name == "ac_cal_level1c":
            for field in ("ssb_fq", "altitude_range", "hotload_range"):
                bounds, dimensions = f"_pg_{field}_lower_bounds", f"_pg_{field}_dimensions"
                if bounds in table.column_names:
                    table = table.filter(pa.array([value == [1] if value is not None else False for value in table[bounds].to_pylist()], type=pa.bool_()))
                if dimensions in table.column_names:
                    table = table.filter(pa.array([len(value) == 1 if value is not None else False for value in table[dimensions].to_pylist()], type=pa.bool_()))
        return table.select([column for column in table.column_names if not column.startswith("_pg_")])

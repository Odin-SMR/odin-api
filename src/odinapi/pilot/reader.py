"""Read only committed, bounded pilot objects; never connect to PostgreSQL."""

import ast
import base64
import hashlib
import json
import os
import re
import tempfile
from fractions import Fraction
from pathlib import Path, PurePosixPath
from threading import Lock
from urllib.parse import urlparse

import boto3
import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from boto3.s3.transfer import TransferConfig
from botocore.config import Config

SCHEMA_VERSION = "odin.pg-parquet-pilot/v1"


def postgres_float32(value):
    """PG15 shortest float4 text parsed as a Python double by psycopg2.

    Preserve native Arrow/PG bits for SQL and archival validation. PostgreSQL
    float4out uses shortest decimal output at extra_float_digits > 0 and avoids
    exact midpoint strings; see PostgreSQL 15 Numeric Types, section 8.1.3.
    """
    if value is None:
        return None
    native = np.float32(value)
    if not np.isfinite(native):
        return float(native)
    text = np.format_float_scientific(native, unique=True, trim="-")
    # Dragon4 and PG's Ryu normally choose the same shortest decimal. PG avoids
    # exact midpoints for readers that do not implement round-to-even correctly.
    with np.errstate(over="ignore", under="ignore"):
        previous = float(np.nextafter(native, np.float32(-np.inf)))
        following = float(np.nextafter(native, np.float32(np.inf)))
    if np.isfinite(previous) and np.isfinite(following):
        boundaries = {(Fraction(previous) + Fraction(float(native))) / 2,
                      (Fraction(following) + Fraction(float(native))) / 2}
        if Fraction(text) in boundaries:
            for precision in range(1, 10):
                candidate = format(float(native), f".{precision}g")
                if np.float32(float(candidate)) == native and Fraction(candidate) not in boundaries:
                    text = candidate
                    break
    return float(text)


def postgres_value(value, dtype):
    if dtype == "FLOAT":
        return postgres_float32(value)
    if dtype.endswith("[]") and value is not None:
        return [postgres_value(item, dtype[:-2]) for item in value]
    return value


class PilotUnavailable(RuntimeError):
    """Missing/incomplete/corrupt storage is an operational failure."""


class ObjectStore:
    def __init__(self, manifest_uri, cache_dir=None, config_prefix="ODIN_PILOT"):
        self.uri = manifest_uri
        parsed = urlparse(manifest_uri)
        self.bucket = parsed.netloc if parsed.scheme == "s3" else None
        if parsed.scheme not in ("", "file", "s3"):
            raise PilotUnavailable("Unsupported pilot manifest location")
        self.manifest_key = parsed.path.lstrip("/") if self.bucket else Path(parsed.path).name
        self.prefix = str(PurePosixPath(self.manifest_key).parent)
        self.root = Path(parsed.path if parsed.scheme == "file" else manifest_uri).resolve().parent
        self.cache = Path(cache_dir or os.environ.get(config_prefix + "_CACHE_DIR", "/tmp/odin-pilot-cache"))
        self.cache.mkdir(parents=True, exist_ok=True)
        self.max_file_bytes = int(os.environ.get(config_prefix + "_MAX_FILE_BYTES", 512 * 1024**2))
        self.max_cache_bytes = int(os.environ.get(config_prefix + "_MAX_CACHE_BYTES", 4 * 1024**3))
        self.owner = os.environ.get(config_prefix + "_EXPECTED_ACCOUNT", "991049544436")
        self.lock = Lock()
        self.s3 = None
        if self.bucket:
            region = os.environ.get(config_prefix + "_REGION")
            if not region:
                raise PilotUnavailable(config_prefix + "_REGION is required for S3")
            session = boto3.Session(
                profile_name=os.environ.get(config_prefix + "_AWS_PROFILE"), region_name=region
            )
            self.s3 = session.client("s3", config=Config(
                retries={"total_max_attempts": 3, "mode": "standard"},
                connect_timeout=5, read_timeout=30, max_pool_connections=8,
            ))

    def _key(self, key):
        path = PurePosixPath(key)
        if path.is_absolute() or ".." in path.parts or ":" in key or not path.parts:
            raise PilotUnavailable("Invalid pilot object reference")
        return str(path)

    def _remote(self, key):
        return str(PurePosixPath(self.prefix) / self._key(key))

    def _local(self, key):
        path = (self.root / self._key(key)).resolve()
        if not path.is_relative_to(self.root):
            raise PilotUnavailable("Object reference escapes pilot release")
        return path

    def read_json(self, key, optional=False, schema_version=SCHEMA_VERSION):
        key = self._key(key)
        try:
            if self.s3:
                try:
                    response = self.s3.get_object(
                        Bucket=self.bucket, Key=self._remote(key),
                        ExpectedBucketOwner=self.owner,
                    )
                except self.s3.exceptions.NoSuchKey:
                    if optional:
                        return None
                    raise PilotUnavailable("Pilot manifest is not available") from None
                with response["Body"] as body:
                    raw = body.read(8 * 1024**2 + 1)
            else:
                with self._local(key).open("rb") as stream:
                    raw = stream.read(8 * 1024**2 + 1)
        except FileNotFoundError:
            if optional:
                return None
            raise PilotUnavailable("Pilot manifest is not available") from None
        if len(raw) > 8 * 1024**2:
            raise PilotUnavailable("Pilot metadata exceeds reader limit")
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("schema_version") != schema_version:
            raise PilotUnavailable("Unsupported pilot metadata schema")
        return data

    def load_metadata(self):
        # Every request resolves one manifest; Release retains that exact object.
        manifest = self.read_json(PurePosixPath(self.manifest_key).name, optional=True)
        progress = None
        if manifest is None or manifest.get("status") != "validated":
            progress = self.read_json("progress.json", optional=True)
        return manifest, progress

    @staticmethod
    def _verify_file(path, descriptor):
        if path.stat().st_size != descriptor["size_bytes"]:
            raise PilotUnavailable("Pilot object length mismatch")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024**2), b""):
                digest.update(chunk)
        if digest.hexdigest() != descriptor["sha256"]:
            raise PilotUnavailable("Pilot object integrity check failed")
        if pq.ParquetFile(path).metadata.num_rows != descriptor["rows"]:
            raise PilotUnavailable("Pilot object row count mismatch")

    def verified_file(self, descriptor):
        key = self._key(descriptor["key"])
        expected = descriptor["sha256"]
        size = descriptor["size_bytes"]
        if not re.fullmatch(r"[0-9a-f]{64}", expected) or not 0 <= size <= self.max_file_bytes:
            raise PilotUnavailable("Invalid object digest or file size")
        path = self.cache / f"{expected}.parquet"
        with self.lock:
            if path.exists():
                self._verify_file(path, descriptor)
                return path
            if sum(p.stat().st_size for p in self.cache.glob("*.parquet")) + size > self.max_cache_bytes:
                raise PilotUnavailable("Pilot cache capacity exceeded")
            with tempfile.NamedTemporaryFile(dir=self.cache, suffix=".partial", delete=False) as tmp:
                temp_path = Path(tmp.name)
            try:
                if self.s3:
                    assert self.bucket is not None  # The client is only created for S3 URIs.
                    remote_key = self._remote(key)
                    info = self.s3.head_object(Bucket=self.bucket, Key=remote_key, ExpectedBucketOwner=self.owner)
                    if info["ContentLength"] != size:
                        raise PilotUnavailable("Pilot object length mismatch")
                    self.s3.download_file(
                        self.bucket, remote_key, str(temp_path),
                        ExtraArgs={"ExpectedBucketOwner": self.owner},
                        Config=TransferConfig(max_concurrency=2),
                    )
                else:
                    with self._local(key).open("rb") as source, temp_path.open("wb") as dest:
                        while chunk := source.read(1024**2):
                            if dest.tell() + len(chunk) > size:
                                raise PilotUnavailable("Pilot object length mismatch")
                            dest.write(chunk)
                self._verify_file(temp_path, descriptor)
                temp_path.replace(path)
            finally:
                temp_path.unlink(missing_ok=True)
        return path


def _overlaps(stats, filters):
    """Use only declared statistics; missing statistics never exclude rows."""
    for name, (lower, upper) in filters.items():
        low = stats.get("min", {}).get(name)
        high = stats.get("max", {}).get(name)
        if isinstance(lower, str) or isinstance(low, str):
            lower, upper = str(lower), str(upper)
        if low is not None and high is not None and (high < lower or low > upper):
            return False
    return True


class Release:
    def __init__(self, store, manifest):
        self.store = store
        self.manifest = manifest
        if manifest.get("status") != "validated" or not manifest.get("release_id"):
            raise PilotUnavailable("Pilot release has not completed validation")
        self.release_id = manifest["release_id"]
        self.tables = manifest.get("tables", {})
        self.decoded_bytes = 0
        self.max_read_bytes = int(os.environ.get("ODIN_PILOT_MAX_READ_BYTES", 512 * 1024**2))

    def read_table(self, name, filters=None):
        entry = self.tables.get(f"public.{name}")
        if entry is None or entry.get("validation", {}).get("status") != "passed":
            raise PilotUnavailable(f"Required pilot table {name} is not validated")
        schema_bytes = entry.get("schema", {}).get("arrow_schema_base64")
        schema = pa.ipc.read_schema(pa.BufferReader(base64.b64decode(schema_bytes))) if schema_bytes else None
        filters = filters or {}
        pieces = []
        for file in entry.get("files", []):
            if not _overlaps(file, filters):
                continue
            parquet = pq.ParquetFile(self.store.verified_file(file))
            if schema is None:
                schema = parquet.schema_arrow
            if not parquet.schema_arrow.equals(schema, check_metadata=False):
                raise PilotUnavailable("Pilot object schema mismatch")
            groups = file.get("row_groups")
            if groups and sorted(g["index"] for g in groups) != list(range(parquet.num_row_groups)):
                raise PilotUnavailable("Pilot row-group manifest is incomplete")
            indices = [g["index"] for g in groups if _overlaps(g, filters)] if groups else list(range(parquet.num_row_groups))
            if indices:
                self.decoded_bytes += sum(parquet.metadata.row_group(i).total_byte_size for i in indices)
                if self.decoded_bytes > self.max_read_bytes:
                    raise PilotUnavailable("Pilot request exceeds decoded-data limit")
                pieces.append(parquet.read_row_groups(indices))
        if schema is None:
            raise PilotUnavailable(f"Pilot table {name} lacks an explicit Arrow schema")
        table = pa.concat_tables(pieces) if pieces else pa.Table.from_batches([], schema=schema)
        for field, (lower, upper) in filters.items():
            if field in table.column_names:
                # PyArrow registers these compute kernels at import time.
                table = table.filter(pc.and_(pc.greater_equal(table[field], lower), pc.less_equal(table[field], upper)))  # ty: ignore[unresolved-attribute]
        if name == "ac_cal_level1c":
            # PG array equality includes dimensions/lower bounds. Every legacy
            # binding here is a one-dimensional literal with lower bound 1.
            for field in ("ssb_fq", "altitude_range", "hotload_range"):
                bounds = f"_pg_{field}_lower_bounds"
                dimensions = f"_pg_{field}_dimensions"
                if bounds in table.column_names:
                    mask = [value == [1] if value is not None else False for value in table[bounds].to_pylist()]
                    table = table.filter(pa.array(mask, type=pa.bool_()))
                if dimensions in table.column_names:
                    mask = [len(value) == 1 if value is not None else False for value in table[dimensions].to_pylist()]
                    table = table.filter(pa.array(mask, type=pa.bool_()))
        # Preservation companions remain in Parquet, outside scientific joins.
        return table.select([c for c in table.column_names if not c.startswith("_pg_")])


class Row(dict):
    def __getattr__(self, name):
        return self[name]

    def _asdict(self):
        return dict(self)


class Result(list):
    def all(self):
        return self


class QueryExecutor:
    """A request-owned SQL connection over located Arrow tables only."""
    def __init__(self, release):
        self.release = release
        self.con = duckdb.connect()
        self.con.execute("SET threads=1")
        self.con.execute("SET memory_limit='512MB'")

    def close(self):
        self.con.close()

    def _register(self, name, filters):
        table = self.release.read_table(name, filters)
        self.con.register(name, table)
        return table

    def __call__(self, statement, params):
        sql = str(statement)
        names = set(re.findall(r"\b(?:from|join)\s+(\w+)", sql, re.IGNORECASE))
        if ("ac_level1b" in names or "ac_cal_level1b" in names) and "c" in params:
            primary = "ac_level1b" if "ac_level1b" in names else "ac_cal_level1b"
            key = "calstw" if primary == "ac_level1b" else "stw"
            primary_filters = {key: (params["c"], params["c"]), "backend": (params["b"], params["b"]), "freqmode": (params["f"], params["f"]), "version": (8, 8)}
            rows = self._register(primary, primary_filters)
            stws = rows["stw"].to_pylist()
            lower, upper = (min(stws), max(stws)) if stws else (0, -1)
            for name in names - {primary}:
                self._register(name, {"stw": (lower, upper), "backend": (params["b"], params["b"])})
        elif "ac_level0" in names:
            # The original reference query intentionally includes BOTH backends.
            for name in names:
                offset = params["so"] if name == "fba_level0" else 0
                self._register(name, {"stw": (params["s1"] + offset, params["s2"] + offset)})
        else:
            for name in names:
                filters = {}
                if name == "ac_cal_level1c":
                    filters = {"freqmode": (params["f"], params["f"]), "version": (params["v"], params["v"]), "intmode": (params["i"], params["i"])}
                elif name in ("scans_cache", "measurements_cache"):
                    if "d" in params:
                        filters["date"] = (params["d"], params["d"])
                    elif "date1" in params:
                        filters["date"] = (params["date1"], params.get("date2", params["date1"]))
                    if name == "scans_cache" and "s" in params:
                        filters["scanid"] = (params["s"], params["s"])
                    for parameter, field in (("b", "backend"), ("f", "freqmode")):
                        if parameter in params:
                            filters[field] = (params[parameter], params[parameter])
                elif name == "ac_cal_level1b" and "s1" in params:
                    filters = {"stw": (params["s1"], params["s2"]),
                               "backend": (params["b"], params["b"]),
                               "freqmode": (params["f"], params["f"])}
                self._register(name, filters)
        bindings = dict(params)
        sql = re.sub(r":(\w+)", r"$\1", sql)
        if "ac_cal_level1c" in names:
            # PG coerces brace-form bindings to the array column's exact type.
            types = {r[0]: r[1] for r in self.con.execute("DESCRIBE ac_cal_level1c").fetchall()}
            for parameter, column in (("s", "ssb_fq"), ("a", "altitude_range"), ("h", "hotload_range")):
                value = bindings[parameter]
                if isinstance(value, str):
                    bindings[parameter] = ast.literal_eval(value.replace("{", "[").replace("}", "]"))
                sql = sql.replace("$" + parameter, "CAST($" + parameter + f" AS {types[column]})")
        cursor = self.con.execute(sql, bindings)
        description = cursor.description
        if description is None:
            raise PilotUnavailable("Archive query returned no result schema")
        columns = [d[0] for d in description]
        types = [str(d[1]) for d in description]
        return Result(Row(zip(columns, (postgres_value(value, dtype) for value, dtype in zip(row, types))))
                      for row in cursor.fetchall())

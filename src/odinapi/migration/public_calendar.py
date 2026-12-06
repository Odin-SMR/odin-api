"""Read the frozen measurements_cache calendar, independently of the science archive."""

from datetime import date
from functools import lru_cache
import hashlib
import json
import os
import re

import boto3
from botocore.config import Config
import pyarrow as pa

from odinapi.pilot.reader import PilotUnavailable


MAX_BYTES = 8 * 1024**2
SCHEMA = pa.schema(
    [
        ("date", pa.date32()),
        ("backend", pa.string()),
        ("freqmode", pa.int32()),
        ("nscans", pa.int64()),
    ]
)


class PublicCalendar:
    def __init__(self, client, bucket, prefix, release_id, digest):
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("Invalid calendar manifest SHA256")
        self.client, self.bucket, self.prefix = client, bucket, prefix.rstrip("/")
        self.release_id, self.digest = release_id, digest
        self.owner = os.environ.get("ODIN_MIGRATION_EXPECTED_ACCOUNT", "991049544436")

    @classmethod
    def from_env(cls):
        values = [
            os.environ.get("ODIN_CALENDAR_" + key)
            for key in ("BUCKET", "PREFIX", "RELEASE", "MANIFEST_SHA256")
        ]
        if not any(values):
            return None
        if not all(values):
            raise ValueError("Incomplete calendar configuration")
        region = os.environ.get("ODIN_MIGRATION_REGION") or os.environ.get(
            "ODIN_PILOT_REGION"
        )
        if not region:
            raise ValueError("Missing calendar region")
        client = boto3.client(
            "s3",
            region_name=region,
            config=Config(
                retries={"total_max_attempts": 3}, connect_timeout=5, read_timeout=30
            ),
        )
        return cls(client, *values)

    def _read_json(self, key, digest, size=None):
        response = self.client.get_object(
            Bucket=self.bucket,
            Key=f"{self.prefix}/{key}",
            ExpectedBucketOwner=self.owner,
        )
        with response["Body"] as stream:
            raw = stream.read((size if size is not None else MAX_BYTES) + 1)
        if (
            len(raw) > MAX_BYTES
            or (size is not None and len(raw) != size)
            or hashlib.sha256(raw).hexdigest() != digest
        ):
            raise PilotUnavailable("Calendar object failed verification")
        try:
            doc = json.loads(raw)
        except (ValueError, UnicodeError) as error:
            raise PilotUnavailable("Invalid calendar JSON") from error
        if not isinstance(doc, dict):
            raise PilotUnavailable("Invalid calendar JSON object")
        return doc

    @lru_cache(maxsize=1)
    def references(self):
        manifest = self._read_json("manifest.json", self.digest)
        if (
            manifest.get("schema_version") != "odin.l1-statistics-snapshot/v1"
            or manifest.get("release_id") != self.release_id
        ):
            raise PilotUnavailable("Unexpected calendar release or schema")
        refs = manifest.get("calendar")
        if not isinstance(refs, dict) or not refs:
            raise PilotUnavailable("Missing calendar year index")
        for year, ref in refs.items():
            if (
                not re.fullmatch(r"[1-9][0-9]{0,3}", year)
                or not isinstance(ref, dict)
                or ref.get("key") != f"calendar/{int(year):04d}.json"
                or not isinstance(ref.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])
                or type(ref.get("size_bytes")) is not int
                or not 1 <= ref["size_bytes"] <= MAX_BYTES
            ):
                raise PilotUnavailable("Invalid calendar year reference")
        return refs

    @lru_cache(maxsize=4)
    def year(self, number):
        year = str(number)
        ref = self.references().get(year)
        if ref is None:
            return {}
        days = self._read_json(ref["key"], ref["sha256"], ref["size_bytes"])
        for day, rows in days.items():
            try:
                parsed = date.fromisoformat(day)
            except ValueError as exc:
                raise PilotUnavailable("Invalid calendar day") from exc
            if (
                parsed.isoformat() != day
                or parsed.year != number
                or not isinstance(rows, list)
            ):
                raise PilotUnavailable("Invalid calendar day")
            for row in rows:
                if (
                    not isinstance(row, dict)
                    or set(row) != {"backend", "freqmode", "nscans"}
                    or (
                        row["backend"] is not None
                        and not isinstance(row["backend"], str)
                    )
                    or any(
                        row[k] is not None and type(row[k]) is not int
                        for k in ("freqmode", "nscans")
                    )
                ):
                    raise PilotUnavailable("Invalid calendar row")
        return days

    def read_table(self, name, filters):
        if name != "measurements_cache" or "date" not in filters:
            raise PilotUnavailable("Calendar requires a bounded date selection")
        start, end = filters["date"]
        if (end - start).days > 365:
            raise PilotUnavailable("Calendar request is limited to 366 days")
        rows = []
        for number in range(start.year, end.year + 1):
            for day, items in self.year(number).items():
                if start.isoformat() <= day <= end.isoformat():
                    rows.extend(
                        dict(item, date=date.fromisoformat(day)) for item in items
                    )
        return pa.Table.from_pylist(rows, schema=SCHEMA)

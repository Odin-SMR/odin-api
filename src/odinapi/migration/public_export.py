"""Read a SHA-pinned export catalog independently of the validator's manifest."""

from functools import cached_property
import hashlib
from pathlib import Path, PurePosixPath
import re

from odinapi.migration.reader import FullRelease, FullStore
from odinapi.migration.timeline import RETAINED_TABLES, load_source_manifest
from odinapi.pilot.reader import PilotUnavailable


class ExportStore:
    def __init__(self, catalog_uri, source_uri, digest, cache_dir):
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("Invalid public export manifest SHA256")
        self.catalog = FullStore(catalog_uri, Path(cache_dir) / "indexes")
        self.source = FullStore(source_uri, Path(cache_dir) / "parquet")
        self.digest = digest

    @cached_property
    def manifest(self):
        manifest, raw = load_source_manifest(self.catalog)
        if hashlib.sha256(raw).hexdigest() != self.digest:
            raise PilotUnavailable("Public export manifest failed verification")
        return manifest

    def read_reference(self, reference, release_id, table):
        parts = PurePosixPath(reference["key"]).parts
        bare = table.removeprefix("public.")
        if len(parts) >= 3 and parts[:2] == ("catalogs", bare):
            store = self.catalog
        elif (
            len(parts) == 4
            and parts[:2] == ("units", bare)
            and parts[3] == "export.json"
        ):
            store = self.source
        else:
            raise PilotUnavailable("Unexpected public export reference")
        result = store.read_reference(reference, release_id, table)
        if store is self.source and result.get("unit", {}).get("id") != parts[2]:
            raise PilotUnavailable("Public export unit identifier mismatch")
        if store is self.catalog and result.get("kind") not in {"leaf", "branch"}:
            raise PilotUnavailable("Invalid public export index")
        return result

    def parquet(self, descriptor):
        return self.source.parquet(descriptor)


class ExportRelease(FullRelease):
    """Use complete export receipts; source reread acceptance remains pending."""

    def __init__(self, store, manifest):
        if (
            manifest.get("schema_version") != "odin.pg-parquet-public-export/v1"
            or manifest.get("status") != "exported"
            or manifest.get("validation", {}).get("status") != "pending"
            or manifest.get("coverage", {}).get("whole_mission") is not True
            or not isinstance(manifest.get("release_id"), str)
            or not manifest["release_id"]
            or set(manifest.get("tables", {})) != RETAINED_TABLES
        ):
            raise PilotUnavailable("Invalid public mission export manifest")
        self.store, self.manifest = store, manifest
        self.release_id = manifest["release_id"]
        self.tables = manifest["tables"]
        self._set_request_limits()

    def _check_entry(self, entry):
        if entry is None or entry.get("validation", {}).get("status") != "pending":
            raise PilotUnavailable("Unexpected public export table state")

    def _check_unit(self, unit):
        if unit.get("validation", {}).get("status") != "pending":
            raise PilotUnavailable("Unexpected public export unit state")

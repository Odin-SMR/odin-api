"""Serve existing public URLs from an explicitly selected, read-only S3 release."""

import hashlib
import os
from datetime import date, timedelta
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from botocore.exceptions import BotoCoreError, ClientError
from flask import abort, g, jsonify, request

from odinapi.http_app import create_http_app
from odinapi.migration.public_calendar import PublicCalendar
from odinapi.migration.public_export import ExportRelease, ExportStore
from odinapi.migration.reader import FullRelease, FullStore
from odinapi.migration.timeline import load_source_manifest
from odinapi.pilot.reader import ObjectStore, PilotUnavailable, QueryExecutor, Release
from odinapi.utils.defs import FREQMODE_TO_BACKEND
from odinapi.utils.get_args import get_datetime


PILOT_DAY = {
    "level1_cached.freqmodeinfo",
    "level1_cached.backendinfo",
    "level1_cached.scansinfo",
    "level1_cached.scaninfo",
    "no_backend.scansinfonobackend",
    "no_backend.scaninfonobackend",
}
PILOT_SCAN = {
    "level1_scan.scanlog",
    "level1_scan.scan",
    "level1_scan.ptz",
    "level1_scan.apriori",
    "no_backend.scanlogv5",
    "no_backend.l1bv5",
    "no_backend.ptznobackend",
    "no_backend.apriorinobackend",
}
UNAVAILABLE = "Mission archive validation is in progress. This request is outside the validated pilot coverage."


def _dates_covered(start, length, days):
    if (
        length <= 0
        or length > len(days)
        or any(
            (start + timedelta(days=n)).isoformat() not in days for n in range(length)
        )
    ):
        raise PilotUnavailable(UNAVAILABLE)


def _require_pilot_coverage(release, executor):
    coverage = release.manifest["coverage"]
    days = set(coverage["dates"])
    args = request.view_args or {}
    mode = args.get("freqmode")
    scan = args.get("scanno")
    if mode is not None and (
        mode not in coverage["freqmodes"]
        or g.archive_backend != FREQMODE_TO_BACKEND.get(mode)
    ):
        raise PilotUnavailable(UNAVAILABLE)

    if request.endpoint == "level1_cached.periodinfo":
        try:
            start = date(args["year"], args["month"], args["day"])
            length = int(request.args.get("length", 42))
        except (ValueError, OverflowError):
            abort(400)
        _dates_covered(start, length, days)
    elif request.endpoint in PILOT_DAY:
        if args["date"] not in days:
            raise PilotUnavailable(UNAVAILABLE)
    elif request.endpoint == "no_backend.scanslist":
        try:
            start, end = get_datetime("start_time"), get_datetime("end_time")
            if start is None or end is None or start >= end:
                abort(400)
            span = end - start
        except (TypeError, ValueError):
            abort(400)
        _dates_covered(
            start.date(), span.days + int(bool(span.seconds or span.microseconds)), days
        )
    elif request.endpoint in PILOT_SCAN:
        if scan not in coverage["scan_ids"] or (
            "date" in args and args["date"] not in days
        ):
            raise PilotUnavailable(UNAVAILABLE)
        rows = executor.execute(
            "select date from scans_cache where scanid=:s and freqmode=:f and backend=:b",
            {"s": scan, "f": mode, "b": g.archive_backend},
        )
        if not rows or any(row.date.isoformat() not in days for row in rows):
            raise PilotUnavailable(UNAVAILABLE)
    else:
        raise PilotUnavailable(UNAVAILABLE)


class _FileTimes(list):
    def first(self):
        return (self[0].created,) if self else None


class ArchiveSession(QueryExecutor):
    """Adapt legacy read statements to the same bounded archive executor."""

    def _register(self, name, filters):
        return super()._register(name, filters | self.extra_filters.get(name, {}))

    def execute(self, statement, params=None):
        params = dict(params or {})
        sql = str(statement)
        self.extra_filters = {}
        # The older date/mode views supply ISO date strings to PostgreSQL.
        for key in ("d", "date1", "date2", "d1", "d2", "date"):
            if isinstance(params.get(key), str):
                params[key] = date.fromisoformat(params[key])
        if "stw1" in params:
            self.extra_filters["ac_cal_level1b"] = {
                "stw": (params["stw1"], params["stw2"])
            }
        if "d1" in params:
            self.extra_filters["measurements_cache"] = {
                "date": (params["d1"], params["d2"])
            }
        if "collocations" in sql:
            self.extra_filters["collocations"] = {
                k: (params[k], params[k]) for k in ("date", "scanid") if k in params
            }
        # Preserve PG column labels and its unanchored regex predicate.
        for expr, alias in (
            ("count(distinct(stw))", "count"),
            ("count(distinct(scanid))", "count"),
            ("count(*)", "count"),
            ("sum(nscans)", "sum"),
        ):
            sql = sql.replace(expr, f"{expr} as {alias}")
        sql = sql.replace("file ~ :f", "regexp_matches(file, :f)")
        if "from measurements_cache" in sql:
            sql = sql.replace("backend= :backend", "rtrim(backend) = rtrim(:backend)")
        rows = self(sql, params)
        if "from level0_files_imported" in sql:
            # FileInfo uses Result.first()[0]; preserve its SQLAlchemy result interface.
            return _FileTimes(rows)
        return rows


class ArchiveDatabase:
    def __init__(self, store, full, calendar):
        self.calendar = calendar
        self.store = store
        self.full = full

    @property
    def session(self):
        if "archive_session" in g:
            return g.archive_session
        if self.calendar is not None and request.endpoint in {
            "level1_cached.periodinfo",
            "level1_cached.freqmodeinfo",
            "level1_cached.backendinfo",
        }:
            g.archive_release = self.calendar.release_id
            g.archive_calendar = self.calendar.digest
            if request.args.get("release_id", g.archive_release) != g.archive_release:
                abort(409, "Requested release differs from the calendar snapshot.")
            g.archive_session = ArchiveSession(self.calendar)
            return g.archive_session
        if self.store is None:
            raise PilotUnavailable("Public science archive has not been configured.")
        # Read only the published manifest. The validator's progress, leases
        # and intermediate objects have no part in public serving.
        if isinstance(self.store, ExportStore):
            release = ExportRelease(self.store, self.store.manifest)
            manifest = release.manifest
        else:
            if self.full:
                manifest, raw_manifest = load_source_manifest(self.store)
            else:
                manifest = self.store.read_json(
                    PurePosixPath(self.store.manifest_key).name, optional=True
                )
            if not manifest or manifest.get("status") != "validated":
                raise PilotUnavailable(
                    "The selected science archive is awaiting validation."
                )
            release = (FullRelease if self.full else Release)(self.store, manifest)
        if bool(manifest.get("coverage", {}).get("whole_mission")) != self.full:
            raise PilotUnavailable("Unexpected public science archive coverage.")
        if self.full and not isinstance(self.store, ExportStore):
            g.archive_manifest = hashlib.sha256(raw_manifest).hexdigest()
        g.archive_release = release.release_id
        if request.args.get("release_id", release.release_id) != release.release_id:
            abort(409, "Requested release differs from the active archive.")
        executor = g.archive_session = ArchiveSession(release)
        if not self.full:
            _require_pilot_coverage(release, executor)
        return executor


def create_app(*, store=None, full=None, public_base=None, calendar=None):
    """Start an independent public service. Configuration chooses one immutable release."""
    kind = None
    if full is None:
        kind = os.environ.get("ODIN_PUBLIC_ARCHIVE_KIND", "pilot")
        if kind not in {"pilot", "full", "export"}:
            raise ValueError("ODIN_PUBLIC_ARCHIVE_KIND must be pilot, export or full")
        full = kind != "pilot"
    uri = os.environ.get("ODIN_PUBLIC_MANIFEST_URI")
    if store is None and uri:
        if not uri.startswith("s3://"):
            raise ValueError("ODIN_PUBLIC_MANIFEST_URI must identify an S3 manifest")
        cache = os.environ.get("ODIN_PUBLIC_CACHE_DIR", "/tmp/odin-public-archive")
        if kind == "export":
            source = os.environ.get("ODIN_PUBLIC_SOURCE_URI", "")
            if not source.startswith("s3://") or source == uri:
                raise ValueError(
                    "Public export requires separate S3 source and serving manifests"
                )
            store = ExportStore(
                uri, source, os.environ.get("ODIN_PUBLIC_MANIFEST_SHA256", ""), cache
            )
        else:
            store = (FullStore if full else ObjectStore)(uri, cache_dir=cache)
    app = create_http_app()
    app.extensions["odin_archive_database"] = ArchiveDatabase(
        store, full, calendar or PublicCalendar.from_env()
    )
    public_base = public_base or os.environ.get(
        "ODIN_PUBLIC_BASE_URL", "https://odin-smr.org"
    )
    origin = urlsplit(public_base)
    if (
        origin.scheme not in {"https", "http"}
        or not origin.netloc
        or origin.path not in ("", "/")
    ):
        raise ValueError("ODIN_PUBLIC_BASE_URL must be an origin")
    http_app = app.wsgi_app

    def canonical_origin(environ, start_response):
        environ["HTTP_HOST"] = origin.netloc
        environ["wsgi.url_scheme"] = origin.scheme
        return http_app(environ, start_response)

    app.wsgi_app = canonical_origin

    @app.before_request
    def select_backend():
        args = request.view_args or {}
        backend = args.get("backend") or request.args.get("backend")
        mode = args.get("freqmode")
        if (
            backend
            and args.get("backend")
            and request.args.get("backend", backend).rstrip() != backend.rstrip()
        ):
            abort(400, "Conflicting backend identifiers")
        g.archive_backend = (
            backend.rstrip(" ") if backend else FREQMODE_TO_BACKEND.get(mode)
        )
        if (
            mode is not None
            and backend
            and g.archive_backend not in {"AC1", "AC2", "AOS", "FB", "-"}
        ):
            abort(400, "Unsupported backend")

    @app.after_request
    def provenance(response):
        response.headers["X-Odin-Reader"] = "s3-public"
        if getattr(g, "archive_release", None) or response.status_code == 503:
            response.headers["X-Odin-Source"] = (
                "s3-parquet-migration" if full else "s3-parquet-pilot"
            )
            response.headers["X-Odin-Coverage"] = "mission" if full else "pilot"
            response.headers["X-Odin-Release"] = getattr(g, "archive_release", "")
            response.headers["Access-Control-Expose-Headers"] = (
                "X-Odin-Source, X-Odin-Release, X-Odin-Coverage"
            )
            response.headers["Cache-Control"] = "no-store"
            if getattr(g, "archive_manifest", None):
                response.headers["X-Odin-Validation"] = "validated"
                response.headers["X-Odin-Manifest-SHA256"] = g.archive_manifest
                response.headers["Access-Control-Expose-Headers"] += (
                    ", X-Odin-Validation, X-Odin-Manifest-SHA256"
                )
            if isinstance(store, ExportStore):
                response.headers["X-Odin-Source"] = "s3-parquet-export"
                response.headers["X-Odin-Validation"] = "pending"
                response.headers["X-Odin-Manifest-SHA256"] = store.digest
                response.headers["Access-Control-Expose-Headers"] += (
                    ", X-Odin-Validation, X-Odin-Manifest-SHA256"
                )
        if getattr(g, "archive_calendar", None):
            response.headers.pop("X-Odin-Manifest-SHA256", None)
            response.headers["X-Odin-Validation"] = "pending"
            response.headers["X-Odin-Source"] = "s3-measurements-cache"
            response.headers["X-Odin-Coverage"] = "mission"
            response.headers["X-Odin-Statistics-Manifest-SHA256"] = g.archive_calendar
            response.headers["Access-Control-Expose-Headers"] += (
                ", X-Odin-Statistics-Manifest-SHA256"
            )
        return response

    @app.teardown_request
    def close_session(error=None):
        executor = g.pop("archive_session", None)
        if executor is not None:
            executor.close()

    @app.errorhandler(PilotUnavailable)
    def unavailable(error):
        return jsonify(detail=str(error)), 503

    @app.errorhandler(BotoCoreError)
    @app.errorhandler(ClientError)
    @app.errorhandler(OSError)
    def storage_error(error):
        app.logger.error("Public archive read failed: %s", type(error).__name__)
        return jsonify(detail="Public archive storage is unavailable"), 503

    return app

"""Separate mission archive app: no database configuration or connection."""

import os
from datetime import date, timedelta
from urllib.parse import urlencode

from botocore.exceptions import BotoCoreError, ClientError
from flask import Flask, current_app, g, jsonify, request
from werkzeug.exceptions import HTTPException

from odinapi.custom_json import CustomJSONProvider
from odinapi.pilot.app import HTTPExceptionForPilot, LOG_KEYS
from odinapi.pilot.reader import PilotUnavailable, QueryExecutor
from odinapi.utils.defs import FREQMODE_TO_BACKEND
from odinapi.views.level1b_scandata_exporter_v2 import get_scan_data_v2, scan2dictlist_v4
from odinapi.views.level1b_scanlogdata_exporter import ScanInfoExporter

from .reader import FullRelease, FullStore, SCHEMA_VERSION
from .timeline import PATH as TIMELINE_PATH, load_source_manifest, parse_year, register_route

PREFIX = "/rest_api/migration/v1"
SOURCE = "s3-parquet-migration"


def _coverage(metadata):
    coverage = metadata.get("coverage", {})
    return {key: coverage.get(key, [] if key in ("freqmodes", "backends", "versions") else None)
            for key in ("date_start", "date_end", "freqmodes", "backends", "versions")} | {
        "whole_mission": bool(coverage.get("whole_mission")),
    }


def _status(metadata=None):
    metadata = metadata or {}
    result = {
        "schema_version": SCHEMA_VERSION, "release_id": metadata.get("release_id"),
        "status": metadata.get("status", "not_configured"),
        "ready": metadata.get("status") == "validated",
        "source": SOURCE, "coverage": _coverage(metadata),
        "scope": metadata.get("scope"), "exclusions": metadata.get("exclusions", []),
        "tables": {name: {"rows": entry.get("rows"), "validation": entry.get("validation", {}),
                          "min": entry.get("min", {}), "max": entry.get("max", {})}
                   for name, entry in metadata.get("tables", {}).items()},
        "serving": {"spectra_backends": ["AC1", "AC2"], "spectrum_version": 8,
                    "date_catalog_source": "measurements_cache", "postgres_fallback": False},
    }
    for key in ("counters", "limits", "current_table", "current_unit", "started_at", "updated_at",
                "validated_at", "error_code", "waiting_phase", "waiting_writer_count",
                "writer_wait_seconds"):
        if key in metadata:
            result[key] = metadata[key]
    return result


def _public_base():
    return current_app.config["MIGRATION_PUBLIC_BASE_URL"] or request.host_url.rstrip("/")


def _backend_identifier(value):
    # measurements_cache uses character(3); scans_cache uses varchar. Keep the
    # stored values in metadata/data and use the logical identifier for routing.
    return value.rstrip(" ") if isinstance(value, str) else value


def _url(path, backend=None):
    parameters = {"release_id": g.release_id}
    if backend is not None:
        parameters["backend"] = _backend_identifier(backend)
    return f"{_public_base()}{PREFIX}{path}?{urlencode(parameters)}"


def _log_urls(log, backend):
    path = f"/level1/{log['FreqMode']}/{log['ScanID']}"
    log["URLS"] = {"URL-log": _url(path + "/Log/", backend),
                   "URL-spectra": _url(path + "/L1b/", backend)}
    return log


def create_app(manifest_uri=None, store=None, timeline_store=None):
    app = Flask(__name__)
    app.json = CustomJSONProvider(app)
    app.config["MIGRATION_PUBLIC_BASE_URL"] = os.environ.get("ODIN_MIGRATION_PUBLIC_BASE_URL", "").rstrip("/")
    uri = manifest_uri or os.environ.get("ODIN_MIGRATION_MANIFEST_URI")
    object_store = store or (FullStore(uri) if uri else None)

    @app.before_request
    def pin_release():
        g.release_id = None
        if request.path == PREFIX + "/health":
            return
        if request.path == PREFIX + TIMELINE_PATH:
            g.timeline_year = parse_year(request.args.get("year"))
        if object_store is None:
            if request.path != PREFIX + "/status":
                raise PilotUnavailable("Migration source is not configured")
            g.metadata = None
            return
        if request.path == PREFIX + TIMELINE_PATH:
            manifest, g.timeline_manifest_raw = load_source_manifest(object_store)
            progress = None
        else:
            manifest, progress = object_store.load_metadata()
        g.metadata = manifest if manifest and manifest.get("status") == "validated" else (progress or manifest)
        g.metadata = g.metadata or {"status": "not_started"}
        g.release_id = g.metadata.get("release_id")
        if request.path == PREFIX + "/status":
            return
        if not manifest:
            raise PilotUnavailable("Migration release has not completed validation")
        g.release = FullRelease(object_store, manifest)
        g.release_id = g.release.release_id
        requested = request.args.get("release_id")
        if requested and requested != g.release_id:
            return jsonify(detail="Migration release changed; refresh status before continuing"), 409
        if request.path != PREFIX + TIMELINE_PATH:
            g.executor = QueryExecutor(g.release)

    @app.teardown_request
    def close_reader(error=None):
        executor = getattr(g, "executor", None)
        if executor is not None:
            executor.close()

    @app.after_request
    def provenance(response):
        response.headers["X-Odin-Source"] = SOURCE
        response.headers["X-Odin-Release"] = getattr(g, "release_id", None) or ""
        response.headers["X-Odin-Coverage"] = "mission"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Access-Control-Expose-Headers"] = "X-Odin-Source, X-Odin-Release, X-Odin-Coverage"
        if "X-Odin-Timeline-SHA256" in response.headers:
            response.headers["Access-Control-Expose-Headers"] += ", X-Odin-Timeline-SHA256, X-Odin-Source-Manifest-SHA256"
        return response

    @app.errorhandler(PilotUnavailable)
    def unavailable(error):
        if request.path == PREFIX + "/status":
            result = _status()
            result.update(status="unavailable", ready=False, error=str(error))
            return jsonify(result), 503
        return jsonify(detail=str(error)), 503

    @app.errorhandler(Exception)
    def error_response(error):
        if isinstance(error, HTTPException):
            return jsonify(detail=error.description), error.code
        app.logger.error("Migration request failed: %s", type(error).__name__)
        detail = "Migration storage is unavailable" if isinstance(error, (BotoCoreError, ClientError, OSError)) else "Migration release cannot serve this request"
        return unavailable(PilotUnavailable(detail))

    def backend_for(freqmode, require_spectra=False):
        backend = _backend_identifier(request.args.get("backend") or FREQMODE_TO_BACKEND.get(freqmode))
        coverage = _coverage(g.release.manifest)
        backends = {_backend_identifier(value) for value in coverage["backends"]}
        if not backend or backend not in backends or freqmode not in coverage["freqmodes"]:
            raise HTTPExceptionForPilot(404, "Backend or frequency mode is outside archive coverage")
        if require_spectra and backend not in ("AC1", "AC2"):
            raise HTTPExceptionForPilot(404, "Reconstructed spectra are available for AC1 and AC2")
        return backend

    def require_period(start, end):
        coverage = _coverage(g.release.manifest)
        if not coverage["date_start"] or not coverage["date_end"]:
            raise HTTPExceptionForPilot(404, "Stored date catalogue is empty")
        if start.isoformat() > coverage["date_end"] or end.isoformat() < coverage["date_start"]:
            raise HTTPExceptionForPilot(404, "Period is outside stored date coverage")

    def selected_date(day):
        try:
            selected = date.fromisoformat(day)
        except ValueError:
            raise HTTPExceptionForPilot(404, "Invalid observation date") from None
        require_period(selected, selected)
        return selected

    def measurement_data(rows):
        return [{"Date": row.date.isoformat(), "Backend": row.backend, "FreqMode": row.freqmode,
                 "NumScan": row.nscans,
                 "URL": (_url(f"/freqmode_info/{row.date.isoformat()}/{row.freqmode}/", row.backend)
                         if row.backend is not None and row.freqmode is not None else None)}
                for row in rows]

    @app.get(PREFIX + "/health")
    def health():
        return jsonify(service="odin-parquet-migration", healthy=True)

    @app.get(PREFIX + "/status")
    def status():
        return jsonify(_status(g.metadata))

    @app.get(PREFIX + "/period_info/<int:year>/<int:month>/<int:day>/")
    def period_info(year, month, day):
        try:
            start = date(year, month, day)
            length = int(request.args.get("length", 42))
            if not 1 <= length <= 366:
                raise ValueError
            end = start + timedelta(days=length - 1)
        except (ValueError, OverflowError):
            raise HTTPExceptionForPilot(400, "Invalid date or period length") from None
        require_period(start, end)
        rows = g.executor("select date, freqmode, backend, nscans from measurements_cache "
                          "where date between :date1 and :date2 order by backend, freqmode",
                          {"date1": start, "date2": end})
        data = measurement_data(rows)
        return jsonify(PeriodStart=start.isoformat(), PeriodEnd=end.isoformat(),
                       Data=data, Type="freqmode_info", Count=len(data))

    @app.get(PREFIX + "/freqmode_info/<day>/")
    def date_info(day):
        selected = selected_date(day)
        rows = g.executor("select date, freqmode, backend, nscans from measurements_cache "
                          "where date = :d order by backend, freqmode", {"d": selected})
        data = measurement_data(rows)
        return jsonify(Date=day, Data=data, Type="freqmode_info", Count=len(data))

    @app.get(PREFIX + "/freqmode_info/<day>/<int:freqmode>/")
    def freqmode_info(day, freqmode):
        selected = selected_date(day)
        backend = backend_for(freqmode)
        rows = g.executor("select * from scans_cache where date = :d and freqmode = :f "
                          "and backend = :b order by backend, freqmode",
                          {"d": selected, "f": freqmode, "b": backend})
        data = [_log_urls({public: row[column] for column, public in LOG_KEYS.items() if column in row}, backend)
                for row in rows]
        return jsonify(Data=data, Type="Log", Count=len(data))

    @app.get(PREFIX + "/level1/<int:freqmode>/<int:scanid>/Log/")
    def log(freqmode, scanid):
        backend = backend_for(freqmode)
        rows = g.executor("select * from scans_cache where scanid = :s and freqmode = :f "
                          "and backend = :b order by backend, freqmode",
                          {"s": scanid, "f": freqmode, "b": backend})
        if rows:
            data = {public: rows[0][column] for column, public in LOG_KEYS.items() if column in rows[0]}
        elif backend in ("AC1", "AC2"):
            # A cached identifier list never gates source-native reconstruction.
            data = ScanInfoExporter(backend, freqmode, execute=g.executor).extract_scan_log(scanid)
        else:
            data = {}
        return jsonify(Data=_log_urls(data, backend) if data else {}, Type="Log", Count=None)

    @app.get(PREFIX + "/level1/<int:freqmode>/<int:scanid>/L1b/")
    def l1b(freqmode, scanid):
        backend = backend_for(freqmode, require_spectra=True)
        debug_arg = request.args.get("debug", "false").lower()
        if debug_arg not in ("true", "false", "1", "0", "yes", "no", "y", "n", ""):
            raise HTTPExceptionForPilot(400, "Invalid debug parameter")
        data = get_scan_data_v2(backend, freqmode, scanid,
                               debug=debug_arg in ("true", "1", "yes", "y"), execute=g.executor)
        if data == {}:
            raise HTTPExceptionForPilot(404, "No reconstructed spectrum is available")
        return jsonify(Data=scan2dictlist_v4(data), Type="L1b", Count=None)

    register_route(app, PREFIX, object_store, timeline_store)
    return app

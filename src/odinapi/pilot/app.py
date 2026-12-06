"""Additive pilot routes with no production configuration or PostgreSQL init."""

import os
from datetime import date, timedelta

from botocore.exceptions import BotoCoreError, ClientError
from flask import Flask, current_app, g, jsonify, request
from werkzeug.exceptions import HTTPException

from odinapi.custom_json import CustomJSONProvider
from odinapi.utils.defs import FREQMODE_TO_BACKEND
from odinapi.views.level1b_scandata_exporter_v2 import (
    get_scan_data_v2,
    scan2dictlist_v4,
)
from odinapi.views.level1b_scanlogdata_exporter import ScanInfoExporter

from .reader import ObjectStore, PilotUnavailable, QueryExecutor, Release, SCHEMA_VERSION

PREFIX = "/rest_api/pilot/v1"
SOURCE = "s3-parquet-pilot"
LOG_KEYS = {
    "freqmode": "FreqMode", "scanid": "ScanID", "altend": "AltEnd",
    "altstart": "AltStart", "latend": "LatEnd", "latstart": "LatStart",
    "lonend": "LonEnd", "lonstart": "LonStart", "mjdend": "MJDEnd",
    "mjdstart": "MJDStart", "numspec": "NumSpec", "sunzd": "SunZD",
    "datetime": "DateTime", "quality": "Quality",
}


def _coverage(metadata):
    coverage = metadata.get("coverage", {})
    dates = coverage.get("dates") or ([metadata["scope"]["date"]] if metadata.get("scope", {}).get("date") else [])
    return {
        "dates": dates, "date_start": min(dates) if dates else None,
        "date_end": max(dates) if dates else None,
        "freqmodes": coverage.get("freqmodes", []),
        "scan_ids": coverage.get("scan_ids", []), "whole_mission": False,
    }


def _status(metadata=None):
    metadata = metadata or {}
    result = {
        "schema_version": SCHEMA_VERSION, "release_id": metadata.get("release_id"),
        "status": metadata.get("status", "not_configured"),
        "ready": metadata.get("status") == "validated",
        "source": SOURCE, "coverage": _coverage(metadata),
        "scope": metadata.get("scope"), "exclusions": metadata.get("exclusions", []),
        "tables": {
            name: {"rows": entry.get("rows", 0), "files": len(entry.get("files", [])),
                   "validation": entry.get("validation", {})}
            for name, entry in metadata.get("tables", {}).items()
        },
    }
    for key in ("counters", "limits", "current_table", "started_at", "updated_at", "error_code"):
        if key in metadata:
            result[key] = metadata[key]
    return result


def _log_urls(log, release_id):
    fm, scan = log["FreqMode"], log["ScanID"]
    base = f"{_public_base()}{PREFIX}/level1/{fm}/{scan}"
    log["URLS"] = {
        "URL-log": f"{base}/Log/?release_id={release_id}",
        "URL-spectra": f"{base}/L1b/?release_id={release_id}",
    }
    return log


def _public_base():
    return current_app.config["PILOT_PUBLIC_BASE_URL"] or request.host_url.rstrip("/")


def create_app(manifest_uri=None, store=None):
    app = Flask(__name__)
    app.json = CustomJSONProvider(app)
    app.config["PILOT_PUBLIC_BASE_URL"] = os.environ.get("ODIN_PILOT_PUBLIC_BASE_URL", "").rstrip("/")
    uri = manifest_uri or os.environ.get("ODIN_PILOT_MANIFEST_URI")
    object_store = store or (ObjectStore(uri) if uri else None)

    @app.before_request
    def pin_release():
        g.release_id = None
        if request.path == PREFIX + "/health":
            return
        if object_store is None:
            if request.path != PREFIX + "/status":
                raise PilotUnavailable("Pilot source is not configured")
            g.metadata = None
            return
        manifest, progress = object_store.load_metadata()
        g.metadata = manifest if manifest and manifest.get("status") == "validated" else (progress or manifest)
        if g.metadata is None:
            g.metadata = {"status": "not_started"}
        g.release_id = g.metadata.get("release_id")
        if request.path == PREFIX + "/status":
            return
        if not manifest:
            raise PilotUnavailable("Pilot release has not completed validation")
        g.release = Release(object_store, manifest)
        g.release_id = g.release.release_id
        requested_release = request.args.get("release_id")
        if requested_release and requested_release != g.release_id:
            return jsonify(detail="Pilot release changed; refresh status before continuing"), 409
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
        response.headers["X-Odin-Coverage"] = "pilot"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Access-Control-Expose-Headers"] = "X-Odin-Source, X-Odin-Release, X-Odin-Coverage"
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
        # Do not return storage exception messages, object paths or credentials.
        app.logger.error("Pilot request failed: %s", type(error).__name__)
        detail = "Pilot storage is unavailable" if isinstance(error, (BotoCoreError, ClientError, OSError)) else "Pilot release cannot serve this request"
        return unavailable(PilotUnavailable(detail))

    def mode_backend(freqmode):
        backend = FREQMODE_TO_BACKEND.get(freqmode)
        if backend not in ("AC1", "AC2"):
            raise HTTPExceptionForPilot(404, "Frequency mode is not available in this pilot")
        return backend

    def require_date(day):
        if day.isoformat() not in _coverage(g.release.manifest)["dates"]:
            raise HTTPExceptionForPilot(404, "Date is outside pilot coverage")

    @app.get(PREFIX + "/status")
    def status():
        return jsonify(_status(g.metadata))

    @app.get(PREFIX + "/health")
    def health():
        return jsonify(service="odin-parquet-pilot", healthy=True)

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
        dates = _coverage(g.release.manifest)["dates"]
        if not any(start.isoformat() <= d <= end.isoformat() for d in dates):
            raise HTTPExceptionForPilot(404, "Period is outside pilot coverage")
        rows = g.executor(
            "select date, freqmode, backend, nscans from measurements_cache "
            "where date between :date1 and :date2 order by backend, freqmode",
            {"date1": start, "date2": end},
        )
        data = [{
            "Date": r.date.isoformat(), "Backend": r.backend,
            "FreqMode": r.freqmode, "NumScan": r.nscans,
            "URL": f"{_public_base()}{PREFIX}/freqmode_info/{r.date.isoformat()}/{r.freqmode}/?release_id={g.release_id}",
        } for r in rows]
        return jsonify(PeriodStart=start.isoformat(), PeriodEnd=end.isoformat(),
                       Data=data, Type="freqmode_info", Count=len(data))

    @app.get(PREFIX + "/freqmode_info/<day>/<int:freqmode>/")
    def freqmode_info(day, freqmode):
        try:
            selected = date.fromisoformat(day)
        except ValueError:
            raise HTTPExceptionForPilot(404, "Invalid observation date") from None
        require_date(selected)
        backend = mode_backend(freqmode)
        rows = g.executor(
            "select * from scans_cache where date = :d and freqmode = :f "
            "and backend = :b order by backend, freqmode",
            {"d": selected, "f": freqmode, "b": backend},
        )
        data = [_log_urls({public: row[column] for column, public in LOG_KEYS.items() if column in row}, g.release_id) for row in rows]
        return jsonify(Data=data, Type="Log", Count=len(data))

    def scan_reader(freqmode, scanid):
        backend = mode_backend(freqmode)
        coverage = _coverage(g.release.manifest)
        if scanid not in coverage["scan_ids"]:
            raise HTTPExceptionForPilot(404, "Scan is outside pilot coverage")
        return backend

    @app.get(PREFIX + "/level1/<int:freqmode>/<int:scanid>/Log/")
    def log(freqmode, scanid):
        backend = scan_reader(freqmode, scanid)
        rows = g.executor(
            "select * from scans_cache where scanid = :s and freqmode = :f "
            "and backend = :b order by backend, freqmode",
            {"s": scanid, "f": freqmode, "b": backend},
        )
        if rows:
            data = {public: rows[0][column] for column, public in LOG_KEYS.items() if column in rows[0]}
        else:
            data = ScanInfoExporter(backend, freqmode, execute=g.executor).extract_scan_log(scanid)
        return jsonify(Data=_log_urls(data, g.release_id) if data else {}, Type="Log", Count=None)

    @app.get(PREFIX + "/level1/<int:freqmode>/<int:scanid>/L1b/")
    def l1b(freqmode, scanid):
        backend = scan_reader(freqmode, scanid)
        debug_arg = request.args.get("debug", "false").lower()
        if debug_arg not in ("true", "false", "1", "0", "yes", "no", "y", "n", ""):
            raise HTTPExceptionForPilot(400, "Invalid debug parameter")
        data = get_scan_data_v2(backend, freqmode, scanid,
                               debug=debug_arg in ("true", "1", "yes", "y"), execute=g.executor)
        if data == {}:
            raise HTTPExceptionForPilot(404, "No reconstructed spectrum is available")
        return jsonify(Data=scan2dictlist_v4(data), Type="L1b", Count=None)

    return app


class HTTPExceptionForPilot(HTTPException):
    def __init__(self, code, description):
        super().__init__(description=description)
        self.code = code

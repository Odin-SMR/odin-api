import logging
from datetime import datetime
from typing import List, Literal, TypedDict

from botocore.exceptions import ClientError
from flask import current_app, has_app_context
from netCDF4 import Dataset, Group
import numpy as np
import pyarrow.compute as pc
import pyarrow.dataset as ds
import s3fs

from odinapi.utils import NETCDF_LOCK
from odinapi.utils.time_util import datetime2mjd, mjd2datetime

logger = logging.getLogger("odinapi.ptz")

Backend = Literal["AC1", "AC2"]


class PTZ(TypedDict):
    Pressure: list[float | None]
    Temperature: list[float | None]
    Altitude: list[float | None]
    Latitude: float
    Longitude: float
    MJD: float


def prefix_names(stw: int) -> List[str]:
    dir_name = stw >> 6 * 4
    return [f"{dir_name:x}", f"{dir_name-1:x}"]


def _legacy_levels(data: Group, name: str, units: str) -> np.ma.MaskedArray:
    variable = data.variables[name]
    if variable.dimensions != ("level",) or variable.units.lower() != units.lower():
        raise ValueError(f"Unexpected dimensions or units for ZPT variable {name}")
    return np.ma.masked_invalid(variable[:].astype(np.float64))


def _get_legacy_ptz(s3: s3fs.S3FileSystem, scanid: int, mjd: float) -> PTZ | None:
    # The historical writer used the UTC scan midpoint and decimal scan ID.
    key = f"odin-zpt/{mjd2datetime(mjd):%Y/%m}/ZPT_{scanid}.nc"
    try:
        contents = s3.cat_file(key)
    except FileNotFoundError as e:
        # s3fs translates both NoSuchBucket and NoSuchKey to FileNotFoundError.
        cause = e.__cause__
        if isinstance(cause, ClientError) and cause.response["Error"]["Code"] not in {
            "NoSuchKey",
            "NotFound",
            "404",
        }:
            raise
        return None

    try:
        with NETCDF_LOCK, Dataset("profile.nc", memory=contents) as source:
            data = source.groups["Data"]
            altitude = _legacy_levels(data, "Z", "km")
            pressure = _legacy_levels(data, "P", "hPa")
            temperature = _legacy_levels(data, "T", "K")
            latitude = float(np.ma.filled(data.variables["latitude"][...], np.nan))
            longitude = float(np.ma.filled(data.variables["longitude"][...], np.nan))
            if not altitude.size or not np.isfinite([latitude, longitude]).all():
                raise ValueError("Invalid archived ZPT grid or coordinates")
            observation = datetime.strptime(source.geoloc_datetime, "%Y-%m-%dT%H:%M:%S")
            return PTZ(
                Altitude=(altitude * 1000).tolist(),
                Pressure=(pressure * 100).round(8).tolist(),
                Temperature=temperature.round(3).tolist(),
                Latitude=latitude,
                Longitude=longitude,
                MJD=datetime2mjd(observation),
            )
    except (
        AttributeError,
        IndexError,
        KeyError,
        RuntimeError,
        TypeError,
        ValueError,
    ) as e:
        raise OSError("Archived NetCDF ZPT could not be decoded") from e


def get_ptz(
    backend: Backend,
    scanid: int,
    mjd: float,
    lat: float,
    lon: float,
    *,
    allow_legacy: bool = True,
) -> PTZ | None:
    s3 = s3fs.S3FileSystem(
        config_kwargs={
            "retries": {"max_attempts": 10, "mode": "adaptive"},
        }
    )
    result: PTZ | None = None
    parquet_read_failed = False
    for prefix in prefix_names(scanid):
        s3_path = f"odin-zpt/{backend.lower()}/{prefix}"
        s3.invalidate_cache(s3_path)
        try:
            dataset = ds.dataset(s3_path, format="parquet", filesystem=s3)
        except FileNotFoundError:
            logger.warning(
                "Path does not exist: %s, looking for scanid %x(%i)",
                s3_path,
                scanid,
                scanid,
            )
            continue
        except Exception as e:
            if has_app_context() and "odin_archive_database" in current_app.extensions:
                raise OSError("PTZ archive could not be read") from e
            logger.error("Error reading dataset in %s: %s", s3_path, e)
            parquet_read_failed = True
            continue
        try:
            table = dataset.to_table(filter=ds.field("ScanID") == scanid)
        except Exception as e:
            if has_app_context() and "odin_archive_database" in current_app.extensions:
                raise OSError("PTZ archive could not be read") from e
            logger.error(
                "Error exporting dataset to table with ScanID filter (%i) from %s: %s",
                scanid,
                s3_path,
                e,
            )
            parquet_read_failed = True
            continue
        if table.num_rows == 0:
            logger.debug(
                "No ptz data found for scanid %x(%i) in path %s",
                scanid,
                scanid,
                s3_path,
            )
            continue
        ptz = table.sort_by("z")
        logger.debug("found scanid %x(%i) in path %s", scanid, scanid, s3_path)
        result = PTZ(
            Altitude=pc.multiply(ptz["z"], 1000).to_pylist(),  # type:ignore
            Pressure=pc.round(pc.multiply(ptz["p"], 100), ndigits=8).to_pylist(),  # type: ignore
            Temperature=pc.round(ptz["t"], ndigits=3).to_pylist(),  # type:ignore
            Latitude=lat,
            Longitude=lon,
            MJD=mjd,
        )
    if result is not None or parquet_read_failed or not allow_legacy:
        return result
    return _get_legacy_ptz(s3, scanid, mjd)

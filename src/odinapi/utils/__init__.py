from threading import Lock


# libnetcdf calls from all readers share a process and must be serialized.
NETCDF_LOCK = Lock()

"""Provide functions for generation of API urls"""


def archive_backend_url(url, freqmode, backend):
    from flask import current_app, has_app_context
    from urllib.parse import urlencode
    from odinapi.utils.defs import FREQMODE_TO_BACKEND

    if has_app_context() and "odin_archive_database" in current_app.extensions:
        if backend is None or freqmode is None:
            return None
        if backend.rstrip(" ") != FREQMODE_TO_BACKEND.get(freqmode):
            return url + "?" + urlencode({"backend": backend.rstrip(" ")})
    return url


def get_freqmode_info_url(root_url, version, date, backend, freqmode):
    if version in {"v4"}:
        from flask import current_app, has_app_context
        if has_app_context() and "odin_archive_database" in current_app.extensions:
            if backend is None or freqmode is None:
                return None
            backend = backend.rstrip(" ")
        return "{0}rest_api/{1}/freqmode_info/{2}/{3}/{4}/".format(
            root_url, version, date, backend, freqmode
        )
    else:
        url = "{0}rest_api/{1}/freqmode_info/{2}/{3}/".format(root_url, version, date, freqmode)
        return archive_backend_url(url, freqmode, backend)


def get_freqmode_raw_url(root_url, version, date, backend, freqmode):
    if version in {"v4"}:
        return "{0}rest_api/{1}/freqmode_raw/{2}/{3}/{4}/".format(
            root_url, version, date, backend, freqmode
        )
    else:
        return "{0}rest_api/{1}/freqmode_raw/{2}/{3}/".format(
            root_url, version, date, freqmode
        )

"""Convenient module-level API backed by a lazily created session."""

import atexit
import threading

from .task import DownloadSession

_lock = threading.Lock()
_session = None


def _default_session():
    global _session
    with _lock:
        if _session is None:
            _session = DownloadSession()
        return _session


def rawRequest(request, **kwargs):
    return _default_session().rawRequest(request, **kwargs)


def request(request_config, **kwargs):
    return _default_session().request(request_config, **kwargs)


async def asyncRequest(request_config, **kwargs):
    return await _default_session().asyncRequest(request_config, **kwargs)


def callbackRequest(request_config, callback, **kwargs):
    return _default_session().callbackRequest(request_config, callback, **kwargs)


def shutdown():
    global _session
    with _lock:
        session, _session = _session, None
    if session is not None:
        session.close()


atexit.register(shutdown)
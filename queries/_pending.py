"""Share only identical work that is already in flight in this process."""
from concurrent.futures import Future
from threading import Lock


class PendingLookups:
    def __init__(self):
        self._guard = Lock()
        self._active = {}

    def run(self, key, lookup):
        with self._guard:
            future = self._active.get(key)
            owner = future is None
            if owner:
                future = self._active[key] = Future()
        if not owner:
            return future.result()
        try:
            value = lookup()
        except BaseException as exc:
            future.set_exception(exc)
            raise
        else:
            future.set_result(value)
            return value
        finally:
            with self._guard:
                self._active.pop(key, None)

"""One short-lived cache of each device's Tuya status, shared by every reader.

/json/<id>, /metrics/<id> and /devices/<id>/status all read the same Tuya
status call, and Home Assistant polls several of them for the same devices. This
cache makes them share one Tuya call per device per TTL. Concurrent misses on a
device wait for the one call in flight instead of each making their own.

Only successful responses are kept, so a Tuya error is retried on the next
read. A command invalidates its device: the next read goes to Tuya, and a read
already in flight when the command landed does not store its older result.
Tuya's status shows a command about 2 s after the command succeeds (measured
1.5-1.8 s on 2027-01-01), so for `settle` seconds after a command every read
goes to Tuya and none is kept; otherwise a read in that window would pin the
old value for a whole TTL.
"""

import threading
import time
from typing import Any, Callable


def _is_success(result: Any) -> bool:
    return isinstance(result, dict) and result.get("success") is True


class StatusCache:
    def __init__(
        self,
        ttl: float,
        settle: float = 0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._settle = settle
        self._clock = clock
        self._lock = threading.Lock()  # guards the three dicts below
        self._entries: dict[str, tuple[float, Any]] = {}
        self._generations: dict[str, int] = {}
        self._settled_at: dict[str, float] = {}
        self._fetch_locks: dict[str, threading.Lock] = {}

    def get(self, device_id: str, fetch: Callable[[], Any]) -> Any:
        with self._lock:
            fetch_lock = self._fetch_locks.setdefault(device_id, threading.Lock())
        with fetch_lock:
            with self._lock:
                entry = self._entries.get(device_id)
                if entry is not None and self._clock() - entry[0] < self._ttl:
                    return entry[1]
                generation = self._generations.get(device_id, 0)
                settled = self._clock() >= self._settled_at.get(device_id, 0)
            result = fetch()
            if settled and _is_success(result):
                with self._lock:
                    if self._generations.get(device_id, 0) == generation:
                        self._entries[device_id] = (self._clock(), result)
            return result

    def invalidate(self, device_id: str) -> None:
        with self._lock:
            self._entries.pop(device_id, None)
            self._generations[device_id] = self._generations.get(device_id, 0) + 1
            self._settled_at[device_id] = self._clock() + self._settle

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._settled_at.clear()

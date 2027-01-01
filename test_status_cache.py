"""Every read of a device's status shares one 30 s cache of the Tuya call.

Home Assistant polls /json/<id> and /devices/<id>/status for the same devices;
both read the same Tuya status, so within the TTL they must cost one Tuya call
between them, and a command must make the next read go to Tuya again.
"""

import threading
import unittest
from unittest import mock

import prometheus_exporter
from metrics_definition import Thermostat
from status_cache import StatusCache
from test_slack import import_api

OK = {"success": True, "result": [{"code": "temp_current", "value": 215}]}
HEADERS = {"X-API-KEY": "test-service-key"}


class CountingCloud:
    def __init__(self) -> None:
        self.token = "t"
        self.getstatus = mock.Mock(return_value=OK)
        self.sendcommand = mock.Mock(return_value={"success": True, "result": True})


class ApiSharesStatusTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.api = import_api()

    def setUp(self) -> None:
        self.cloud = CountingCloud()
        self.client = self.api.app.test_client()
        self.api.status_cache.clear()
        self.addCleanup(self.api.status_cache.clear)
        for patcher in (
            mock.patch.object(self.api, "cloud", self.cloud),
            mock.patch.object(self.api, "send_message"),
            mock.patch.dict(prometheus_exporter.device_id_to_metrics, {"dev": Thermostat}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, path: str):
        response = self.client.get(path, headers=HEADERS)
        self.assertEqual(response.status_code, 200)
        return response

    def test_repeated_status_reads_make_one_tuya_call(self) -> None:
        self.get("/devices/dev/status")
        second = self.get("/devices/dev/status")

        self.assertEqual(second.get_json()["status"], OK)
        self.assertEqual(self.cloud.getstatus.call_count, 1)

    def test_json_and_status_share_one_tuya_call(self) -> None:
        self.get("/json/dev")
        self.get("/devices/dev/status")

        self.assertEqual(self.cloud.getstatus.call_count, 1)

    def test_a_command_makes_the_next_read_fresh(self) -> None:
        self.get("/devices/dev/status")
        self.client.post(
            "/devices/dev/commands",
            json={"commands": [{"code": "switch", "value": True}]},
            headers=HEADERS,
        )
        self.get("/json/dev")

        self.assertEqual(self.cloud.getstatus.call_count, 2)


class StatusCacheTest(unittest.TestCase):
    def test_entries_expire_after_the_ttl(self) -> None:
        now = [0.0]
        cache = StatusCache(ttl=30, clock=lambda: now[0])
        fetch = mock.Mock(return_value=OK)

        cache.get("dev", fetch)
        now[0] = 29.9
        cache.get("dev", fetch)
        now[0] = 30.0
        cache.get("dev", fetch)

        self.assertEqual(fetch.call_count, 2)

    def test_failures_are_not_cached(self) -> None:
        cache = StatusCache(ttl=30)
        fetch = mock.Mock(side_effect=[{"success": False, "code": 501}, OK])

        self.assertEqual(cache.get("dev", fetch)["code"], 501)
        self.assertEqual(cache.get("dev", fetch), OK)

    def test_concurrent_misses_make_one_call(self) -> None:
        cache = StatusCache(ttl=30)
        release = threading.Event()
        calls = []

        def fetch():
            calls.append(1)
            release.wait(5)
            return OK

        threads = [
            threading.Thread(target=cache.get, args=("dev", fetch)) for _ in range(8)
        ]
        for t in threads:
            t.start()
        release.set()
        for t in threads:
            t.join(5)

        self.assertEqual(len(calls), 1)

    def test_reads_right_after_a_command_are_not_kept(self) -> None:
        # Tuya's status shows a command ~2 s after it succeeds (measured
        # 1.5-1.8 s), so a read inside the settle window may be stale.
        now = [0.0]
        cache = StatusCache(ttl=30, settle=5, clock=lambda: now[0])
        fetch = mock.Mock(return_value=OK)

        cache.invalidate("dev")
        now[0] = 1.0
        cache.get("dev", fetch)
        now[0] = 3.0
        cache.get("dev", fetch)
        now[0] = 5.0
        cache.get("dev", fetch)
        now[0] = 6.0
        cache.get("dev", fetch)

        self.assertEqual(fetch.call_count, 3)

    def test_invalidation_during_a_fetch_discards_its_result(self) -> None:
        cache = StatusCache(ttl=30)
        fetch = mock.Mock(return_value=OK)

        def stale_fetch():
            cache.invalidate("dev")  # a command lands while this read is in flight
            return OK

        cache.get("dev", stale_fetch)
        cache.get("dev", fetch)

        fetch.assert_called_once()


if __name__ == "__main__":
    unittest.main()

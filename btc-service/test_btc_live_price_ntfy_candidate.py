import io
import json
import time
import unittest
import urllib.error
from unittest.mock import patch

import btc_binance_signal_service as service


class _Response:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class LivePriceAndNotificationTests(unittest.TestCase):
    def setUp(self):
        service.State.live_price = None
        service.State.live_price_updated = None
        service.State.live_price_age_seconds = None
        service.State.ntfy_cooldown_until = 0.0
        service.State.ntfy_delivery = {
            "successes": 0, "failures": 0, "rate_limited": 0,
            "last_status": "never", "last_http_status": None,
            "last_error": None, "last_attempts": 0,
            "last_attempt_at": None, "last_success_at": None,
        }

    def test_live_ticker_uses_binance_ticker_payload(self):
        with patch.object(service.urllib.request, "urlopen",
                          return_value=_Response({"symbol": "BTCUSDT", "price": "87321.45"})):
            self.assertEqual(service.fetch_live_price(), 87321.45)

    def test_klines_exclude_current_unclosed_candle(self):
        now_ms = int(time.time() * 1000)
        rows = []
        for i in range(12):
            close_time = now_ms - 120_000 + i
            rows.append([i, "100", "102", "99", "101", "1", close_time])
        rows.append([99, "101", "103", "100", "102", "1", now_ms + 300_000])
        with patch.object(service.urllib.request, "urlopen",
                          return_value=_Response(rows)):
            candles = service.fetch_klines()
        self.assertEqual(len(candles), 12)
        self.assertTrue(all(c["close_time"] < now_ms for c in candles))

    def test_http_429_sets_global_retry_after_cooldown(self):
        service.NTFY_TOPIC = "test-topic"
        headers = {"Retry-After": "3600"}
        error = urllib.error.HTTPError(
            "https://ntfy.sh/test-topic", 429, "Too Many Requests", headers, io.BytesIO(b"")
        )
        with patch.object(service.urllib.request, "urlopen", side_effect=error):
            self.assertFalse(service.send_ntfy("test", "body"))
        self.assertGreaterEqual(service.State.ntfy_cooldown_until - time.time(), 3598)
        self.assertEqual(service.State.ntfy_delivery["last_status"], "rejected")
        self.assertEqual(service.State.ntfy_delivery["last_http_status"], 429)

    def test_network_failure_is_unknown_not_rejected(self):
        service.NTFY_TOPIC = "test-topic"
        with patch.object(service.urllib.request, "urlopen",
                          side_effect=urllib.error.URLError("network unavailable")):
            self.assertFalse(service.send_ntfy("test", "body"))
        self.assertEqual(service.State.ntfy_delivery["last_status"], "unknown")


if __name__ == "__main__":
    unittest.main()

import importlib.util
import io
import json
import pathlib
import time
import unittest
import urllib.error
from unittest.mock import patch

# Load the candidate beside this test, not the different root-level module.
MODULE_PATH = pathlib.Path(__file__).resolve().with_name("btc_binance_signal_service.py")
SPEC = importlib.util.spec_from_file_location("gti_btc_candidate_under_test", MODULE_PATH)
service = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(service)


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
        service.State.active_trade = None
        service.State.pending_exit = None
        service.State.last_closed_trade = None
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

    def test_http_2xx_is_recorded_as_accepted(self):
        service.NTFY_TOPIC = "test-topic"
        response = _Response({}, status=201)
        with patch.object(service.urllib.request, "urlopen", return_value=response):
            self.assertTrue(service.send_ntfy("BTCUSD SELL", "entry body"))
        self.assertEqual(service.State.ntfy_delivery["last_status"], "accepted")
        self.assertEqual(service.State.ntfy_delivery["last_http_status"], 201)
        self.assertEqual(service.State.ntfy_delivery["successes"], 1)

    def test_sell_entry_notification_uses_sell_title_and_direction(self):
        signal = {
            "symbol": "BTCUSD", "decision": "SELL", "direction": "SELL",
            "confidence": 85.0, "market_bias": "Bearish",
            "entry": 48000.0, "stop_loss": 48100.0, "take_profit": 47800.0,
            "confluences": ["BOS_BEARISH", "ORDER_BLOCK", "FVG", "LIQUIDITY_SWEEP"],
        }
        with patch.object(service, "send_ntfy", return_value=True) as sender:
            self.assertTrue(service.send_entry_notification(signal))
        args, kwargs = sender.call_args
        self.assertEqual(args[0], "BTCUSD SELL")
        self.assertIn("Direction: SELL", args[1])
        self.assertIn("Confidence: 85.0%", args[1])
        self.assertIn("Entry: 48000.00  SL: 48100.00  TP: 47800.00", args[1])
        self.assertEqual(kwargs["priority"], "5")
        self.assertEqual(kwargs["tag"], "chart_with_downwards_trend")

    def test_take_profit_exit_notification_uses_tp_hit_label(self):
        trade = {
            "symbol": "BTCUSD", "direction": "SELL", "entry": 48000.0,
            "stop_loss": 48100.0, "take_profit": 47800.0,
        }
        with patch.object(service, "send_ntfy", return_value=True) as sender:
            self.assertTrue(service.send_exit_notification(trade, "TP_HIT", 47790.0))
        args, kwargs = sender.call_args
        self.assertEqual(args[0], "BTCUSD TAKE PROFIT HIT")
        self.assertIn("TAKE PROFIT HIT", args[1])
        self.assertIn("Trade: SELL opened at 48000.00", args[1])
        self.assertEqual(kwargs["priority"], "5")
        self.assertEqual(kwargs["tag"], "moneybag")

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

    def _run_entry_scan(self, confidence):
        service.State.active_trade = None
        service.State.last_signal_notify_ts = 0.0
        service.State.last_signal_attempt_ts = 0.0
        signal = {
            "symbol": "BTCUSD",
            "decision": "BUY",
            "direction": "BUY",
            "confidence": confidence,
            "market_bias": "Bullish",
            "entry": 48000.0,
            "stop_loss": 47900.0,
            "take_profit": 48200.0,
            "confluences": ["BOS_BULLISH", "ORDER_BLOCK", "FVG"],
        }
        with patch.object(service, "fetch_klines", return_value=[]), \
             patch.object(service, "analyze", return_value=signal), \
             patch.object(service, "fetch_live_price", return_value=48000.0), \
             patch.object(service, "send_entry_notification", return_value=True) as sender:
            service.scan_once()
        return signal, sender

    def test_below_minimum_confidence_is_blocked_from_notification_and_trade(self):
        self.assertEqual(service.MIN_CONFIDENCE, 80.0)
        signal, sender = self._run_entry_scan(70.0)
        sender.assert_not_called()
        self.assertFalse(service.State.last_signal["entry_authorized"])
        self.assertEqual(
            service.State.last_signal["authorization_reason"],
            "CONFIDENCE_BELOW_MINIMUM",
        )
        self.assertIsNone(service.State.active_trade)

    def test_exit_failure_remains_pending_until_accepted_after_retrace(self):
        service.State.active_trade = {
            "symbol": "BTCUSD", "direction": "SELL", "entry": 48000.0,
            "stop_loss": 48100.0, "take_profit": 47800.0,
            "opened_at": "test", "entry_notified": True,
        }
        with patch.object(service, "send_exit_notification", side_effect=[False, True]) as sender:
            self.assertFalse(service.check_active_trade(48100.0))
            self.assertIsNotNone(service.State.active_trade)
            self.assertEqual(service.State.pending_exit["outcome"], "SL_HIT")
            self.assertTrue(service.check_active_trade(48020.0))
        self.assertEqual(sender.call_count, 2)
        self.assertIsNone(service.State.active_trade)
        self.assertIsNone(service.State.pending_exit)
        self.assertTrue(service.State.last_closed_trade["notified"])

    def test_take_profit_exit_closes_only_after_acceptance(self):
        service.State.active_trade = {
            "symbol": "BTCUSD", "direction": "BUY", "entry": 48000.0,
            "stop_loss": 47900.0, "take_profit": 48200.0,
            "opened_at": "test", "entry_notified": True,
        }
        with patch.object(service, "send_exit_notification", return_value=True) as sender:
            self.assertTrue(service.check_active_trade(48200.0))
            self.assertFalse(service.check_active_trade(48250.0))
        sender.assert_called_once()
        self.assertEqual(service.State.last_closed_trade["outcome"], "TP_HIT")

    def test_at_minimum_confidence_can_be_authorized(self):
        signal, sender = self._run_entry_scan(80.0)
        sender.assert_called_once()
        self.assertTrue(service.State.last_signal["entry_authorized"])
        self.assertEqual(service.State.last_signal["authorization_reason"], "AUTHORIZED")
        self.assertIsNotNone(service.State.active_trade)


if __name__ == "__main__":
    unittest.main()

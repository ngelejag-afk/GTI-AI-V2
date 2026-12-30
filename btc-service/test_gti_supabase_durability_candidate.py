import importlib.util
import pathlib
import unittest
from unittest.mock import patch

MODULE_PATH = pathlib.Path(__file__).resolve().with_name("btc_binance_signal_service.py")
SPEC = importlib.util.spec_from_file_location("gti_supabase_durability_candidate", MODULE_PATH)
service = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(service)


class SupabaseDurabilityTests(unittest.TestCase):
    def setUp(self):
        service.PERSISTENCE_CONFIGURED = True
        service.DURABLE_STATE_REQUIRED = True
        service.PERSISTENCE_HEALTHY = True
        service.PERSISTENCE_ERROR = None
        service.SUPABASE_URL = "https://example.supabase.co"
        service.SUPABASE_SERVICE_ROLE_KEY = "test-secret"
        service.State.active_trade = None
        service.State.pending_exit = None
        service.State.last_closed_trade = None
        service.State.ntfy_cooldown_until = 0.0
        service.State.last_signal_notify_ts = 0.0
        service.State.last_signal_attempt_ts = 0.0
        service.State.last_entry_notification = None

    def test_restore_recovers_active_trade_pending_exit_and_full_cooldown(self):
        pending = {
            "trade": {"symbol": "BTCUSD", "direction": "BUY", "entry": 90000.0,
                      "stop_loss": 89000.0, "take_profit": 92000.0, "opened_at": "t1"},
            "outcome": "TP_HIT", "exit_price": 92000.0,
            "triggered_at": "2026-12-30 10:00:00 UTC",
        }
        response = {
            "state": {"active_trade": pending["trade"], "pending_exit": pending,
                      "last_signal_notify_ts": 100.0},
            "ntfy_cooldown_until": "2026-12-31T12:00:00+00:00",
            "pending_exits": [],
        }
        with patch.object(service, "_supabase_rpc", return_value=response):
            result = service.restore_runtime_state()
        self.assertTrue(result["restored"])
        self.assertEqual(service.State.active_trade["entry"], 90000.0)
        self.assertEqual(service.State.pending_exit["outcome"], "TP_HIT")
        self.assertGreater(service.State.ntfy_cooldown_until, 0)
        self.assertEqual(service.State.last_signal_notify_ts, 100.0)

    def test_pending_outbox_rehydrates_trade_even_if_snapshot_lacks_pending_exit(self):
        trade = {"symbol": "BTCUSD", "direction": "SELL", "entry": 90000.0,
                 "stop_loss": 91000.0, "take_profit": 88000.0, "opened_at": "t2"}
        response = {"state": {"active_trade": trade},
                    "ntfy_cooldown_until": None,
                    "pending_exits": [{"event_id": "stable-event", "trade_id": "trade-1",
                        "payload": {"trade": trade, "outcome": "SL_HIT",
                                    "exit_price": 91000.0, "triggered_at": "t3"}}]}
        with patch.object(service, "_supabase_rpc", return_value=response):
            service.restore_runtime_state()
        self.assertEqual(service.State.pending_exit["event_id"], "stable-event")
        self.assertEqual(service.State.pending_exit["outcome"], "SL_HIT")
        self.assertEqual(service.State.active_trade["direction"], "SELL")

    def test_exit_is_enqueued_before_send_and_accepted_after_http_acceptance(self):
        service.State.active_trade = {
            "symbol": "BTCUSD", "direction": "BUY", "entry": 90000.0,
            "stop_loss": 89000.0, "take_profit": 92000.0, "opened_at": "trade-3",
        }
        calls = []
        def rpc(name, payload=None, timeout=10):
            calls.append((name, payload))
            if name == "gti_runtime_load":
                return {}
            return None
        with patch.object(service, "_supabase_rpc", side_effect=rpc), \
             patch.object(service, "send_exit_notification", return_value=True) as sender:
            self.assertTrue(service.check_active_trade(92000.0))
        names = [name for name, _ in calls]
        self.assertLess(names.index("gti_exit_enqueue"), names.index("gti_exit_accept"))
        sender.assert_called_once()
        enqueue = next(payload for name, payload in calls if name == "gti_exit_enqueue")
        accepted = next(payload for name, payload in calls if name == "gti_exit_accept")
        self.assertEqual(enqueue["p_event_id"], accepted["p_event_id"])
        self.assertIsNone(service.State.active_trade)
        self.assertEqual(service.State.last_closed_trade["outcome"], "TP_HIT")

    def test_duplicate_exit_generation_uses_same_stable_event_id(self):
        pending = {
            "trade": {"symbol": "BTCUSD", "direction": "BUY", "entry": 90000.0,
                      "stop_loss": 89000.0, "take_profit": 92000.0, "opened_at": "trade-4"},
            "outcome": "TP_HIT", "exit_price": 92000.0,
            "triggered_at": "2026-12-30 10:00:00 UTC",
        }
        with patch.object(service, "_supabase_rpc", return_value=None):
            first = service.persist_pending_exit(dict(pending))
            second = service.persist_pending_exit(dict(pending))
        self.assertEqual(first, second)

    def test_required_persistence_failure_blocks_new_entry(self):
        service.PERSISTENCE_CONFIGURED = False
        service.PERSISTENCE_HEALTHY = False
        signal = {"symbol": "BTCUSD", "decision": "BUY", "direction": "BUY",
                  "confidence": 85.0, "market_bias": "Bullish", "entry": 90000.0,
                  "stop_loss": 89000.0, "take_profit": 92000.0,
                  "confluences": ["BOS", "FVG"]}
        with patch.object(service, "fetch_klines", return_value=[]), \
             patch.object(service, "analyze", return_value=signal), \
             patch.object(service, "fetch_live_price", return_value=90000.0), \
             patch.object(service, "send_entry_notification") as sender:
            service.scan_once()
        sender.assert_not_called()
        self.assertIsNone(service.State.active_trade)

    def test_runtime_save_failure_marks_durable_state_unhealthy(self):
        with patch.object(service, "_supabase_rpc", side_effect=RuntimeError("database unavailable")):
            self.assertFalse(service.persist_runtime_state())
        self.assertFalse(service.PERSISTENCE_HEALTHY)
        self.assertIn("database unavailable", service.PERSISTENCE_ERROR)


if __name__ == "__main__":
    unittest.main()

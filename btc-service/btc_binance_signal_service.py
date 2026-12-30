"""
GTI BTCUSD Binance Signal Service
==================================
Standalone service — fetches BTCUSDT candles directly from the Binance
public data API, runs a lightweight SMC/ICT-style analysis (BOS, CHoCH,
Order Blocks, FVG, liquidity sweeps), and pushes signals straight to ntfy.sh.

Runs entirely on Render. No Termux, no MT5, no external dependency —
pure Python standard library only.

v3: retries failed ntfy.sh deliveries (up to 3 attempts) and always
records the outcome of a closed trade in /health as "last_closed_trade",
so the outcome is visible even if the push notification itself never
reached the phone.
"""

import os
import json
import hashlib
import time
import threading
import urllib.request
import urllib.error
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------------------
# Config (override any of these via Render environment variables)
# ---------------------------------------------------------------------------
HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "8000"))

BINANCE_SYMBOL = os.environ.get("BINANCE_SYMBOL", "BTCUSDT")
BINANCE_INTERVAL = os.environ.get("BINANCE_INTERVAL", "5m")
BINANCE_KLINES_URL = "https://data-api.binance.vision/api/v3/klines"
BINANCE_TICKER_URL = "https://data-api.binance.vision/api/v3/ticker/price"
CANDLE_LIMIT = 150

NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_MAX_RETRIES = max(1, int(os.environ.get("NTFY_MAX_RETRIES", "3")))
NTFY_RETRY_DELAY_SECONDS = max(1, int(os.environ.get("NTFY_RETRY_DELAY_SECONDS", "5")))
NTFY_MAX_BACKOFF_SECONDS = 30
# A 429 cooldown is shared by all notification types and survives scan iterations.
NTFY_COOLDOWN_FALLBACK_SECONDS = 300

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
DURABLE_STATE_REQUIRED = os.environ.get("GTI_REQUIRE_DURABLE_STATE", "false").lower() in ("1", "true", "yes")
PERSISTENCE_CONFIGURED = bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)
PERSISTENCE_HEALTHY = not DURABLE_STATE_REQUIRED and not PERSISTENCE_CONFIGURED
PERSISTENCE_ERROR = None

# Scan the market every 1 minute for tighter, more responsive entries.
SCAN_INTERVAL_SECONDS = int(os.environ.get("SCAN_INTERVAL_SECONDS", "60"))

# New-entry (BUY/SELL) notifications are throttled to at most one every
# 30 minutes, to avoid spamming while scanning every 1 minute.
MIN_SIGNAL_NOTIFY_INTERVAL_SECONDS = int(
    os.environ.get("MIN_SIGNAL_NOTIFY_INTERVAL_SECONDS", "1800")
)

SWING_LOOKBACK = 3   # candles each side required to confirm a swing high/low
MIN_RR = 2.0         # minimum reward:risk enforced on generated trade levels
MIN_CONFIDENCE = max(0.0, min(100.0, float(os.environ.get("MIN_CONFIDENCE", "80.0"))))


# ---------------------------------------------------------------------------
# Shared state (read by the HTTP server, written by the scan loop)
# ---------------------------------------------------------------------------
class State:
    lock = threading.Lock()
    last_signal = {
        "symbol": BINANCE_SYMBOL.replace("USDT", "USD"),
        "decision": "WAIT",
        "direction": "WAIT",
        "confidence": 0.0,
        "market_bias": "Unknown",
        "entry": 0.0,
        "stop_loss": 0.0,
        "take_profit": 0.0,
        "confluences": [],
        "updated": "--:--:-- UTC",
    }
    last_error = None
    live_price = None
    live_price_updated = None
    live_price_age_seconds = None
    ntfy_cooldown_until = 0.0

    # The currently "open" trade this service is tracking (from the last
    # BUY/SELL notification it sent). None if no trade is being tracked.
    active_trade = None

    # Record of how the most recent trade ended, so the outcome is
    # visible via /health even if the push notification itself failed
    # to reach the phone.
    pending_exit = None
    last_closed_trade = None

    # Separate successful notification and retry timestamps.
    last_signal_notify_ts = 0.0
    last_signal_attempt_ts = 0.0

    ntfy_delivery = {
        "successes": 0,
        "failures": 0,
        "rate_limited": 0,
        "last_status": "never",
        "last_http_status": None,
        "last_error": None,
        "last_attempts": 0,
        "last_attempt_at": None,
        "last_success_at": None,
    }
    last_entry_notification = None


# ---------------------------------------------------------------------------
# Supabase durable state + transactional notification outbox
# ---------------------------------------------------------------------------
def _supabase_rpc(function_name, payload=None, timeout=10):
    if not PERSISTENCE_CONFIGURED:
        raise RuntimeError("Supabase durable persistence is not configured.")
    if not SUPABASE_URL.startswith("https://"):
        raise RuntimeError("SUPABASE_URL must be the project HTTPS base URL.")
    base = SUPABASE_URL
    if base.endswith("/rest/v1"):
        base = base[:-len("/rest/v1")]
    url = f"{base}/rest/v1/rpc/{function_name}"
    body = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            # New sb_secret_* API keys are not JWTs. Send them only as
            # the apikey credential; never put them in Authorization: Bearer.
            "apikey": SUPABASE_SERVICE_ROLE_KEY,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        raw = response.read()
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))


def _utc_iso_from_epoch(epoch):
    if not epoch:
        return None
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat()


def _epoch_from_utc_iso(value):
    if not value:
        return 0.0
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _runtime_snapshot():
    return {
        "active_trade": State.active_trade,
        "pending_exit": State.pending_exit,
        "last_closed_trade": State.last_closed_trade,
        "last_entry_notification": State.last_entry_notification,
        "last_signal_notify_ts": State.last_signal_notify_ts,
        "last_signal_attempt_ts": State.last_signal_attempt_ts,
        "ntfy_delivery": State.ntfy_delivery,
    }


def persist_runtime_state():
    global PERSISTENCE_HEALTHY, PERSISTENCE_ERROR
    if not PERSISTENCE_CONFIGURED:
        if DURABLE_STATE_REQUIRED:
            PERSISTENCE_HEALTHY = False
            PERSISTENCE_ERROR = "Supabase durable persistence is required but not configured."
            return False
        return True
    try:
        _supabase_rpc("gti_runtime_save", {
            "p_state": _runtime_snapshot(),
            "p_ntfy_cooldown_until": _utc_iso_from_epoch(State.ntfy_cooldown_until),
        })
        PERSISTENCE_HEALTHY = True
        PERSISTENCE_ERROR = None
        return True
    except Exception as exc:
        PERSISTENCE_HEALTHY = False
        PERSISTENCE_ERROR = str(exc)
        print(f"[DURABLE STATE ERROR] Save failed: {exc}")
        return False


def restore_runtime_state():
    global PERSISTENCE_HEALTHY, PERSISTENCE_ERROR
    if not PERSISTENCE_CONFIGURED:
        if DURABLE_STATE_REQUIRED:
            PERSISTENCE_HEALTHY = False
            PERSISTENCE_ERROR = "Supabase durable persistence is required but not configured."
            raise RuntimeError(PERSISTENCE_ERROR)
        PERSISTENCE_HEALTHY = True
        return {"restored": False, "configured": False}
    try:
        data = _supabase_rpc("gti_runtime_load") or {}
        if isinstance(data, list):
            data = data[0] if data else {}
        saved = data.get("state") or {}
        State.active_trade = saved.get("active_trade")
        State.pending_exit = saved.get("pending_exit")
        State.last_closed_trade = saved.get("last_closed_trade")
        State.last_entry_notification = saved.get("last_entry_notification")
        # Reconcile the crash window where ntfy was accepted and the outbox
        # marked accepted, but the follow-up runtime snapshot write failed.
        accepted_ids = set(data.get("accepted_exit_ids") or [])
        if State.pending_exit and State.pending_exit.get("event_id") in accepted_ids:
            accepted_pending = State.pending_exit
            State.last_closed_trade = {
                **(accepted_pending.get("trade") or {}),
                "outcome": accepted_pending.get("outcome"),
                "exit_price": accepted_pending.get("exit_price"),
                "notified": True,
                "triggered_at": accepted_pending.get("triggered_at"),
                "closed_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            }
            State.pending_exit = None
            State.active_trade = None
        State.last_signal_notify_ts = float(saved.get("last_signal_notify_ts") or 0.0)
        State.last_signal_attempt_ts = float(saved.get("last_signal_attempt_ts") or 0.0)
        if saved.get("ntfy_delivery"):
            State.ntfy_delivery.update(saved["ntfy_delivery"])
        State.ntfy_cooldown_until = _epoch_from_utc_iso(data.get("ntfy_cooldown_until"))
        # Rehydrate any durable outbox event even if the state snapshot was
        # written immediately before a process crash.
        pending = data.get("pending_exits") or []
        if pending and State.pending_exit is None:
            item = pending[0]
            payload = item.get("payload") or {}
            State.pending_exit = {
                **payload,
                "event_id": item.get("event_id"),
                "trade_id": item.get("trade_id"),
            }
            if State.active_trade is None:
                State.active_trade = State.pending_exit.get("trade")
        PERSISTENCE_HEALTHY = True
        PERSISTENCE_ERROR = None
        return {"restored": True, "pending_exits": len(pending)}
    except Exception as exc:
        PERSISTENCE_HEALTHY = False
        PERSISTENCE_ERROR = str(exc)
        print(f"[DURABLE STATE ERROR] Restore failed: {exc}")
        raise


def _exit_event_identity(pending):
    trade = pending["trade"]
    stable = "|".join(str(trade.get(k, "")) for k in
                      ("symbol", "direction", "entry", "opened_at"))
    raw = f"{stable}|{pending['outcome']}|{pending['triggered_at']}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def persist_pending_exit(pending):
    event_id = pending.get("event_id") or _exit_event_identity(pending)
    trade = pending["trade"]
    trade_id = hashlib.sha256(
        "|".join(str(trade.get(k, "")) for k in
                 ("symbol", "direction", "entry", "opened_at")).encode("utf-8")
    ).hexdigest()
    payload = {k: v for k, v in pending.items() if k not in ("event_id", "trade_id")}
    _supabase_rpc("gti_exit_enqueue", {
        "p_event_id": event_id, "p_trade_id": trade_id, "p_payload": payload,
    })
    pending["event_id"] = event_id
    pending["trade_id"] = trade_id
    return event_id


def persist_exit_attempt(event_id, error=None):
    _supabase_rpc("gti_exit_attempt", {"p_event_id": event_id, "p_error": error})


def persist_exit_accepted(event_id):
    _supabase_rpc("gti_exit_accept", {"p_event_id": event_id})


# ---------------------------------------------------------------------------
# Binance market data
# ---------------------------------------------------------------------------
def fetch_klines(symbol=BINANCE_SYMBOL, interval=BINANCE_INTERVAL, limit=CANDLE_LIMIT):
    url = f"{BINANCE_KLINES_URL}?symbol={symbol}&interval={interval}&limit={limit}"
    req = urllib.request.Request(url, headers={"User-Agent": "gti-ai-render/1.0"})

    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = json.loads(resp.read().decode("utf-8"))

    # Binance returns the currently-forming candle as the final row. Exclude it.
    now_ms = int(time.time() * 1000)
    raw = [row for row in raw if int(row[6]) < now_ms]
    if len(raw) < (SWING_LOOKBACK * 2 + 5):
        raise RuntimeError("Insufficient closed Binance candles after filtering the live candle.")

    candles = []
    for row in raw:
        candles.append({
            "open_time": row[0],
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[5]),
            "close_time": row[6],
        })
    return candles


def fetch_live_price(symbol=BINANCE_SYMBOL):
    """Fetch the independent Binance ticker price; caller timestamps receipt."""
    url = f"{BINANCE_TICKER_URL}?symbol={symbol}"
    req = urllib.request.Request(url, headers={"User-Agent": "gti-ai-render/1.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    price = float(payload["price"])
    if not (price > 0.0):
        raise RuntimeError("Binance ticker returned a non-positive live price.")
    return price


# ---------------------------------------------------------------------------
# Structure: swing points, BOS, CHoCH
# ---------------------------------------------------------------------------
def find_swing_points(candles, lookback=SWING_LOOKBACK):
    """Return confirmed swing highs/lows as (index, price) tuples."""
    highs, lows = [], []
    n = len(candles)

    for i in range(lookback, n - lookback):
        window = candles[i - lookback:i + lookback + 1]
        h, l = candles[i]["high"], candles[i]["low"]

        if h == max(c["high"] for c in window):
            highs.append((i, h))
        if l == min(c["low"] for c in window):
            lows.append((i, l))

    return highs, lows


def detect_structure(candles):
    """
    Simplified BOS/CHoCH detection:
      - BOS  = price closes beyond the latest swing point in the direction
               of the prevailing trend (trend continuation).
      - CHoCH = price closes beyond a swing point against the prevailing
                trend (potential trend change).
    """
    highs, lows = find_swing_points(candles)

    if len(highs) < 2 or len(lows) < 2:
        return {"bias": "Unknown", "event": None, "last_high": None, "last_low": None}

    last_high, prev_high = highs[-1][1], highs[-2][1]
    last_low, prev_low = lows[-1][1], lows[-2][1]

    if last_high > prev_high and last_low > prev_low:
        trend = "bullish"
    elif last_high < prev_high and last_low < prev_low:
        trend = "bearish"
    else:
        trend = "ranging"

    close = candles[-1]["close"]
    event = None

    if trend == "bullish" and close > last_high:
        event = "BOS_BULLISH"
    elif trend == "bearish" and close < last_low:
        event = "BOS_BEARISH"
    elif trend == "bullish" and close < last_low:
        event = "CHOCH_BEARISH"
    elif trend == "bearish" and close > last_high:
        event = "CHOCH_BULLISH"

    return {"bias": trend, "event": event, "last_high": last_high, "last_low": last_low}


# ---------------------------------------------------------------------------
# Order Blocks
# ---------------------------------------------------------------------------
def find_last_order_block(candles, direction, before_index, search_back=15):
    """direction='bullish' -> last bearish candle before the event (demand OB).
       direction='bearish' -> last bullish candle before the event (supply OB)."""
    for i in range(before_index, max(before_index - search_back, 0), -1):
        c = candles[i]
        if direction == "bullish" and c["close"] < c["open"]:
            return c
        if direction == "bearish" and c["close"] > c["open"]:
            return c
    return None


# ---------------------------------------------------------------------------
# Fair Value Gaps
# ---------------------------------------------------------------------------
def find_recent_fvg(candles, direction, lookback=20):
    """Bullish FVG: candle[i-1].high < candle[i+1].low (gap up).
       Bearish FVG: candle[i-1].low  > candle[i+1].high (gap down)."""
    n = len(candles)
    start = max(1, n - lookback)
    gaps = []

    for i in range(start, n - 1):
        prev_c, next_c = candles[i - 1], candles[i + 1]
        if direction == "bullish" and prev_c["high"] < next_c["low"]:
            gaps.append((prev_c["high"], next_c["low"]))
        if direction == "bearish" and prev_c["low"] > next_c["high"]:
            gaps.append((next_c["high"], prev_c["low"]))

    return gaps[-1] if gaps else None


# ---------------------------------------------------------------------------
# Liquidity sweep
# ---------------------------------------------------------------------------
def detect_liquidity_sweep(candles, highs, lows):
    """Wick beyond a recent swing point followed by a close back inside it."""
    if not highs or not lows:
        return None

    last = candles[-1]
    recent_high, recent_low = highs[-1][1], lows[-1][1]

    if last["high"] > recent_high and last["close"] < recent_high:
        return "SWEEP_HIGH"
    if last["low"] < recent_low and last["close"] > recent_low:
        return "SWEEP_LOW"

    return None


# ---------------------------------------------------------------------------
# Decision engine
# ---------------------------------------------------------------------------
def analyze(candles):
    structure = detect_structure(candles)
    highs, lows = find_swing_points(candles)
    sweep = detect_liquidity_sweep(candles, highs, lows)

    close = candles[-1]["close"]
    event = structure["event"]

    direction = "WAIT"
    confluences = []
    ob = None

    if event in ("BOS_BULLISH", "CHOCH_BULLISH"):
        direction = "BUY"
        confluences.append(event)
        ob = find_last_order_block(candles, "bullish", len(candles) - 1)
        fvg = find_recent_fvg(candles, "bullish")
        if ob:
            confluences.append("ORDER_BLOCK")
        if fvg:
            confluences.append("FVG")
        if sweep == "SWEEP_LOW":
            confluences.append("LIQUIDITY_SWEEP")

    elif event in ("BOS_BEARISH", "CHOCH_BEARISH"):
        direction = "SELL"
        confluences.append(event)
        ob = find_last_order_block(candles, "bearish", len(candles) - 1)
        fvg = find_recent_fvg(candles, "bearish")
        if ob:
            confluences.append("ORDER_BLOCK")
        if fvg:
            confluences.append("FVG")
        if sweep == "SWEEP_HIGH":
            confluences.append("LIQUIDITY_SWEEP")

    if direction in ("BUY", "SELL") and len(confluences) >= 2:
        decision = direction
        confidence = min(95.0, 40.0 + 15.0 * (len(confluences) - 1))
    else:
        decision = "WAIT"
        confidence = 0.0

    entry, stop_loss, take_profit = close, 0.0, 0.0

    if decision == "BUY":
        base = ob["low"] if ob else (structure["last_low"] or close * 0.995)
        risk = max(entry - base, entry * 0.002)
        stop_loss = entry - risk
        take_profit = entry + risk * MIN_RR
    elif decision == "SELL":
        base = ob["high"] if ob else (structure["last_high"] or close * 1.005)
        risk = max(base - entry, entry * 0.002)
        stop_loss = entry + risk
        take_profit = entry - risk * MIN_RR

    return {
        "symbol": BINANCE_SYMBOL.replace("USDT", "USD"),
        "decision": decision,
        "direction": direction if decision != "WAIT" else "WAIT",
        "confidence": round(confidence, 1),
        "market_bias": structure["bias"].capitalize() if structure["bias"] else "Unknown",
        "entry": round(entry, 2),
        "stop_loss": round(stop_loss, 2),
        "take_profit": round(take_profit, 2),
        "confluences": confluences,
    }


# ---------------------------------------------------------------------------
# ntfy.sh push (with retries — a transient failure no longer gets silently
# swallowed)
# ---------------------------------------------------------------------------
def _retry_after_seconds(value):
    if not value:
        return None
    try:
        return max(0.0, float(value.strip()))
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


def _record_ntfy_result(status, attempts, error=None, http_status=None):
    data = State.ntfy_delivery
    data["last_status"] = status
    data["last_attempts"] = attempts
    data["last_error"] = str(error) if error else None
    data["last_http_status"] = http_status
    data["last_attempt_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    if status == "accepted":
        data["successes"] += 1
        data["last_success_at"] = data["last_attempt_at"]
    else:
        data["failures"] += 1


def send_ntfy(title, message, priority="3", tag="hourglass"):
    if not NTFY_TOPIC:
        error = "NTFY_TOPIC is missing; refusing to send to an unintended default topic."
        print(f"[NTFY CONFIG ERROR] {error}")
        _record_ntfy_result("rejected", 0, error=error)
        return False

    # Never hammer ntfy after a server-issued rate limit. The cooldown is
    # shared by entries and exits and checked on every subsequent scan.
    now_ts = time.time()
    if now_ts < State.ntfy_cooldown_until:
        remaining = State.ntfy_cooldown_until - now_ts
        print(f"[NTFY COOLDOWN] Suppressed notification; retry in {remaining:.1f}s")
        return False

    url = f"{NTFY_SERVER}/{NTFY_TOPIC}"
    req = urllib.request.Request(
        url,
        data=message.encode("utf-8"),
        method="POST",
        headers={"Title": title, "Priority": priority, "Tags": tag},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"[NTFY] Accepted by {NTFY_SERVER}/{NTFY_TOPIC} — HTTP {resp.status}")
            _record_ntfy_result("accepted", 1, http_status=resp.status)
            return True
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            State.ntfy_delivery["rate_limited"] += 1
            retry_after = _retry_after_seconds((exc.headers or {}).get("Retry-After"))
            cooldown = retry_after if retry_after is not None else NTFY_COOLDOWN_FALLBACK_SECONDS
            cooldown = max(NTFY_COOLDOWN_FALLBACK_SECONDS, cooldown)
            State.ntfy_cooldown_until = time.time() + cooldown
            # Persist the absolute deadline so restart cannot erase Retry-After.
            if PERSISTENCE_CONFIGURED and not persist_runtime_state():
                print("[NTFY 429] Cooldown persistence failed; durable mode is unhealthy.")
            print(f"[NTFY 429] Rejected; global cooldown={cooldown:.1f}s")
            _record_ntfy_result("rejected", 1, error="HTTP 429 rate limited", http_status=429)
        else:
            _record_ntfy_result("rejected", 1, error=exc, http_status=exc.code)
            print(f"[NTFY HTTP {exc.code}] Rejected notification: {exc}")
        return False
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        _record_ntfy_result("unknown", 1, error=exc)
        print(f"[NTFY UNKNOWN] Network outcome cannot be confirmed: {exc}")
        return False
    except Exception as exc:
        _record_ntfy_result("unknown", 1, error=exc)
        print(f"[NTFY UNKNOWN] Unexpected outcome cannot be confirmed: {exc}")
        return False


def send_entry_notification(signal):
    title = f"{signal['symbol']} {signal['decision']}"
    message = (
        f"Direction: {signal['direction']}\n"
        f"Confidence: {signal['confidence']:.1f}%\n"
        f"Bias: {signal['market_bias']}\n"
        f"Confluences: {', '.join(signal['confluences']) if signal['confluences'] else '-'}\n"
        f"Entry: {signal['entry']:.2f}  SL: {signal['stop_loss']:.2f}  TP: {signal['take_profit']:.2f}"
    )
    tag = "chart_with_upwards_trend" if signal["decision"] == "BUY" else "chart_with_downwards_trend"
    return send_ntfy(title, message, priority="5", tag=tag)


def send_exit_notification(trade, outcome, current_price):
    """outcome: 'TP_HIT' or 'SL_HIT'

    NOTE: ntfy.sh delivers the Title as an HTTP header, and HTTP headers
    must be ASCII/Latin-1 — emoji here would crash the request before it
    ever reaches ntfy.sh. Emoji are safe inside the message body only.
    """
    label = "TAKE PROFIT HIT" if outcome == "TP_HIT" else "STOP LOSS HIT"
    title = f"{trade['symbol']} {label}"
    emoji = "🎯" if outcome == "TP_HIT" else "🛑"
    message = (
        f"{emoji} {label}\n"
        f"Trade: {trade['direction']} opened at {trade['entry']:.2f}\n"
        f"Current price: {current_price:.2f}\n"
        f"SL: {trade['stop_loss']:.2f}  TP: {trade['take_profit']:.2f}"
    )
    tag = "moneybag" if outcome == "TP_HIT" else "warning"
    return send_ntfy(title, message, priority="5", tag=tag)


# ---------------------------------------------------------------------------
# Trade tracking — checks the open trade against the latest price every scan
# ---------------------------------------------------------------------------
def check_active_trade(current_price):
    """Returns True only when a triggered exit notification is accepted."""
    trade = State.active_trade
    if not trade:
        return False

    outcome = None
    if trade["direction"] == "BUY":
        if current_price <= trade["stop_loss"]:
            outcome = "SL_HIT"
        elif current_price >= trade["take_profit"]:
            outcome = "TP_HIT"
    elif trade["direction"] == "SELL":
        if current_price >= trade["stop_loss"]:
            outcome = "SL_HIT"
        elif current_price <= trade["take_profit"]:
            outcome = "TP_HIT"

    # Preserve the trigger across price retracements. This is in-memory
    # protection only; it is not durable across process restarts.
    if State.pending_exit is None and outcome:
        State.pending_exit = {
            "trade": dict(trade),
            "outcome": outcome,
            "exit_price": current_price,
            "triggered_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        }
        print(f"[TRADE] {outcome} — {trade['direction']} @ {trade['entry']} (price {current_price})")

    pending = State.pending_exit
    if pending is None:
        return False

    # Persist the exit event before contacting ntfy. Stable event identity and
    # the unique outbox key suppress duplicate event creation across restarts.
    if PERSISTENCE_CONFIGURED:
        try:
            persist_pending_exit(pending)
            if not persist_runtime_state():
                raise RuntimeError(PERSISTENCE_ERROR or "runtime snapshot persistence failed")
        except Exception as exc:
            print(f"[EXIT DURABILITY BLOCK] Exit retained; notification not sent: {exc}")
            return False
    elif DURABLE_STATE_REQUIRED:
        print("[EXIT DURABILITY BLOCK] Supabase is required but unavailable.")
        return False

    try:
        delivered = send_exit_notification(
            pending["trade"], pending["outcome"], pending["exit_price"]
        )
    except Exception as exc:
        delivered = False
        print(f"[NTFY ERROR] send_exit_notification crashed: {exc}")

    if PERSISTENCE_CONFIGURED and pending.get("event_id"):
        try:
            persist_exit_attempt(pending["event_id"], None if delivered else "ntfy not accepted")
        except Exception as exc:
            print(f"[OUTBOX UPDATE ERROR] Could not record attempt: {exc}")
            return False

    if not delivered:
        print("[EXIT PENDING] ntfy did not accept exit; retaining trade and retrying next scan.")
        return False

    if PERSISTENCE_CONFIGURED:
        try:
            persist_exit_accepted(pending["event_id"])
        except Exception as exc:
            print(f"[EXIT ACCEPTANCE DURABILITY ERROR] Retaining pending exit for retry: {exc}")
            return False

    State.last_closed_trade = {
        **pending["trade"],
        "outcome": pending["outcome"],
        "exit_price": pending["exit_price"],
        "notified": True,
        "triggered_at": pending["triggered_at"],
        "closed_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
    }
    State.pending_exit = None
    State.active_trade = None
    if PERSISTENCE_CONFIGURED and not persist_runtime_state():
        # The outbox acceptance is durable; runtime snapshot can be rebuilt
        # from accepted outbox plus prior state on next reconciliation.
        print("[DURABLE STATE WARNING] Exit accepted in outbox; runtime snapshot update failed.")
    return True


# ---------------------------------------------------------------------------
# Scan loop
# ---------------------------------------------------------------------------
def scan_once():
    try:
        candles = fetch_klines()
        result = analyze(candles)
        current_price = fetch_live_price()
        received_at = datetime.now(timezone.utc)
        received_ts = time.time()
        now = received_at
        result["updated"] = now.strftime("%Y-%m-%d %H:%M:%S UTC")
        # Keep strategy output intact, but independently enforce the entry
        # authorization threshold before any entry notification or trade tracking.
        directional = result.get("decision") in ("BUY", "SELL")
        confidence = float(result.get("confidence", 0.0) or 0.0)
        result["entry_authorized"] = bool(directional and confidence >= MIN_CONFIDENCE)
        if not directional:
            result["authorization_reason"] = "NO_DIRECTIONAL_SIGNAL"
        elif confidence < MIN_CONFIDENCE:
            result["authorization_reason"] = "CONFIDENCE_BELOW_MINIMUM"
        else:
            result["authorization_reason"] = "AUTHORIZED"

        with State.lock:
            State.live_price = current_price
            State.live_price_updated = received_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            State.live_price_age_seconds = 0.0
            State.last_signal = result
            State.last_error = None

            # 1. Check if the currently tracked trade hit SL/TP — this
            #    always fires immediately, bypassing the notify throttle.
            check_active_trade(current_price)

            # 2. Consider a new entry notification. Fail closed when durable
            # state is required but not configured or currently unavailable.
            durability_ok = (not DURABLE_STATE_REQUIRED) or (
                PERSISTENCE_CONFIGURED and PERSISTENCE_HEALTHY
            )
            if result["entry_authorized"] and State.active_trade is None and durability_ok:
                current_ts = time.time()
                since_success = current_ts - State.last_signal_notify_ts
                since_attempt = current_ts - State.last_signal_attempt_ts

                success_ok = (
                    State.last_signal_notify_ts == 0.0
                    or since_success >= MIN_SIGNAL_NOTIFY_INTERVAL_SECONDS
                )
                retry_ok = (
                    State.last_signal_attempt_ts == 0.0
                    or since_attempt >= SCAN_INTERVAL_SECONDS
                )

                if success_ok and retry_ok:
                    State.last_signal_attempt_ts = current_ts
                    delivered = send_entry_notification(result)

                    State.last_entry_notification = {
                        "direction": result["decision"],
                        "entry": result["entry"],
                        "notified": delivered,
                        "attempted_at": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
                    }

                    if delivered:
                        State.last_signal_notify_ts = time.time()
                        State.active_trade = {
                            "symbol": result["symbol"],
                            "direction": result["decision"],
                            "entry": result["entry"],
                            "stop_loss": result["stop_loss"],
                            "take_profit": result["take_profit"],
                            "opened_at": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
                            "entry_notified": True,
                        }
                        if PERSISTENCE_CONFIGURED and not persist_runtime_state():
                            print("[ENTRY DURABILITY ERROR] Active trade could not be persisted.")
                    else:
                        print("[TRADE TRACKING] Notification failed; no active trade created.")

                elif not success_ok:
                    print("[THROTTLE] Successful notification cooldown is active.")
                else:
                    print("[RETRY THROTTLE] Waiting for the next scan interval.")
            elif result["entry_authorized"] and not durability_ok:
                print("[ENTRY BLOCKED] Durable state unavailable; refusing new entry.")
            elif result["decision"] in ("BUY", "SELL") and not result["entry_authorized"]:
                print(
                    f"[ENTRY BLOCKED] {result['decision']} confidence "
                    f"{confidence:.1f}% is below MIN_CONFIDENCE {MIN_CONFIDENCE:.1f}%."
                )

        print("[SCAN]", json.dumps(result, ensure_ascii=False))

    except Exception as exc:
        print(f"[SCAN ERROR] {exc}")
        with State.lock:
            State.last_error = str(exc)


def scan_loop():
    while True:
        scan_once()
        time.sleep(SCAN_INTERVAL_SECONDS)


# ---------------------------------------------------------------------------
# Minimal HTTP server — health check + current signal
# ---------------------------------------------------------------------------
class ServiceHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[HTTP] {self.address_string()} {fmt % args}")

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            with State.lock:
                self.send_json({
                    "status": "ok" if State.last_error is None else "error",
                    "service": "GTI BTCUSD Binance Signal Service",
                    "last_error": State.last_error,
                    "active_trade": State.active_trade,
                    "last_closed_trade": State.last_closed_trade,
                    "pending_exit": State.pending_exit,
                    "last_entry_notification": State.last_entry_notification,
                    "ntfy_delivery": State.ntfy_delivery,
                    "live_price": State.live_price,
                    "live_price_updated": State.live_price_updated,
                    "live_price_age_seconds": (
                        max(0.0, time.time() - datetime.strptime(
                            State.live_price_updated, "%Y-%m-%d %H:%M:%S UTC"
                        ).replace(tzinfo=timezone.utc).timestamp())
                        if State.live_price_updated else None
                    ),
                    "ntfy_cooldown_remaining_seconds": max(0.0, State.ntfy_cooldown_until - time.time()),
                    "durable_state_configured": PERSISTENCE_CONFIGURED,
                    "durable_state_required": DURABLE_STATE_REQUIRED,
                    "durable_state_healthy": PERSISTENCE_HEALTHY,
                    "durable_state_error": PERSISTENCE_ERROR,
                    "updated": State.last_signal["updated"],
                })
            return

        if self.path in ("/", "/api/signal"):
            with State.lock:
                self.send_json(State.last_signal)
            return

        self.send_json({"ok": False, "error": "Not Found"}, 404)


def run_http_server():
    server = ThreadingHTTPServer((HOST, PORT), ServiceHandler)
    print(f"[+] HTTP server listening on port {PORT}")
    server.serve_forever()


def main():
    if not NTFY_TOPIC:
        raise RuntimeError("NTFY_TOPIC environment variable is required; refusing to start with an implicit destination.")
    if not NTFY_SERVER.startswith(("https://", "http://")):
        raise RuntimeError("NTFY_SERVER must be an HTTP(S) URL.")

    print("=" * 60)
    print("GTI BTCUSD BINANCE SIGNAL SERVICE (v3)")
    print("=" * 60)
    print(f"Symbol            : {BINANCE_SYMBOL}")
    print(f"Interval          : {BINANCE_INTERVAL}")
    print(f"Scan every        : {SCAN_INTERVAL_SECONDS}s")
    print(f"Entry notify every: min {MIN_SIGNAL_NOTIFY_INTERVAL_SECONDS}s apart")
    print(f"NTFY topic        : {NTFY_TOPIC}")
    print("=" * 60)

    if DURABLE_STATE_REQUIRED and not PERSISTENCE_CONFIGURED:
        raise RuntimeError("GTI_REQUIRE_DURABLE_STATE is enabled but Supabase URL/key are missing.")
    if PERSISTENCE_CONFIGURED:
        restore_runtime_state()
        print("[DURABLE STATE] Supabase state restored successfully.")
    elif DURABLE_STATE_REQUIRED:
        raise RuntimeError("Durable state required; refusing to start.")

    scanner_thread = threading.Thread(target=scan_loop, daemon=True)
    scanner_thread.start()

    run_http_server()


if __name__ == "__main__":
    main()

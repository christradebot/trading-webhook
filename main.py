"""
Trading bot backend — TradingView -> Flask -> Alpaca.

TradingView decides everything; Alpaca only executes. This file translates
between the two and deliberately makes no price judgements of its own: Alpaca's
free IEX data is unreliable on thin small caps (TNON entry $11.51 vs quote
$4.55; RDAC $14.33 vs $7.84), so every price arrives from TradingView.

ENTRY MODES
  BRACKET  (regular hours, 09:30-11:35 ET). Limit entry + take-profit + native
           stop as one Alpaca bracket. The stop rests at the exchange; stop_update
           and exit messages manage it.
  MANUAL   (premarket, 04:00-09:29 ET). A plain extended-hours LIMIT with no
           protective legs, because Alpaca refuses stop orders outside regular
           hours. Requested with "managed":"manual" or take_profit and stop_loss
           both 0, and FORCED for any premarket entry (PREMARKET_FORCE_MANUAL).
           The position is unprotected until the operator acts; the watchdog
           warns once, and EOD flatten is the only automated backstop.

POSITION SIZING (% of account equity)
  qty = floor( min(equity * size_pct/100, buying_power * 0.98) / entry_limit )
  size_pct arrives in every entry from the Pine script's dropdown. A payload
  with no usable size_pct (an alert built from an older script) is sized at
  DEFAULT_SIZE_PCT and logged as such. An ADD buys ADD_SIZE_FRACTION of the
  normal size, capped so the combined position never exceeds MAX_POSITION_PCT.
  The stop distance plays no part in the size: a wider stop is a bigger dollar
  loss at the same size_pct. TradingView alerts freeze their inputs when
  created, so changing the dropdown means recreating the alert.

ENTRY-BAR VOLUME FLOOR
  Enforced here as well as in Pine, because a running TradingView alert holds a
  frozen copy of the script (NCPL and XLAB, 22 Oct, were entered on 93.7K and
  264K against a 300K floor). Every entry must carry "vol". With a floor set for
  the route, a missing or low vol is refused.
    MIN_ENTRY_VOLUME          bracket/RTH route, shares. Default 300000.
    MANUAL_MIN_ENTRY_VOLUME   manual/premarket route. Default 0 (off).

INBOUND MESSAGE TYPES
  entry        bracket order, or plain extended-hours limit if manual
  stop_update  replace the native stop leg's price (ratchet up only)
  exit         cancel resting legs, then close. AT MARKET in the regular
               session; outside it a marketable SELL LIMIT at the sender's
               "exit_limit" (Alpaca refuses market orders in extended hours).
               An exit outside regular hours with no exit_limit is refused loudly.

CREDENTIAL FAILURES (7 Dec)
  The first live start sent live keys to the PAPER endpoint (the LIVE_TRADING
  variable did not exist) and Alpaca answered 40110000 "request is not
  authorized" to every call. The old code treated that as an emergency, called
  flatten about ten times a second and never paused. An authorisation failure
  now raises ONE alert, backs off, and retries; nothing is flattened, because a
  position cannot be closed with credentials Alpaca rejects. The startup log
  states which endpoint (LIVE or PAPER) the bot is talking to.

ACCOUNT TYPE
  A cash account (no margin) spends settled cash only. Startup logs the account
  multiplier, cash, day-trade status and any trading block so this is visible.
"""

import hmac
import logging
import os
import re
import signal
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from zoneinfo import ZoneInfo

from flask import Flask, request

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import (
    ReplaceOrderRequest,
    GetOrdersRequest,
    LimitOrderRequest,
    StopOrderRequest,
    TakeProfitRequest,
    StopLossRequest,
)
from alpaca.trading.enums import OrderSide, TimeInForce, OrderType, OrderClass, QueryOrderStatus
from requests.exceptions import Timeout, ConnectionError

# ============================================================
# Timezones: NY_TZ is what the bot reasons in; MEL_TZ is display only.
# ============================================================
NY_TZ = ZoneInfo("America/New_York")
MEL_TZ = ZoneInfo("Australia/Melbourne")


class DualTZFormatter(logging.Formatter):
    """Stamps each record in New York time and Melbourne time."""

    def formatTime(self, record, datefmt=None):
        et = datetime.fromtimestamp(record.created, NY_TZ)
        mel = datetime.fromtimestamp(record.created, MEL_TZ)
        return f"{et:%Y-%m-%d %H:%M:%S} ET / {mel:%H:%M} Mel"


_fmt = DualTZFormatter("%(asctime)s [%(levelname)s] %(message)s")

log_handler = RotatingFileHandler("bot.log", maxBytes=10 * 1024 * 1024, backupCount=10)
log_handler.setFormatter(_fmt)
stream_handler = logging.StreamHandler()
stream_handler.setFormatter(_fmt)

logging.basicConfig(level=logging.INFO, handlers=[log_handler, stream_handler])
logger = logging.getLogger("trading_bot")

app = Flask(__name__)


def env_bool(name, default=False):
    """Tolerant boolean env var: true/1/yes/y/on (any case, optional quotes)."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().strip("\"'").strip().lower() in ("true", "1", "yes", "y", "on")


def env_float(name, default):
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return float(default)


def env_int(name, default):
    try:
        return int(float(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return int(default)


is_live = env_bool("LIVE_TRADING", False)
MODE = "LIVE" if is_live else "PAPER"
BUILD_TAG = os.getenv("RAILWAY_GIT_COMMIT_SHA", "local")[:8]

logger.info(
    f"--- BOT STARTED: LIVE_TRADING={is_live} (raw value: {os.getenv('LIVE_TRADING')!r}) "
    f"endpoint={MODE} BUILD={BUILD_TAG} ---"
)
if not is_live:
    logger.warning(
        "[BOOT] LIVE_TRADING is not true, so this bot is talking to Alpaca's PAPER endpoint. "
        "Live API keys will be refused there (error 40110000). Set LIVE_TRADING=True in the "
        "service variables to trade the live account."
    )
if os.getenv("APCA_API_BASE_URL"):
    logger.info(
        f"[BOOT] APCA_API_BASE_URL is set ({os.getenv('APCA_API_BASE_URL')}) but this bot does NOT read it; "
        f"LIVE_TRADING alone chooses the {MODE} endpoint."
    )

trading_client = TradingClient(
    (os.getenv("APCA_API_KEY_ID") or "").strip(),
    (os.getenv("APCA_API_SECRET_KEY") or "").strip(),
    paper=not is_live,
)

bot_start_time = time.time()
manager_status = {"last_heartbeat": time.time(), "is_alive": True}
symbol_error_counts = {}
symbol_alert_cooldown = {}

# ============================================================
# CONFIG
# ============================================================
ENTRY_ORDER_TIMEOUT_SECONDS = env_int("ENTRY_ORDER_TIMEOUT_SECONDS", 300)

# Exits: market in the regular session, marketable sell limit outside it.
REGULAR_SESSION_START = os.getenv("REGULAR_SESSION_START", "09:30")
REGULAR_SESSION_END = os.getenv("REGULAR_SESSION_END", "15:59")
EXIT_FILL_TIMEOUT = env_int("EXIT_FILL_TIMEOUT", 60)

# BRACKET window (regular hours) and MANUAL window (premarket), both ET.
TRADING_WINDOW_START = os.getenv("TRADING_WINDOW_START", "09:30")
TRADING_WINDOW_END = os.getenv("TRADING_WINDOW_END", "11:35")
PREMARKET_WINDOW_START = os.getenv("PREMARKET_WINDOW_START", "04:00")
PREMARKET_WINDOW_END = os.getenv("PREMARKET_WINDOW_END", "09:29")

MAX_CONCURRENT_POSITIONS = env_int("MAX_CONCURRENT_POSITIONS", 1)

# Sizing. DEFAULT_SIZE_PCT is used only when a payload has no usable size_pct.
DEFAULT_SIZE_PCT = env_float("DEFAULT_SIZE_PCT", 25.0)
MAX_POSITION_PCT = env_float("MAX_POSITION_PCT", 100.0)
MAX_STOP_DISTANCE_PCT = env_float("MAX_STOP_DISTANCE_PCT", 15.0)  # bracket entries only

MIN_ENTRY_VOLUME = env_float("MIN_ENTRY_VOLUME", 300000)
MANUAL_MIN_ENTRY_VOLUME = env_float("MANUAL_MIN_ENTRY_VOLUME", 0)

# Alpaca refuses a bracket whose stop is not at least one cent below the entry.
MIN_STOP_GAP = env_float("MIN_STOP_GAP", 0.01)

# Fractional positions worth less than this do not use a slot, are not tracked
# and do not trigger the naked-position watchdog (EOD flatten still closes them).
# 7 Dec: three leftover positions (two of them fractional dust) held all slots
# and blocked five signals.
DUST_POSITION_MAX_VALUE = env_float("DUST_POSITION_MAX_VALUE", 1.0)

# ADD (scale-in), once per position.
ADD_ENABLED = env_bool("ADD_ENABLED", True)
ADD_SIZE_FRACTION = env_float("ADD_SIZE_FRACTION", 1.0)
ADD_FILL_TIMEOUT = env_int("ADD_FILL_TIMEOUT", 120)

# 'Asset is not tradable' (42210000) is retried briefly in the background.
NOT_TRADABLE_RETRY_SECONDS = env_int("NOT_TRADABLE_RETRY_SECONDS", 30)
NOT_TRADABLE_RETRY_INTERVAL = env_float("NOT_TRADABLE_RETRY_INTERVAL", 5)
NOT_TRADABLE_MSG = "Asset not tradable"

# Stop re-arm (naked-position watchdog).
REARM_STOP = env_bool("REARM_STOP", True)
MAX_REARM_ATTEMPTS = env_int("MAX_REARM_ATTEMPTS", 3)
REARM_BREACH_PAD_PCT = env_float("REARM_BREACH_PAD_PCT", 0.5)
REARM_FALLBACK_PCT = env_float("REARM_FALLBACK_PCT", 10.0)

# Premarket resting target.
MANUAL_TP = env_bool("MANUAL_TP", True)
TP_ARM_TIMEOUT = env_int("TP_ARM_TIMEOUT", 300)
TP_GUARD_SECONDS = env_int("TP_GUARD_SECONDS", 21600)

ORDERS_HEARTBEAT_SECONDS = env_int("ORDERS_HEARTBEAT_SECONDS", 600)
EOD_FLATTEN_TIME = os.getenv("EOD_FLATTEN_TIME", "15:45")
DEFAULT_SIGNAL_TAG = os.getenv("DEFAULT_SIGNAL_TAG", "UNTAGGED")

# Credential-failure handling.
AUTH_ALERT_INTERVAL = env_int("AUTH_ALERT_INTERVAL", 300)
AUTH_BACKOFF_MAX = env_int("AUTH_BACKOFF_MAX", 60)

# Which strategies may trade, and by which route (prefix match). ADD NEW SCRIPT
# TAGS HERE. If either list is set as an env var in Railway, that value wins and
# the default is never read; the [CONFIG] boot line shows the live lists.
MANUAL_SIGNALS = [t.strip().upper() for t in os.getenv(
    "MANUAL_SIGNALS",
    "KST_X,LOW_TEST,HTF_REVERSAL,BLUE,RETEST,VSA_PM,CHRISBOT").split(",") if t.strip()]
BRACKET_SIGNALS = [t.strip().upper() for t in os.getenv(
    "BRACKET_SIGNALS",
    "KST_X,BLUE,VSA_2BLUE,VSA_2PURP,PMR,CHRISBOT").split(",") if t.strip()]

# Alpaca cannot bracket before 09:30, so any entry inside the premarket window
# is handled as manual whatever legs it carries.
PREMARKET_FORCE_MANUAL = env_bool("PREMARKET_FORCE_MANUAL", True)
ENFORCE_SIGNAL_OWNERSHIP = env_bool("ENFORCE_SIGNAL_OWNERSHIP", True)

# ============================================================
# SHARED STATE
# ============================================================
order_lock = threading.Lock()
recent_signals = {}
SIGNAL_DEDUPE_WINDOW_SECONDS = 15
pending_signal_types = {}

# One not-tradable retry thread per symbol; an exit message cancels it.
not_tradable_lock = threading.Lock()
not_tradable_retrying = set()

# Exits are serialised per symbol; active_exit remembers the working sell limit.
exit_state_lock = threading.Lock()
active_exit = {}            # symbol -> (order_id, limit_price)
exit_locks_guard = threading.Lock()
exit_locks = {}             # symbol -> threading.Lock
EXIT_REPLACING = "REPLACING"
EXIT_FILL_LOOKBACK_GRACE_SECONDS = 30

# Manual-path symbols have no stop leg BY DESIGN.
manual_managed_lock = threading.Lock()
manual_managed_symbols = set()

reject_tally_lock = threading.Lock()
reject_reason_counts = {}

signal_stats_lock = threading.Lock()
signal_stats = defaultdict(lambda: {"entries": 0, "wins": 0, "losses": 0, "pl": 0.0})

force_close_lock = threading.Lock()
force_close_symbols = set()

added_lock = threading.Lock()
added_symbols = set()
add_stop_leg_ids = {}       # symbol -> STOP leg ids that protect ADDs

# The open-orders LIST endpoint does not reliably return both OCO siblings once
# the parent has filled, so the stop leg's id is remembered and looked up directly.
stop_leg_lock = threading.Lock()
stop_leg_ids = {}

# The price the stop SHOULD be at (AMOD, 2 Oct: cancelling a part-filled parent
# took the stop leg with it). A cancelled leg takes its price with it, so the
# price is remembered separately and the watchdog can put a stop back.
stop_price_lock = threading.Lock()
last_known_stop = {}
rearm_attempts = {}

# symbol -> consecutive watchdog cycles with an open position and no live stop.
naked_streak = {}

# Credential state.
auth_lock = threading.Lock()
auth_state = {"ok": True, "since": None, "last_alert": 0.0, "failures": 0}


# ============================================================
# STATE HELPERS
# ============================================================
def remember_stop_price(symbol, price):
    try:
        price = float(price)
    except (TypeError, ValueError):
        return
    if price <= 0:
        return
    with stop_price_lock:
        last_known_stop[symbol] = price


def forget_stop_price(symbol):
    with stop_price_lock:
        last_known_stop.pop(symbol, None)
        rearm_attempts.pop(symbol, None)


def mark_manual(symbol):
    with manual_managed_lock:
        manual_managed_symbols.add(symbol)


def unmark_manual(symbol):
    with manual_managed_lock:
        manual_managed_symbols.discard(symbol)


def is_manual(symbol):
    with manual_managed_lock:
        return symbol in manual_managed_symbols


def remember_stop_leg(symbol, order):
    """Pulls the STOP leg's id out of a submit/replace response."""
    for leg in (getattr(order, "legs", None) or []):
        if leg.type == OrderType.STOP:
            with stop_leg_lock:
                stop_leg_ids[symbol] = leg.id
            logger.info(f"[LEG] {symbol} stop leg id captured: {leg.id}")
            return leg.id
    return None


def forget_stop_leg(symbol):
    with stop_leg_lock:
        stop_leg_ids.pop(symbol, None)


def send_alert(message):
    logger.info(f"ALERT: {message}")


def reject(tag, symbol, message, http_status=200, log_level="info", sig=None):
    """Central reject helper: every rejection is tagged in the log and tallied."""
    key = f"{tag}|{sig.upper()}" if sig else tag
    with reject_tally_lock:
        reject_reason_counts[key] = reject_reason_counts.get(key, 0) + 1
    prefix = f"[REJECT:{tag}]" if not sig else f"[REJECT:{tag}][{sig.upper()}]"
    full_message = f"{prefix} {symbol} — {message}"
    if log_level == "error":
        logger.error(full_message)
    elif log_level == "debug":
        logger.debug(full_message)
    else:
        logger.info(f"ALERT: {full_message}")
    return message, http_status


def log_reject_summary():
    with reject_tally_lock:
        if not reject_reason_counts:
            logger.info("[SUMMARY] No rejected signals today.")
        else:
            parts = ", ".join(
                f"{count}x {key}"
                for key, count in sorted(reject_reason_counts.items(), key=lambda kv: -kv[1])
            )
            logger.info(f"[SUMMARY] Reject reasons today: {parts}")
        reject_reason_counts.clear()


def log_signal_summary():
    with signal_stats_lock:
        if not signal_stats:
            logger.info("[SUMMARY] No entries taken today.")
        else:
            for tag, s in sorted(signal_stats.items()):
                closed = s["wins"] + s["losses"]
                wr = (s["wins"] / closed * 100) if closed else 0.0
                logger.info(
                    f"[SUMMARY] {tag}: entries={s['entries']} closed={closed} "
                    f"W/L={s['wins']}/{s['losses']} ({wr:.0f}%) P/L=${s['pl']:.2f}"
                )
        signal_stats.clear()


# ============================================================
# ERROR CLASSIFICATION
# ============================================================
def is_transient_error(e):
    if isinstance(e, (Timeout, ConnectionError)):
        return True
    err_str = str(e)
    transient = ["429", "500", "502", "503", "504", "timeout", "reset", "temporarily unavailable"]
    return any(i in err_str for i in transient)


def is_not_tradable_error(e):
    """Alpaca's 'asset is not tradable' refusal (code 42210000)."""
    err_str = str(e)
    return "42210000" in err_str or "is not tradable" in err_str.lower()


def is_auth_error(e):
    """True only for a genuine authentication/authorisation failure.

    Alpaca's code 40110000 ("request is not authorized") is the credentials
    refusal. Plain digits are NOT enough: 40310000 (insufficient qty) contains
    '403', and 403 is also used for order-level refusals with a 4031xxxx code."""
    s = str(e)
    low = s.lower()
    if "40110000" in s or "request is not authorized" in low:
        return True
    business_403 = re.search(r'"code"\s*:\s*403\d{5}', s)
    code = getattr(e, "status_code", None)
    if code in (401, 403):
        return not business_403
    return bool(re.search(r"\b(401|403)\b", low)) and ("unauthorized" in low or "forbidden" in low) \
        and not business_403


def note_auth_failure(e, where=""):
    """Alpaca is rejecting the credentials. Alert (rate-limited), never flatten:
    a position cannot be closed with credentials that Alpaca refuses."""
    now = time.time()
    with auth_lock:
        auth_state["failures"] += 1
        if auth_state["ok"]:
            auth_state["ok"] = False
            auth_state["since"] = now
        should_alert = now - auth_state["last_alert"] >= AUTH_ALERT_INTERVAL
        if should_alert:
            auth_state["last_alert"] = now
    if should_alert:
        send_alert(
            f"[CRIT] ALPACA REJECTED THE API CREDENTIALS{(' (' + where + ')') if where else ''}: {e}. "
            f"The bot is talking to the {MODE} endpoint. Check LIVE_TRADING (True = live, anything else "
            f"= paper) and that APCA_API_KEY_ID / APCA_API_SECRET_KEY are the {MODE} pair. NOTHING is "
            f"being flattened or traded; retrying with backoff. Check Alpaca by hand for open positions."
        )


def note_auth_ok():
    with auth_lock:
        was_bad = not auth_state["ok"]
        since = auth_state["since"]
        auth_state["ok"] = True
        auth_state["since"] = None
        auth_state["failures"] = 0
    if was_bad:
        mins = (time.time() - since) / 60 if since else 0
        send_alert(f"[RECOVERED] Alpaca accepted the credentials again after {mins:.1f} min.")


def auth_ok():
    with auth_lock:
        return auth_state["ok"]


def _status_name(order):
    """Order status as a bare lowercase word ('OrderStatus.CANCELED' -> 'canceled')."""
    return str(getattr(order, "status", "")).lower().split(".")[-1]


# ============================================================
# TIME WINDOWS
# ============================================================
def _in_window(start_str, end_str):
    """True if now (New York) is inside start..end, END MINUTE INCLUSIVE.

    Compared at minute resolution: Pine alerts fire on bar close, a second or
    two past the minute, so an end of 09:29 must accept 09:29:59."""
    now_ny = datetime.now(NY_TZ).time().replace(second=0, microsecond=0)
    start = datetime.strptime(start_str, "%H:%M").time()
    end = datetime.strptime(end_str, "%H:%M").time()
    return start <= now_ny <= end


def within_trading_window():
    return _in_window(TRADING_WINDOW_START, TRADING_WINDOW_END)


def within_premarket_window():
    return _in_window(PREMARKET_WINDOW_START, PREMARKET_WINDOW_END)


def within_regular_session():
    """Market orders are accepted (distinct from the narrower bracket-entry window)."""
    return _in_window(REGULAR_SESSION_START, REGULAR_SESSION_END)


# ============================================================
# PRICE / SIZE HELPERS
# ============================================================
def round_tick(price):
    """Whole cents at or above $1; sub-penny only below it."""
    tick = 0.01 if price >= 1.0 else 0.0001
    return round(round(price / tick) * tick, 4)


def size_position(entry_limit, size_pct, buying_power, equity):
    """Shares to buy: a percentage of account EQUITY, bounded by buying power.

    Returns (qty, note). Missing/malformed/zero/over-100 size_pct falls back to
    DEFAULT_SIZE_PCT and the note says so. Always clamped by MAX_POSITION_PCT
    and by 98% of buying power."""
    try:
        pct = float(size_pct)
    except (TypeError, ValueError):
        pct = None

    if pct is not None and 0 < pct <= 100:
        source = "payload"
    else:
        source = f"DEFAULT — payload size_pct was {size_pct!r} (alert built from an older script?)"
        pct = DEFAULT_SIZE_PCT

    pct_applied = min(pct, MAX_POSITION_PCT)
    capped_note = "" if pct_applied == pct else f" (clamped from {pct:g}% by MAX_POSITION_PCT)"

    if entry_limit <= 0:
        return 0, f"entry_limit {entry_limit} is not positive"

    target_value = equity * (pct_applied / 100.0)
    bp_ceiling = buying_power * 0.98
    cap_value = min(target_value, bp_ceiling)
    qty = int(cap_value // entry_limit)
    binding = "buying power" if bp_ceiling < target_value else f"{pct_applied:g}% of equity"

    note = (
        f"%-of-account: {pct_applied:g}% of ${equity:.2f} = ${target_value:.2f} "
        f"[size_pct source: {source}]{capped_note}; bp ceiling ${bp_ceiling:.2f}; "
        f"-> {qty} sh @ {entry_limit}; binding constraint: {binding}"
    )
    return qty, note


def position_value(p):
    try:
        return abs(float(getattr(p, "market_value", 0) or 0))
    except (TypeError, ValueError):
        return 0.0


def is_dust(p):
    """A fractional position worth less than DUST_POSITION_MAX_VALUE."""
    try:
        qty = abs(float(p.qty))
    except (TypeError, ValueError):
        return False
    value = position_value(p)
    return qty < 1 and 0 < value < DUST_POSITION_MAX_VALUE


# ============================================================
# ORDER / POSITION HELPERS
# ============================================================
def get_open_orders(symbol=None, nested=True):
    """Open orders, nested by default. With nested=False the query returned only
    the take-profit leg of a bracket (confirmed live 24 Aug): Alpaca returns OCO
    siblings as LEGS of one another, so a flat query silently loses one."""
    if symbol:
        f = GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol], nested=nested)
    else:
        f = GetOrdersRequest(status=QueryOrderStatus.OPEN, nested=nested)
    return trading_client.get_orders(filter=f)


def flatten_orders(orders):
    """Walks an order list and returns every order AND every nested leg."""
    seen = set()
    out = []

    def walk(o):
        oid = getattr(o, "id", None)
        if oid is not None and oid in seen:
            return
        if oid is not None:
            seen.add(oid)
        out.append(o)
        for leg in (getattr(o, "legs", None) or []):
            walk(leg)

    for o in orders:
        walk(o)
    return out


DEAD_STATUSES = ("filled", "canceled", "cancelled", "expired", "rejected", "done_for_day", "replaced")


def _is_live(order):
    return str(getattr(order, "status", "")).lower().split(".")[-1] not in DEAD_STATUSES


def _get_primary_stop_orders(symbol):
    """Live STOP order(s) for a symbol. Tries the remembered leg id first,
    because the list endpoint drops the stop sibling once the entry fills."""
    with stop_leg_lock:
        leg_id = stop_leg_ids.get(symbol)

    if leg_id:
        try:
            o = trading_client.get_order_by_id(leg_id)
            if o is not None and _is_live(o) and getattr(o, "stop_price", None) is not None:
                return [o]
            logger.info(
                f"[LEG] {symbol} remembered stop leg {leg_id} is no longer live "
                f"(status={getattr(o, 'status', '?')}); falling back to list scan"
            )
            forget_stop_leg(symbol)
        except Exception as e:
            logger.warning(f"[LEG] {symbol} direct lookup of {leg_id} failed: {e}; falling back to list scan")

    stops = []
    for o in flatten_orders(get_open_orders(symbol)):
        if o.type == OrderType.STOP and getattr(o, "stop_price", None) is not None and _is_live(o):
            stops.append(o)
    if stops:
        with stop_leg_lock:
            stop_leg_ids[symbol] = stops[0].id
    return stops


def get_stop_orders(symbol):
    """Every live STOP: the original bracket's leg plus any leg protecting an
    ADD. A stop_update ratchets all of them."""
    stops = list(_get_primary_stop_orders(symbol))
    seen = {str(o.id) for o in stops}
    with stop_leg_lock:
        extra = list(add_stop_leg_ids.get(symbol, []))
    for lid in extra:
        if str(lid) in seen:
            continue
        try:
            o = trading_client.get_order_by_id(lid)
        except Exception as e:
            logger.warning(f"[ADD] {symbol} could not read add stop leg {lid}: {e}")
            continue
        if o is not None and _is_live(o) and getattr(o, "stop_price", None) is not None:
            stops.append(o)
            seen.add(str(o.id))
    return stops


def position_count_safe():
    """Open position count, or -1 if it cannot be determined (EOD must not mark
    the day complete on a failed lookup)."""
    try:
        return len(trading_client.get_all_positions())
    except Exception as e:
        logger.warning(f"Could not count positions: {e}")
        return -1


def open_exposure_count():
    """Slots consumed: open positions (dust excluded) plus resting unfilled
    entries, counted as distinct symbols."""
    symbols = {p.symbol for p in trading_client.get_all_positions() if not is_dust(p)}
    for o in flatten_orders(get_open_orders()):
        if o.side == OrderSide.BUY:
            symbols.add(o.symbol)
    return len(symbols)


def get_position(symbol):
    for p in trading_client.get_all_positions():
        if p.symbol == symbol:
            return p
    return None


def position_gone(symbol):
    try:
        return get_position(symbol) is None
    except Exception:
        return False


def retry_replace_order(order_id, replace_request, retries=3, delay=1.0):
    for attempt in range(1, retries + 1):
        try:
            return trading_client.replace_order_by_id(order_id, replace_request)
        except Exception as e:
            if attempt == retries or not is_transient_error(e):
                raise
            logger.warning(f"Transient error replacing {order_id} ({attempt}/{retries}): {e}")
            time.sleep(delay)


def retry_cancel_order(order_id, retries=3, delay=1.0):
    for attempt in range(1, retries + 1):
        try:
            return trading_client.cancel_order_by_id(order_id)
        except Exception as e:
            if attempt == retries or not is_transient_error(e):
                raise
            logger.warning(f"Transient error cancelling {order_id} ({attempt}/{retries}): {e}")
            time.sleep(delay)


def cancel_resting_legs(symbol):
    """Cancels every open order for a symbol before a close. Closing while a
    bracket sibling still rests leaves a stray order that can fire later
    against a position that no longer exists (AMIX)."""
    cancelled = 0
    try:
        for o in flatten_orders(get_open_orders(symbol)):
            try:
                retry_cancel_order(o.id)
                cancelled += 1
            except Exception as e:
                logger.warning(f"Could not cancel {o.id} for {symbol}: {e}")
    except Exception as e:
        logger.warning(f"Could not list open orders for {symbol}: {e}")

    # The list endpoint can drop a stop sibling once its parent has filled, so
    # also cancel any ADD-protection stop legs by their remembered ids.
    with stop_leg_lock:
        add_ids = list(add_stop_leg_ids.get(symbol, []))
    for lid in add_ids:
        try:
            trading_client.cancel_order_by_id(lid)
            cancelled += 1
        except Exception as e:
            logger.debug(f"[ADD] {symbol} add stop leg {lid} not cancelled (probably already gone): {e}")
    return cancelled


def verify_legs_cancelled(symbol, timeout_s=3.0, poll_s=0.4):
    """Polls until no open SELL order or leg remains. Bounded on purpose:
    waiting indefinitely would be worse than a stray order."""
    deadline = time.time() + timeout_s
    remaining = []
    while True:
        try:
            remaining = [o for o in flatten_orders(get_open_orders(symbol)) if o.side == OrderSide.SELL]
        except Exception as e:
            logger.warning(f"Could not verify leg cancellation for {symbol}: {e}")
            return False, []
        if not remaining:
            return True, []
        if time.time() >= deadline:
            return False, remaining
        time.sleep(poll_s)


def close_position_with_retry(symbol, reason, attempts=3, delay=1.0):
    """Closes a position, retrying on failure. A close that fails AFTER the legs
    were cancelled leaves an unprotected position."""
    for attempt in range(1, attempts + 1):
        try:
            trading_client.close_position(symbol)
            return True
        except Exception as e:
            if position_gone(symbol):
                logger.info(f"[EXIT] {symbol} — already flat before close completed ({reason})")
                return True
            if attempt == attempts:
                with force_close_lock:
                    force_close_symbols.add(symbol)
                send_alert(
                    f"[CRIT] Failed to close {symbol} after {attempts} attempts ({reason}): {e} — "
                    f"POSITION MAY BE UNPROTECTED (legs already cancelled). "
                    f"Registered for retry every cycle until flat."
                )
                return False
            logger.warning(f"Close attempt {attempt}/{attempts} failed for {symbol}: {e}. Retrying...")
            time.sleep(delay)
    return False


# ============================================================
# EXIT STATE
# ============================================================
def set_active_exit(symbol, order_id, limit_price):
    with exit_state_lock:
        active_exit[symbol] = (order_id, limit_price)


def clear_active_exit(symbol, order_id=None):
    """Forget the working exit. With order_id, only if it is still THAT order."""
    with exit_state_lock:
        cur = active_exit.get(symbol)
        if cur is not None and (order_id is None or cur[0] == order_id):
            active_exit.pop(symbol, None)


def exit_superseded(symbol, order_id):
    """True if a newer exit has replaced this one."""
    with exit_state_lock:
        cur = active_exit.get(symbol)
    return cur is not None and cur[0] != order_id


def get_working_exit(symbol):
    """(order_id, limit) of the extended-hours exit still resting, or None. A
    partially filled exit is still working."""
    with exit_state_lock:
        cur = active_exit.get(symbol)
    if not cur or cur[0] == EXIT_REPLACING:
        return None
    try:
        o = trading_client.get_order_by_id(cur[0])
    except Exception as e:
        logger.warning(f"[EXIT] {symbol} could not read the working exit {cur[0]}: {e}")
        return None
    if _is_live(o):
        return cur
    clear_active_exit(symbol, cur[0])
    return None


def exit_lock_for(symbol):
    with exit_locks_guard:
        lock = exit_locks.get(symbol)
        if lock is None:
            lock = exit_locks[symbol] = threading.Lock()
        return lock


def summarize_exit_fills(orders, opened_at):
    """Sums EVERY sell fill since the position opened (a close can be several
    orders: partial fills, a replaced exit, duplicate exits).
    Returns (qty, avg_price, n_orders, order_types, last_fill_time)."""
    total_qty = 0.0
    total_val = 0.0
    n = 0
    types = set()
    last = None
    floor = opened_at - timedelta(seconds=EXIT_FILL_LOOKBACK_GRACE_SECONDS)
    for o in orders:
        if o.side != OrderSide.SELL:
            continue
        try:
            fq = float(getattr(o, "filled_qty", 0) or 0)
            fp = float(getattr(o, "filled_avg_price", 0) or 0)
        except (TypeError, ValueError):
            continue
        if fq <= 0 or fp <= 0:
            continue
        ts = getattr(o, "submitted_at", None) or getattr(o, "created_at", None)
        try:
            if ts is not None and ts < floor:
                continue
        except TypeError:
            pass
        total_qty += fq
        total_val += fq * fp
        n += 1
        types.add(str(getattr(o, "type", "")).lower().split(".")[-1])
        ft = getattr(o, "filled_at", None)
        if ft is not None and (last is None or ft > last):
            last = ft
    avg = (total_val / total_qty) if total_qty > 0 else 0.0
    return total_qty, avg, n, types, last


def watch_exit_fill(symbol, order_id, want_qty, reason):
    """Follows an extended-hours exit until it fills, dies, or times out. A LIMIT
    can rest unfilled; without this the operator would believe they were flat."""
    deadline = time.time() + EXIT_FILL_TIMEOUT
    while time.time() < deadline:
        time.sleep(5)
        if exit_superseded(symbol, order_id):
            return
        try:
            o = trading_client.get_order_by_id(order_id)
        except Exception:
            continue

        status = _status_name(o)
        try:
            filled = int(float(getattr(o, "filled_qty", 0) or 0))
        except (TypeError, ValueError):
            filled = 0

        if status == "filled":
            clear_active_exit(symbol, order_id)
            unmark_manual(symbol)
            pending_signal_types.pop(symbol, None)
            send_alert(f"[EXIT] {symbol} — FLAT. {filled} sh sold ({reason})")
            return

        if status in ("canceled", "cancelled", "rejected", "expired"):
            if exit_superseded(symbol, order_id):
                return
            clear_active_exit(symbol, order_id)
            if position_gone(symbol):
                unmark_manual(symbol)
                pending_signal_types.pop(symbol, None)
                send_alert(f"[EXIT] {symbol} — flat ({reason}); exit order ended {status.upper()}")
                return
            send_alert(
                f"[CRIT] {symbol} EXIT ORDER {status.upper()} ({reason}) — "
                f"{filled} of {want_qty} sh sold. YOU ARE STILL LONG. Close it by hand."
            )
            return

    if exit_superseded(symbol, order_id):
        return

    try:
        still = get_position(symbol)
    except Exception:
        still = None

    if still is None:
        clear_active_exit(symbol, order_id)
        unmark_manual(symbol)
        pending_signal_types.pop(symbol, None)
        send_alert(f"[EXIT] {symbol} — flat ({reason})")
        return

    send_alert(
        f"[CRIT] {symbol} EXIT LIMIT STILL RESTING after {EXIT_FILL_TIMEOUT}s ({reason}) — "
        f"you are STILL LONG {still.qty} sh. The limit is above the bid, or the book is "
        f"too thin to take it. Close it by hand at Alpaca."
    )


def close_position_extended(symbol, qty, limit_price, reason):
    """Closes a position outside regular hours with a marketable SELL LIMIT
    (close_position() submits a MARKET order, which Alpaca refuses in extended
    hours). limit_price comes from the Pine script, already discounted below the
    bar low so it is marketable; this function makes no price judgement."""
    try:
        sell = LimitOrderRequest(
            symbol=symbol,
            qty=qty,
            side=OrderSide.SELL,
            time_in_force=TimeInForce.DAY,
            limit_price=round_tick(limit_price),
            extended_hours=True,
        )
        placed = trading_client.submit_order(sell)
    except Exception as e:
        send_alert(
            f"[CRIT] {symbol} EXTENDED-HOURS EXIT FAILED to submit ({reason}): {e} — "
            f"you are STILL LONG {qty} sh and NOTHING is resting. Close it by hand."
        )
        return False

    set_active_exit(symbol, placed.id, round_tick(limit_price))
    send_alert(
        f"[EXIT] {symbol} — extended-hours SELL LIMIT {qty} sh @ ${round_tick(limit_price)} "
        f"({reason}) | Order ID: {placed.id} | NOT a market order — watching it fill"
    )
    threading.Thread(
        target=watch_exit_fill, args=(symbol, placed.id, qty, reason), daemon=True
    ).start()
    return True


# ============================================================
# STOP RE-ARM (naked-position watchdog)
# ============================================================
def rearm_stop(position):
    """Puts a standalone STOP back under a bracket position that lost its leg.

    Indifferent to HOW the stop went missing (cancelled bracket parent, rejected
    leg, manual cancel). Outcomes: RESTORED at the remembered level; BREACHED
    (price already passed it, so the stop goes just under market); or GAVE UP
    after MAX_REARM_ATTEMPTS. It never closes a position."""
    symbol = position.symbol
    if not REARM_STOP:
        return
    tries = rearm_attempts.get(symbol, 0)
    if tries >= MAX_REARM_ATTEMPTS:
        send_alert(
            f"[CRIT] {symbol} still has NO STOP after {tries} re-arm attempts — "
            f"not retrying. CLOSE IT BY HAND or accept it is unprotected."
        )
        return

    try:
        qty = abs(int(float(position.qty)))
        current = float(position.current_price)
        entry = float(position.avg_entry_price)
    except (TypeError, ValueError) as e:
        send_alert(f"[CRIT] {symbol} re-arm could not read the position — {e}. Still unprotected.")
        return

    if qty < 1 or current <= 0:
        return

    with stop_price_lock:
        want = last_known_stop.get(symbol)

    source = "remembered"
    if want is None or want <= 0:
        want = entry * (1.0 - REARM_FALLBACK_PCT / 100.0)
        source = f"fallback {REARM_FALLBACK_PCT:.0f}% under entry"

    breached = want >= current
    if breached:
        want = current * (1.0 - REARM_BREACH_PAD_PCT / 100.0)

    want = round_tick(want)
    if want <= 0:
        send_alert(f"[CRIT] {symbol} re-arm price computed as ${want} — cannot place a stop. Unprotected.")
        return

    def _submit(price):
        return trading_client.submit_order(StopOrderRequest(
            symbol=symbol, qty=qty, side=OrderSide.SELL,
            time_in_force=TimeInForce.DAY, stop_price=price,
        ))

    rearm_attempts[symbol] = tries + 1
    try:
        placed = _submit(want)
    except Exception as e:
        # The position's price can be a few seconds stale. Alpaca's refusal
        # carries the live market_price, so retry once just under that.
        m = re.search(r'"market_price"\s*:\s*"([\d.]+)"', str(e))
        if m and "stop price must be less than current price" in str(e):
            try:
                want = round_tick(float(m.group(1)) * (1.0 - REARM_BREACH_PAD_PCT / 100.0))
                breached = True
                placed = _submit(want)
            except Exception as e2:
                send_alert(
                    f"[CRIT] {symbol} re-arm FAILED (attempt {tries + 1}/{MAX_REARM_ATTEMPTS}) — {e2}. "
                    f"Position of {qty} sh is UNPROTECTED."
                )
                return
        else:
            send_alert(
                f"[CRIT] {symbol} re-arm FAILED (attempt {tries + 1}/{MAX_REARM_ATTEMPTS}) — {e}. "
                f"Position of {qty} sh is UNPROTECTED."
            )
            return

    with stop_leg_lock:
        stop_leg_ids[symbol] = placed.id
    remember_stop_price(symbol, want)
    naked_streak.pop(symbol, None)
    rearm_attempts.pop(symbol, None)

    if breached:
        send_alert(
            f"[REARM] {symbol} stop RESTORED at ${want} for {qty} sh — but price "
            f"${current:.4f} had ALREADY passed the intended level while unprotected, so this "
            f"sits {REARM_BREACH_PAD_PCT}% under market, not where the stop belonged. "
            f"Worse exit than intended; better than none. Order ID: {placed.id}"
        )
    else:
        send_alert(
            f"[REARM] {symbol} stop RESTORED at ${want} for {qty} sh ({source}) — "
            f"position is protected again. Order ID: {placed.id}"
        )


# ============================================================
# POSITION MANAGER — housekeeping only
# ============================================================
def position_manager_loop():
    last_equity_log = 0.0
    eod_flatten_triggered_date = None
    last_eod_failure_alert = 0.0
    last_orders_debug = 0.0
    last_orders_snapshot = None
    auth_fail_count = 0

    open_positions_tracked = {}
    cancel_requested_order_ids = set()
    manual_reminder_sent = set()
    dust_logged = set()

    while True:
        try:
            manager_status["last_heartbeat"] = time.time()
            manager_status["is_alive"] = True
            now = time.time()
            now_ny_dt = datetime.now(NY_TZ)

            # EOD flatten, keyed off the NEW YORK date (the operator is in
            # Melbourne, where one US session spans two local dates). Per symbol:
            # cancel the legs, verify they are gone, then close with retries —
            # close_all_positions did not reliably cancel first (TOPS, 22 Sep: a
            # market sell filled ZERO because the legs reserved the shares).
            current_date_str = now_ny_dt.strftime("%Y-%m-%d")
            eod_target_time = datetime.strptime(EOD_FLATTEN_TIME, "%H:%M").time()

            if now_ny_dt.time() >= eod_target_time and eod_flatten_triggered_date != current_date_str:
                try:
                    eod_positions = trading_client.get_all_positions()
                except Exception as e:
                    if is_auth_error(e):
                        raise
                    eod_positions = None
                    if time.time() - last_eod_failure_alert >= 60:
                        send_alert(f"[CRIT] EOD could not list positions: {e} — retrying.")
                        last_eod_failure_alert = time.time()

                if eod_positions is not None:
                    if eod_positions:
                        send_alert(
                            f"[EOD] Reached {EOD_FLATTEN_TIME} ET. Flattening "
                            f"{len(eod_positions)} position(s): "
                            f"{[p.symbol for p in eod_positions]}"
                        )

                    all_flat = True
                    for p in eod_positions:
                        sym = p.symbol
                        cancelled = cancel_resting_legs(sym)
                        clear, remaining = verify_legs_cancelled(sym)
                        if not clear and remaining:
                            send_alert(
                                f"[EOD] {sym} — {len(remaining)} sell leg(s) still visible after "
                                f"cancel; closing anyway. A live leg reserves the shares and the "
                                f"market order fills ZERO."
                            )
                        if close_position_with_retry(sym, "eod_flatten"):
                            send_alert(
                                f"[EOD] {sym} — closed {p.qty} shares "
                                f"(cancelled {cancelled} leg(s), legs_clear={clear})"
                            )
                        else:
                            all_flat = False

                    try:
                        leftovers = flatten_orders(get_open_orders())
                        for o in leftovers:
                            try:
                                retry_cancel_order(o.id)
                            except Exception as e:
                                logger.warning(f"[EOD] could not cancel {o.id} for {o.symbol}: {e}")
                        if leftovers:
                            send_alert(f"[EOD] Cancelled {len(leftovers)} remaining open order(s).")
                    except Exception as e:
                        logger.warning(f"[EOD] could not list open orders: {e}")

                    # Only mark the day done when the account is actually flat.
                    if all_flat and position_count_safe() == 0:
                        send_alert("[EOD] Account is flat.")
                        time.sleep(3)
                        log_reject_summary()
                        log_signal_summary()
                        eod_flatten_triggered_date = current_date_str
                    elif time.time() - last_eod_failure_alert >= 60:
                        send_alert(
                            "[CRIT] EOD flatten incomplete — still holding. Retrying every cycle. "
                            "If this persists past the close the position carries overnight."
                        )
                        last_eod_failure_alert = time.time()

            if now - last_equity_log >= 3600:
                try:
                    account = trading_client.get_account()
                    equity = float(account.equity)
                    bp = float(account.buying_power)
                    note = "" if abs(bp - equity) < 1.0 else f" [WARN: BP/equity {bp / equity:.2f}x]"
                    logger.info(f"ACCOUNT EQUITY: ${equity:.2f} | Buying Power: ${bp:.2f}{note}")
                    last_equity_log = now
                except Exception as e:
                    if is_auth_error(e):
                        raise
                    logger.warning(f"Failed to log account equity: {e}")

            with force_close_lock:
                stuck = list(force_close_symbols)
            for sym in stuck:
                if position_gone(sym):
                    with force_close_lock:
                        force_close_symbols.discard(sym)
                    send_alert(f"[EXIT] {sym} — position confirmed flat, cleared from force-close retry.")
                    continue
                try:
                    cancel_resting_legs(sym)
                    trading_client.close_position(sym)
                    send_alert(f"[EXIT] {sym} — force-close retry submitted.")
                except Exception as e:
                    logger.warning(f"Force-close retry failed for {sym}: {e}")

            all_positions = trading_client.get_all_positions()
            auth_fail_count = 0
            note_auth_ok()

            # Fractional dust does not use a slot, is not tracked, and does not
            # trigger the watchdog. EOD flatten (above) still closes it.
            positions = []
            for p in all_positions:
                if is_dust(p):
                    if p.symbol not in dust_logged:
                        dust_logged.add(p.symbol)
                        logger.info(
                            f"[DUST] {p.symbol} qty {p.qty} (~${position_value(p):.2f}) is below "
                            f"${DUST_POSITION_MAX_VALUE:g} — ignored (no slot, no tracking, no watchdog)"
                        )
                else:
                    positions.append(p)
                    dust_logged.discard(p.symbol)
            current_symbols = {p.symbol for p in positions}

            # Close detection.
            for symbol in set(open_positions_tracked.keys()) - current_symbols:
                info = open_positions_tracked.pop(symbol)
                sig = info.get("signal", DEFAULT_SIGNAL_TAG)
                try:
                    lookback_start = info["opened_at"] - timedelta(minutes=5)
                    peak = info.get("peak_qty", info["qty"])

                    exit_qty, exit_avg, exit_n, exit_types, exit_last = 0.0, 0.0, 0, set(), None
                    for attempt in range(3):
                        recent = trading_client.get_orders(
                            filter=GetOrdersRequest(
                                status=QueryOrderStatus.CLOSED,
                                symbols=[symbol],
                                limit=50,
                                after=lookback_start,
                                nested=False,
                            )
                        )
                        exit_qty, exit_avg, exit_n, exit_types, exit_last = summarize_exit_fills(
                            recent, info["opened_at"]
                        )
                        if exit_qty >= peak - 0.5 or attempt == 2:
                            break
                        time.sleep(1.5)

                    if exit_n:
                        exit_price = exit_avg
                        qty = exit_qty
                        pl = (exit_price - info["entry_price"]) * qty
                        pl_pct = ((exit_price / info["entry_price"]) - 1) * 100
                        exit_time = exit_last.astimezone(NY_TZ).strftime("%H:%M:%S") if exit_last else "?"
                        tag = "[WIN]" if pl >= 0 else "[LOSS]"
                        short = f" | WARNING: sold {qty:g} of {peak:g} sh — fills not all visible yet" \
                            if qty < peak - 0.5 else ""
                        logger.info(
                            f"{tag} {symbol} [{sig}] entry ${info['entry_price']:.4f} -> "
                            f"exit ${exit_price:.4f} @ {exit_time} ET | qty {qty:g} | "
                            f"P/L: ${pl:.2f} ({pl_pct:+.2f}%) | exit: {'/'.join(sorted(exit_types))} "
                            f"({exit_n} order(s)){short}"
                        )
                        with signal_stats_lock:
                            s = signal_stats[sig]
                            s["pl"] += pl
                            if pl >= 0:
                                s["wins"] += 1
                            else:
                                s["losses"] += 1
                    else:
                        logger.info(
                            f"[?] {symbol} [{sig}] closed | qty {info['qty']:g} | "
                            f"(exit fill details unavailable after 3 attempts)"
                        )
                except Exception as e:
                    if is_auth_error(e):
                        raise
                    logger.warning(f"Could not log close summary for {symbol}: {e}")

                symbol_error_counts[symbol] = 0
                symbol_alert_cooldown.pop(symbol, None)
                pending_signal_types.pop(symbol, None)
                manual_reminder_sent.discard(symbol)
                unmark_manual(symbol)
                forget_stop_leg(symbol)
                with added_lock:
                    added_symbols.discard(symbol)
                with stop_leg_lock:
                    add_stop_leg_ids.pop(symbol, None)

            for p in positions:
                if p.symbol not in open_positions_tracked:
                    open_positions_tracked[p.symbol] = {
                        "qty": float(p.qty),
                        "entry_price": float(p.avg_entry_price),
                        "opened_at": datetime.now(timezone.utc),
                        "signal": pending_signal_types.get(p.symbol, DEFAULT_SIGNAL_TAG),
                        "peak_qty": float(p.qty),
                    }
                else:
                    tracked = open_positions_tracked[p.symbol]
                    tracked["peak_qty"] = max(tracked.get("peak_qty", 0.0), float(p.qty))
                    tracked["qty"] = float(p.qty)
                    tracked["entry_price"] = float(p.avg_entry_price)

            all_open_orders = flatten_orders(get_open_orders())

            # Naked-position watchdog. A BRACKET position with no live stop is an
            # emergency and keeps alerting; a MANUAL position has no stop by
            # design and gets ONE reminder.
            for p in positions:
                if is_manual(p.symbol):
                    if p.symbol not in manual_reminder_sent:
                        manual_reminder_sent.add(p.symbol)
                        send_alert(
                            f"[MANUAL] {p.symbol} filled premarket with NO protective stop (qty {p.qty}). "
                            f"Set the stop and target by hand. EOD flatten at {EOD_FLATTEN_TIME} ET is the only "
                            f"automated backstop."
                        )
                    continue
                try:
                    live_stops = get_stop_orders(p.symbol)
                except Exception:
                    live_stops = []
                if live_stops:
                    naked_streak.pop(p.symbol, None)
                else:
                    naked_streak[p.symbol] = naked_streak.get(p.symbol, 0) + 1
                    if naked_streak[p.symbol] == 2:
                        send_alert(
                            f"[CRIT] {p.symbol} has an OPEN POSITION and NO LIVE STOP ORDER "
                            f"(qty {p.qty}) — position is unprotected."
                        )
                        rearm_stop(p)
            for sym in list(naked_streak.keys()):
                if sym not in current_symbols:
                    naked_streak.pop(sym, None)
            for sym in list(last_known_stop.keys()):
                if sym not in current_symbols:
                    forget_stop_price(sym)

            # [ORDERS] prints when it CHANGES, plus a heartbeat.
            if positions:
                stop_orders = [o for o in all_open_orders if o.type == OrderType.STOP]
                snapshot = (
                    tuple(sorted((o.symbol, str(o.type).split('.')[-1], str(o.status).split('.')[-1], str(o.stop_price)) for o in all_open_orders)),
                    tuple(sorted(p.symbol for p in positions)),
                    tuple(sorted(manual_managed_symbols)),
                    tuple(sorted((k, str(v)) for k, v in stop_leg_ids.items())),
                )
                changed = snapshot != last_orders_snapshot
                stale = (now - last_orders_debug) >= ORDERS_HEARTBEAT_SECONDS
                if changed or stale:
                    logger.info(
                        f"[ORDERS] visible={[(o.symbol, str(o.type).split('.')[-1], str(o.status).split('.')[-1], str(o.stop_price)) for o in all_open_orders]} "
                        f"| stop_legs={[(o.symbol, str(o.stop_price)) for o in stop_orders]} "
                        f"| positions={[p.symbol for p in positions]} "
                        f"| manual={sorted(manual_managed_symbols)} "
                        f"| remembered_legs={dict(stop_leg_ids)}"
                        f"{'' if changed else '  (heartbeat — unchanged)'}"
                    )
                    last_orders_snapshot = snapshot
                    last_orders_debug = now
            else:
                last_orders_snapshot = None

            cancel_requested_order_ids &= {o.id for o in all_open_orders}

            # Stale entry cleanup.
            for o in all_open_orders:
                if o.side == OrderSide.BUY:
                    age = (datetime.now(timezone.utc) - o.created_at).total_seconds()
                    if age >= ENTRY_ORDER_TIMEOUT_SECONDS and o.id not in cancel_requested_order_ids:
                        # A PARTIALLY filled bracket is the dangerous case:
                        # cancelling the parent takes the stop leg with it (AMOD,
                        # 2 Oct). The cancel still happens, but the watchdog is
                        # primed to re-arm on the very next cycle.
                        try:
                            part = int(float(getattr(o, "filled_qty", 0) or 0))
                        except (TypeError, ValueError):
                            part = 0
                        try:
                            retry_cancel_order(o.id)
                            cancel_requested_order_ids.add(o.id)
                            if part < 1 and o.symbol in current_symbols:
                                # A stale unfilled ADD on an open position: only
                                # the add is abandoned; a new add may be tried.
                                with added_lock:
                                    added_symbols.discard(o.symbol)
                                send_alert(
                                    f"[TIMEOUT] Requested cancel for stale unfilled ADD on {o.symbol} after "
                                    f"{age:.0f}s — the open position is unchanged."
                                )
                            elif part < 1:
                                pending_signal_types.pop(o.symbol, None)
                                unmark_manual(o.symbol)
                                send_alert(
                                    f"[TIMEOUT] Requested cancel for stale unfilled entry for {o.symbol} "
                                    f"after {age:.0f}s — slot frees once Alpaca confirms."
                                )
                            elif is_manual(o.symbol):
                                send_alert(
                                    f"[TIMEOUT] {o.symbol} manual entry was PARTIALLY filled ({part} sh); the "
                                    f"unfilled remainder was cancelled after {age:.0f}s. The {part} sh are real "
                                    f"and have NO stop — manage them by hand."
                                )
                            else:
                                naked_streak[o.symbol] = 1
                                send_alert(
                                    f"[TIMEOUT] {o.symbol} entry was PARTIALLY filled ({part} sh) and has been "
                                    f"cancelled after {age:.0f}s — this also kills the bracket's stop leg. "
                                    f"Re-arming the stop on the next cycle; the tag is kept because the "
                                    f"position is real."
                                )
                        except Exception as e:
                            if is_auth_error(e):
                                raise
                            send_alert(f"[CRIT] Failed to cancel stale entry {o.id} for {o.symbol}: {e}")

        except Exception as e:
            if is_auth_error(e):
                # Credentials refused: alert once, back off, retry. NEVER flatten.
                note_auth_failure(e, "position manager")
                auth_fail_count += 1
                backoff = min(AUTH_BACKOFF_MAX, 5 * (2 ** min(auth_fail_count - 1, 4)))
                end = time.time() + backoff
                while time.time() < end:
                    manager_status["last_heartbeat"] = time.time()
                    manager_status["is_alive"] = True
                    time.sleep(1)
                continue
            logger.warning(f"Transient error in position manager: {e}. Retrying...")

        time.sleep(2)


def position_manager():
    while True:
        try:
            position_manager_loop()
        except Exception as e:
            logger.exception(f"Position manager crashed: {e}")
            manager_status["is_alive"] = False
        time.sleep(5)


def verify_account_on_boot():
    """Logs which endpoint the bot is on and the account facts that matter for
    live trading. Runs in the background so a slow Alpaca cannot block boot."""
    for attempt in range(1, 4):
        try:
            a = trading_client.get_account()
            note_auth_ok()
            mult = str(getattr(a, "multiplier", "?"))
            cash_acct = mult in ("1", "1.0")
            logger.info(
                f"[BOOT] Connected to Alpaca {MODE}. status={getattr(a, 'status', '?')} "
                f"equity=${float(a.equity):.2f} cash=${float(getattr(a, 'cash', 0) or 0):.2f} "
                f"buying_power=${float(a.buying_power):.2f} multiplier={mult} "
                f"({'CASH account, no margin: spends settled cash only' if cash_acct else 'margin account'}) "
                f"day_trades={getattr(a, 'daytrade_count', '?')} pdt={getattr(a, 'pattern_day_trader', '?')}"
            )
            if getattr(a, "trading_blocked", False) or getattr(a, "account_blocked", False):
                send_alert(
                    f"[CRIT] Alpaca reports this account is BLOCKED (trading_blocked="
                    f"{getattr(a, 'trading_blocked', '?')}, account_blocked={getattr(a, 'account_blocked', '?')}) — "
                    f"entries will be refused."
                )
            if getattr(a, "pattern_day_trader", False):
                send_alert("[CRIT] Alpaca flags this account as a PATTERN DAY TRADER — check its day-trade limits.")
            return
        except Exception as e:
            if is_auth_error(e):
                note_auth_failure(e, "startup check")
            else:
                logger.warning(f"[BOOT] account check {attempt}/3 failed: {e}")
            time.sleep(5 * attempt)


threading.Thread(target=position_manager, daemon=True).start()
threading.Thread(target=verify_account_on_boot, daemon=True).start()


def handle_shutdown(signum, frame):
    logger.info("Shutdown signal received.")
    sys.exit(0)


signal.signal(signal.SIGINT, handle_shutdown)
signal.signal(signal.SIGTERM, handle_shutdown)


def note_if_auth(e, where):
    if is_auth_error(e):
        note_auth_failure(e, where)


def log_startup_config():
    logger.info(
        f"[CONFIG] mode={MODE} | bracket_window={TRADING_WINDOW_START}-{TRADING_WINDOW_END} ET | "
        f"premarket_manual_window={PREMARKET_WINDOW_START}-{PREMARKET_WINDOW_END} ET | "
        f"max_concurrent={MAX_CONCURRENT_POSITIONS} | max_stop_dist={MAX_STOP_DISTANCE_PCT}% | "
        f"entry_timeout={ENTRY_ORDER_TIMEOUT_SECONDS}s | eod_flatten={EOD_FLATTEN_TIME} ET | "
        f"min_stop_gap=${MIN_STOP_GAP:.2f} | dust<${DUST_POSITION_MAX_VALUE:g}"
    )
    logger.info(
        f"[CONFIG] sizing=% OF ACCOUNT EQUITY from the script's size_pct | ceiling {MAX_POSITION_PCT:g}% "
        f"of equity (includes an add) | qty = min(equity x size_pct, 98% of buying power) / entry_limit | "
        f"no usable size_pct -> DEFAULT_SIZE_PCT={DEFAULT_SIZE_PCT:g}%. The stop distance does NOT change "
        f"the size."
    )
    logger.info(
        f"[CONFIG] signals allowed — manual/premarket: {', '.join(MANUAL_SIGNALS)} | "
        f"bracket/RTH: {', '.join(BRACKET_SIGNALS)}. Anything else is rejected as SIGNAL_NOT_ALLOWED."
    )
    logger.info(
        f"[CONFIG] entry-bar volume floor: bracket/RTH "
        f"{'OFF' if MIN_ENTRY_VOLUME <= 0 else f'{MIN_ENTRY_VOLUME:,.0f} sh'} | manual/premarket "
        f"{'OFF' if MANUAL_MIN_ENTRY_VOLUME <= 0 else f'{MANUAL_MIN_ENTRY_VOLUME:,.0f} sh'}. An entry "
        f"with no 'vol' is rejected as VOL_MISSING when a floor is set."
    )
    logger.info(
        f"[CONFIG] premarket routing: {'FORCED MANUAL' if PREMARKET_FORCE_MANUAL else 'payload decides'} | "
        f"ownership check: {'ON' if ENFORCE_SIGNAL_OWNERSHIP else 'OFF'} | "
        f"add-once: {'ON' if ADD_ENABLED else 'OFF'} (x{ADD_SIZE_FRACTION:g}, fill timeout {ADD_FILL_TIMEOUT}s) | "
        f"not-tradable retry: {'OFF' if NOT_TRADABLE_RETRY_SECONDS <= 0 else f'{NOT_TRADABLE_RETRY_SECONDS}s'}"
    )
    logger.info(
        f"[CONFIG] exits: {REGULAR_SESSION_START}-{REGULAR_SESSION_END} ET at MARKET; outside it a SELL LIMIT "
        f"at the sender's exit_limit (watched {EXIT_FILL_TIMEOUT}s). No exit_limit outside regular hours = "
        f"REFUSED. EOD flatten {EOD_FLATTEN_TIME} ET is the last backstop. Credential failures alert, back "
        f"off and retry; they never flatten."
    )
    if os.getenv("WEBHOOK_SECRET"):
        logger.info("[CONFIG] webhook secret: SET")
    else:
        logger.error("[CONFIG] webhook secret: NOT SET — every webhook will be refused until WEBHOOK_SECRET is configured")


log_startup_config()


# ============================================================
# ROUTES (read-only status)
# ============================================================
@app.route("/health", methods=["GET"])
def health():
    alive = manager_status["is_alive"]
    heartbeat_age = time.time() - manager_status["last_heartbeat"]
    is_healthy = alive and heartbeat_age < 30
    try:
        positions_count = len(trading_client.get_all_positions())
    except Exception:
        positions_count = 0
    payload = {
        "alive": alive,
        "mode": MODE,
        "credentials_ok": auth_ok(),
        "build": BUILD_TAG,
        "heartbeat_age": round(heartbeat_age, 2),
        "positions": positions_count,
        "manual_positions": sorted(manual_managed_symbols),
        "uptime_hours": round((time.time() - bot_start_time) / 3600.0, 2),
        "now_et": datetime.now(NY_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "now_melbourne": datetime.now(MEL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
    }
    return (payload, 200) if is_healthy else (payload, 500)


@app.route("/reject-summary", methods=["GET"])
def reject_summary():
    with reject_tally_lock:
        return dict(reject_reason_counts), 200


@app.route("/signal-summary", methods=["GET"])
def signal_summary():
    with signal_stats_lock:
        return {k: dict(v) for k, v in signal_stats.items()}, 200


# ============================================================
# SIGNAL OWNERSHIP / WHITELIST
# ============================================================
def owns_position(symbol, data):
    """Is the sender of this message the script that opened the position?

    A Pine script cannot see whether its entry was accepted. If the bot rejected
    it the script still believes it is in a trade and eventually sends an exit,
    which would close whatever real position exists on the symbol (22 Sep: a
    rejected KST RTH entry closed an unrelated premarket position in GRML).
    Messages with no signal tag are allowed through. Returns (ok, reason)."""
    if not ENFORCE_SIGNAL_OWNERSHIP:
        return True, None

    claimed = str(data.get("signal", "")).upper()
    if not claimed:
        return True, None

    owner = pending_signal_types.get(symbol)
    if owner is None:
        return True, None

    if claimed != owner:
        return False, (
            f"'{claimed}' does not own this position — it was opened by "
            f"'{owner}'. Ignoring so a phantom position cannot close a real one"
        )
    return True, None


def signal_allowed(signal_type, manual_mode):
    allowed = MANUAL_SIGNALS if manual_mode else BRACKET_SIGNALS
    if "*" in allowed:
        return True
    return any(signal_type.startswith(prefix) for prefix in allowed)


# ============================================================
# PREMARKET RESTING TARGET
# ============================================================
def arm_manual_take_profit(symbol, buy_order_id, tp_price, signal_type):
    """Waits for a premarket BUY to fill, then rests a SELL LIMIT at the target
    for the quantity ACTUALLY filled, and keeps guarding it: if the position goes
    to zero while the sell is still open, the sell is cancelled (a sell that
    outlives its position fills into a SHORT). Runs on its own thread; if it
    fails the position is exactly what it would have been without it."""
    try:
        tp_rounded = round_tick(tp_price)
        deadline = time.time() + TP_ARM_TIMEOUT
        filled_qty = 0

        while time.time() < deadline:
            time.sleep(2.0)
            try:
                o = trading_client.get_order_by_id(buy_order_id)
            except Exception as e:
                logger.warning(f"[TP] {symbol} could not read the buy order — {e}")
                continue
            try:
                filled_qty = int(float(getattr(o, "filled_qty", 0) or 0))
            except (TypeError, ValueError):
                filled_qty = 0
            status = _status_name(o)
            if status in ("canceled", "cancelled", "expired", "rejected", "filled"):
                break

        if filled_qty < 1:
            send_alert(
                f"[TP] {symbol} [{signal_type}] buy did not fill within {TP_ARM_TIMEOUT}s — "
                f"no target placed. Nothing is resting."
            )
            return

        try:
            sell = LimitOrderRequest(
                symbol=symbol,
                qty=filled_qty,
                side=OrderSide.SELL,
                time_in_force=TimeInForce.DAY,
                limit_price=tp_rounded,
                extended_hours=True,
            )
            placed = trading_client.submit_order(sell)
        except Exception as e:
            send_alert(
                f"[CRIT] {symbol} [{signal_type}] TARGET ORDER FAILED — {e}. "
                f"You are holding {filled_qty} sh with NO target and NO stop. Manage it by hand."
            )
            return

        send_alert(
            f"[TP] {symbol} [{signal_type}] target RESTING at ${tp_rounded} for {filled_qty} sh "
            f"(extended hours). If you exit by hand, CANCEL IT — or let this thread do it. "
            f"Order ID: {placed.id}"
        )

        guard_until = time.time() + TP_GUARD_SECONDS
        while time.time() < guard_until:
            time.sleep(10.0)
            try:
                st = _status_name(trading_client.get_order_by_id(placed.id))
            except Exception:
                continue
            # TERMINAL statuses only: PARTIALLY_FILLED must keep the guard running.
            if st in ("filled", "canceled", "cancelled", "expired", "rejected"):
                if st == "filled":
                    send_alert(f"[TP] {symbol} [{signal_type}] target FILLED at ${tp_rounded}.")
                return
            try:
                held = {p.symbol for p in trading_client.get_all_positions()}
            except Exception:
                continue
            if symbol not in held:
                try:
                    trading_client.cancel_order_by_id(placed.id)
                    send_alert(
                        f"[TP] {symbol} [{signal_type}] position is flat but the target was still "
                        f"resting — CANCELLED it. A sell that outlives its position goes short."
                    )
                except Exception as e:
                    send_alert(
                        f"[CRIT] {symbol} could not cancel the orphaned target — {e}. "
                        f"CANCEL IT BY HAND NOW or it will fill you short at ${tp_rounded}."
                    )
                return
    except Exception as e:
        send_alert(f"[CRIT] {symbol} take-profit watcher crashed — {e}. No target is resting.")


# ============================================================
# ADD (scale-in)
# ============================================================
def adjust_add_size(qty, position, entry_limit, equity):
    """Sizes an ADD: ADD_SIZE_FRACTION of the normal size, capped so the combined
    position stays inside MAX_POSITION_PCT of equity. Returns (qty, note)."""
    try:
        existing_qty = abs(int(float(position.qty)))
    except (TypeError, ValueError):
        existing_qty = 0
    existing_value = position_value(position)
    if existing_value <= 0:
        try:
            existing_value = existing_qty * float(position.current_price)
        except (TypeError, ValueError):
            existing_value = existing_qty * entry_limit
    scaled = int(qty * ADD_SIZE_FRACTION)
    room_value = equity * (MAX_POSITION_PCT / 100.0) - existing_value
    qty_room = int(room_value // entry_limit) if room_value > 0 else 0
    final = max(0, min(scaled, qty_room))
    note = (
        f"ADD: normal size {qty} x {ADD_SIZE_FRACTION:g} = {scaled} sh; position holds {existing_qty} sh "
        f"(${existing_value:.2f}); cap {MAX_POSITION_PCT:.0f}% of ${equity:.2f} leaves room for {qty_room} sh -> {final} sh"
    )
    return final, note


def arm_add_protection(symbol, buy_order_id, tp_price, stop_price, signal_type):
    """Bracket-route ADD: waits for the add BUY to fill, then protects JUST the
    added shares with their own OCO (target + stop), falling back to a plain
    stop. The original bracket keeps protecting the original shares. If both
    fail the alert says so; the Pine exit and the EOD flatten still cover them."""
    try:
        deadline = time.time() + ADD_FILL_TIMEOUT
        filled_qty = 0
        terminal = False
        while time.time() < deadline:
            time.sleep(2.0)
            try:
                o = trading_client.get_order_by_id(buy_order_id)
            except Exception as e:
                logger.warning(f"[ADD] {symbol} could not read the add buy — {e}")
                continue
            try:
                filled_qty = int(float(getattr(o, "filled_qty", 0) or 0))
            except (TypeError, ValueError):
                filled_qty = 0
            if _status_name(o) in ("canceled", "cancelled", "expired", "rejected", "filled"):
                terminal = True
                break

        if not terminal:
            # Still resting: stop it filling later at a stale price, then protect what filled.
            try:
                retry_cancel_order(buy_order_id)
            except Exception as e:
                logger.warning(f"[ADD] {symbol} could not cancel the unfilled add buy — {e}")
            time.sleep(1.0)
            try:
                o = trading_client.get_order_by_id(buy_order_id)
                filled_qty = int(float(getattr(o, "filled_qty", 0) or 0))
            except Exception:
                pass

        if filled_qty < 1:
            with added_lock:
                added_symbols.discard(symbol)
            send_alert(
                f"[ADD] {symbol} [{signal_type}] the add did not fill within {ADD_FILL_TIMEOUT}s — nothing was added. "
                f"The original position is unchanged."
            )
            return

        if position_gone(symbol):
            send_alert(
                f"[ADD] {symbol} [{signal_type}] the position closed while the add was filling — {filled_qty} sh may "
                f"have been bought after the exit. CHECK ALPACA."
            )
            return

        stop_rounded = round_tick(stop_price)
        tp_rounded = round_tick(tp_price) if tp_price and tp_price > 0 else None
        placed = None
        kind = ""
        if tp_rounded:
            try:
                placed = trading_client.submit_order(LimitOrderRequest(
                    symbol=symbol,
                    qty=filled_qty,
                    side=OrderSide.SELL,
                    time_in_force=TimeInForce.DAY,
                    limit_price=tp_rounded,
                    order_class=OrderClass.OCO,
                    take_profit=TakeProfitRequest(limit_price=tp_rounded),
                    stop_loss=StopLossRequest(stop_price=stop_rounded),
                ))
                kind = f"OCO target ${tp_rounded} / stop ${stop_rounded}"
            except Exception as e:
                logger.warning(f"[ADD] {symbol} OCO protection refused ({e}) — falling back to a plain stop")
                placed = None
        if placed is None:
            try:
                placed = trading_client.submit_order(StopOrderRequest(
                    symbol=symbol,
                    qty=filled_qty,
                    side=OrderSide.SELL,
                    time_in_force=TimeInForce.DAY,
                    stop_price=stop_rounded,
                ))
                kind = f"plain STOP ${stop_rounded} (no target on the added shares)"
            except Exception as e:
                send_alert(
                    f"[CRIT] {symbol} [{signal_type}] ADD FILLED ({filled_qty} sh) but its protection FAILED — {e}. "
                    f"The added shares have NO resting stop. The script's exit (closes the whole position) and the "
                    f"EOD flatten still cover them. Consider closing by hand."
                )
                return

        stop_id = None
        for leg in (getattr(placed, "legs", None) or []):
            if leg.type == OrderType.STOP:
                stop_id = leg.id
        if stop_id is None and getattr(placed, "type", None) == OrderType.STOP:
            stop_id = placed.id
        if stop_id is not None:
            with stop_leg_lock:
                add_stop_leg_ids.setdefault(symbol, []).append(stop_id)

        send_alert(
            f"[ADD] {symbol} [{signal_type}] add FILLED {filled_qty} sh; protected with {kind}. "
            f"Order ID: {placed.id} — stop_update now ratchets both stops."
        )
    except Exception as e:
        send_alert(f"[CRIT] {symbol} add-protection watcher crashed — {e}. Check the added shares by hand.")


# ============================================================
# NOT-TRADABLE RETRY
# ============================================================
def cancel_not_tradable_retry(symbol):
    """Tells a pending retry for this symbol to stop. True if one was pending.
    Called by handle_exit: a late retry must not open a trade the script has
    already given up on."""
    with not_tradable_lock:
        if symbol in not_tradable_retrying:
            not_tradable_retrying.discard(symbol)
            return True
    return False


def not_tradable_retry_loop(data, symbol, signal_type):
    """Background retry for an entry Alpaca refused as 'not tradable'. Each
    attempt is a complete pass through handle_entry, so every check (window,
    volume floor, slot, position/add state, duplicate guard, sizing) is re-run;
    the retry can never enter anything a fresh alert would have been refused."""
    deadline = time.time() + NOT_TRADABLE_RETRY_SECONDS
    attempt = 0
    try:
        while time.time() < deadline:
            time.sleep(NOT_TRADABLE_RETRY_INTERVAL)

            with not_tradable_lock:
                still_wanted = symbol in not_tradable_retrying
            if not still_wanted:
                logger.info(f"[RETRY] {symbol} [{signal_type}] not-tradable retry cancelled (exit received)")
                return

            attempt += 1
            try:
                msg, status = handle_entry(data, symbol, signal_type, time.time(), in_retry=True)
            except Exception as e:
                send_alert(f"[CRIT] {symbol} [{signal_type}] not-tradable retry crashed on attempt {attempt}: {e}")
                return

            if msg == NOT_TRADABLE_MSG:
                continue

            if msg == "Success":
                send_alert(
                    f"[RETRY] {symbol} [{signal_type}] entry went through on retry attempt {attempt} "
                    f"(Alpaca accepted the symbol again)."
                )
            else:
                logger.info(
                    f"[RETRY] {symbol} [{signal_type}] retry stopped on attempt {attempt} — "
                    f"entry was not placed: {msg}"
                )
            return

        send_alert(
            f"[CRIT] {symbol} [{signal_type}] still NOT TRADABLE after {NOT_TRADABLE_RETRY_SECONDS}s of retries — "
            f"giving up. No entry was placed. Check Alpaca's asset status and the exchange halt list."
        )
    finally:
        with not_tradable_lock:
            not_tradable_retrying.discard(symbol)


def handle_not_tradable(data, symbol, signal_type, err, in_retry):
    """First failure: record NOT_TRADABLE as its own reject and start the
    background retry. Failures inside the retry are quiet."""
    if in_retry:
        logger.info(f"[RETRY] {symbol} [{signal_type}] still not tradable — {err}")
        return NOT_TRADABLE_MSG, 503

    if NOT_TRADABLE_RETRY_SECONDS <= 0:
        return reject(
            "NOT_TRADABLE", symbol,
            f"Alpaca refused the entry as not tradable ({err}) — retry is OFF, nothing was placed",
            http_status=503, log_level="error", sig=signal_type,
        )

    with not_tradable_lock:
        already = symbol in not_tradable_retrying
        if not already:
            not_tradable_retrying.add(symbol)

    if already:
        return reject(
            "NOT_TRADABLE", symbol,
            f"Alpaca refused the entry as not tradable ({err}) — a retry for this symbol is already running",
            http_status=503, sig=signal_type,
        )

    result = reject(
        "NOT_TRADABLE", symbol,
        f"Alpaca refused the entry as not tradable ({err}) — retrying every "
        f"{NOT_TRADABLE_RETRY_INTERVAL:g}s for up to {NOT_TRADABLE_RETRY_SECONDS}s",
        http_status=503, sig=signal_type,
    )
    threading.Thread(
        target=not_tradable_retry_loop, args=(data, symbol, signal_type), daemon=True
    ).start()
    return result


# ============================================================
# ENTRY
# ============================================================
def handle_entry(data, symbol, signal_type, start_time, in_retry=False):
    try:
        entry_limit = float(data["entry_limit"])
    except (KeyError, ValueError, TypeError) as e:
        return reject("MALFORMED", symbol, f"malformed entry payload — {e}",
                      http_status=400, sig=signal_type)

    # take_profit / stop_loss are optional on a manual entry.
    try:
        stop_loss = float(data.get("stop_loss", 0) or 0)
        take_profit = float(data.get("take_profit", 0) or 0)
    except (ValueError, TypeError) as e:
        return reject("MALFORMED", symbol, f"malformed tp/sl values — {e}",
                      http_status=400, sig=signal_type)

    # Manual mode: explicitly requested, or implied by both legs being zero.
    managed = str(data.get("managed", "")).lower()
    manual_mode = managed == "manual" or (stop_loss == 0 and take_profit == 0)

    # Premarket is always the manual route: Alpaca cannot bracket before 09:30,
    # so a premarket payload carrying legs is converted, not refused (CIGL, 14
    # Oct). The take_profit is kept and still arms a resting sell limit.
    if PREMARKET_FORCE_MANUAL and not manual_mode and within_premarket_window():
        logger.info(
            f"[ROUTE] {symbol} [{signal_type}] arrived premarket with bracket legs "
            f"(sl={stop_loss}, tp={take_profit}) — Alpaca cannot bracket before 09:30, "
            f"so this is being handled as a MANUAL entry."
        )
        manual_mode = True

    if manual_mode:
        stop_loss = 0.0   # never submitted on this route

    # Whitelist first: a tag that is not being traded never reaches the broker.
    if not signal_allowed(signal_type, manual_mode):
        route = "manual/premarket" if manual_mode else "bracket/RTH"
        allowed = MANUAL_SIGNALS if manual_mode else BRACKET_SIGNALS
        return reject(
            "SIGNAL_NOT_ALLOWED", symbol,
            f"'{signal_type}' is not permitted on the {route} route "
            f"(allowed: {', '.join(allowed)}) — check for a stale TradingView alert",
            sig=signal_type,
        )

    # ---- ENTRY-BAR VOLUME FLOOR (server-side copy) --------------------------
    route_label = "manual/premarket" if manual_mode else "bracket/RTH"
    vol_floor = MANUAL_MIN_ENTRY_VOLUME if manual_mode else MIN_ENTRY_VOLUME

    bar_vol = None
    raw_vol = data.get("vol")
    if raw_vol is not None:
        try:
            bar_vol = float(raw_vol)
        except (ValueError, TypeError):
            bar_vol = None

    alert_min_vol = data.get("min_vol")
    script_ver = str(data.get("ver", "none"))
    vol_txt = "not sent" if bar_vol is None else f"{bar_vol:,.0f}"
    vol_note = (
        f" | vol={vol_txt} alert_floor={alert_min_vol if alert_min_vol is not None else 'not sent'} "
        f"server_floor={vol_floor:,.0f} ver={script_ver}"
    )

    if vol_floor > 0:
        if bar_vol is None:
            return reject(
                "VOL_MISSING", symbol,
                f"no usable 'vol' in the entry payload (ver={script_ver}) and the {route_label} "
                f"floor is {vol_floor:,.0f} sh — this alert was built from a script that does not "
                f"send entry-bar volume. Delete it and recreate it from the current saved script",
                sig=signal_type,
            )
        if bar_vol < vol_floor:
            return reject(
                "VOLUME_TOO_LOW", symbol,
                f"entry bar volume {bar_vol:,.0f} is under the {route_label} floor of "
                f"{vol_floor:,.0f} sh (alert's own floor: "
                f"{alert_min_vol if alert_min_vol is not None else 'not sent'}, ver={script_ver})",
                sig=signal_type,
            )
        try:
            if alert_min_vol is not None and float(alert_min_vol) < vol_floor:
                logger.warning(
                    f"[VOL] {symbol} [{signal_type}] this alert's own floor ({alert_min_vol}) is "
                    f"lower than the server floor ({vol_floor:,.0f}) — the server floor is what "
                    f"applied. Recreate the alert if the lower number was not intended."
                )
        except (ValueError, TypeError):
            pass

    if manual_mode:
        if not within_premarket_window():
            now_ny_str = datetime.now(NY_TZ).strftime("%H:%M:%S")
            return reject(
                "PREMARKET_WINDOW", symbol,
                f"manual entry arrived at {now_ny_str} ET, outside "
                f"{PREMARKET_WINDOW_START}-{PREMARKET_WINDOW_END} ET (entry={entry_limit})",
                sig=signal_type,
            )
        if entry_limit <= 0:
            return reject("ENTRY_INVALID", symbol, f"entry_limit must be positive (got {entry_limit})",
                          sig=signal_type)
    else:
        if not within_trading_window():
            now_ny_str = datetime.now(NY_TZ).strftime("%H:%M:%S")
            return reject(
                "WINDOW", symbol,
                f"arrived at {now_ny_str} ET, outside {TRADING_WINDOW_START}-{TRADING_WINDOW_END} ET "
                f"(entry={entry_limit}, sl={stop_loss}, tp={take_profit})",
                sig=signal_type,
            )
        if not stop_loss > 0:
            return reject("SL_INVALID", symbol, f"stop_loss must be positive (got {stop_loss})", sig=signal_type)
        if not stop_loss < entry_limit:
            return reject("SL_GE_ENTRY", symbol, f"stop_loss ({stop_loss}) must be below entry ({entry_limit})",
                          sig=signal_type)
        if take_profit == 0.0:
            return reject("TP_NOT_SET", symbol, "take_profit is 0.0 — target not set on this ticker's chart",
                          sig=signal_type)
        if not entry_limit < take_profit:
            return reject("TP_LE_ENTRY", symbol, f"entry ({entry_limit}) must be below take_profit ({take_profit})",
                          sig=signal_type)

        # Alpaca's absolute minimum gap (DCX, 24 Sep): widen rather than let the submit fail.
        if entry_limit - stop_loss < MIN_STOP_GAP:
            widened = round_tick(entry_limit - MIN_STOP_GAP)
            if widened <= 0:
                return reject(
                    "PRICE_TOO_LOW", symbol,
                    f"entry {entry_limit} is below the ${MIN_STOP_GAP:.2f} minimum stop gap — "
                    f"a bracket cannot be placed on this price",
                    sig=signal_type,
                )
            logger.info(
                f"[STOP] {symbol} stop widened {stop_loss} -> {widened} to meet Alpaca's "
                f"${MIN_STOP_GAP:.2f} minimum gap below entry {entry_limit}"
            )
            stop_loss = widened

        stop_distance_pct = ((entry_limit - stop_loss) / entry_limit) * 100
        if stop_distance_pct > MAX_STOP_DISTANCE_PCT:
            return reject(
                "STOP_TOO_WIDE", symbol,
                f"stop distance {stop_distance_pct:.2f}% exceeds MAX_STOP_DISTANCE_PCT={MAX_STOP_DISTANCE_PCT}%",
                sig=signal_type,
            )

    # ---- ADD (scale-in): is this message an add to a real, open position? ----
    is_add = False
    add_position = None
    if ADD_ENABLED and str(data.get("add", "")).lower() in ("true", "1", "yes"):
        try:
            add_position = get_position(symbol)
        except Exception as e:
            note_if_auth(e, "add position check")
            return reject("POSITION_CHECK_FAILED", symbol, f"could not verify position for an add: {e}",
                          http_status=500, log_level="error", sig=signal_type)
        if add_position is None:
            logger.info(
                f"[ADD] {symbol} [{signal_type}] add requested but there is NO open position — the script "
                f"believed it was in a trade that is not real. Handling as a NORMAL entry."
            )
        else:
            owned, why = owns_position(symbol, data)
            if not owned:
                return reject("NOT_OWNER", symbol, f"add ignored — {why}", sig=signal_type)
            with added_lock:
                already = symbol in added_symbols
            if already:
                return reject("ADD_ALREADY", symbol,
                              "this position has already been added to once — no further adds", sig=signal_type)
            is_add = True

    with order_lock:
        now = time.time()
        for k in [k for k, t in recent_signals.items() if now - t >= SIGNAL_DEDUPE_WINDOW_SECONDS]:
            recent_signals.pop(k, None)
        dedupe_key = (symbol, signal_type + ("_ADD" if is_add else ""))
        if recent_signals.get(dedupe_key) is not None:
            return reject("DUPLICATE", symbol, f"duplicate entry within {SIGNAL_DEDUPE_WINDOW_SECONDS}s",
                          sig=signal_type)

        try:
            in_use = 0 if is_add else open_exposure_count()   # an add uses the slot it already holds
            if in_use >= MAX_CONCURRENT_POSITIONS:
                return reject("CONCURRENCY_CAP", symbol,
                              f"{in_use}/{MAX_CONCURRENT_POSITIONS} slots in use", sig=signal_type)
        except Exception as e:
            note_if_auth(e, "concurrency check")
            return reject("CONCURRENCY_CHECK_FAILED", symbol,
                          f"could not verify concurrency cap, rejecting for safety: {e}",
                          http_status=500, log_level="error", sig=signal_type)

        try:
            account = trading_client.get_account()
            buying_power = float(account.buying_power)
            equity = float(account.equity)
        except Exception as e:
            note_if_auth(e, "buying power check")
            return reject("BUYING_POWER_CHECK_FAILED", symbol,
                          f"could not check buying power, rejecting for safety: {e}",
                          http_status=500, log_level="error", sig=signal_type)

        if getattr(account, "trading_blocked", False) or getattr(account, "account_blocked", False):
            return reject("ACCOUNT_BLOCKED", symbol,
                          "Alpaca reports trading is blocked on this account — no order was sent",
                          http_status=503, log_level="error", sig=signal_type)

        # SIZING: a percentage of account equity from the script's size_pct.
        qty, size_note = size_position(entry_limit, data.get("size_pct"), buying_power, equity)
        logger.info(f"[SIZE] {symbol} [{signal_type}] {size_note}")
        if is_add:
            qty, add_note = adjust_add_size(qty, add_position, entry_limit, equity)
            size_note = add_note
            logger.info(f"[SIZE] {symbol} [{signal_type}] {add_note}")

        if qty < 1:
            return reject("INSUFFICIENT_BP", symbol,
                          f"computed size is 0 shares at entry={entry_limit} — {size_note}",
                          sig=signal_type)

        try:
            if is_add:
                # An ADD is a plain limit BUY; protection is attached after the fill.
                order = LimitOrderRequest(
                    symbol=symbol, qty=qty, side=OrderSide.BUY,
                    time_in_force=TimeInForce.DAY,
                    limit_price=round_tick(entry_limit),
                    extended_hours=manual_mode,
                )
            elif manual_mode:
                # Plain extended-hours LIMIT (TIF must be DAY; no legs).
                order = LimitOrderRequest(
                    symbol=symbol, qty=qty, side=OrderSide.BUY,
                    time_in_force=TimeInForce.DAY,
                    limit_price=round_tick(entry_limit),
                    extended_hours=True,
                )
            else:
                order = LimitOrderRequest(
                    symbol=symbol, qty=qty, side=OrderSide.BUY,
                    time_in_force=TimeInForce.DAY,
                    limit_price=round_tick(entry_limit),
                    order_class=OrderClass.BRACKET,
                    take_profit=TakeProfitRequest(limit_price=round_tick(take_profit)),
                    stop_loss=StopLossRequest(stop_price=round_tick(stop_loss)),
                )

            # Recorded BEFORE the call, so a failing submit is not retried by the
            # same alert seconds later as a fresh attempt (DCX: four [CRIT] in 20s).
            recent_signals[dedupe_key] = now
            submitted = trading_client.submit_order(order)

            if is_add:
                # Deliberately NOT touching the owner tag, manual flag, remembered
                # stop leg/price or entry stats: the original position's.
                with added_lock:
                    added_symbols.add(symbol)
                latency_ms = (time.time() - start_time) * 1000
                send_alert(
                    f"[ADD] {symbol} [{signal_type}] qty={qty} limit={entry_limit} "
                    f"{'(extended hours, no resting legs) ' if manual_mode else ''}| {size_note} | "
                    f"equity=${equity:.2f} bp=${buying_power:.2f}{vol_note} | Order ID: {submitted.id} | "
                    f"Status: {submitted.status} | Latency: {latency_ms:.1f}ms"
                )
                if manual_mode:
                    if MANUAL_TP and take_profit > 0 and take_profit > entry_limit:
                        threading.Thread(
                            target=arm_manual_take_profit,
                            args=(symbol, submitted.id, take_profit, signal_type),
                            daemon=True,
                        ).start()
                else:
                    threading.Thread(
                        target=arm_add_protection,
                        args=(symbol, submitted.id, take_profit, stop_loss, signal_type),
                        daemon=True,
                    ).start()
                return "Success", 200

            pending_signal_types[symbol] = signal_type

            with signal_stats_lock:
                signal_stats[signal_type]["entries"] += 1

            if manual_mode:
                mark_manual(symbol)
            else:
                unmark_manual(symbol)
                # Remember the stop price BEFORE the leg can go missing.
                remember_stop_price(symbol, stop_loss)
                if remember_stop_leg(symbol, submitted) is None:
                    logger.warning(
                        f"[LEG] {symbol} submit response contained no STOP leg — "
                        f"stop_update will have to fall back to scanning the order list"
                    )

            latency_ms = (time.time() - start_time) * 1000
            note = "" if abs(buying_power - equity) < 1.0 else f" [WARN: BP/equity {buying_power / equity:.2f}x]"
            if manual_mode:
                # A target is OPTIONAL; with none you manage the exit by hand.
                tp_ok = MANUAL_TP and take_profit > 0 and take_profit > entry_limit
                if take_profit > 0 and not tp_ok:
                    logger.warning(
                        f"[TP] {symbol} take_profit {take_profit} is not above entry {entry_limit} "
                        f"(or MANUAL_TP is off) — ignoring it, no target will rest"
                    )
                tp_note = (
                    f"target ${round_tick(take_profit)} will rest once filled"
                    if tp_ok else "NO TP/SL — SET THEM BY HAND ONCE FILLED"
                )
                send_alert(
                    f"[ENTRY-MANUAL] {symbol} [{signal_type}] qty={qty} limit={entry_limit} | {size_note} | "
                    f"extended_hours=True {tp_note} | "
                    f"equity=${equity:.2f} bp=${buying_power:.2f}{note}{vol_note} | Order ID: {submitted.id} | "
                    f"Status: {submitted.status} | Latency: {latency_ms:.1f}ms"
                )
                if tp_ok:
                    threading.Thread(
                        target=arm_manual_take_profit,
                        args=(symbol, submitted.id, take_profit, signal_type),
                        daemon=True,
                    ).start()
            else:
                stop_distance_pct = ((entry_limit - stop_loss) / entry_limit) * 100
                send_alert(
                    f"[ENTRY] {symbol} [{signal_type}] qty={qty} limit={entry_limit} TP={take_profit} "
                    f"SL={stop_loss} (stop dist {stop_distance_pct:.2f}%) | {size_note} | equity=${equity:.2f} "
                    f"bp=${buying_power:.2f}{note}{vol_note} | Order ID: {submitted.id} | "
                    f"Status: {submitted.status} | Latency: {latency_ms:.1f}ms"
                )
        except Exception as e:
            if is_not_tradable_error(e):
                # The broker refused the SYMBOL, not the order. Release the dedupe
                # key so neither a re-fired alert nor the retry is blocked as a
                # DUPLICATE (AKAN, 20 Nov).
                recent_signals.pop(dedupe_key, None)
                return handle_not_tradable(data, symbol, signal_type, e, in_retry)
            note_if_auth(e, "order submit")
            send_alert(f"[CRIT] Failed to submit entry order for {symbol}: {e}")
            return "Order submission failed", 500

    return "Success", 200


# ============================================================
# STOP UPDATE
# ============================================================
def handle_stop_update(data, symbol):
    """Replaces the native stop leg's price. Pine has already decided the level;
    this only moves the order (ratchet up only)."""
    sig = pending_signal_types.get(symbol)

    try:
        stop_price = round_tick(float(data["stop_price"]))
    except (KeyError, ValueError, TypeError) as e:
        return reject("MALFORMED", symbol, f"malformed stop_update payload — {e}",
                      http_status=400, sig=sig)

    owned, why = owns_position(symbol, data)
    if not owned:
        return reject("NOT_OWNER", symbol, f"stop_update to ${stop_price} ignored — {why}", sig=sig)

    if is_manual(symbol):
        return reject("MANUAL_POSITION", symbol,
                      f"stop_update to ${stop_price} ignored — {symbol} was entered manually "
                      f"and has no bot-managed stop leg",
                      log_level="debug", sig=sig)

    try:
        position = get_position(symbol)
    except Exception as e:
        note_if_auth(e, "stop_update position check")
        return reject("POSITION_CHECK_FAILED", symbol, f"could not verify position: {e}",
                      http_status=500, log_level="error", sig=sig)

    if position is None:
        return reject("NO_POSITION", symbol,
                      f"stop_update to ${stop_price} ignored — no open position "
                      f"(Pine believes it is in a trade that did not fill)",
                      log_level="debug", sig=sig)

    try:
        stop_orders = get_stop_orders(symbol)
    except Exception as e:
        note_if_auth(e, "stop_update order lookup")
        return reject("ORDER_LOOKUP_FAILED", symbol, f"could not list stop orders: {e}",
                      http_status=500, log_level="error", sig=sig)

    if not stop_orders:
        return reject("NO_STOP_ORDER", symbol,
                      f"position open but NO stop order visible — cannot ratchet to ${stop_price}",
                      log_level="error", sig=sig)

    moved = 0
    for o in stop_orders:
        current_stop = float(o.stop_price)
        # Ratchet up only: a replayed or out-of-order webhook must never loosen a stop.
        if stop_price <= current_stop:
            continue
        try:
            replaced = retry_replace_order(o.id, ReplaceOrderRequest(stop_price=stop_price))
            new_id = getattr(replaced, "id", None)
            if new_id is not None:
                # A replace creates a NEW order id; keep each stop's id in its own slot.
                with stop_leg_lock:
                    adds = add_stop_leg_ids.get(symbol, [])
                    idx = next((i for i, x in enumerate(adds) if str(x) == str(o.id)), None)
                    if idx is not None:
                        adds[idx] = new_id
                    else:
                        stop_leg_ids[symbol] = new_id
            # Keep the re-arm price in step with the ratchet, so a vanished leg
            # is restored at the CURRENT stop and never a stale entry-time one.
            remember_stop_price(symbol, stop_price)
            accepted = getattr(replaced, "stop_price", None)
            accepted_str = f"${float(accepted):.4f}" if accepted is not None else "unconfirmed"
            logger.info(
                f"[TRAIL] {symbol} [{sig or '-'}] requested=${stop_price:.4f} "
                f"current=${current_stop:.4f} accepted={accepted_str}"
            )
            moved += 1
        except Exception as e:
            note_if_auth(e, "stop replace")
            send_alert(f"[CRIT] Failed to move stop for {symbol} to ${stop_price}: {e}")
            return "Stop replace failed", 500

    if moved == 0:
        return reject("STOP_NOT_HIGHER", symbol,
                      f"requested ${stop_price} is not above the current stop — no change",
                      sig=sig)

    return "Success", 200


# ============================================================
# EXIT
# ============================================================
def handle_exit(data, symbol):
    """Closes the position. Exit messages for one symbol are SERIALISED: the Pine
    script can send the same exit several times within a second (VWAV, 20 Nov),
    and concurrent copies cancelled each other's sells and sized orders from a
    stale quantity."""
    with exit_lock_for(symbol):
        return _handle_exit_locked(data, symbol)


def _handle_exit_locked(data, symbol):
    reason = str(data.get("reason", "unspecified"))
    sig = pending_signal_types.get(symbol)

    owned, why = owns_position(symbol, data)
    if not owned:
        return reject("NOT_OWNER", symbol, f"exit ({reason}) ignored — {why}",
                      sig=str(data.get("signal", "")).upper() or sig)

    # The script has given up on this trade: stop any pending not-tradable retry.
    if cancel_not_tradable_retry(symbol):
        send_alert(
            f"[RETRY] {symbol} exit ({reason}) received while an entry was being retried after a "
            f"'not tradable' refusal — retry cancelled, no entry will be placed."
        )

    try:
        position = get_position(symbol)
    except Exception as e:
        note_if_auth(e, "exit position check")
        return reject("POSITION_CHECK_FAILED", symbol, f"could not verify position: {e}",
                      http_status=500, log_level="error", sig=sig)

    if position is None:
        try:
            pending = [o for o in flatten_orders(get_open_orders(symbol)) if o.side == OrderSide.BUY]
        except Exception:
            pending = []
        if pending:
            for o in pending:
                try:
                    retry_cancel_order(o.id)
                except Exception as e:
                    logger.warning(f"Could not cancel pending entry {o.id} for {symbol}: {e}")
            pending_signal_types.pop(symbol, None)
            unmark_manual(symbol)
            send_alert(f"[EXIT] {symbol} — no position; cancelled {len(pending)} pending entry order(s) ({reason})")
            return "Success", 200
        return reject("NO_POSITION", symbol, f"exit ({reason}) ignored — nothing open",
                      log_level="debug", sig=sig)

    in_regular = within_regular_session()

    try:
        exit_limit = float(data.get("exit_limit", 0) or 0)
    except (TypeError, ValueError):
        exit_limit = 0.0

    # ---- AN EXIT IS ALREADY WORKING (extended hours) ----
    # A resting sell limit keeps working through partial fills, so a repeat of
    # the same exit must NOT cancel it; only a LOWER limit is worth replacing it.
    replacing = False
    if not in_regular:
        working = get_working_exit(symbol)
        if working is not None:
            w_id, w_limit = working
            if exit_limit <= 0 or round_tick(exit_limit) >= w_limit:
                return reject(
                    "EXIT_ALREADY_WORKING", symbol,
                    f"exit ({reason}) ignored — a SELL LIMIT @ ${w_limit} (order {w_id}) is already "
                    f"working and keeps working through partial fills",
                    sig=sig,
                )
            replacing = True
            set_active_exit(symbol, EXIT_REPLACING, w_limit)
            send_alert(
                f"[EXIT] {symbol} — new exit limit ${round_tick(exit_limit)} is lower than the working "
                f"${w_limit}; replacing it ({reason})"
            )

    qty = position.qty
    cancelled = cancel_resting_legs(symbol)

    clear, remaining = verify_legs_cancelled(symbol)
    if not clear and remaining:
        logger.warning(
            f"[EXIT] {symbol} — {len(remaining)} sell leg(s) still visible after cancel "
            f"({[str(o.id) for o in remaining]}); closing anyway rather than leaving the position open"
        )

    # ---- REGULAR HOURS: market close ----
    if in_regular:
        if close_position_with_retry(symbol, reason):
            unmark_manual(symbol)
            send_alert(
                f"[EXIT] {symbol} [{sig or '-'}] — closing {qty} shares at market ({reason}); "
                f"cancelled {cancelled} resting leg(s), legs_clear={clear}"
            )
            return "Success", 200
        return "Close failed", 500

    # ---- OUTSIDE REGULAR HOURS: marketable sell limit ----
    # The price must come from the sender; the bot refuses to invent one.
    if exit_limit <= 0:
        send_alert(
            f"[CRIT] {symbol} [{sig or '-'}] EXIT ({reason}) ARRIVED OUTSIDE REGULAR HOURS "
            f"WITH NO exit_limit — Alpaca refuses market orders before 09:30, so nothing "
            f"could be sent. YOU ARE STILL LONG {qty} sh. Close it by hand. "
            f"(Update the Pine script to send exit_limit.)"
        )
        return reject("NO_EXIT_LIMIT", symbol,
                      f"exit ({reason}) outside regular hours needs an exit_limit price",
                      sig=sig)

    # Re-read the quantity AFTER the cancel (VWAV: "requested 51, available 12").
    try:
        fresh = get_position(symbol)
    except Exception as e:
        logger.warning(f"[EXIT] {symbol} could not re-read the position after cancelling ({e}); using the earlier quantity")
        fresh = position
    if fresh is None:
        clear_active_exit(symbol)
        unmark_manual(symbol)
        pending_signal_types.pop(symbol, None)
        send_alert(f"[EXIT] {symbol} — flat once the earlier exit was cancelled ({reason}); nothing more to sell")
        return "Success", 200
    qty = fresh.qty

    try:
        want_qty = abs(int(float(qty)))
    except (TypeError, ValueError):
        want_qty = 0

    if want_qty < 1:
        if replacing:
            clear_active_exit(symbol, EXIT_REPLACING)
        return reject("BAD_QTY", symbol, f"position qty unreadable or fractional ({qty})", sig=sig)

    if close_position_extended(symbol, want_qty, exit_limit, reason):
        return "Success", 200

    if replacing:
        clear_active_exit(symbol, EXIT_REPLACING)
    return "Close failed", 500


# ============================================================
# WEBHOOK
# ============================================================
@app.route("/", methods=["POST"])
def webhook():
    start_time = time.time()

    if not manager_status["is_alive"] or (time.time() - manager_status["last_heartbeat"] > 60):
        send_alert("[CRIT] Manager thread offline — signal rejected.")
        return "System Offline", 503

    data = request.get_json(force=True, silent=True)
    if not data:
        # The body IS the diagnosis: an empty one means an alert whose message box
        # is blank; plain text (e.g. a price alert) means a TradingView alert that
        # is not built from the script is pointed at this webhook.
        raw = request.get_data(as_text=True) or ""
        preview = " ".join(raw.split())[:200]
        preview = re.sub(r'("secret"\s*:\s*")[^"]*(")', r"\1***\2", preview)
        detail = (
            f"body was EMPTY ({len(raw)} bytes, content-type={request.headers.get('Content-Type', 'none')}) "
            f"— a TradingView alert with an empty message box, or one whose condition is not "
            f"'Any alert() function call'"
            if not preview else
            f"unparseable body ({len(raw)} bytes, content-type={request.headers.get('Content-Type', 'none')}) "
            f"— first 200 chars: {preview} (a TradingView alert that is not built from the bot scripts "
            f"has this webhook URL ticked)"
        )
        return reject("NO_JSON", "-", detail, http_status=400)

    # FAIL CLOSED: `get("secret") != getenv(...)` is False when BOTH are None.
    expected_secret = os.getenv("WEBHOOK_SECRET") or ""
    if not expected_secret:
        return reject("BAD_SECRET", data.get("symbol", "-"),
                      "WEBHOOK_SECRET is not configured on the server — refusing every request",
                      http_status=503, log_level="error")
    if not hmac.compare_digest(str(data.get("secret", "")).encode("utf-8"), expected_secret.encode("utf-8")):
        return reject("BAD_SECRET", data.get("symbol", "-"), "invalid webhook secret", http_status=401)

    symbol = str(data.get("symbol", "UNKNOWN")).upper()
    msg_type = str(data.get("type", "entry")).lower()
    signal_type = str(data.get("signal", DEFAULT_SIGNAL_TAG)).upper()

    # With the credentials refused nothing can be traded or managed; say so
    # plainly instead of failing deep inside a handler.
    if not auth_ok():
        return reject(
            "ALPACA_AUTH", symbol,
            f"{msg_type} refused: Alpaca is rejecting the API credentials on the {MODE} endpoint "
            f"(check LIVE_TRADING and the key pair). Nothing was sent to the broker",
            http_status=503, log_level="error", sig=signal_type,
        )

    if msg_type == "entry":
        return handle_entry(data, symbol, signal_type, start_time)
    if msg_type == "stop_update":
        return handle_stop_update(data, symbol)
    if msg_type == "exit":
        return handle_exit(data, symbol)

    return reject("UNKNOWN_TYPE", symbol, f"unrecognised message type '{msg_type}'",
                  http_status=400, sig=signal_type)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)))

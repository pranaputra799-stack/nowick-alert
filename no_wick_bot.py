#!/usr/bin/env python3
"""No-Wick Telegram alert bot.

Two data sources, same signal logic:
  mt5   -> reads closed candles from a running MetaTrader 5 terminal (Windows, local)
  oanda -> reads closed candles from OANDA v20 REST API (practice/live token, cloud friendly)

Signal (from "NO WICK STRATEGY"):
  bullish: close > open and open == low   (no lower wick)
  bearish: close < open and open == high  (no upper wick)
"""

import argparse
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

LOG = logging.getLogger("nowick")

PRIMARY_PAIRS = ["CAD/JPY", "USD/CHF", "USD/JPY", "AUD/USD", "GBP/USD"]
SECONDARY_PAIRS = ["AUD/CAD", "USD/CAD", "AUD/JPY", "GBP/JPY", "EUR/USD"]
DEFAULT_PAIRS = PRIMARY_PAIRS + SECONDARY_PAIRS

TF_SECONDS = {"M15": 15 * 60, "M30": 30 * 60, "H1": 3600, "H4": 4 * 3600, "D1": 24 * 3600}
OANDA_GRANULARITY = {"M15": "M15", "M30": "M30", "H1": "H1", "H4": "H4", "D1": "D"}

NY_TZ = ZoneInfo("America/New_York")
JAKARTA_TZ = ZoneInfo("Asia/Jakarta")

KEY_ENABLED = "_enabled"
KEY_ZONE_ALERT_DATE = "_zone_alert_date"
KEY_TRADING_HOURS_ALERT_DATE = "_trading_hours_alert_date"
KEY_TRADING_HOURS_SESSION = "_trading_hours_session"
KEY_TRADING_HOURS_ENDED = "_trading_hours_ended"
KEY_TRADING_HOURS = "_trading_hours"
KEY_SIGNALS_MODE = "_signals_mode"
KEY_WATCHLIST = "_watchlist"
KEY_MT5_OFFSET_HOURS = "_mt5_server_offset_hours"
KEY_USERS = "_users"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class Config:
    telegram_token: str
    telegram_chat_id: str
    allowed_chat_ids: list
    source: str
    timeframe: str
    pairs: list
    mt5_symbol_suffix: str
    oanda_token: str
    oanda_env: str
    skip_no_trade_zone: bool
    zone_start: str
    zone_end: str
    trading_hours_start: str
    trading_hours_end: str
    trading_hours_tz: str
    trading_hours_alert: bool
    signals_mode: str
    wick_tolerance_pips: float
    sl_pips: float
    poll_seconds: float
    state_file: str


def load_dotenv(path: Path):
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def _env(name, default=None):
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _env_bool(name, default):
    value = _env(name)
    if value is None:
        return default
    return value.lower() in ("1", "true", "yes", "on", "ya")


def _env_float(name, default):
    value = _env(name)
    if value is None:
        return default
    return float(value)


_PAIR_RE = re.compile(r"^[A-Z]{3}/[A-Z]{3}$")


def normalize_pair(text: str):
    """'eurusd' -> 'EUR/USD'. Return None if invalid."""
    pair = text.strip().upper().replace("_", "/").replace("-", "/")
    if "/" not in pair and len(pair) == 6 and pair.isalpha():
        pair = pair[:3] + "/" + pair[3:]
    if _PAIR_RE.match(pair):
        return pair
    return None


def load_config(args) -> Config:
    source = (args.source or _env("SOURCE", "mt5")).lower()
    if source not in ("mt5", "oanda"):
        raise SystemExit("SOURCE harus 'mt5' atau 'oanda'")

    timeframe = _env("TIMEFRAME", "M15").upper()
    if timeframe not in TF_SECONDS:
        raise SystemExit(f"TIMEFRAME tidak dikenal: {timeframe}. Pilih: {', '.join(TF_SECONDS)}")

    pairs_env = _env("PAIRS")
    pairs = []
    if pairs_env:
        for raw in pairs_env.split(","):
            if not raw.strip():
                continue
            pair = normalize_pair(raw)
            if pair is None:
                raise SystemExit(f"Pair tidak valid di PAIRS: {raw.strip()} (contoh: EUR/USD)")
            if pair not in pairs:
                pairs.append(pair)
    else:
        pairs = list(DEFAULT_PAIRS)

    signals_mode = (_env("SIGNALS_MODE", "24h") or "24h").lower()
    if signals_mode not in ("24h", "trading_hours"):
        signals_mode = "24h"
    return Config(
        telegram_token=_env("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=_env("TELEGRAM_CHAT_ID", ""),
        allowed_chat_ids=[c.strip() for c in (_env("ALLOWED_CHAT_IDS", "") or "").split(",") if c.strip()],
        source=source,
        timeframe=timeframe,
        pairs=pairs,
        mt5_symbol_suffix=_env("MT5_SYMBOL_SUFFIX", ""),
        oanda_token=_env("OANDA_API_TOKEN", ""),
        oanda_env=_env("OANDA_ENV", "practice").lower(),
        skip_no_trade_zone=_env_bool("SKIP_NO_TRADE_ZONE", True),
        zone_start=_env("NO_TRADE_ZONE_START", "15:00"),
        zone_end=_env("NO_TRADE_ZONE_END", "19:00"),
        trading_hours_start=_env("TRADING_HOURS_START", "19:00"),
        trading_hours_end=_env("TRADING_HOURS_END", "22:00"),
        trading_hours_tz=normalize_hours_tz(_env("TRADING_HOURS_TZ", "WIB")),
        trading_hours_alert=_env_bool("TRADING_HOURS_ALERT", True),
        signals_mode=signals_mode,
        wick_tolerance_pips=_env_float("WICK_TOLERANCE_PIPS", 0.1),
        sl_pips=_env_float("SL_PIPS", 30.6),
        poll_seconds=_env_float("POLL_SECONDS", 20.0),
        state_file=_env("STATE_FILE", "state.json"),
    )


# ---------------------------------------------------------------------------
# Signal logic
# ---------------------------------------------------------------------------

@dataclass
class Candle:
    pair: str
    open_time: int  # true UTC epoch seconds
    open: float
    high: float
    low: float
    close: float


def pip_size(pair: str) -> float:
    p = pair.upper()
    if "XAU" in p or "GOLD" in p:
        return 0.1
    if "XAG" in p or "SILVER" in p:
        return 0.01
    if p.endswith("JPY"):
        return 0.01
    return 0.0001


def price_decimals(pip: float) -> int:
    if pip >= 0.1:
        return 2
    if pip >= 0.01:
        return 3
    return 5


def detect_signal(candle: Candle, tolerance: float):
    """Return 'BULL', 'BEAR' or None. tolerance is in price units."""
    if candle.close > candle.open and abs(candle.low - candle.open) <= tolerance:
        return "BULL"
    if candle.close < candle.open and abs(candle.high - candle.open) <= tolerance:
        return "BEAR"
    return None


def _hhmm_to_minutes(text: str) -> int:
    h, m = text.split(":")
    return int(h) * 60 + int(m)


_TZ_LABELS = {
    "NY": "NY", "NEWYORK": "NY", "NEW_YORK": "NY", "AMERICA/NEW_YORK": "NY",
    "WIB": "WIB", "JAKARTA": "WIB", "ASIA/JAKARTA": "WIB",
    "UTC": "UTC", "GMT": "UTC",
}


def normalize_hours_tz(text, default="WIB") -> str:
    """'ny' / 'WIB' / 'Asia/Jakarta' -> label kanonik: NY, WIB, UTC."""
    key = (text or "").strip().upper().replace(" ", "").replace("-", "_")
    return _TZ_LABELS.get(key, default)


def tz_for_label(label: str) -> ZoneInfo:
    if label == "NY":
        return NY_TZ
    if label == "UTC":
        return timezone.utc
    return JAKARTA_TZ


def _zone_session(dt: datetime, start_min: int, end_min: int):
    """Tanggal sesi zona (tanggal NY saat zona mulai), atau None jika di luar zona."""
    minutes = dt.hour * 60 + dt.minute
    if start_min <= end_min:
        if start_min <= minutes < end_min:
            return dt.date().isoformat()
        return None
    if minutes >= start_min:
        return dt.date().isoformat()
    if minutes < end_min:
        return (dt.date() - timedelta(days=1)).isoformat()
    return None


def in_no_trade_zone(open_time_utc: int, start_min: int, end_min: int) -> bool:
    dt = datetime.fromtimestamp(open_time_utc, tz=timezone.utc).astimezone(NY_TZ)
    return _zone_session(dt, start_min, end_min) is not None


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def http_json(url, payload=None, headers=None, timeout=20):
    hdrs = {"User-Agent": "nowick-bot/1.0", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from None


class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat_id = chat_id

    def send(self, text: str, chat_id=None):
        result = http_json(self.url, {
            "chat_id": chat_id or self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })
        if not result.get("ok"):
            raise RuntimeError(f"Telegram error: {result}")


def format_signal(signal, pair, timeframe, candle: Candle, cfg: Config, source_label: str) -> str:
    pip = pip_size(pair)
    dec = price_decimals(pip)
    entry = candle.close
    if signal == "BULL":
        side, emoji = "BULLISH - buy", "\U0001F7E2"
        stop = entry - cfg.sl_pips * pip
    else:
        side, emoji = "BEARISH - sell", "\U0001F534"
        stop = entry + cfg.sl_pips * pip

    if pair in PRIMARY_PAIRS:
        tag = "primary"
    elif pair in SECONDARY_PAIRS:
        tag = "secondary"
    else:
        tag = "custom"

    t_utc = datetime.fromtimestamp(candle.open_time, tz=timezone.utc)
    t_wib = t_utc.astimezone(JAKARTA_TZ)
    return "\n".join([
        f"{emoji} <b>NO-WICK {signal}</b>",
        f"Pair: <b>{pair}</b> ({tag})",
        f"Direction: <b>{side}</b>",
        f"Timeframe: {timeframe}",
        f"Entry (close): <code>{entry:.{dec}f}</code>",
        f"Stop loss ({cfg.sl_pips} pips): <code>{stop:.{dec}f}</code>",
        f"Candle: {t_utc:%Y-%m-%d %H:%M} UTC / {t_wib:%H:%M} WIB",
        f"Source: {source_label}",
    ])


def format_zone_alert(cfg: Config, now_utc: float) -> str:
    t_utc = datetime.fromtimestamp(now_utc, tz=timezone.utc)
    ny = t_utc.astimezone(NY_TZ)
    wib = t_utc.astimezone(JAKARTA_TZ)
    lines = [
        "\U0001F6AB <b>Masuk No Trading Zone</b>",
        f"Zona: {cfg.zone_start}-{cfg.zone_end} New York",
        f"Sekarang: {ny:%H:%M} NY / {wib:%H:%M} WIB",
    ]
    if cfg.skip_no_trade_zone:
        lines.append("Sinyal no-wick dilewati sampai zona selesai.")
    else:
        lines.append("Sinyal no-wick tetap jalan (SKIP_NO_TRADE_ZONE=false).")
    return "\n".join(lines)


def format_trading_hours_start(cfg: Config, now_utc: float) -> str:
    t_utc = datetime.fromtimestamp(now_utc, tz=timezone.utc)
    ny = t_utc.astimezone(NY_TZ)
    wib = t_utc.astimezone(JAKARTA_TZ)
    tz_label = normalize_hours_tz(cfg.trading_hours_tz)
    lines = [
        "\U0001F7E2 <b>Jam Trading Dimulai</b>",
        f"Jam trading: {cfg.trading_hours_start}-{cfg.trading_hours_end} {tz_label}",
        f"Sekarang: {ny:%H:%M} NY / {wib:%H:%M} WIB",
    ]
    return "\n".join(lines)


def format_trading_hours_end(cfg: Config, now_utc: float) -> str:
    t_utc = datetime.fromtimestamp(now_utc, tz=timezone.utc)
    ny = t_utc.astimezone(NY_TZ)
    wib = t_utc.astimezone(JAKARTA_TZ)
    tz_label = normalize_hours_tz(cfg.trading_hours_tz)
    lines = [
        "\U0001F534 <b>Jam Trading Selesai</b>",
        f"Jam trading: {cfg.trading_hours_start}-{cfg.trading_hours_end} {tz_label}",
        f"Sekarang: {ny:%H:%M} NY / {wib:%H:%M} WIB",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Dedup state
# ---------------------------------------------------------------------------

def _pg_url():
    """URL database dari env, misal DATABASE_URL=... atau PG* variabel."""
    url = _env("DATABASE_URL") or _env("POSTGRES_URL")
    if url:
        return url
    host = _env("PGHOST") or _env("DB_HOST") or "localhost"
    port = _env("PGPORT") or "5432"
    name = _env("PGDATABASE") or _env("DB_NAME") or "postgres"
    user = _env("PGUSER") or _env("DB_USER") or "postgres"
    password = _env("PGPASSWORD") or _env("DB_PASSWORD") or ""
    return f"postgresql://{user}:{urllib.parse.quote(password, safe='')}@{host}:{port}/{name}"


def _pg_dsn():
    """URL database dari env, misal DATABASE_URL=... atau PG* variabel."""
    url = _env("DATABASE_URL") or _env("POSTGRES_URL")
    if url:
        return url
    host = _env("PGHOST") or _env("DB_HOST") or "localhost"
    port = _env("PGPORT") or "5432"
    name = _env("PGDATABASE") or _env("DB_NAME") or "postgres"
    user = _env("PGUSER") or _env("DB_USER") or "postgres"
    password = _env("PGPASSWORD") or _env("DB_PASSWORD") or ""
    return f"postgresql://{user}:{urllib.parse.quote(password, safe='')}@{host}:{port}/{name}"


class State:
    def __init__(self, path: str):
        self.path = Path(path)
        self.data = {}
        self.dirty = False
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception as exc:
                LOG.warning("state file rusak (%s), mulai dari kosong", exc)
                self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value):
        self.data[key] = value
        self.dirty = True

    def is_enabled(self) -> bool:
        return bool(self.data.get(KEY_ENABLED, True))

    def set_enabled(self, enabled: bool):
        self.data[KEY_ENABLED] = bool(enabled)
        self.dirty = True

    def save(self):
        if not self.dirty:
            return
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)
        self.dirty = False


# ---------------------------------------------------------------------------
# Telegram control commands
# ---------------------------------------------------------------------------

class PostgresState(State):
    """State simpan di database. Dipakai saat paket host menghapus disk tiap deploy."""

    def __init__(self, dsn: str):
        super().__init__(":memory:")
        self.dsn = dsn
        self._conn = None
        self._lock = threading.Lock()
        self._connect()

    def _connect(self):
        try:
            import psycopg
        except ImportError:
            raise SystemExit("Butuh psycopg: jalankan pip install 'psycopg[binary]'")
        self._conn = psycopg.connect(self.dsn, autocommit=True)
        with self._conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS bot_state (id int PRIMARY KEY, data jsonb)")
            cur.execute("INSERT INTO bot_state (id, data) VALUES (1, '{}'::jsonb) ON CONFLICT (id) DO NOTHING")
        self.data = self._load()
        self.dirty = False

    def _load(self) -> dict:
        with self._conn.cursor() as cur:
            cur.execute("SELECT data FROM bot_state WHERE id = 1")
            row = cur.fetchone()
        return dict(row[0]) if row and row[0] else {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value):
        self.data[key] = value
        self.dirty = True

    def save(self):
        if not self.dirty:
            return
        with self._lock:
            with self._conn.cursor() as cur:
                cur.execute("UPDATE bot_state SET data = %s::jsonb WHERE id = 1", (json.dumps(self.data),))
        self.dirty = False


class UserState:
    """State milik satu pengguna, disimpan dengan prefix chat id di state bersama."""

    def __init__(self, root: State, chat_id):
        self.root = root
        self.chat_id = str(chat_id)
        self.prefix = f"u:{self.chat_id}:"

    def get(self, key):
        return self.root.get(self.prefix + key)

    def set(self, key, value):
        self.root.set(self.prefix + key, value)

    def is_enabled(self) -> bool:
        value = self.get(KEY_ENABLED)
        return True if value is None else bool(value)

    def set_enabled(self, enabled: bool):
        self.set(KEY_ENABLED, bool(enabled))

    def save(self):
        self.root.save()


def load_user_ids(state: State):
    raw = state.get(KEY_USERS)
    if not isinstance(raw, list):
        return []
    ids = []
    for item in raw:
        chat_id = str(item)
        if chat_id and chat_id not in ids:
            ids.append(chat_id)
    return ids


def register_user(state: State, chat_id, cfg: Config) -> UserState:
    chat_id = str(chat_id)
    ids = load_user_ids(state)
    us = UserState(state, chat_id)
    if chat_id not in ids:
        ids.append(chat_id)
        state.set(KEY_USERS, ids)
    if us.get(KEY_WATCHLIST) is None:
        us.set(KEY_WATCHLIST, list(cfg.pairs))
    if not isinstance(us.get(KEY_TRADING_HOURS), dict):
        us.set(KEY_TRADING_HOURS, {
            "start": cfg.trading_hours_start,
            "end": cfg.trading_hours_end,
            "tz": normalize_hours_tz(cfg.trading_hours_tz),
        })
    if us.get(KEY_SIGNALS_MODE) not in ("24h", "trading_hours"):
        us.set(KEY_SIGNALS_MODE, cfg.signals_mode)
    if us.get(KEY_ENABLED) is None:
        us.set(KEY_ENABLED, True)
    state.save()
    return us


def build_user_cfg(cfg: Config, us: UserState) -> Config:
    saved = us.get(KEY_WATCHLIST)
    if isinstance(saved, list):
        pairs = []
        for item in saved:
            pair = normalize_pair(item) if isinstance(item, str) else None
            if pair and pair not in pairs:
                pairs.append(pair)
    else:
        pairs = list(cfg.pairs)
    start, end, tz_label = cfg.trading_hours_start, cfg.trading_hours_end, cfg.trading_hours_tz
    trading = us.get(KEY_TRADING_HOURS)
    if isinstance(trading, dict):
        if isinstance(trading.get("start"), str) and trading["start"].strip():
            start = trading["start"].strip()
        if isinstance(trading.get("end"), str) and trading["end"].strip():
            end = trading["end"].strip()
        if isinstance(trading.get("tz"), str) and trading["tz"].strip():
            tz_label = normalize_hours_tz(trading["tz"], tz_label)
    mode = us.get(KEY_SIGNALS_MODE)
    if mode not in ("24h", "trading_hours"):
        mode = cfg.signals_mode
    return replace(cfg, pairs=pairs, trading_hours_start=start, trading_hours_end=end,
                   trading_hours_tz=tz_label, signals_mode=mode)


class ChatTelegram:
    """Pengirim ke satu chat pengguna."""

    def __init__(self, telegram: "Telegram", chat_id):
        self.telegram = telegram
        self.chat_id = str(chat_id)

    def send(self, text: str):
        self.telegram.send(text, chat_id=self.chat_id)


class CachedSource:
    """Cache candle per loop supaya data tidak diambil ulang untuk tiap pengguna."""

    def __init__(self, source):
        self.source = source
        self.cache = {}

    def fetch_closed(self, pair, timeframe):
        key = (pair, timeframe)
        if key not in self.cache:
            self.cache[key] = self.source.fetch_closed(pair, timeframe)
        return self.cache[key]

    def label(self):
        return self.source.label()

    def __getattr__(self, name):
        return getattr(self.source, name)


class TelegramControl:
    """Baca perintah /on, /off, /watchlist, /add, /remove dari Telegram."""

    def __init__(self, cfg: Config, state: State, telegram: Telegram, source, bot_name: str):
        self.cfg = cfg
        self.base_cfg = cfg
        self.state = state
        self.root_state = state
        self.telegram = telegram
        self.source = source
        self.bot_name = bot_name
        self.url = f"https://api.telegram.org/bot{cfg.telegram_token}/getUpdates"
        self.offset = None
        self.reply_chat_id = None
        self._last_error_log = 0.0

    def poll(self):
        params = {"timeout": "0", "allowed_updates": '["message"]'}
        if self.offset is None:
            params["offset"] = "-1"
            params["limit"] = "1"
        else:
            params["offset"] = str(self.offset)
        try:
            data = http_json(f"{self.url}?{urllib.parse.urlencode(params)}")
        except Exception as exc:
            now = time.time()
            if now - self._last_error_log >= 60:
                LOG.warning("Gagal ambil perintah Telegram: %s", exc)
                self._last_error_log = now
            return
        updates = data.get("result") or []
        if self.offset is None:
            # Lewati perintah lama yang belum diproses sebelum bot start.
            for upd in updates:
                if isinstance(upd, dict) and "update_id" in upd:
                    self.offset = int(upd["update_id"]) + 1
            if self.offset is None:
                self.offset = 0
            return
        for upd in updates:
            if not isinstance(upd, dict) or "update_id" not in upd:
                continue
            self.offset = int(upd["update_id"]) + 1
            try:
                reply = self.handle_update(upd)
            except Exception as exc:
                LOG.error("Gagal proses perintah Telegram: %s", exc)
                continue
            if reply:
                try:
                    self.telegram.send(reply, chat_id=self.reply_chat_id)
                except Exception as exc:
                    LOG.error("Gagal kirim balasan Telegram: %s", exc)

    def handle_update(self, update):
        message = update.get("message")
        if not isinstance(message, dict):
            return None
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        if not chat_id:
            return None
        allowed = [str(x) for x in self.base_cfg.allowed_chat_ids]
        if allowed and chat_id not in allowed:
            LOG.warning("Chat %s ditolak (tidak ada di ALLOWED_CHAT_IDS)", chat_id)
            return None
        text = (message.get("text") or "").strip()
        if not text.startswith("/"):
            return None
        self.reply_chat_id = chat_id
        known = chat_id in load_user_ids(self.root_state)
        us = register_user(self.root_state, chat_id, self.base_cfg)
        if not known:
            LOG.info("Pengguna baru terdaftar: chat %s", chat_id)
        parts = text.split()
        command = parts[0][1:].split("@", 1)[0].lower()
        arg = parts[1] if len(parts) > 1 else ""
        user_cfg = build_user_cfg(self.base_cfg, us)
        self.cfg, self.state = user_cfg, us
        try:
            return self.handle_command(command, arg)
        finally:
            self.cfg, self.state = self.base_cfg, self.root_state

    def handle_command(self, command, arg):
        if command == "on":
            self.state.set_enabled(True)
            self.state.save()
            return "\u2705 Bot <b>ON</b>. Alert akan dikirim."
        if command == "off":
            self.state.set_enabled(False)
            self.state.save()
            return "\U0001F6D1 Bot <b>OFF</b>. Alert tidak dikirim. Ketik /on untuk aktifkan lagi."
        if command == "status":
            return self.status_text()
        if command in ("watchlist", "pairs"):
            return self.watchlist_text()
        if command == "add":
            pair = normalize_pair(arg)
            if pair is None:
                return "Format pair salah. Contoh: /add EUR/USD"
            if pair in self.cfg.pairs:
                return f"Pair <b>{pair}</b> sudah ada di watchlist."
            self.cfg.pairs.append(pair)
            self._save_watchlist()
            return (f"Pair ditambahkan: <b>{pair}</b>\n"
                    f"Watchlist ({len(self.cfg.pairs)}): {', '.join(self.cfg.pairs)}")
        if command in ("remove", "del", "rm"):
            pair = normalize_pair(arg)
            if pair is None:
                return "Format pair salah. Contoh: /remove EUR/USD"
            if pair not in self.cfg.pairs:
                return f"Pair <b>{pair}</b> tidak ada di watchlist."
            self.cfg.pairs.remove(pair)
            self._save_watchlist()
            if not self.cfg.pairs:
                return f"Pair dihapus: <b>{pair}</b>\nWatchlist kosong. Tambah dengan /add PAIR."
            return (f"Pair dihapus: <b>{pair}</b>\n"
                    f"Watchlist ({len(self.cfg.pairs)}): {', '.join(self.cfg.pairs)}")
        if command in ("trading", "tradinghours"):
            return self.trading_text()
        if command in ("settrading", "settradinghours"):
            return self.set_trading(arg)
        if command == "mode":
            return self.mode_text()
        if command in ("setmode",):
            return self.set_mode(arg)
        if command in ("help", "start"):
            return self.help_text()
        return "Perintah tidak dikenal. Ketik /help."

    def _save_watchlist(self):
        self.state.set(KEY_WATCHLIST, list(self.cfg.pairs))
        self.state.save()

    def _save_trading_hours(self):
        self.state.set(KEY_TRADING_HOURS, {
            "start": self.cfg.trading_hours_start,
            "end": self.cfg.trading_hours_end,
            "tz": normalize_hours_tz(self.cfg.trading_hours_tz),
        })
        self.state.save()

    def trading_text(self):
        start_min = _hhmm_to_minutes(self.cfg.trading_hours_start)
        end_min = _hhmm_to_minutes(self.cfg.trading_hours_end)
        now = time.time()
        tz_label = normalize_hours_tz(self.cfg.trading_hours_tz)
        dt = datetime.fromtimestamp(now, tz=timezone.utc).astimezone(tz_for_label(tz_label))
        session = _zone_session(dt, start_min, end_min)
        status = "sedang di dalam" if session is not None else "di luar"
        alert = "ON" if self.cfg.trading_hours_alert else "OFF"
        lines = [
            "\U0001F552 <b>Jam Trading</b>",
            f"Window: {self.cfg.trading_hours_start}-{self.cfg.trading_hours_end} {tz_label} ({status})",
            f"Sekarang: {dt:%H:%M} {tz_label}",
            f"Alert: {alert}",
        ]
        return "\n".join(lines)

    def set_trading(self, arg):
        text = (arg or "").strip()
        if not text:
            return "Format: /settrading 19:00 22:00 WIB  (atau /settrading 19:00-22:00 NY)"
        if "-" in text and " " not in text:
            parts = text.split("-", 1)
        else:
            parts = text.split()
        if len(parts) < 2:
            return "Format: /settrading 19:00 22:00 WIB"
        start, end = parts[0], parts[1]
        try:
            _hhmm_to_minutes(start)
            _hhmm_to_minutes(end)
        except Exception:
            return "Jam tidak valid. Contoh: /settrading 19:00 22:00 WIB"
        tz_label = normalize_hours_tz(self.cfg.trading_hours_tz)
        if len(parts) >= 3:
            key = parts[2].upper().replace(" ", "").replace("-", "_")
            if key not in _TZ_LABELS:
                return "Zona tidak dikenal. Pakai WIB atau NY. Contoh: /settrading 19:00 22:00 WIB"
            tz_label = _TZ_LABELS[key]
        self.cfg.trading_hours_start = start
        self.cfg.trading_hours_end = end
        self.cfg.trading_hours_tz = tz_label
        self._save_trading_hours()
        return (f"Jam trading diset: <b>{start}-{end}</b> {tz_label}\n"
                f"Tersimpan di state.")

    def _save_signals_mode(self):
        self.state.set(KEY_SIGNALS_MODE, self.cfg.signals_mode)
        self.state.save()

    def mode_text(self):
        desc = "24 jam (semua jam, kecuali No Trading Zone)" if self.cfg.signals_mode == "24h" else "hanya jam trading"
        tz_label = normalize_hours_tz(self.cfg.trading_hours_tz)
        return ("\U0001F501 <b>Mode Sinyal</b>\n"
                f"Mode: <b>{self.cfg.signals_mode}</b> ({desc})\n"
                f"Jam trading: {self.cfg.trading_hours_start}-{self.cfg.trading_hours_end} {tz_label}")

    def set_mode(self, arg):
        mode = (arg or "").strip().lower()
        if mode in ("24", "24h", "24jam", "all"):
            mode = "24h"
        elif mode in ("trading", "tradinghours", "jam", "th"):
            mode = "trading_hours"
        if mode not in ("24h", "trading_hours"):
            return "Format: /setmode 24h  atau  /setmode trading"
        self.cfg.signals_mode = mode
        self._save_signals_mode()
        desc = "24 jam" if mode == "24h" else "hanya jam trading"
        return f"Mode sinyal diset: <b>{mode}</b> ({desc}). Tersimpan di state."

    def watchlist_text(self):
        if not self.cfg.pairs:
            return "Watchlist kosong. Tambah dengan /add PAIR."
        return (f"\U0001F4CB <b>Watchlist ({len(self.cfg.pairs)})</b>\n"
                + ", ".join(self.cfg.pairs))

    def status_text(self):
        zone_start = _hhmm_to_minutes(self.cfg.zone_start)
        zone_end = _hhmm_to_minutes(self.cfg.zone_end)
        inside = in_no_trade_zone(int(time.time()), zone_start, zone_end)
        zone_now = "sedang di dalam" if inside else "di luar"
        status = "ON" if self.state.is_enabled() else "OFF"
        lines = [
            f"\U0001F916 <b>{self.bot_name}</b>",
            f"Status: <b>{status}</b>",
            f"Sumber: {self.source.label()}",
        ]
        if hasattr(self.source, "offset_label"):
            lines.append(f"Offset jam server: {self.source.offset_label()}")
        lines.extend([
            f"Timeframe: {self.cfg.timeframe}",
            f"No Trading Zone: {self.cfg.zone_start}-{self.cfg.zone_end} NY ({zone_now})",
            f"Jam Trading: {self.cfg.trading_hours_start}-{self.cfg.trading_hours_end} {normalize_hours_tz(self.cfg.trading_hours_tz)}",
            f"Mode Sinyal: {self.cfg.signals_mode}",
            f"Watchlist ({len(self.cfg.pairs)}): {', '.join(self.cfg.pairs) or '-'}",
        ])
        return "\n".join(lines)

    def help_text(self):
        lines = [
            f"\U0001F916 <b>{self.bot_name}</b>",
            "Bot ini bisa dipakai beberapa orang. Setting kamu tersimpan per chat.",
            "Perintah:",
            "/on - aktifkan alert",
            "/off - matikan alert",
            "/status - cek status bot",
            "/watchlist - lihat daftar pair",
            "/add EUR/USD - tambah pair",
            "/remove EUR/USD - hapus pair",
            "/trading - lihat jam trading",
            "/settrading 19:00 22:00 WIB - set jam trading (zona: WIB atau NY)",
            "/mode - lihat mode sinyal",
            "/setmode 24h|trading - set mode sinyal",
        ]
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Data sources
# ---------------------------------------------------------------------------

_RFC3339_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$")


def parse_rfc3339(text: str) -> int:
    match = _RFC3339_RE.match(text)
    if not match:
        raise ValueError(f"bad RFC3339 time: {text}")
    base, frac, tz = match.groups()
    frac = (frac or "0")[:6].ljust(6, "0")
    tz = "+00:00" if tz == "Z" else tz
    return int(datetime.fromisoformat(f"{base}.{frac}{tz}").timestamp())


class OandaSource:
    def __init__(self, cfg: Config):
        if not cfg.oanda_token:
            raise SystemExit("OANDA_API_TOKEN belum di-set di .env")
        if cfg.oanda_env not in ("practice", "live"):
            raise SystemExit("OANDA_ENV harus 'practice' atau 'live'")
        self.cfg = cfg
        self.base = "https://api-fxpractice.oanda.com" if cfg.oanda_env == "practice" else "https://api-fxtrade.oanda.com"

    def label(self) -> str:
        return f"OANDA ({self.cfg.oanda_env})"

    def fetch_closed(self, pair: str, timeframe: str):
        instrument = pair.replace("/", "_")
        url = (f"{self.base}/v3/instruments/{instrument}/candles"
               f"?granularity={OANDA_GRANULARITY[timeframe]}&count=3&price=M")
        data = http_json(url, headers={"Authorization": f"Bearer {self.cfg.oanda_token}"})
        complete = [c for c in data.get("candles", []) if c.get("complete")]
        if not complete:
            return None
        c = complete[-1]
        mid = c["mid"]
        return Candle(
            pair=pair,
            open_time=parse_rfc3339(c["time"]),
            open=float(mid["o"]),
            high=float(mid["h"]),
            low=float(mid["l"]),
            close=float(mid["c"]),
        )


class Mt5Source:
    OFFSET_FRESH_SECONDS = 120
    OFFSET_ROUND_SECONDS = 900
    OFFSET_RETRY_SECONDS = 20
    OFFSET_RECHECK_SECONDS = 60
    OFFSET_WARN_SECONDS = 300
    OFFSET_MIN_SECONDS = -12 * 3600
    OFFSET_MAX_SECONDS = 14 * 3600

    def __init__(self, cfg: Config, state: State = None):
        self.cfg = cfg
        self.state = state
        self._mt5 = None
        self._tf = None
        self._offset_seconds = None
        self._offset_source = "auto"
        self._last_detect_try = 0.0
        self._last_offset_warn = 0.0
        self._first_attempt_at = 0.0
        self._seen_tick_ms = {}
        saved = state.get(KEY_MT5_OFFSET_HOURS) if state is not None else None
        if isinstance(saved, (int, float)):
            self._offset_seconds = int(round(float(saved) * 3600))
            self._offset_source = "state"

    def label(self) -> str:
        return "MT5"

    def offset_label(self) -> str:
        if self._offset_seconds is None:
            return "UTC+0 (sementara, belum terdeteksi)"
        hours = self._offset_seconds / 3600
        if self._offset_source == "state":
            return f"UTC{hours:+g} (otomatis, tersimpan)"
        return f"UTC{hours:+g} (otomatis)"

    def _connect(self):
        try:
            import MetaTrader5 as mt5
        except ImportError:
            raise SystemExit("Library MetaTrader5 belum terpasang. Jalankan: pip install MetaTrader5 (hanya Windows).")
        if not mt5.initialize():
            raise RuntimeError(f"MT5 initialize gagal: {mt5.last_error()}. Pastikan terminal MT5 terbuka dan sudah login.")
        self._mt5 = mt5
        self._tf = {
            "M15": mt5.TIMEFRAME_M15,
            "M30": mt5.TIMEFRAME_M30,
            "H1": mt5.TIMEFRAME_H1,
            "H4": mt5.TIMEFRAME_H4,
            "D1": mt5.TIMEFRAME_D1,
        }
        LOG.info("Terhubung ke MT5 (versi %s)", mt5.version())
        self._refresh_offset(force=True)

    def _candidate_symbols(self):
        symbols = []
        for pair in self.cfg.pairs[:2]:
            symbol = pair.replace("/", "") + self.cfg.mt5_symbol_suffix
            if symbol not in symbols:
                symbols.append(symbol)
        fallback = "EURUSD" + self.cfg.mt5_symbol_suffix
        if fallback not in symbols:
            symbols.append(fallback)
        return symbols

    def _detect_offset(self):
        """Offset server (detik) dari tick MT5. Butuh dua sampel dengan tick yang bergerak."""
        mt5 = self._mt5
        now_ms = time.time() * 1000
        for symbol in self._candidate_symbols():
            try:
                if not mt5.symbol_select(symbol, True):
                    continue
                tick = mt5.symbol_info_tick(symbol)
            except Exception:
                continue
            if tick is None:
                continue
            tick_ms = float(getattr(tick, "time_msc", 0) or 0)
            if tick_ms <= 0:
                tick_ms = float(getattr(tick, "time", 0) or 0) * 1000
            if tick_ms <= 0:
                continue
            prev_tick_ms = self._seen_tick_ms.get(symbol)
            self._seen_tick_ms[symbol] = tick_ms
            raw_diff_ms = tick_ms - now_ms
            offset = int(round(raw_diff_ms / 1000 / self.OFFSET_ROUND_SECONDS)) * self.OFFSET_ROUND_SECONDS
            residual_ms = raw_diff_ms - offset * 1000
            if abs(residual_ms) > self.OFFSET_FRESH_SECONDS * 1000:
                continue
            if not (self.OFFSET_MIN_SECONDS <= offset <= self.OFFSET_MAX_SECONDS):
                continue
            if prev_tick_ms is None or tick_ms <= prev_tick_ms:
                # Tick belum bergerak (market tutup atau belum ada sampel kedua).
                continue
            return offset
        return None

    def _refresh_offset(self, force=False):
        now = time.time()
        if self._first_attempt_at == 0.0:
            self._first_attempt_at = now
        interval = self.OFFSET_RECHECK_SECONDS if self._offset_seconds is not None else self.OFFSET_RETRY_SECONDS
        if not force and now - self._last_detect_try < interval:
            return
        self._last_detect_try = now
        offset = self._detect_offset()
        if offset is None:
            if (self._offset_seconds is None and now - self._first_attempt_at >= 60
                    and now - self._last_offset_warn >= self.OFFSET_WARN_SECONDS):
                self._last_offset_warn = now
                LOG.warning("Offset jam server MT5 belum bisa dideteksi (tick belum segar). Pakai sementara UTC+0.")
            return
        hours = offset / 3600
        if self._offset_seconds != offset:
            LOG.info("Offset jam server MT5 terdeteksi otomatis: UTC%+g (%g jam)", hours, hours)
        elif self._offset_source != "auto":
            LOG.info("Offset jam server MT5 dipakai: UTC%+g (%g jam)", hours, hours)
        self._offset_seconds = offset
        self._offset_source = "auto"
        if self.state is not None and self.state.get(KEY_MT5_OFFSET_HOURS) != hours:
            self.state.set(KEY_MT5_OFFSET_HOURS, hours)

    def fetch_closed(self, pair: str, timeframe: str):
        if self._mt5 is None:
            self._connect()
        self._refresh_offset()
        mt5 = self._mt5
        symbol = pair.replace("/", "") + self.cfg.mt5_symbol_suffix
        if not mt5.symbol_select(symbol, True):
            LOG.warning("Simbol %s tidak ada di MT5. Cek nama simbol di Market Watch.", symbol)
            return None
        # index 1 = candle terakhir yang sudah close (index 0 = candle yang masih jalan)
        rates = mt5.copy_rates_from_pos(symbol, self._tf[timeframe], 1, 1)
        if rates is None or len(rates) == 0:
            LOG.warning("Data candle %s kosong: %s", symbol, mt5.last_error())
            return None
        r = rates[0]
        raw_time = int(r["time"])  # waktu server broker
        offset = self._offset_seconds if self._offset_seconds is not None else 0
        return Candle(
            pair=pair,
            open_time=raw_time - offset,
            open=float(r["open"]),
            high=float(r["high"]),
            low=float(r["low"]),
            close=float(r["close"]),
        )


def make_source(cfg: Config, state: State = None):
    return Mt5Source(cfg, state) if cfg.source == "mt5" else OandaSource(cfg)


# ---------------------------------------------------------------------------
# Bot loop
# ---------------------------------------------------------------------------

def _check_user(source, cfg: Config, telegram, state, warmup: bool, dry_run: bool, enabled: bool = True) -> int:
    now = time.time()
    zone_start = _hhmm_to_minutes(cfg.zone_start)
    zone_end = _hhmm_to_minutes(cfg.zone_end)
    sent = 0

    now_ny = datetime.fromtimestamp(now, tz=timezone.utc).astimezone(NY_TZ)
    zone_session = _zone_session(now_ny, zone_start, zone_end)
    if zone_session is not None and state.get(KEY_ZONE_ALERT_DATE) != zone_session:
        if warmup:
            state.set(KEY_ZONE_ALERT_DATE, zone_session)
            LOG.info("Sedang di No Trading Zone; alert masuk tidak dikirim saat warm-up")
        elif not enabled:
            state.set(KEY_ZONE_ALERT_DATE, zone_session)
            LOG.info("Masuk No Trading Zone, tapi bot OFF; alert tidak dikirim")
        elif dry_run:
            state.set(KEY_ZONE_ALERT_DATE, zone_session)
            LOG.info("DRY RUN zone alert:\n%s", format_zone_alert(cfg, now))
            sent += 1
        else:
            try:
                telegram.send(format_zone_alert(cfg, now))
            except Exception as exc:
                LOG.error("Gagal kirim alert No Trading Zone: %s", exc)
            else:
                state.set(KEY_ZONE_ALERT_DATE, zone_session)
                LOG.info("Alert No Trading Zone terkirim")
                sent += 1

    # Trading hours alert (start + end), sekali per sesi.
    th_tz_label = normalize_hours_tz(cfg.trading_hours_tz)
    now_th = datetime.fromtimestamp(now, tz=timezone.utc).astimezone(tz_for_label(th_tz_label))
    if cfg.trading_hours_alert:
        th_start = _hhmm_to_minutes(cfg.trading_hours_start)
        th_end = _hhmm_to_minutes(cfg.trading_hours_end)
        th_session_now = _zone_session(now_th, th_start, th_end)
        saved_session = state.get(KEY_TRADING_HOURS_SESSION)
        ended = bool(state.get(KEY_TRADING_HOURS_ENDED))
        if th_session_now is not None:
            if saved_session != th_session_now:
                if not enabled:
                    state.set(KEY_TRADING_HOURS_SESSION, th_session_now)
                    state.set(KEY_TRADING_HOURS_ENDED, False)
                    LOG.info("Masuk jam trading, tapi bot OFF; alert tidak dikirim")
                elif dry_run:
                    state.set(KEY_TRADING_HOURS_SESSION, th_session_now)
                    state.set(KEY_TRADING_HOURS_ENDED, False)
                    LOG.info("DRY RUN trading hours start:\n%s", format_trading_hours_start(cfg, now))
                    sent += 1
                else:
                    try:
                        telegram.send(format_trading_hours_start(cfg, now))
                    except Exception as exc:
                        LOG.error("Gagal kirim alert jam trading mulai: %s", exc)
                    else:
                        state.set(KEY_TRADING_HOURS_SESSION, th_session_now)
                        state.set(KEY_TRADING_HOURS_ENDED, False)
                        LOG.info("Alert jam trading mulai terkirim")
                        sent += 1
        else:
            # Outside window: send end alert once if a session was entered and not ended.
            if saved_session is not None and not ended:
                # Guard against stale state from long ago.
                try:
                    session_date = datetime.fromisoformat(saved_session).date()
                    if (now_th.date() - session_date).days <= 2:
                        stale = False
                    else:
                        stale = True
                except Exception:
                    stale = False
                if not stale:
                    if warmup:
                        state.set(KEY_TRADING_HOURS_ENDED, True)
                        LOG.info("Di luar jam trading; alert selesai tidak dikirim saat warm-up")
                    elif not enabled:
                        state.set(KEY_TRADING_HOURS_ENDED, True)
                        LOG.info("Di luar jam trading, tapi bot OFF; alert selesai tidak dikirim")
                    elif dry_run:
                        state.set(KEY_TRADING_HOURS_ENDED, True)
                        LOG.info("DRY RUN trading hours end:\n%s", format_trading_hours_end(cfg, now))
                        sent += 1
                    else:
                        try:
                            telegram.send(format_trading_hours_end(cfg, now))
                        except Exception as exc:
                            LOG.error("Gagal kirim alert jam trading selesai: %s", exc)
                        else:
                            state.set(KEY_TRADING_HOURS_ENDED, True)
                            LOG.info("Alert jam trading selesai terkirim")
                            sent += 1

    for pair in cfg.pairs:
        key = f"{cfg.source}:{pair}:{cfg.timeframe}"
        try:
            candle = source.fetch_closed(pair, cfg.timeframe)
        except Exception as exc:
            LOG.warning("%s: gagal ambil candle: %s", pair, exc)
            continue
        if candle is None:
            continue
        if state.get(key) == candle.open_time:
            continue
        state.set(key, candle.open_time)

        if warmup:
            LOG.info("%s: warm-up, candle terakhir dicatat (tidak di-alert)", pair)
            continue

        age = now - (candle.open_time + TF_SECONDS[cfg.timeframe])
        if age > 180:
            LOG.info("%s: candle sudah lama ditutup (%.0f detik lalu), dilewati", pair, age)
            continue

        if cfg.skip_no_trade_zone and in_no_trade_zone(candle.open_time, zone_start, zone_end):
            LOG.info("%s: candle di dalam No Trading Zone %s-%s NY, dilewati", pair, cfg.zone_start, cfg.zone_end)
            continue

        if cfg.signals_mode == "trading_hours":
            th_start = _hhmm_to_minutes(cfg.trading_hours_start)
            th_end = _hhmm_to_minutes(cfg.trading_hours_end)
            if _zone_session(now_th, th_start, th_end) is None:
                LOG.info("%s: di luar jam trading %s-%s %s, sinyal dilewati (mode trading hours)", pair, cfg.trading_hours_start, cfg.trading_hours_end, th_tz_label)
                continue

        pip = pip_size(pair)
        signal = detect_signal(candle, cfg.wick_tolerance_pips * pip)
        if signal is None:
            continue
        if not enabled:
            LOG.info("%s: sinyal %s terdeteksi tapi bot OFF, dilewati", pair, signal)
            continue

        text = format_signal(signal, pair, cfg.timeframe, candle, cfg, source.label())
        if dry_run:
            LOG.info("DRY RUN %s %s:\n%s", pair, signal, text)
            sent += 1
        else:
            try:
                telegram.send(text)
            except Exception as exc:
                LOG.error("%s: gagal kirim Telegram: %s", pair, exc)
                continue
            LOG.info("Alert terkirim: %s %s (%s)", pair, signal, cfg.timeframe)
            sent += 1

    state.save()
    return sent


def check_once(source, cfg: Config, telegram, state: State, warmup: bool, dry_run: bool, enabled: bool = True, users=None) -> int:
    chat_ids = [str(c) for c in users] if users is not None else load_user_ids(state)
    if not chat_ids:
        return _check_user(source, cfg, telegram, state, warmup, dry_run, enabled)
    total = 0
    cached = CachedSource(source)
    for chat_id in chat_ids:
        us = UserState(state, chat_id)
        user_cfg = build_user_cfg(cfg, us)
        sender = ChatTelegram(telegram, chat_id) if telegram is not None else None
        total += _check_user(cached, user_cfg, sender, us, warmup, dry_run, us.is_enabled())
    return total


def run(source=None, env_file=".env", default_state="state.json", bot_name="No-Wick Bot"):
    parser = argparse.ArgumentParser(description=f"{bot_name}: No-Wick Telegram alert")
    parser.add_argument("--source", choices=["mt5", "oanda"], default=source, help="timpa sumber data")
    parser.add_argument("--once", action="store_true", help="cek sekali lalu keluar")
    parser.add_argument("--dry-run", action="store_true", help="cetak sinyal ke log, jangan kirim ke Telegram")
    parser.add_argument("--test-telegram", action="store_true", help="kirim pesan tes ke Telegram lalu keluar")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    load_dotenv(Path(__file__).with_name(env_file))
    if default_state:
        os.environ.setdefault("STATE_FILE", str(Path(__file__).with_name(default_state)))
    cfg = load_config(args)

    telegram = None
    if not args.dry_run or args.test_telegram:
        if not cfg.telegram_token or not cfg.telegram_chat_id:
            raise SystemExit(f"TELEGRAM_BOT_TOKEN dan TELEGRAM_CHAT_ID harus di-set di {env_file}")
        telegram = Telegram(cfg.telegram_token, cfg.telegram_chat_id)

    if args.test_telegram:
        telegram.send(f"Test OK: {bot_name} aktif.")
        LOG.info("Pesan tes terkirim.")
        return

    use_pg = bool(_env("DATABASE_URL") or _env("POSTGRES_URL") or _env("PGHOST"))
    if use_pg:
        state = PostgresState(_pg_dsn())
        LOG.info("State disimpan di database (%s)", cfg.source)
    else:
        state = State(cfg.state_file)
    owner = str(cfg.telegram_chat_id)
    if owner and owner not in load_user_ids(state):
        # Pengguna pertama (owner) mewarisi setting global lama, sekali saja.
        us_owner = UserState(state, owner)
        for key, value in list(state.data.items()):
            if key in (KEY_USERS, KEY_MT5_OFFSET_HOURS) or key.startswith("u:"):
                continue
            if us_owner.get(key) is None:
                us_owner.set(key, value)
        register_user(state, owner, cfg)
        LOG.info("Owner chat %s didaftarkan dari setting lama", owner)
    user_ids = load_user_ids(state)

    source_obj = make_source(cfg, state)
    control = None
    if telegram is not None:
        control = TelegramControl(cfg, state, telegram, source_obj, bot_name)

    LOG.info("%s mulai: source=%s timeframe=%s pairs=%d users=%d skip_zone=%s state=%s",
             bot_name, cfg.source, cfg.timeframe, len(cfg.pairs), len(user_ids),
             cfg.skip_no_trade_zone, cfg.state_file)

    warmup = True
    last_check = 0.0
    tick = min(2.0, max(0.2, cfg.poll_seconds))
    try:
        while True:
            now = time.time()
            if last_check == 0.0 or now - last_check >= cfg.poll_seconds:
                last_check = now
                try:
                    check_once(source_obj, cfg, telegram, state, warmup=warmup, dry_run=args.dry_run, enabled=state.is_enabled())
                    warmup = False
                except SystemExit:
                    raise
                except Exception as exc:
                    LOG.error("Error di loop: %s", exc)
            if control is not None:
                control.poll()
            if args.once:
                break
            time.sleep(tick)
    except KeyboardInterrupt:
        LOG.info("Berhenti.")
    finally:
        state.save()


if __name__ == "__main__":
    run()

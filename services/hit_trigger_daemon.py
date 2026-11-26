"""
Hit Trigger Daemon — level-based alerting.

PURPOSE
Monitor live prices against critical OI levels and emit exactly one alert per
level, per kind of alert, per day — the key carries the date, asset, expiry,
side, strike and alert type, and no thesis (see alert_store.make_dedup_key).

HOW IT WORKS
On every price message, for each tracked expiry, it asks one question per level:
"is price at or beyond this level right now?" Every level that answers yes is
classified against combined conviction, given a dedup key, and written with
INSERT OR IGNORE. Only rows that actually insert produce a notification.

STATELESS BY DESIGN
No state is carried between ticks — no previous price, no per-level flags, no
daily reset, no baseline. Deduplication lives entirely in alert_store's UNIQUE
constraint, so a mid-session restart needs no restore and a new trading day
needs no reset (the date is part of the key).

A thesis is retired only when the predicted move reaches the SAFE (far) wall —
never at the near wall, which is a waypoint the move may run past.

INTEGRATION
- Input:  ZMQ price updates from ohlc_engine.py (5-second cadence)
- Input:  component_scores.db (wall strikes, 2nd-wall qualification ratios)
- Input:  theses.db (open theses, reversal closures, AND conviction — derived from
          the open theses themselves, never from the copy in component_scores)
- Output: alerts_oi.db rows, log lines, Telegram pushes
"""

import os
import sys
import time
import json
import sqlite3
import logging
import zmq
import signal
import html as _html
import requests

from store import db
from datetime import datetime, date
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass

from config.asset_config import get_assets_df, parse_underlying_symbol, underlying_symbol
from market.scheduler import ScheduleManager
from market.levels import (
    Level, build_levels, breached, classify, closes_thesis, already_beyond_at_open,
    CALL, PUT,
    COMPLETION_PARTIAL, COMPLETION_FULL, INVALIDATION, ENTRY_SIGNAL, RANGE_ENTRY,
)
from store import thesis_store
from store import alert_store
from market import bias
from market.strikes import format_strike
from services import bootstrap

# ⚠ MUST STAY ABOVE ZMQ_SUBSCRIBE_ADDRESS BELOW — it loads .env, and that line
# reads the environment at module scope. The log file is 'hit_trigger.log', NOT
# 'hit_trigger_daemon.log': normalising it to match the module name starts a new
# empty file while the real one stops growing, with nothing to indicate it.
#
# override_env=True is this service's existing behaviour. LOG_LEVEL here was
# hardcoded to INFO until 2026-08-27, so the variable in .env reached two of five
# services and silently did nothing in this one.
bootstrap.configure('hit_trigger.log', override_env=True)
logger = logging.getLogger(__name__)

# Configuration
DATABASE_PATH = "data/component_scores.db"
OPTIONS_DB_PATH = "data/options_database.db"
SECOND_WALL_RATIO_THRESHOLD = 0.75   # 2nd wall monitored only when 2nd/1st OI ratio >= this
ZMQ_SUBSCRIBE_ADDRESS = os.getenv("ZMQ_OHLC_SUBSCRIBE_ADDRESS", "tcp://127.0.0.1:5556")
RELOAD_INTERVAL_SECONDS = 10.0


# ================================
# DISPLAY NAMING — single source
# ================================
# Stored value -> what the user reads. Kept in one place so the marquee, the
# Recent Alerts card and Telegram can never drift apart.

# TRADING LANGUAGE, not system vocabulary — changed 2026-08-15.
#
# ⚠ THESE STRINGS MUST STAY IDENTICAL TO `dashboard.ALERT_DISPLAY`. They are two
# definitions of one naming — this one for Telegram, that one for the screen —
# and nothing enforces their agreement. Change one without the other and the same
# alert reads differently depending on where it is seen.
ALERT_DISPLAY = {
    COMPLETION_PARTIAL: "EXIT - PARTIAL",
    COMPLETION_FULL:    "EXIT - COMPLETE",
    INVALIDATION:       "REVERSAL",
    ENTRY_SIGNAL:       "ENTRY",
    RANGE_ENTRY:        "RANGE ENTRY",
}

# Colour follows the marquee badge: an exit that is only part done is red, a
# completed one green. Previously 🔵 and 🟣, which said nothing about how far the
# move got.
ALERT_EMOJI = {
    COMPLETION_PARTIAL: "🔴",
    COMPLETION_FULL:    "🟢",
    INVALIDATION:       "🔴",
    ENTRY_SIGNAL:       "🟢",
    RANGE_ENTRY:        "⚪",
}


# ================================
# DATA CLASSES
# ================================

@dataclass
class HitTriggerConfig:
    database_path: str = DATABASE_PATH
    zmq_address: str = ZMQ_SUBSCRIBE_ADDRESS


@dataclass
class CriticalLevels:
    """
    The monitored walls for one (asset, expiry).

    Deliberately does NOT carry primary/secondary strikes. Safe-vs-risky is
    decided by levels.build_levels() over the MONITORED set — two sources for
    one label is how the "thesis retires at the near wall" bug survived.

    It also deliberately does NOT carry conviction. Conviction is derived from
    the OPEN THESES at classification time (thesis_store.combined_conviction),
    never from the copy in component_scores. Those two disagreed constantly: the
    scorer refreshes component_scores when a snapshot arrives (minutes) while the
    alerter closes a thesis instantly, so this field used to hand `classify` a
    conviction belonging to a thesis that no longer existed — 14.9% of alerts
    were self-contradictory. The field is removed rather than left unread so it
    cannot be picked up again.
    """
    asset_id: int
    symbol: str                          # underlying_symbol, e.g. asset_2885_NSE_EQ
    expiry: str
    call_1st_strike: float
    call_1st_critical: float
    call_2nd_strike: float
    call_2nd_critical: Optional[float]   # None when the qualification gate is shut
    put_1st_strike: float
    put_1st_critical: float
    put_2nd_strike: float
    put_2nd_critical: Optional[float]
    timestamp: str


def _levels_for(cl: CriticalLevels) -> List[Level]:
    """
    Turn a CriticalLevels row into labelled Level objects.

    A wall whose qualification gate is shut is OMITTED entirely — that omission
    is what lets build_levels() see a single level on that side and label it
    SAFE, so it can still complete the thesis. Including it would leave the
    survivor marked RISKY with no way to ever finish.
    """
    raw: List[Tuple[str, str, float, float]] = [
        (CALL, "1st_highest", cl.call_1st_strike, cl.call_1st_critical),
    ]
    if cl.call_2nd_critical is not None:
        raw.append((CALL, "2nd_highest", cl.call_2nd_strike, cl.call_2nd_critical))
    raw.append((PUT, "1st_highest", cl.put_1st_strike, cl.put_1st_critical))
    if cl.put_2nd_critical is not None:
        raw.append((PUT, "2nd_highest", cl.put_2nd_strike, cl.put_2nd_critical))
    return build_levels(raw)


# ================================
# TELEGRAM NOTIFIER
# ================================

class TelegramNotifier:
    """Optional Telegram push. No-op if env vars are not set."""

    def __init__(self):
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        topic_id = os.getenv("TELEGRAM_TOPIC_ID", "").strip()

        if not token or not chat_id:
            self.enabled = False
            logger.info("TelegramNotifier: disabled (TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set)")
            return

        self.enabled = True
        self._url = f"https://api.telegram.org/bot{token}/sendMessage"
        self._chat_id = chat_id
        self._topic_id = int(topic_id) if topic_id else None
        logger.info("TelegramNotifier: enabled")

    def send(self, message: str) -> None:
        """
        Fire-and-forget. Never raises.

        The request address carries the bot token, and the `requests` library
        quotes that address in its connection-error text. So nothing here logs
        the error text or the address: a failure logs only the exception's type,
        a refusal only Telegram's status code and its own one-line reason.
        """
        if not self.enabled:
            return
        try:
            payload = {"chat_id": self._chat_id, "text": message, "parse_mode": "HTML"}
            if self._topic_id is not None:
                payload["message_thread_id"] = self._topic_id
            resp = requests.post(self._url, json=payload, timeout=10)
            if not resp.ok:
                logger.warning(f"TelegramNotifier: refused — HTTP {resp.status_code} "
                               f"{_telegram_reason(resp)}")
        except Exception as e:
            logger.error(f"TelegramNotifier: send failed: {type(e).__name__}")


def _telegram_reason(resp) -> str:
    """Telegram's own reason for a refusal (its `description` field, e.g.
    `Bad Request: chat not found`), or an empty string when the reply has none."""
    try:
        return str(resp.json().get("description", ""))
    except (ValueError, AttributeError):
        return ""


# ================================
# CRITICAL LEVEL CALCULATOR
# ================================

class CriticalLevelCalculator:
    """Derive per-expiry critical levels from component_scores + options_data."""

    def __init__(self, database_path: str, source_db: str = OPTIONS_DB_PATH):
        self.database_path = database_path
        self.source_db = source_db
        self.strike_intervals = self._load_strike_intervals()

    def _load_strike_intervals(self) -> Dict[Tuple[int, str], float]:
        """Strike intervals from the shared asset_config CSV loader."""
        import pandas as pd
        try:
            df = get_assets_df()
            intervals = {}
            for _, row in df.iterrows():
                asset_id = row['asset_id']
                segment_code = row['segment_code']
                interval = row.get('strike_size')
                if pd.notna(interval) and pd.notna(segment_code):
                    intervals[(asset_id, segment_code)] = float(interval)
            logger.info(f"Loaded strike intervals for {len(intervals)} assets")
            return intervals
        except Exception as e:
            logger.error(f"Error loading strike intervals: {e}")
            return {}

    def _fetch_wall_strike_data(self, asset_rows: list) -> dict:
        """
        Bulk-fetch latest volume / OI / IV at every wall strike.

        asset_rows: (underlying_symbol, expiry, c1, c2, p1, p2)
        Returns {(symbol, expiry, strike, option_type): {volume, oi, iv}}
        """
        result = {}
        if not asset_rows:
            return result
        try:
            # 10s rather than the 30s default: this runs on the daemon's 10-second
            # reload cadence, and blocking longer than that on a lock would stall
            # live price monitoring.
            with db.read_only(self.source_db, timeout=10.0) as conn:
                for sym, expiry, c1, c2, p1, p2 in asset_rows:
                    strikes = list({c1, c2, p1, p2})
                    placeholders = ','.join('?' * len(strikes))
                    db_rows = conn.execute(
                        f"""SELECT option_type, strike, volume, oi, iv
                            FROM options_data
                            WHERE underlying_symbol = ? AND expiry = ?
                              AND strike IN ({placeholders})
                              AND timestamp = (
                                  SELECT MAX(timestamp) FROM options_data
                                  WHERE underlying_symbol = ? AND expiry = ?
                              )""",
                        [sym, expiry] + strikes + [sym, expiry]
                    ).fetchall()
                    for opt_type, strike, volume, oi, iv in db_rows:
                        result[(sym, expiry, float(strike), opt_type)] = {
                            'volume': volume or 0, 'oi': oi or 0, 'iv': iv,
                        }
        except Exception as e:
            logger.warning(f"Wall strike data fetch failed: {e}")
        return result

    def get_latest_critical_levels(self) -> Dict[Tuple[int, str, str], CriticalLevels]:
        """
        Latest levels for every non-expired (asset, expiry).

        Keyed (asset_id, segment_code, expiry) so EVERY tracked expiry is
        monitored — keying without expiry made it last-row-wins, which silently
        monitored an arbitrary (usually the farthest) expiry per asset.
        """
        # NOT AN ERROR: the scorer has not written yet.
        #
        # `db.connect_ro` RAISES on a missing file, deliberately — a plain
        # sqlite3.connect would silently CREATE an empty database, so a reader
        # pointed at a wrong path would quietly return nothing for ever. The
        # documented consequence is that every read site carries this guard and
        # returns whatever empty result it already returns; the dashboard's eight
        # readers all do. This one did not, so a cold start logged
        # "unable to open database file" at ERROR — a routine condition wearing
        # the badge of a fault, which is how ERROR lines stop being read.
        #
        # An empty map is the honest answer here: nothing has been scored, so
        # there are no levels to monitor. The next reload, ten seconds later,
        # picks them up.
        if not os.path.exists(self.database_path):
            logger.info(
                f"No scores database yet at {self.database_path} — "
                "nothing to monitor until the scorer writes its first row"
            )
            return {}

        try:
            # READ-ONLY: this is a pure SELECT. The alerter's own writes go to
            # theses.db and alerts_oi.db through their stores — it never writes
            # component_scores. Opening read-write here was both unnecessary and
            # a way to create the file if the path were ever wrong.
            with db.read_only(self.database_path, timeout=10.0) as conn:
                cursor = conn.cursor()
                cursor.execute("""
            -- NOTE: this SELECT and the positional unpacks below must change in
            -- lockstep. Adding or removing a column here without updating every
            -- tuple shape silently shifts the ones after it — call_ratio would
            -- receive the wrong value and the 2nd-wall gate would misbehave with
            -- no error. combined_conviction is deliberately NOT selected: see
            -- the CriticalLevels docstring.
            SELECT
                cs.underlying_symbol, cs.expiry,
                cs.call_highest_strike, cs.call_second_highest_strike,
                cs.put_highest_strike, cs.put_second_highest_strike,
                cs.call_ratio, cs.put_ratio, cs.timestamp
            FROM component_scores cs
            INNER JOIN (
                SELECT underlying_symbol, expiry, MAX(timestamp) as max_timestamp
                FROM component_scores
                WHERE expiry >= ?
                GROUP BY underlying_symbol, expiry
            ) latest
            ON cs.underlying_symbol = latest.underlying_symbol
                AND cs.expiry = latest.expiry
                AND cs.timestamp = latest.max_timestamp
            ORDER BY cs.underlying_symbol, cs.expiry
                """, (date.today().isoformat(),))
                rows = cursor.fetchall()

            def _compute_critical(K, vol, oi_val, numerator_iv, denominator_iv,
                                  interval, direction):
                """Dynamic offset from the wall strike. direction: +1 calls, -1 puts."""
                try:
                    if (oi_val and oi_val > 0 and numerator_iv and denominator_iv
                            and denominator_iv > 0):
                        signal = (vol / oi_val) * (numerator_iv / denominator_iv)
                        return K + direction * (signal / 50) * interval
                except Exception:
                    pass
                return K  # fallback: the wall strike itself

            asset_rows, valid_rows = [], []
            skipped: List[str] = []
            for row in rows:
                (underlying_symbol, expiry, call_1st, call_2nd, put_1st, put_2nd,
                 call_ratio, put_ratio, timestamp) = row
                call_ratio = call_ratio or 0.0
                put_ratio = put_ratio or 0.0
                try:
                    asset_id, segment_code = parse_underlying_symbol(underlying_symbol)
                except ValueError:
                    logger.warning(f"Could not parse asset id from {underlying_symbol}")
                    continue
                key = (asset_id, segment_code)
                if key not in self.strike_intervals:
                    logger.warning(f"No strike interval for {underlying_symbol}, skipping")
                    continue
                # A score row with NULL wall strikes cannot yield a level. Reject
                # it HERE, before its NULLs reach _fetch_wall_strike_data's
                # `strike IN (...)` and _compute_critical — where the arithmetic
                # used to raise and abort the whole map. Skip this asset only;
                # its previous good row stays newest, so the next reload picks
                # the real levels back up.
                if None in (call_1st, call_2nd, put_1st, put_2nd):
                    skipped.append(f"{underlying_symbol}/{expiry}")
                    continue
                interval = self.strike_intervals[key]
                asset_rows.append((underlying_symbol, expiry, call_1st, call_2nd,
                                   put_1st, put_2nd))
                valid_rows.append((underlying_symbol, expiry, call_1st, call_2nd,
                                   put_1st, put_2nd, call_ratio,
                                   put_ratio, timestamp, asset_id, segment_code, interval))

            strike_data = self._fetch_wall_strike_data(asset_rows)
            out: Dict[Tuple[int, str, str], CriticalLevels] = {}

            for (underlying_symbol, expiry, call_1st, call_2nd, put_1st, put_2nd,
                 call_ratio, put_ratio, timestamp,
                 asset_id, segment_code, interval) in valid_rows:

                # PER-ASSET guard. Anything unexpected in one asset's row must
                # cost that asset only. Without this, an exception here unwinds
                # to the method-level handler below, which returns {} — leaving
                # EVERY asset unmonitored until the next good snapshot arrives.
                try:
                    ce1      = strike_data.get((underlying_symbol, expiry, call_1st, 'CE'), {})
                    pe_at_c1 = strike_data.get((underlying_symbol, expiry, call_1st, 'PE'), {})
                    ce2      = strike_data.get((underlying_symbol, expiry, call_2nd, 'CE'), {})
                    pe_at_c2 = strike_data.get((underlying_symbol, expiry, call_2nd, 'PE'), {})
                    pe1      = strike_data.get((underlying_symbol, expiry, put_1st,  'PE'), {})
                    ce_at_p1 = strike_data.get((underlying_symbol, expiry, put_1st,  'CE'), {})
                    pe2      = strike_data.get((underlying_symbol, expiry, put_2nd,  'PE'), {})
                    ce_at_p2 = strike_data.get((underlying_symbol, expiry, put_2nd,  'CE'), {})

                    # Rounded to 2dp: prices arrive in paise, so anything beyond that
                    # is float noise being compared against a 2dp price.
                    call_1st_critical = round(_compute_critical(
                        call_1st, ce1.get('volume', 0), ce1.get('oi', 0),
                        ce1.get('iv'), pe_at_c1.get('iv'), interval, +1), 2)
                    call_2nd_critical = (round(_compute_critical(
                        call_2nd, ce2.get('volume', 0), ce2.get('oi', 0),
                        ce2.get('iv'), pe_at_c2.get('iv'), interval, +1), 2)
                        if call_ratio >= SECOND_WALL_RATIO_THRESHOLD else None)
                    put_1st_critical = round(_compute_critical(
                        put_1st, pe1.get('volume', 0), pe1.get('oi', 0),
                        pe1.get('iv'), ce_at_p1.get('iv'), interval, -1), 2)
                    put_2nd_critical = (round(_compute_critical(
                        put_2nd, pe2.get('volume', 0), pe2.get('oi', 0),
                        pe2.get('iv'), ce_at_p2.get('iv'), interval, -1), 2)
                        if put_ratio >= SECOND_WALL_RATIO_THRESHOLD else None)
                except Exception as e:
                    logger.error(
                        f"Could not compute levels for {underlying_symbol}/{expiry}, "
                        f"skipping this asset: {e}"
                    )
                    skipped.append(f"{underlying_symbol}/{expiry}")
                    continue

                out[(asset_id, segment_code, expiry)] = CriticalLevels(
                    asset_id=asset_id,
                    symbol=underlying_symbol,
                    expiry=expiry,
                    call_1st_strike=call_1st,
                    call_1st_critical=call_1st_critical,
                    call_2nd_strike=call_2nd,
                    call_2nd_critical=call_2nd_critical,
                    put_1st_strike=put_1st,
                    put_1st_critical=put_1st_critical,
                    put_2nd_strike=put_2nd,
                    put_2nd_critical=put_2nd_critical,
                    timestamp=timestamp,
                )

            # A shrinking count must never be silent — an asset that stops being
            # monitored is invisible on every screen. One aggregated line per
            # reload, not one per asset: this runs every 10s and nothing rotates.
            if skipped:
                shown = ', '.join(skipped[:10])
                more = f" (+{len(skipped) - 10} more)" if len(skipped) > 10 else ""
                logger.warning(
                    f"NOT MONITORING {len(skipped)} (asset, expiry) pairs this "
                    f"reload — unusable levels: {shown}{more}"
                )
            logger.info(
                f"Calculated critical levels for {len(out)} (asset, expiry) pairs"
                + (f" ({len(skipped)} skipped)" if skipped else "")
            )
            return out

        # TWO TIERS, and they must not be collapsed back into one.
        #
        # A locked database and a genuine bug used to produce the identical line
        # and the identical empty map, so the day this query actually breaks it
        # would look exactly like the noise a cold start already produced — with
        # no traceback to act on. Same split as the dashboard's read functions.
        #
        # Neither tier re-raises: an empty map costs one reload cycle of
        # monitoring, ten seconds, while letting this propagate would take the
        # alerter down entirely.
        except sqlite3.OperationalError as e:
            # Transient and real: lock contention, or the EOD VACUUM holding the
            # file. One line, no traceback — nothing is wrong with the code.
            logger.warning(f"Critical levels unavailable this reload — {e}")
            return {}
        except Exception:
            # A defect. Full traceback, naming the fault.
            logger.exception("Unexpected failure computing critical levels")
            return {}


# ================================
# ALERT GENERATOR
# ================================

class AlertGenerator:
    """Log + Telegram. Persistence belongs to alert_store."""

    def __init__(self, notifier: TelegramNotifier):
        self._notifier = notifier

    def notify(self, alert: Dict) -> None:
        """Called ONLY for alerts that were genuinely new (emit returned an id)."""
        self._log(alert)
        self._notifier.send(self._format_telegram(alert))

    def _log(self, alert: Dict) -> None:
        display = ALERT_DISPLAY.get(alert['alert_type'], alert['alert_type'].upper())
        strike = alert.get('strike')
        where = (f"{alert['side'].upper()} {format_strike(strike)} ({alert.get('label') or '-'})"
                 if strike is not None else f"{alert['side'].upper()} thesis")
        price = alert.get('price')
        crit = alert.get('critical_level')
        at = (f" price {price:.2f} -> CRIT {crit:.2f}"
              if price is not None and crit is not None else "")
        logger.warning(
            f"{display} | {alert.get('symbol') or alert['underlying_symbol']} "
            f"exp {alert['expiry']} | {where}{at} | streak {alert.get('conviction')}"
        )

    def _format_telegram(self, alert: Dict) -> str:
        """
        HTML message: bold header outside, aligned data inside a <pre> block.

        The header stays OUT of the <pre> deliberately. Telegram ignores nested
        entities inside <pre>/<code>, so wrapping the whole message would strip the
        bold from the alert type and asset name — the two things you scan for when
        several alerts land together. Inside the block, monospace + preserved
        whitespace lines the numbers up into columns.

        Renders conditionally: a reversal invalidation has no strike, price or
        critical level, so it must not print a bare zero — and with only one body
        line it stays plain text, where a code block would be chrome around nothing.
        """
        atype = alert['alert_type']
        emoji = ALERT_EMOJI.get(atype, "⚪")
        display = ALERT_DISPLAY.get(atype, atype.upper())

        try:
            time_str = datetime.fromisoformat(alert['timestamp']).strftime("%H:%M") + " IST"
        except Exception:
            time_str = alert['timestamp']

        try:
            exp_str = datetime.strptime(alert['expiry'], "%Y-%m-%d").strftime("%d %b").lstrip("0")
        except Exception:
            exp_str = alert['expiry']

        sym = _html.escape(str(alert.get('symbol') or alert['underlying_symbol']))
        head = (f"{emoji} <b>{display}</b> | {time_str}\n"
                f"<b>{sym}</b> | {exp_str}\n\n")

        conv = alert.get('conviction')
        bias_word = bias.bias_label(bias.categorize_conviction(conv))
        label = str(alert.get('label') or '').lower()

        strike = alert.get('strike')
        if strike is None:
            # Reversal: no wall, no level, no conviction. Two prose lines need no
            # alignment, so it stays plain text — a code block here would be
            # chrome around nothing.
            side_word = str(alert.get('side') or '').title()
            return head + f"{side_word} view reversed\nOpposite wall shift"

        # What happened, in trading terms, before any numbers. This is the line
        # that used to be missing entirely: the reader was told the wall but not
        # the direction, and not whether this was an entry or an exit.
        if atype == COMPLETION_FULL:
            lines = [f"{bias_word} move complete", f"Reached {label} wall"]
        elif atype == COMPLETION_PARTIAL:
            lines = [f"{bias_word} move part done", f"Reached {label} wall"]
        elif atype == RANGE_ENTRY:
            lines = [f"Range entry - {label}"]
        else:
            lines = [f"{bias_word} entry - {label}"]

        # `Label - (value)` rows, the same scheme the marquee tooltip uses. The
        # label column is padded so the values line up inside the <pre>; the
        # brackets are part of the value, not the alignment.
        #
        # LEVEL IS THE CRITICAL LEVEL, not the price — the threshold that was
        # actually reached. `price → crit` printed both and made the reader work
        # out which mattered.
        #
        # The label column is six wide — the width of "Streak". The widest row
        # is `Wall   - (CALL 57,000)` at 22 columns for a five-digit strike,
        # which is the whole current roster; test_no_line_is_wide_enough_to_wrap
        # pins the bound.
        crit = alert.get('critical_level')
        if crit is not None:
            lines.append(f"{'Level':<6} - ({crit:,.2f})")
        lines.append(f"{'Wall':<6} - ({alert['side'].upper()} {format_strike(strike, grouped=True)})")
        if conv is not None:
            # Labelled "Streak": `conviction` is combined_conviction, which since
            # 2026-11-14 is the NET STREAK — the two sides' signed streaks
            # averaged, so it reads in halves. (A separate "Score" — conviction
            # x urgency x freshness — existed on the dashboard until the same
            # day and was deliberately never carried here.)
            lines.append(f"{'Streak':<6} - ({conv:+.1f})")

        body = _html.escape("\n".join(lines))
        return head + f"<pre>{body}</pre>"


# ================================
# DAEMON
# ================================

class HitTriggerDaemon:
    """Stateless alerter: evaluate levels, emit, notify what was new."""

    def __init__(self, config: HitTriggerConfig):
        self.config = config
        self.level_calculator = CriticalLevelCalculator(config.database_path)
        self._notifier = TelegramNotifier()
        self.alert_generator = AlertGenerator(self._notifier)
        self.schedule_manager = ScheduleManager()

        # Refreshed on the reload cadence — never mutated per tick.
        self.critical_levels_map: Dict[Tuple[int, str, str], CriticalLevels] = {}
        self._open_theses: Dict[Tuple[str, str, str], sqlite3.Row] = {}

        # Display names come from the CSV, not from price messages: a reversal
        # alert can fire for an asset that has not ticked yet this session.
        self._display_names: Dict[str, str] = self._load_display_names()

        self.zmq_context = None
        self.zmq_subscriber = None
        self.running = False
        logger.info("HitTriggerDaemon initialized")

    @staticmethod
    def _load_display_names() -> Dict[str, str]:
        names: Dict[str, str] = {}
        try:
            df = get_assets_df()
            for _, row in df.iterrows():
                key = underlying_symbol(row['asset_id'], row['segment_code'])
                names[key] = str(row['asset_name'])
        except Exception as e:
            logger.error(f"Could not load display names: {e}")
        return names

    def start(self) -> None:
        logger.info("Starting HitTriggerDaemon...")
        thesis_store.init_schema()
        alert_store.init_schema()
        self._reload()
        self._init_zmq()
        self.running = True
        self._monitoring_loop()

    def stop(self) -> None:
        logger.info("Stopping HitTriggerDaemon...")
        self.running = False
        if self.zmq_subscriber:
            self.zmq_subscriber.close()
        if self.zmq_context:
            self.zmq_context.term()
        logger.info("HitTriggerDaemon stopped")

    def _reload(self) -> None:
        """Refresh levels + open theses, then emit any pending reversal alerts."""
        self.critical_levels_map = self.level_calculator.get_latest_critical_levels()
        self._open_theses = thesis_store.get_all_open()
        logger.info(
            f"Reloaded {len(self.critical_levels_map)} level sets, "
            f"{len(self._open_theses)} open theses"
        )
        self._emit_reversal_alerts()

    def _emit_reversal_alerts(self) -> None:
        """
        Alert on theses killed today by an opposite-direction shift.

        Runs on the reload cadence, not per tick. Re-scanning is free: the key
        is thesis-scoped, so each reversal fires exactly once, ever.
        """
        today = date.today().isoformat()
        try:
            reversed_theses = thesis_store.get_recently_reversed(today)
        except Exception as e:
            logger.error(f"Reversal scan failed: {e}")
            return

        for t in reversed_theses:
            alert = {
                'dedup_key': alert_store.make_reversal_key(t['id']),
                'thesis_id': t['id'],
                'underlying_symbol': t['underlying_symbol'],
                'symbol': self._display_names.get(t['underlying_symbol']),
                'expiry': t['expiry'],
                'side': t['side'],
                'strike': None,
                'alert_type': INVALIDATION,
                'oi_rank': None,
                'label': None,
                'critical_level': None,
                'price': None,
                'conviction': None,
                'timestamp': t['closed_at'] or datetime.now().isoformat(),
            }
            try:
                if alert_store.emit(alert):
                    self.alert_generator.notify(alert)
            except Exception as e:
                logger.error(f"Failed emitting reversal alert for thesis {t['id']}: {e}")

    def _init_zmq(self) -> None:
        self.zmq_context = zmq.Context()
        self.zmq_subscriber = self.zmq_context.socket(zmq.SUB)
        self.zmq_subscriber.connect(self.config.zmq_address)
        self.zmq_subscriber.setsockopt_string(zmq.SUBSCRIBE, "PRICE.")
        logger.info(f"ZMQ subscriber connected to {self.config.zmq_address}")

    def _monitoring_loop(self) -> None:
        logger.info("Starting monitoring loop...")
        last_reload = time.monotonic()

        while self.running:
            try:
                if not self.schedule_manager.should_run_now():
                    time.sleep(60)
                    continue

                if time.monotonic() - last_reload >= RELOAD_INTERVAL_SECONDS:
                    self._reload()
                    last_reload = time.monotonic()

                if self.zmq_subscriber.poll(timeout=1000):
                    raw = self.zmq_subscriber.recv_string()
                    _topic, payload = raw.split(' ', 1)
                    self._process_price_update(json.loads(payload))

            except KeyboardInterrupt:
                logger.info("Received interrupt signal")
                break
            except Exception as e:
                logger.error(f"Error in monitoring loop: {e}")
                time.sleep(1)

        logger.info("Monitoring loop ended")

    def _process_price_update(self, price_data: Dict) -> None:
        asset_id = price_data.get('asset_id')
        segment_code = price_data.get('segment_code')
        price = price_data.get('last_price')
        if not asset_id or not segment_code or price is None:
            return

        for (aid, seg, expiry) in list(self.critical_levels_map.keys()):
            if aid == asset_id and seg == segment_code:
                try:
                    self._evaluate(aid, seg, expiry, price)
                except Exception as e:
                    logger.error(f"Evaluate failed for {aid}/{seg}/{expiry}: {e}")

    def _evaluate(self, asset_id: int, segment_code: str, expiry: str,
                  price: float) -> None:
        """Emit an alert for every level price is currently at or beyond."""
        cl = self.critical_levels_map.get((asset_id, segment_code, expiry))
        if cl is None:
            return

        hit = breached(price, _levels_for(cl))
        if not hit:
            return

        underlying = cl.symbol
        today = date.today().isoformat()
        now = datetime.now().isoformat()
        # Derived from the OPEN THESES — the same dict that supplies thesis_id
        # below, so conviction and thesis identity cannot contradict EACH OTHER.
        #
        # Precisely: _open_theses is refreshed every RELOAD_INTERVAL_SECONDS, and
        # closing a thesis further down does NOT update it, so both facts can be
        # up to one reload behind — but they are behind TOGETHER, which is the
        # property that matters. Reading conviction from component_scores instead
        # made them independently stale, on clocks minutes apart, which is what
        # produced 14.9% self-contradictory alerts: classify() saw a conviction
        # belonging to a thesis that no longer existed.
        #
        # Read ONCE: every level in this tick is judged against the same number,
        # so the outcome does not depend on iteration order even when one of
        # them closes the theses.
        conviction = thesis_store.combined_conviction(self._open_theses, underlying, expiry)
        closed_any = False

        for lv in hit:
            atype = classify(lv, conviction)
            thesis = self._open_theses.get((underlying, expiry, lv.side))
            thesis_id = thesis['id'] if thesis is not None else None

            # A completion asserts "the predicted move reached this wall". If the
            # wall was already behind price when the story opened, no such move
            # happened. Suppress BEFORE emit — and therefore before closed_any —
            # so a completion we have just declared did not occur cannot retire
            # the thesis. spot_at_open NULL (every pre-existing thesis) never
            # suppresses.
            if atype in (COMPLETION_PARTIAL, COMPLETION_FULL) and thesis is not None:
                if already_beyond_at_open(lv, thesis['spot_at_open']):
                    logger.debug(
                        f"Suppressed {atype} for {underlying} {lv.side} {lv.strike}: "
                        f"wall was already beyond spot {thesis['spot_at_open']} at thesis open"
                    )
                    continue

            alert = {
                'dedup_key': alert_store.make_dedup_key(
                    today, underlying, expiry, lv.side, lv.strike, atype),
                'thesis_id': thesis_id,
                'underlying_symbol': underlying,
                'symbol': self._display_names.get(underlying),
                'expiry': expiry,
                'side': lv.side,
                'strike': lv.strike,
                'alert_type': atype,
                'oi_rank': lv.oi_rank,
                'label': lv.label,
                'critical_level': lv.critical,
                'price': price,
                'conviction': conviction,
                'timestamp': now,
            }

            if alert_store.emit(alert):
                self.alert_generator.notify(alert)
                if closes_thesis(atype):
                    closed_any = True

        if closed_any:
            # A full completion realises the JOINT view, so both sides retire.
            for t in thesis_store.get_open_theses_for(underlying, expiry):
                thesis_store.close_thesis(t['id'], thesis_store.CLOSE_COMPLETED, now)
            logger.info(f"Thesis completed for {underlying} {expiry} — both sides closed")


# ================================
# MAIN
# ================================

def main():
    import argparse

    parser = argparse.ArgumentParser(description='Hit Trigger Daemon')
    parser.add_argument('--database', type=str, default=DATABASE_PATH,
                        help='Path to component scores database')
    parser.add_argument('--zmq-address', type=str, default=ZMQ_SUBSCRIBE_ADDRESS,
                        help='ZMQ subscribe address')
    args = parser.parse_args()

    config = HitTriggerConfig(database_path=args.database, zmq_address=args.zmq_address)
    daemon = HitTriggerDaemon(config)

    sched = daemon.schedule_manager.schedule_config
    logger.info("Schedule:")
    logger.info(f"  - Enabled: {sched['enabled']}")
    logger.info(f"  - Schedule Type: {sched['schedule_type']}")
    logger.info(f"  - Window: {sched['start_time']} - {sched['end_time']}")
    if not sched['enabled']:
        logger.warning("Scheduling is DISABLED - daemon runs continuously")

    def signal_handler(sig, frame):
        logger.info(f"Received signal {sig}, initiating shutdown...")
        daemon.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        daemon.start()
    except KeyboardInterrupt:
        logger.info("Received shutdown signal")
    except Exception as e:
        logger.error(f"Fatal error: {e}")
    finally:
        daemon.stop()


if __name__ == '__main__':
    main()

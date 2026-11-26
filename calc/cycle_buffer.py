"""
The multi-expiry cycle buffer — ONE definition of "is this asset's cycle complete?"

`oi_daemon` publishes one `snapshot_ready` per (symbol, expiry). The IV layer needs
the WHOLE cycle before it can compute: CM interpolation needs two expiries
bracketing the tenor. So it buffers arrivals per symbol and flushes when the cycle
is whole. GEX buffered too until 2026-11-16; it is front-month only now and
computes on every front arrival, so the IV layer is this buffer's only user. The
class stays generic and its `label` still names the caller in every log line.

⚠ WHY THIS IS SHARED, AND WHY IT IS THE LEAST ACCEPTABLE DUPLICATION IN THE
SYSTEM. This was ~35 identical lines in gex_calculator and iv_calculator,
differing only in log prefixes. It is the code that decides when to compute at
all, and when it was wrong both calculators went **dark for days** — measured
2026-08-07, Nifty 97 hours and Sensex 190 hours with no GEX row, against a
0-second lag on all 84 other assets, while their Scores rows, walls, conviction
and alerts all kept updating normally.

⚠ THE FLUSH CONDITION IS WHAT THE ENGINE DELIVERED, NEVER THE CSV. Both
calculators used `asset_config`'s `number_expiries` as `expected`. That is a
collection **intent**; the engine publishes one message per **stored** expiry, so
any expiry it could not collect left the buffer one arrival short. It then never
flushed — no timeout, no warning — and the next round's re-arrival eviction wiped
and restarted it, for ever. `expiries_in_cycle` rides on the message and is the
delivery **fact**.

The CSV count is still read, as `configured`, for one purpose: to notice that the
cycle came up short and let the caller say so.

⚠ NO FALLBACK IF `expiries_in_cycle` IS ABSENT. `engine.py` and `oi_daemon.py`
ship in ONE image, so a missing field can only mean a stale build — and falling
back to the CSV would substitute the intent for the fact, which is exactly the
confusion that wedged the buffer. The snapshot is refused and nothing is
buffered, so it cannot corrupt the next cycle either.

⚠ A FRONT-ONLY ARRIVAL IS NOT PART OF ANY CYCLE (2026-11-16). Every intraday sweep
fetches only the front expiry of an asset (services/engine.py's sweep_plan); the
back expiries are fetched once a day, by the full collection after the close
(collect_full_cycle). Every message says which kind it was, in `sweep`: 'full'
when the asset was asked for every configured expiry, 'front' when not. A 'front'
arrival is IGNORED here: not buffered (it would flush a one-expiry "cycle", with no
bracket for the IV layer to form), and not evicting (a partial cycle left by a
failed fetch waits for the next FULL collection's re-arrival, which is the existing
self-healing). A message with no role is refused exactly as
one with no count is: engine and daemon ship in one image, so its absence means a
stale build. The two role names are defined HERE, and the engine imports them —
one vocabulary, owned by the side that decides on it.

⚠ REPORTING STAYS WITH THE CALLER. `Cycle.is_short` says a cycle came up short;
what that MEANS belongs to the caller — the IV layer explains that a thin cycle
may fail to form the `T1 <= tenor < T2` bracket. Same split as
`oi_marking.compute_oi_ratios`, which returns rows and lets the caller write them.

⚠ A NEW PACKAGE DIRECTORY MUST BE ADDED TO THE DOCKERFILE'S COPY LIST. A module
added inside `calc/` needs nothing — `COPY calc/ calc/` takes the whole directory.
A module left out of the image put the engine in a restart loop with no
collection at all on 2026-08-06;
`tests/test_construction.py::test_every_package_is_copied_into_the_image`
enforces it.
"""

import logging
import threading
from dataclasses import dataclass
from typing import Dict, List, Optional

import pandas as pd

from config.asset_config import get_asset, parse_underlying_symbol

logger = logging.getLogger(__name__)

# The sweep role a snapshot_ready message carries — see the module docstring.
SWEEP_FULL = 'full'       # every configured expiry was asked for; the count is the delivery
SWEEP_FRONT = 'front'     # the front expiry only; not part of any cycle


@dataclass(frozen=True)
class Cycle:
    """A complete cycle, ready to compute on."""

    symbol: str
    expiries: List[str]                     # sorted ascending
    snapshots: Dict[str, pd.DataFrame]      # expiry -> the frame as buffered
    combined: pd.DataFrame                  # all of them, with an `expiry` column
    expected: int                           # what the engine delivered
    configured: int                         # what the CSV asks for

    @property
    def is_short(self) -> bool:
        """The engine delivered fewer expiries than the asset is configured for."""
        return self.expected != self.configured


class CycleBuffer:
    """
    Per-symbol accumulation of per-expiry snapshots.

    `oi_daemon` runs a ThreadPoolExecutor, so every mutation is under a lock.
    """

    def __init__(self, label: str):
        # 'IV' today (GEX used this buffer until 2026-11-16) — appears in this
        # module's log lines so a re-arrival or a
        # refusal names the calculator it belongs to.
        self.label = label
        self._pending: Dict[str, Dict[str, pd.DataFrame]] = {}
        self._lock = threading.Lock()

    def pending_count(self, underlying_symbol: str) -> int:
        """How many arrivals are held for this symbol. Zero once flushed."""
        with self._lock:
            return len(self._pending.get(underlying_symbol, {}))

    def offer(self, underlying_symbol: str, expiry: str,
              snapshot: pd.DataFrame,
              expiries_in_cycle: Optional[int],
              sweep: Optional[str]) -> Optional[Cycle]:
        """
        Add one arrival. Returns a `Cycle` when it completes one, else None.

        None means "nothing to do" for any of three reasons — the cycle is still
        filling, the arrival was a front-only one, or the arrival was refused. All
        leave the caller returning, so they need no distinguishing.

        A malformed `underlying_symbol` RAISES out of `parse_underlying_symbol`
        rather than being buffered against a fabricated single-expiry cycle. Both
        callers wrap this in their own `except`, which logs and skips the
        snapshot. That ordering is deliberate: the lookup happens BEFORE the role
        and `expiries_in_cycle` checks, so a bad symbol raises even when the fields
        are also missing.
        """
        asset_id, segment_code = parse_underlying_symbol(underlying_symbol)
        info = get_asset(asset_id, segment_code)
        configured = max(1, int(info.number_expiries)) if info is not None else 1

        if sweep == SWEEP_FRONT:
            logger.debug(
                f"{self.label}: front-only arrival for {underlying_symbol} {expiry} — "
                f"not part of a cycle, ignored")
            return None
        if sweep != SWEEP_FULL:
            logger.error(
                f"{self.label}: snapshot_ready for {underlying_symbol} carried no sweep "
                f"role ({sweep!r}) — snapshot NOT processed. engine.py and oi_daemon.py "
                f"are out of step; rebuild the image.")
            return None

        if not expiries_in_cycle:
            logger.error(
                f"{self.label}: snapshot_ready for {underlying_symbol} carried no "
                f"expiries_in_cycle — snapshot NOT processed. engine.py and "
                f"oi_daemon.py are out of step; rebuild the image.")
            return None

        expected = max(1, int(expiries_in_cycle))

        with self._lock:
            buf = self._pending.setdefault(underlying_symbol, {})

            # Re-arrival eviction: this expiry is already held, so a prior cycle
            # never completed. Wipe and start fresh — self-healing, no timer.
            if expiry in buf:
                logger.info(
                    f"{self.label} buffer re-arrival for {underlying_symbol} {expiry} — "
                    f"evicting stale cycle ({len(buf)}/{expected})"
                )
                buf = {}
                self._pending[underlying_symbol] = buf

            buf[expiry] = snapshot

            if len(buf) < expected:
                return None                 # still filling

            buffered = self._pending.pop(underlying_symbol)

        # Combining happens OUTSIDE the lock — it is pure pandas work on frames
        # nothing else can reach any more, and holding the lock across it would
        # serialise every symbol behind the slowest concat.
        sorted_expiries = sorted(buffered.keys())
        frames = []
        for exp in sorted_expiries:
            df = buffered[exp].copy()
            df['expiry'] = exp
            frames.append(df)

        return Cycle(
            symbol=underlying_symbol,
            expiries=sorted_expiries,
            snapshots=buffered,
            combined=pd.concat(frames, ignore_index=True),
            expected=expected,
            configured=configured,
        )

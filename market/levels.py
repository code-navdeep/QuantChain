"""
Pure level rules: what counts as breached, and what a breach means.

No I/O, no database, no state — every function is a pure transformation of its
arguments, so the rules can be exercised in milliseconds without a daemon, a
database or market hours.

Two ideas define this module:

1. ALERTING IS LEVEL-BASED, NOT TRANSITION-BASED.
   The question is "is price at or beyond this level right now?" — never "did
   price just move across it?". Price already being beyond a level is still a
   reason to alert, so a gap straight through a wall alerts on the first tick of
   the day. Repetition is prevented solely by the dedup key in alert_store.

2. REACHING A WALL MEANS THE PREDICTED MOVE COMPLETED.
   A bullish thesis anticipates price travelling up to the call wall; reaching
   it means that move has finished. The near (RISKY) wall is only a waypoint —
   the thesis may have been pointing at a larger move ending at the far (SAFE)
   wall — so only the safe wall completes and retires a thesis.
"""

from dataclasses import dataclass
from typing import Iterable, List, Optional, Tuple

# ---- alert taxonomy ---------------------------------------------------------
COMPLETION_PARTIAL = "completion_partial"   # near wall reached; thesis lives on
COMPLETION_FULL = "completion_full"         # far wall reached; thesis completes
INVALIDATION = "invalidation"               # opposite-direction shift killed it
ENTRY_SIGNAL = "entry_signal"               # wrong-side wall reached
RANGE_ENTRY = "range_entry"                 # no live thesis / conviction 0

CALL = "call"
PUT = "put"

SAFE = "safe"     # wall FURTHER from spot — completing it ends the thesis
RISKY = "risky"   # wall NEARER to spot — a waypoint only


@dataclass(frozen=True)
class Level:
    """One monitored OI wall and the price at which it triggers."""
    side: str          # CALL | PUT
    oi_rank: str       # '1st_highest' | '2nd_highest'
    strike: float
    critical: float    # trigger price, rounded to 2dp by the caller
    label: str         # SAFE | RISKY


def build_levels(raw: Iterable[Tuple[str, str, float, float]]) -> List[Level]:
    """
    Build labelled levels from (side, oi_rank, strike, critical) tuples.

    SAFE / RISKY is assigned over the MONITORED levels only — never over both
    wall strikes when one of them isn't being watched. SAFE is ALWAYS the more
    OTM wall — the highest strike for calls, the lowest for puts — and that
    holds even when both walls are ITM, behind spot. This is NOT a
    distance-from-spot measure: where two walls are equidistant, one ITM and one
    OTM, the OTM one is safe.

    This matters because the 2nd wall is dropped when its qualification gate is
    shut (2nd/1st OI ratio < 0.75). With one level left on a side, that level is
    by definition both nearest and furthest, so it IS the safe wall and can
    complete the thesis. Labelling against an unmonitored strike would mark it
    risky and leave the thesis unable to ever complete.
    """
    levels = list(raw)
    out: List[Level] = []
    for side in (CALL, PUT):
        side_levels = [r for r in levels if r[0] == side]
        if not side_levels:
            continue
        strikes = [r[2] for r in side_levels]
        safe_strike = max(strikes) if side == CALL else min(strikes)
        for s, oi_rank, strike, critical in side_levels:
            out.append(Level(
                side=s,
                oi_rank=oi_rank,
                strike=strike,
                critical=critical,
                label=SAFE if strike == safe_strike else RISKY,
            ))
    return out


def is_beyond(price: float, critical: float, side: str) -> bool:
    """
    Is price on the breached side of this level?

    Calls breach upward (price at/above); puts breach downward (price at/below).
    """
    if side == CALL:
        return price >= critical
    return price <= critical


def breached(price: float, levels: Iterable[Level]) -> List[Level]:
    """
    Every level price is currently at or beyond.

    Deliberately stateless: a level that stays breached is returned on every
    single tick. Suppressing the repeat is the dedup key's job, not this rule's
    — conflating the two is what produced the original alert flood.
    """
    return [lv for lv in levels if is_beyond(price, lv.critical, lv.side)]


def already_beyond_at_open(level: Level, spot_at_open: Optional[float]) -> bool:
    """
    Was price ALREADY at or beyond this wall when the thesis opened?

    If so, no move to it ever happened under this thesis, and reporting a
    completion would describe a causal event that did not occur. Measured on live
    data: 42% of completion_partial alerts fired more than 2% past their wall, and
    every one of those was on the near (RISKY) wall.

    This is the ONLY fact that separates the two observationally identical cases:

        wall was behind price before the story began   -> nothing happened
        wall was ahead, and price later gapped past it -> a real, reportable move

    The stateless alerter cannot distinguish them from a tick alone, which is why
    spot is recorded on the thesis at open.

    Compares against `strike`, NOT `critical`: the strike is the wall the thesis
    predicts reaching, whereas `critical` is a dynamic volume/OI/IV offset
    recomputed on every reload and therefore not a stable historical reference.

    UNKNOWN (None) returns False — never suppress on missing information. Every
    thesis opened before spot_at_open existed carries NULL, and must keep behaving
    exactly as it did.
    """
    if spot_at_open is None:
        return False
    return is_beyond(spot_at_open, level.strike, level.side)


def classify(level: Level, conviction: Optional[float]) -> str:
    """
    What a breached level MEANS, given the current COMBINED conviction.

        bullish (> 0) + call wall -> the anticipated up-move reached this wall
                                     -> COMPLETION_FULL if it is the safe wall,
                                        else COMPLETION_PARTIAL
        bullish (> 0) + put  wall -> price went against the thesis -> ENTRY_SIGNAL
        bearish (< 0) + put  wall -> the anticipated down-move reached this wall
                                     -> COMPLETION_FULL / COMPLETION_PARTIAL
        bearish (< 0) + call wall -> ENTRY_SIGNAL
        conviction 0 / no thesis  -> RANGE_ENTRY

    Conviction is the combined (call + put) / 2 figure, not the side's own
    direction — the joint view is what the completion refers to.

    INVALIDATION is never produced here: it comes from an opposite-direction
    shift killing a thesis, which is a scorer event, not a price event.
    """
    if conviction is None or conviction == 0:
        return RANGE_ENTRY

    bullish = conviction > 0
    in_thesis_direction = (level.side == CALL) if bullish else (level.side == PUT)

    if not in_thesis_direction:
        return ENTRY_SIGNAL
    return COMPLETION_FULL if level.label == SAFE else COMPLETION_PARTIAL


def closes_thesis(alert_type: str) -> bool:
    """
    Does this alert retire the thesis?

    Only a full completion — the predicted move ran all the way to the far wall.
    A partial completion is a waypoint and must NOT retire a thesis that may
    have been pointing at a larger move.
    """
    return alert_type == COMPLETION_FULL

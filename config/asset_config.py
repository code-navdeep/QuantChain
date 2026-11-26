#!/usr/bin/env python3
"""
Shared asset configuration module.

Reads, validates, and caches assets/assets_select.csv exactly once at import time.
All other modules import from here instead of reading the CSV themselves.
"""

from __future__ import annotations
import os
import logging
from dataclasses import dataclass, field
from typing import Optional
import pandas as pd

logger = logging.getLogger(__name__)

# Path to CSV relative to this file's location
# ⚠ RELATIVE TO THE WORKING DIRECTORY, NEVER TO `__file__`. This was
# `os.path.dirname(os.path.abspath(__file__))`, correct only while this module
# sat at the project root; from config/ it resolves to config/assets/ and the
# guard below raises at IMPORT time, killing every service. Same trap that left
# the holiday calendar silently empty — see market/market_calendar.py. The plain
# form is what every database path uses: the containers set WORKDIR /app with
# assets/ copied there, and the suite runs from the repository root.
_CSV_PATH = os.path.join('assets', 'assets_select.csv')

VALID_SEGMENT_CODES = {'NSE_EQ', 'IDX_I'}

# The most expiries a single asset may be configured to collect — the bound
# `number_expiries` is validated against.
#
# Until 2026-11-16 this also sized `gex_signals`' extra-expiry slots. GEX is
# front-month only now and records ONE expiry per row, so this constant bounds
# configuration alone.
#
# It was a bare `6` inside _load_and_validate until it was named here.
MAX_NUMBER_EXPIRIES = 6


@dataclass
class AssetInfo:
    asset_id: int
    asset_name: str
    segment_code: str
    exchange: str
    strike_size: float
    lot_size: int
    number_expiries: int
    index: str
    # The CSV column holds comma-separated categories — "Bank_heavy,Nifty_heavy" —
    # so this is a STRING, not a flag. It was `bool` until 2026-08-05, coerced by a
    # membership test against ('1','true','yes'), which made EVERY asset's heavy
    # value False: the field carried no information at all. Consumers split on ','.
    heavy: str
    weight_nifty: float
    weight_bank: float
    weight_midcap: float
    weight_sensex: float


def _load_and_validate() -> tuple[list[AssetInfo], pd.DataFrame]:
    """Load CSV, validate required columns and constraints, return (assets, df)."""
    if not os.path.exists(_CSV_PATH):
        raise RuntimeError(f"Asset CSV not found: {_CSV_PATH}")

    df = pd.read_csv(_CSV_PATH)

    # Required columns with expected types
    required = {
        'asset_id': 'int',
        'asset_name': 'str',
        'segment_code': 'str',
        'exchange': 'str',
        'strike_size': 'float',
        'lot_size': 'int',
        'number_expiries': 'int',
    }

    missing = [c for c in required if c not in df.columns]
    if missing:
        raise RuntimeError(f"Asset CSV missing required columns: {missing}")

    # Validate each row
    for idx, row in df.iterrows():
        row_id = f"row {idx} (asset_id={row.get('asset_id', '?')})"

        # asset_id must be non-null int
        try:
            asset_id = int(row['asset_id'])
        except (ValueError, TypeError):
            raise RuntimeError(f"asset_config: {row_id} has non-integer asset_id: {row['asset_id']!r}")

        # segment_code must be valid
        seg = str(row['segment_code']).strip()
        if seg not in VALID_SEGMENT_CODES:
            raise RuntimeError(
                f"asset_config: {row_id} has invalid segment_code {seg!r}. "
                f"Expected one of {VALID_SEGMENT_CODES}"
            )

        # strike_size must be positive
        try:
            sz = float(row['strike_size'])
            if sz <= 0:
                raise ValueError
        except (ValueError, TypeError):
            raise RuntimeError(f"asset_config: {row_id} has invalid strike_size: {row['strike_size']!r}")

        # lot_size must be positive int
        try:
            ls = int(row['lot_size'])
            if ls <= 0:
                raise ValueError
        except (ValueError, TypeError):
            raise RuntimeError(f"asset_config: {row_id} has invalid lot_size: {row['lot_size']!r}")

        # number_expiries must be 1..MAX_NUMBER_EXPIRIES
        try:
            ne = int(row['number_expiries'])
            if not (1 <= ne <= MAX_NUMBER_EXPIRIES):
                raise ValueError
        except (ValueError, TypeError):
            raise RuntimeError(f"asset_config: {row_id} has invalid number_expiries: {row['number_expiries']!r}")

    # Check composite key uniqueness
    dupes = df.duplicated(subset=['asset_id', 'segment_code'], keep=False)
    if dupes.any():
        dup_rows = df[dupes][['asset_id', 'segment_code']].to_dict('records')
        raise RuntimeError(f"asset_config: Duplicate (asset_id, segment_code) pairs found: {dup_rows}")

    # Build AssetInfo list
    assets = []
    for _, row in df.iterrows():
        def _float(v, default=0.0):
            try:
                return float(v)
            except (ValueError, TypeError):
                return default

        def _str(v):
            """
            Stripped string, with a blank CSV cell mapping to ''.

            pandas hands a blank cell back as NaN, and str(NaN) is the literal
            'nan' — a fabricated value where the correct answer is "none". The
            consumers' `if not value` guards already treat '' as absent.
            """
            if v is None or (isinstance(v, float) and pd.isna(v)):
                return ''
            return str(v).strip()

        assets.append(AssetInfo(
            asset_id=int(row['asset_id']),
            asset_name=str(row['asset_name']).strip(),
            segment_code=str(row['segment_code']).strip(),
            exchange=str(row['exchange']).strip(),
            strike_size=float(row['strike_size']),
            lot_size=int(row['lot_size']),
            number_expiries=int(row['number_expiries']),
            index=_str(row.get('index', '')),
            heavy=_str(row.get('heavy', '')),
            weight_nifty=_float(row.get('weight_nifty', 0.0)),
            weight_bank=_float(row.get('weight_bank', 0.0)),
            weight_midcap=_float(row.get('weight_midcap', 0.0)),
            weight_sensex=_float(row.get('weight_sensex', 0.0)),
        ))

    logger.info(f"asset_config: Loaded {len(assets)} assets from {_CSV_PATH}")
    return assets, df


# Module-level singleton — loaded once at import time
try:
    _ASSETS, _DF = _load_and_validate()
    _ASSET_MAP: dict[tuple[int, str], AssetInfo] = {
        (a.asset_id, a.segment_code): a for a in _ASSETS
    }
    # Reverse index: asset_id -> every asset sharing that id.
    #
    # asset_id is NOT unique. Dhan reuses ids across exchange segments — 25 is
    # BankNifty on IDX_I and ADANIENT on NSE_EQ in the current CSV — which is the
    # whole reason every key in this system is the composite (asset_id,
    # segment_code) pair. This index exists so resolve_segment_code() can see the
    # real set of candidates instead of probing a hardcoded segment list.
    _BY_ASSET_ID: dict[int, list[AssetInfo]] = {}
    for _a in _ASSETS:
        _BY_ASSET_ID.setdefault(_a.asset_id, []).append(_a)
except Exception as _e:
    logger.error(f"asset_config: Failed to load assets: {_e}")
    raise


def get_all_assets() -> list[AssetInfo]:
    """Return list of all AssetInfo objects."""
    return list(_ASSETS)


def get_asset(asset_id: int, segment_code: str) -> Optional[AssetInfo]:
    """Return AssetInfo for (asset_id, segment_code) or None if not found."""
    return _ASSET_MAP.get((asset_id, segment_code))


def get_strike_size(asset_id: int, segment_code: str) -> float:
    """Return strike_size for (asset_id, segment_code). Raises KeyError if not found."""
    asset = _ASSET_MAP.get((asset_id, segment_code))
    if asset is None:
        raise KeyError(f"asset_config: No asset found for ({asset_id}, {segment_code})")
    return asset.strike_size


def get_assets_df() -> pd.DataFrame:
    """Return a copy of the raw assets DataFrame."""
    return _DF.copy()


# ============================================================================
# ASSET IDENTITY — the one place the `asset_{id}_{segment}` string is made,
# read, or derived.
# ============================================================================
#
# An instrument's identity is the composite pair (asset_id, segment_code),
# rendered as `asset_{id}_{segment}` in every database, ZMQ topic and log line.
#
# asset_id ALONE IS NOT AN IDENTITY. Dhan reuses ids across segments, so a key
# that drops the segment silently merges two unrelated instruments — see the
# BankNifty / ADANIENT collision noted on _BY_ASSET_ID above.
#
# These functions live here because this module owns the asset registry, and
# they exist as one implementation because the previous arrangement — thirteen
# hand-written f-strings and six hand-written parsers, two of them byte-identical
# copies of each other — had no way to stop the next one dropping the segment.

_SYMBOL_PREFIX = 'asset'


def underlying_symbol(asset_id: int, segment_code: str) -> str:
    """
    Build the canonical identity string: `asset_{id}_{segment}`.

    Both parts are REQUIRED — that is the point of this function existing.
    """
    return f"{_SYMBOL_PREFIX}_{int(asset_id)}_{segment_code}"


def parse_underlying_symbol(sym: str) -> tuple[int, str]:
    """
    Inverse of underlying_symbol: 'asset_25_NSE_EQ' -> (25, 'NSE_EQ').

    Splits at most twice, because the segment itself contains an underscore
    (`NSE_EQ`): a plain split('_') has to rejoin the tail, and every hand-rolled
    copy of this did that slightly differently.

    RAISES ValueError on a malformed symbol. The previous copies returned
    (None, None) and their callers quietly continued with a default expiry count,
    so a corrupt symbol produced silently wrong scoring instead of a stack trace.
    Every symbol in this system is built by underlying_symbol() above, so a
    malformed one means real corruption and should be loud.
    """
    parts = str(sym).split('_', 2)
    if len(parts) != 3 or parts[0] != _SYMBOL_PREFIX or not parts[2]:
        raise ValueError(f"Malformed underlying_symbol: {sym!r}")
    try:
        asset_id = int(parts[1])
    except (TypeError, ValueError):
        raise ValueError(
            f"Malformed underlying_symbol (non-integer asset_id): {sym!r}"
        )
    return asset_id, parts[2]


def _normalize_name(name: str) -> str:
    """
    Comparison key for asset names — case- and whitespace-insensitive only.

    Punctuation is deliberately preserved, so 'BAJAJ-AUTO' does not collapse into
    'BAJAJAUTO'. If an external source renders names differently from the CSV,
    extend this rule against that source's real values rather than guessing.
    """
    return str(name).strip().upper()


def resolve_segment_code(asset_id: int, asset_name: str = None) -> str:
    """
    Derive the segment_code for an asset_id, disambiguating by name if needed.

    Only consumers whose input arrives WITHOUT a segment need this — archival
    backfills, where the source's own segment column carries a single F&O value
    that cannot distinguish an index from a stock.

        one candidate   -> return it (asset_name is not consulted)
        several         -> match asset_name against the registry
        still ambiguous -> RAISE, naming the asset

    It never guesses. Silently picking a side is how one instrument's entire
    history ends up filed under another instrument's identity, in databases that
    are never pruned.
    """
    candidates = _BY_ASSET_ID.get(int(asset_id), [])
    if not candidates:
        raise KeyError(f"asset_config: No asset found for asset_id {asset_id}")

    if len(candidates) == 1:
        return candidates[0].segment_code

    segments = [c.segment_code for c in candidates]

    if asset_name is None:
        raise ValueError(
            f"asset_config: asset_id {asset_id} spans segments {segments} — "
            f"an asset_name is required to resolve it"
        )

    want = _normalize_name(asset_name)
    matches = [c for c in candidates if _normalize_name(c.asset_name) == want]
    if len(matches) != 1:
        raise ValueError(
            f"asset_config: asset_id {asset_id} spans segments {segments}; "
            f"asset_name {asset_name!r} matched "
            f"{[m.segment_code for m in matches]} — cannot resolve"
        )
    return matches[0].segment_code


# ============================================================================
# SYMBOL-KEYED LOOKUP MAPS — one dictionary per per-asset attribute the UI needs
# ============================================================================
#
# These were four near-identical loaders in dashboard.py, each re-fetching
# get_assets_df() and re-running the same iterrows + underlying_symbol
# construction; `index` and `heavy` were byte-identical apart from the column
# name. They belong here because this module already owns BOTH inputs they need —
# the validated CSV and underlying_symbol() — and nothing outside it may build
# that key by hand.
#
# THEY LIVE AT THE END OF THE FILE ON PURPOSE. They are evaluated at import and
# call underlying_symbol(), which is defined above. Moving this block above the
# ASSET IDENTITY section raises NameError at import.
#
# NO try/except, deliberately. _load_and_validate has already checked the CSV and
# RAISES at import if it is bad, so these run over a known-good registry — a
# handler could only ever catch a defect. And the `{}` it would return is ALSO the
# legitimate result for a config with no matching rows, so a defect and a normal
# absence would be the same value. That is the exact trap the dashboard's pure
# helpers were cleared of; the three loaders replaced here swallowed into
# `print()` + `{}`.
#
# The accessors return the LIVE dict, not a copy — the same contract get_asset()
# already has for AssetInfo. They are read-only lookup tables. A copy would be
# false comfort on get_weight_map() anyway, whose values are themselves dicts that
# a shallow copy would still share.

# The four index display names, in canonical order. Used as pie titles, as the
# membership vocabulary in the `index` column, and as DataFrame column labels in
# the sentiment history. Was hardcoded at three separate places in dashboard.py
# and implied by a fourth (the weight-column mapping below).
INDEX_NAMES = ("NIFTY", "BankNifty", "Midcap", "Sensex")

# The four heavyweight categories, matched against the `heavy` CSV cell. Same
# canonical order as INDEX_NAMES, so the Heavy pies line up with the Simple ones.
#
# ⚠ NOT DERIVABLE FROM INDEX_NAMES — write both out, never compute one from the
# other. The vocabularies disagree in two of four cases:
#
#     NIFTY      -> Nifty_heavy      case differs
#     BankNifty  -> Bank_heavy       truncated
#     Midcap     -> Midcap_heavy     suffix only
#     Sensex     -> Sensex_heavy     suffix only
#
# So the obvious f"{name}_heavy" yields NIFTY_heavy and BankNifty_heavy, which
# match nothing in the CSV — two permanently empty pies, no error, no log line.
# Verified 2026-08-06: all four names below are present, tagging 21 assets
# (Midcap 10, Nifty 8, Sensex 6, Bank 5; 6 assets carry more than one).
HEAVY_CATEGORIES = ("Nifty_heavy", "Bank_heavy", "Midcap_heavy", "Sensex_heavy")

# Display name -> CSV column. The only place those two vocabularies meet; it lived
# inside dashboard's weight loader as four hand-written `if` statements.
_WEIGHT_COLUMNS = (
    ("NIFTY",     "weight_nifty"),
    ("BankNifty", "weight_bank"),
    ("Midcap",    "weight_midcap"),
    ("Sensex",    "weight_sensex"),
)


def _build_weight_map() -> dict[str, dict[str, float]]:
    """
    {symbol: {index_name: weight}}. An asset with no weight anywhere is ABSENT
    from the map, rather than present with an empty dict.

    ONLY REAL WEIGHTS GO IN. A blank cell, a nan or a 0 is not a weight, so it is
    skipped and the charts are built from what actually exists.

    `> 0` is the whole gate — `nan > 0` is False, so one comparison rejects nan,
    blank and zero. Every value in these columns is a plain float (verified 336 of
    336), so no type guard is needed.

    ⚠ IT WAS TRUTHINESS UNTIL 2026-08-28, and bool(nan) is True — so a blank CSV
    cell was STORED as a weight. The weighted pies summed it, and anything + nan
    is nan, so ONE blank cell wiped out an entire pie slice.

    Measured at the change: 336 entries, 117 real and 219 nan, and all 219 nan
    were for indices the asset is NOT a member of. Membership is checked before
    any weight lookup, so none of them was ever read — the map was two-thirds
    unread junk, and the hole was that a MEMBER's blank cell would land in the
    same pile and get summed. All 117 reachable lookups are unchanged by this.
    """
    out: dict[str, dict[str, float]] = {}
    for a in _ASSETS:
        weights = {name: w for name, col in _WEIGHT_COLUMNS
                   if (w := getattr(a, col)) > 0}
        if weights:
            out[underlying_symbol(a.asset_id, a.segment_code)] = weights
    return out


_NAME_MAP:   dict[str, str] = {
    underlying_symbol(a.asset_id, a.segment_code): a.asset_name for a in _ASSETS}
_INDEX_MAP:  dict[str, str] = {
    underlying_symbol(a.asset_id, a.segment_code): a.index for a in _ASSETS}
_HEAVY_MAP:  dict[str, str] = {
    underlying_symbol(a.asset_id, a.segment_code): a.heavy for a in _ASSETS}
_WEIGHT_MAP: dict[str, dict[str, float]] = _build_weight_map()


def get_name_map() -> dict[str, str]:
    """{symbol: asset_name} — every configured asset, display name."""
    return _NAME_MAP


def get_index_map() -> dict[str, str]:
    """
    {symbol: index membership} — the raw `index` cell, e.g. 'NIFTY,BankNifty'.

    A blank cell is '', never the literal 'nan'. See the _str helper in
    _load_and_validate: str(NaN) would fabricate a three-character value that
    splits to ['nan'] and matches no name in INDEX_NAMES.
    """
    return _INDEX_MAP


def get_heavy_map() -> dict[str, str]:
    """{symbol: heavy categories} — the raw `heavy` cell, e.g. 'Bank_heavy,Nifty_heavy'."""
    return _HEAVY_MAP


def get_weight_map() -> dict[str, dict[str, float]]:
    """{symbol: {index_name: weight}} — see _build_weight_map for the nan caveat."""
    return _WEIGHT_MAP

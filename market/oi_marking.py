"""
OI marking — deciding WHICH STRIKE IS A WALL.

This is the origin of every directional claim the system makes. The strikes
marked here become the walls; the walls become theses; the theses become
conviction, scores, critical levels and alerts. If the marking is wrong,
everything downstream is confidently wrong with it.

THE PIPELINE — four steps, always in this order, on the same frame:

    filter_strikes_for_oi_processing(df, 20)   full chain -> ATM+/-20 (40 strikes)
    mark_oi_leaders_on_filtered_data(oi_df, prior_leaders)
                                               flag 1st/2nd OI + highest OI change;
                                               an exact OI tie goes to the INCUMBENT
    merge_oi_results_back_to_full_dataset(...) push the flags back onto every strike
    compute_oi_ratios(oi_df)                   -> ratio rows for oi_ratios, with the
                                               two exact-tie flags

The filter is deliberately narrower than storage: ALL strikes are written to
options_data, but only the ATM window can produce a wall. A strike outside it
can never become a thesis or an alert.

WHY THIS IS NOT IN analytics/
    That package is pure calculation — no I/O, no project imports, every
    function total in its arguments. `filter_strikes_for_oi_processing` calls
    `market.strikes.atm_window_strikes`, which is a project import, so this
    module cannot live there without weakening the one guarantee analytics/ has.
    `market/` is the right home: a market fact with no database behind it.

WHY THIS IS NOT IN engine.py ANY MORE
    Three of these four never touched `self`, and the fourth touched it only
    through a dead fallback. But they lived on PersonalDhanClient, which cannot
    be constructed without Dhan credentials and an open options database — so
    nothing tested the code that decides what a wall is. Here, a hand-built
    40-strike frame is enough.

compute_oi_ratios PERFORMS NO I/O
    It returns the rows; `engine._calculate_and_store_oi_ratios` writes them.
    That write must land inside the caller's already-open transaction, next to
    the options_data insert — opening a second connection would make the two
    independently committable.
"""

import logging

import pandas as pd

from market.strikes import atm_window_strikes

logger = logging.getLogger(__name__)

# The six boolean columns written onto options_data. Declared once here because
# three of the functions below need the identical list, and they must agree.
OI_MARKING_COLUMNS = [
    'is_highest_call_oi',
    'is_second_highest_call_oi',
    'is_highest_put_oi',
    'is_second_highest_put_oi',
    'is_highest_call_oi_change',
    'is_highest_put_oi_change',
]


def filter_strikes_for_oi_processing(df: pd.DataFrame, strike_range: int = 20) -> pd.DataFrame:
    """
    Filter strikes to the `ATM±strike_range` window for OI calculations only.

    OI PROCESSING SYSTEM - Context-Aware Strike Filtering

    Anchored at the upper bracket strike (first strike >= spot). The window
    contains `2 * strike_range` strikes total — the bracket pair plus
    `strike_range - 1` further below the lower bracket and `strike_range - 1`
    further above the upper bracket. Storage of ALL strikes in the database
    is unaffected; this filter only shapes the input to the OI scorer.

    Args:
        df: Full options DataFrame
        strike_range: Half-width of the ATM window. Default 20 → 40 strikes.

    Returns:
        Filtered DataFrame containing only the `ATM±strike_range` window.
    """
    if df.empty:
        logger.debug("OI PROCESSING: Empty DataFrame passed to strike filter - returning unchanged")
        return df

    try:
        underlying_price = df['underlying_price'].iloc[0] if len(df) > 0 else 0
        if underlying_price <= 0:
            logger.warning("OI PROCESSING: No valid underlying price for strike filtering - returning full DataFrame")
            return df

        strikes = sorted(df['strike'].unique())
        if len(strikes) == 0:
            logger.warning("OI PROCESSING: No strikes found for filtering - returning original DataFrame")
            return df

        # Window arithmetic is shared with historical_extractor via
        # market.strikes —
        # these two MUST agree or the scorer and the archived RV history are
        # built from different strike sets. See the ATM WINDOW note in
        # market/strikes.py.
        selected_strikes = atm_window_strikes(strikes, underlying_price, strike_range)

        filtered_df = df[df['strike'].isin(selected_strikes)].copy()

        logger.info(f"OI PROCESSING: Filtered strikes for OI context - {len(strikes)} → {len(selected_strikes)} strikes (ATM±{strike_range} at spot {underlying_price})")
        return filtered_df

    except Exception as e:
        logger.error(f"OI PROCESSING ERROR: Strike filtering failed: {e}")
        return df


def _pick(cands: pd.DataFrame, incumbent):
    """
    The index label of the wall among `cands` — ONE side, ONE rank.

    THE INCUMBENCY RULE (2026-11-14). The strikes tied at the top OI are the
    candidates. Among them the INCUMBENT — the strike that held this rank at the
    previous snapshot — keeps it; with no incumbent among them, the LOWEST strike.
    A strictly larger OI always wins outright: `tied` then has one member and the
    incumbent is irrelevant. `incumbent` None means no previous snapshot.
    """
    tied = cands[cands['oi'] == cands['oi'].max()]
    if incumbent is not None:
        held = tied.index[tied['strike'] == float(incumbent)]
        if len(held):
            return held[0]
    return tied['strike'].idxmin()


def _rank_two(side: pd.DataFrame, incumbent_1st, incumbent_2nd):
    """
    Index labels of one side's 1st and 2nd wall — None where the side has too
    few strikes. Rank 2 is chosen over what remains after rank 1, with its OWN
    incumbent: the strike that held rank 2 at the previous snapshot.
    """
    if side.empty:
        return None, None
    first = _pick(side, incumbent_1st)
    rest = side.drop(index=first)
    if rest.empty:
        return first, None
    return first, _pick(rest, incumbent_2nd)


def mark_oi_leaders_on_filtered_data(df: pd.DataFrame, prior_leaders: dict = None) -> pd.DataFrame:
    """
    Mark OI leaders on the already-filtered ATM±20 (40-strike) window
    within the OI processing system. This function works on the filtered
    strikes only (same as scoring).

    OI MARKING SYSTEM - Integrated with OI processing workflow

    Marks highest and second highest OI for calls/puts and highest OI change
    for calls/puts within the ATM±20 strike window.

    Args:
        df: DataFrame with option chain data (already filtered to ATM±20)
        prior_leaders: THE INCUMBENCY HINT (2026-11-14) — the walls each
            (underlying_symbol, expiry) held at its previous snapshot, as
            `engine.collect_asset` reads them from the last `oi_ratios` row:

                {(symbol, expiry): {'call_1st': 22800.0, 'call_2nd': 22900.0,
                                    'put_1st':  22500.0, 'put_2nd':  22400.0}}

            Consulted ONLY on an exact OI tie: the strike that held rank 1 keeps
            rank 1, the strike that held rank 2 keeps rank 2; a tie with no
            incumbent among the tied strikes goes to the LOWEST strike. None, or
            a missing key, means no previous snapshot — the lowest-strike rule
            alone. A missing wall is stored as strike 0.0, which no real strike
            equals, so it never matches.

            Until 2026-11-14 this was `nlargest(2, 'oi')`, which breaks a tie by
            FRAME ORDER — the broker's row order — so two strikes carrying equal
            OI could swap ranks between snapshots with nothing traded, and the
            scorer calls every change of the top strike a shift.

    Returns:
        DataFrame with OI marking boolean columns populated

    Integration: Called from OI processing workflow after filtering is complete
    """
    if df.empty:
        return df

    try:
        # Initialize all 6 OI marking columns to False
        oi_marking_columns = OI_MARKING_COLUMNS

        for col in oi_marking_columns:
            df[col] = False

        # Process each underlying_symbol + expiry combination in the filtered data
        for (underlying_symbol, expiry), group in df.groupby(['underlying_symbol', 'expiry']):
            prior = (prior_leaders or {}).get((underlying_symbol, expiry), {})

            # Process Call Options (CE) - already filtered to ATM±20.
            calls = group[group['option_type'] == 'CE']
            first, second = _rank_two(calls, prior.get('call_1st'), prior.get('call_2nd'))
            if first is not None:
                df.loc[first, 'is_highest_call_oi'] = True
            if second is not None:
                df.loc[second, 'is_second_highest_call_oi'] = True

            if len(calls) >= 1:
                # Mark highest OI change for calls
                highest_oi_change_call = calls.nlargest(1, 'daily_oi_change')
                df.loc[highest_oi_change_call.index[0], 'is_highest_call_oi_change'] = True

            # Process Put Options (PE) - already filtered to ATM±20.
            puts = group[group['option_type'] == 'PE']
            first, second = _rank_two(puts, prior.get('put_1st'), prior.get('put_2nd'))
            if first is not None:
                df.loc[first, 'is_highest_put_oi'] = True
            if second is not None:
                df.loc[second, 'is_second_highest_put_oi'] = True

            if len(puts) >= 1:
                # Mark highest OI change for puts
                highest_oi_change_put = puts.nlargest(1, 'daily_oi_change')
                df.loc[highest_oi_change_put.index[0], 'is_highest_put_oi_change'] = True

        logger.info(f"OI MARKING: Successfully marked OI leaders for {len(df)} filtered records")
        return df

    except Exception as e:
        logger.error(f"OI MARKING ERROR: Failed to mark OI leaders: {e}")
        # Return DataFrame with False values on error (already initialized)
        return df


def compute_oi_ratios(df: pd.DataFrame) -> list:
    """
    Compute the oi_ratios rows from a frame with completed OI markings.

    PURE — returns the rows and writes nothing. The caller
    (engine._calculate_and_store_oi_ratios) performs the insert, because that
    write must land inside the transaction that already holds the matching
    options_data insert.

    Args:
        df: DataFrame with completed OI markings (already filtered to ATM±20)

    Returns:
        list[dict], one row per (underlying_symbol, expiry). EMPTY means no rows
        could be produced — an empty input, no groups, or an exception. The
        caller maps that to its `False` return, which is what makes the snapshot
        record `success_no_ratios` rather than `success`.

    A missing wall yields OI 0 and strike 0.0 for that side, and a ratio of 0.0
    when the denominator is 0 — reproduced exactly, because oi_ratios rows are
    read by the scorer and hit_trigger_daemon on those exact conventions.

    `call_wall_tied` / `put_wall_tied` (2026-11-14): 1 when another window strike
    on that side carries exactly the leader's OI — the wall was then decided by
    the incumbency rule, not by OI alone — and 0 otherwise, including when the
    side has no wall. A tie at rank 2 only is NOT flagged: the wall's identity is
    unambiguous there.
    """
    if df.empty:
        logger.debug("OI RATIOS: Empty DataFrame passed - skipping ratio calculation")
        return []

    try:
        logger.info(f"OI RATIOS: Calculating ratios for {len(df)} records")

        # Process each underlying_symbol + expiry combination
        ratio_records = []

        for (underlying_symbol, expiry), group in df.groupby(['underlying_symbol', 'expiry']):
            timestamp = group['timestamp'].iloc[0]  # All records have same timestamp

            # Extract Call OI data
            call_highest_record = group[group['is_highest_call_oi'] == True]
            call_second_highest_record = group[group['is_second_highest_call_oi'] == True]

            if len(call_highest_record) > 0:
                call_highest_oi = int(call_highest_record['oi'].iloc[0])
                call_highest_strike = float(call_highest_record['strike'].iloc[0])
            else:
                call_highest_oi = 0
                call_highest_strike = 0.0

            if len(call_second_highest_record) > 0:
                call_second_highest_oi = int(call_second_highest_record['oi'].iloc[0])
                call_second_highest_strike = float(call_second_highest_record['strike'].iloc[0])
            else:
                call_second_highest_oi = 0
                call_second_highest_strike = 0.0

            # Calculate call ratio
            call_ratio = (call_second_highest_oi / call_highest_oi) if call_highest_oi > 0 else 0.0

            # THE TIE FLAG: another CE strike in the window carries the leader's OI.
            calls = group[group['option_type'] == 'CE']
            call_wall_tied = int(len(call_highest_record) > 0
                                 and int((calls['oi'] == call_highest_oi).sum()) > 1)

            # Extract Put OI data
            put_highest_record = group[group['is_highest_put_oi'] == True]
            put_second_highest_record = group[group['is_second_highest_put_oi'] == True]

            if len(put_highest_record) > 0:
                put_highest_oi = int(put_highest_record['oi'].iloc[0])
                put_highest_strike = float(put_highest_record['strike'].iloc[0])
            else:
                put_highest_oi = 0
                put_highest_strike = 0.0

            if len(put_second_highest_record) > 0:
                put_second_highest_oi = int(put_second_highest_record['oi'].iloc[0])
                put_second_highest_strike = float(put_second_highest_record['strike'].iloc[0])
            else:
                put_second_highest_oi = 0
                put_second_highest_strike = 0.0

            # Calculate put ratio
            put_ratio = (put_second_highest_oi / put_highest_oi) if put_highest_oi > 0 else 0.0

            puts = group[group['option_type'] == 'PE']
            put_wall_tied = int(len(put_highest_record) > 0
                                and int((puts['oi'] == put_highest_oi).sum()) > 1)

            # Create ratio record
            ratio_record = {
                'timestamp': timestamp,
                'underlying_symbol': underlying_symbol,
                'expiry': expiry,
                'call_highest_oi': call_highest_oi,
                'call_second_highest_oi': call_second_highest_oi,
                'call_ratio': call_ratio,
                'put_highest_oi': put_highest_oi,
                'put_second_highest_oi': put_second_highest_oi,
                'put_ratio': put_ratio,
                'call_highest_strike': call_highest_strike,
                'call_second_highest_strike': call_second_highest_strike,
                'put_highest_strike': put_highest_strike,
                'put_second_highest_strike': put_second_highest_strike,
                'call_wall_tied': call_wall_tied,
                'put_wall_tied': put_wall_tied,
            }

            ratio_records.append(ratio_record)

            logger.debug(f"OI RATIOS: {underlying_symbol} {expiry} - Call ratio: {call_ratio:.3f}, Put ratio: {put_ratio:.3f}")

        if not ratio_records:
            logger.warning("OI RATIOS: No ratio records generated")

        return ratio_records

    except Exception as e:
        logger.error(f"OI RATIOS ERROR: Failed to calculate and store ratios: {e}")
        # Never raises: options_data is the irreplaceable raw record, oi_ratios is
        # derivable from it. The caller records the shortfall in collection_status.
        return []


def merge_oi_results_back_to_full_dataset(full_df: pd.DataFrame, oi_df: pd.DataFrame) -> pd.DataFrame:
    """
    Merge OI results calculated on filtered strikes back to the complete dataset.
    Strikes outside the OI processing range get default values, strikes within range get calculated values.

    OI PROCESSING SYSTEM - Result Integration

    Args:
        full_df: Complete DataFrame with all strikes
        oi_df: Filtered DataFrame with OI calculations completed

    Returns:
        Complete DataFrame with OI markings properly distributed
    """
    if full_df.empty:
        logger.debug("OI MERGE: Empty full DataFrame - returning unchanged")
        return full_df

    if oi_df.empty:
        logger.debug("OI MERGE: Empty OI DataFrame - setting all OI markings to False")
        # Initialize all OI marking columns to False for all records
        oi_marking_columns = OI_MARKING_COLUMNS
        for col in oi_marking_columns:
            full_df[col] = False
        return full_df

    try:
        # Columns to merge from oi_df to full_df
        oi_marking_columns = OI_MARKING_COLUMNS

        # Initialize all OI marking columns to False in full dataset
        for col in oi_marking_columns:
            full_df[col] = False

        # Merge columns for matching - ensure we have unique identifiers
        merge_cols = ['underlying_symbol', 'strike', 'option_type', 'expiry', 'timestamp']

        # Prepare oi_df results for merging
        oi_results = oi_df[merge_cols + oi_marking_columns].copy()

        # Merge OI markings from oi_df to full_df
        full_df = full_df.merge(oi_results, on=merge_cols, how='left', suffixes=('', '_oi'))

        # Update the original columns with OI results (True where calculated, False elsewhere)
        for col in oi_marking_columns:
            oi_col = f"{col}_oi"
            if oi_col in full_df.columns:
                full_df[col] = full_df[oi_col].mask(full_df[oi_col].isna(), False).astype(bool)
                full_df.drop(oi_col, axis=1, inplace=True)
            else:
                full_df[col] = False

        logger.info(f"OI MERGE: Successfully merged OI markings from {len(oi_df)} filtered records to {len(full_df)} total records")
        return full_df

    except Exception as e:
        logger.error(f"OI MERGE ERROR: Failed to merge OI results: {e}")
        # Fallback: initialize all OI markings to False
        oi_marking_columns = OI_MARKING_COLUMNS
        for col in oi_marking_columns:
            full_df[col] = False
        return full_df

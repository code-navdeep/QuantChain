"""
config — the asset registry.

`assets/assets_select.csv` is loaded, validated and cached ONCE, at import.
Every consumer reads it from here; nothing parses that CSV by hand.

⚠ THE VALIDATION RUNS AT IMPORT AND RAISES. Deliberate, not an oversight. A
malformed registry fails `import` at container startup — loudly, immediately,
before anything collects — rather than degrading. It is why callers need no
file-existence check, and why a per-asset coercion fallback was deleted: an asset
silently collecting one expiry instead of three starves its GEX/IV cycle buffer
permanently, which is far worse than the raise it was trying to avoid.

This package also owns asset IDENTITY — the `asset_{id}_{segment}` string used as
`underlying_symbol` in every database, ZMQ topic and log line. `asset_id` is NOT
unique on its own (25 is BankNifty on IDX_I and ADANIENT on NSE_EQ), so nothing
anywhere may build or split that string by hand.

⚠ A plain directory, not a distributed package — see `market/__init__.py`.
"""

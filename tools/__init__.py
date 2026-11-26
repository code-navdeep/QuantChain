"""
tools — operator scripts, run by hand.

Broker token renewal and the expiry-cache inspector. Distinct from `services/`
(which run continuously) and `eod/` (which the collection service fires): these
are invoked deliberately by a person, sometimes while the app is live, and are
wired to the double-clickable `.command` / `.bat` launchers.

⚠ THE EXPIRY TOOL EXPIRES ROWS — IT DOES NOT DELETE THEM.

Both make the next lookup a cache miss, so a `DELETE` reads as the obvious
simplification. It is not. The collection service's API-FAILURE branch looks for
an existing cached row and serves the stale list when a fetch fails. Delete the
row and that fallback finds nothing, returns empty, and the asset stores NOTHING
at all until the API recovers — trading a stale-but-usable list for no collection.

Nothing looks broken until the next API failure, which is why the rule is written
here and frozen by a test.

⚠ A plain directory, not a distributed package — see `market/__init__.py`.
"""

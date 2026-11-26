"""
eod — the 15:30 end-of-day workflow, and the three programs it drives.

`services/engine.py` runs `eod.eod.run_eod_tasks()` once per trading day, inside
its close-of-day run: as soon as the collection window has closed, the engine
claims the day in `data/eod_last_run.txt`, fetches every configured expiry of
every asset once, and then runs these steps. A restart cannot repeat it — the
claimed date blocks a second run. The steps in order: archive today's snapshots
to `historical.db`, close the theses whose contracts have expired, replay the
archive through GEX / IV, prune `options_data`, prune the two signal databases
and — at 90 trading days — the scores, closed theses and alerts, and renew the
Dhan token. The authoritative ordering is
`run_eod_tasks` itself.

⚠ EVERY IMPORT OF THESE THREE IS OPTIONAL, AND THAT IS THE POINT.

`eod.eod` imports each under `try/except ImportError` into an availability flag,
and every consumer skips its step with a warning rather than raising. A broken
EOD toolchain must never stop collection — the engine is the sole data producer,
and `options_data` is the only irreplaceable thing in the system. Everything
these programs build can be rebuilt from it; it cannot be rebuilt from anything.

⚠ THIS WAS `scripts/`, A PEP 420 NAMESPACE PACKAGE WITH NO `__init__.py`.

That let the same file be loaded twice under two module names — once as
`historical_extractor`, once as `scripts.historical_extractor` — giving two
class objects and two copies of module state. Every import here is package-style
for that reason. `tools/` was split out at the same time: those two programs are
run by hand by an operator and have no part in the 15:30 sequence.

⚠ NO `__file__`-DERIVED DATA PATHS IN `eod.eod`.

Its `_PROJECT_ROOT` / `_DATA_DIR` were deleted when it moved here rather than
being relocated. Derived from `__file__` in this directory they would resolve to
`eod/data/…`, every `os.path.exists` guard would skip, and the whole 15:30
sequence would do nothing at all — no exception, no log line, a healthy
container.

The three programs below keep their own `PROJECT_ROOT`, which is unaffected:
each derives it one level up from itself, and they were one level down in
`scripts/` exactly as they are here.

⚠ A plain directory, not a distributed package — see `market/__init__.py`.
"""

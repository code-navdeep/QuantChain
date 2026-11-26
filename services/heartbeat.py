"""
Liveness heartbeats — the files the two data producers touch and the dashboard reads.

Each producer stamps a file after a successful cycle; the dashboard's header dot
reports how long ago that was. OI is expected roughly per collection sweep, the
price feed every few seconds, which is why the two have different staleness
thresholds — those live with the reader, not here.

⚠ WHY A MODULE FOR TWO STRINGS. Each path was written TWICE, in different files,
with nothing connecting them:

    engine.py       + dashboard.py    for the OI feed
    ohlc_engine.py  + dashboard.py    for the price feed

Change a writer's path and the dashboard's dot goes **permanently red** —
reporting a dead engine that is running perfectly. There is no error and no log
line: the reader simply stats a file nobody writes any more. A hand-maintained
agreement between a writer and its reader, across files, with a silent failure
mode, is exactly the shape this codebase keeps getting caught by.

⚠ A NEW PACKAGE DIRECTORY MUST BE ADDED TO THE DOCKERFILE'S COPY LIST. A module
added inside `services/` needs nothing — `COPY services/ services/` takes the whole
directory. A module left out of the image put the engine in a restart loop with
no collection at all on 2026-08-06;
`tests/test_construction.py::test_every_package_is_copied_into_the_image`
enforces it.

Stdlib only, deliberately: `ohlc_engine` and `engine` both import this at module
scope, and it has no business dragging anything behind it.
"""

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# Relative, matching every other data path in the system. The containers set
# WORKDIR /app and bind-mount ./data, so this resolves the same in both.
OI = "data/logs/oi_heartbeat.txt"
OHLC = "data/logs/ohlc_heartbeat.txt"


def touch(path: str) -> None:
    """
    Stamp a heartbeat.

    ⚠ NEVER RAISES, DELIBERATELY. A liveness signal must not be able to break
    the thing it reports on — a failed `touch` should cost a grey dot, not a
    collection cycle. Both writers had this guard inline; it belongs with the
    call it protects.

    Logged at DEBUG rather than WARNING: the dashboard already shows the
    consequence, so a failure here is visible without also being noisy.
    """
    try:
        Path(path).touch()
    except Exception as err:
        logger.debug(f"Heartbeat touch failed for {path}: {err}")

#!/usr/bin/env python3
"""
Shared helper for the container liveness probes.

Every probe asks the same question before deciding whether silence is a problem:
**should this service be doing work right now?** That is not the probe's question
to answer — it belongs to `ScheduleManager`, which the services themselves gate
on. Four hand-written copies of "market hours are Mon-Fri 09:15-15:30" lived here
until 2026-08-27, byte-identical to each other, one minute wider than the app's
own session gate, and blind to market holidays.

⚠ WHY THE sys.path LINE. The probes are the ONE thing in this repo still launched
by path — `python healthchecks/check_x.py`, from docker-compose's healthcheck —
so `sys.path[0]` is `healthchecks/`, not `/app`, and the image sets no PYTHONPATH.
Without this line `import market.scheduler` simply fails.

That is deliberate and is not the `-m` rule being broken. A healthcheck runs in
its own short-lived process with no working directory guarantee, and it must keep
working when the app does not — so it bootstraps explicitly rather than relying on
how it was invoked. The five SERVICES are launched as modules; see the note on the
Dockerfile's CMD.

⚠ WHY THIS STILL COUNTS AS STDLIB-ONLY. The probes are kept free of project
dependencies so that a liveness probe still works when the app is broken.
The real requirement is narrower and more useful: **a probe may depend only on
things whose failure means the same thing the probe is reporting.**
`market.scheduler` imports os/json/logging/datetime and `market.market_calendar`,
which is itself stdlib — nothing that can break independently of the container.

`market.strikes` or `market.timeblocks` would drag in pandas (measured: ~29 ms and
14 MB becomes ~359 ms and 67 MB), which is why the holiday reader lives in
`market_calendar` rather than beside them. It is also why `market/__init__.py`
must stay docstring-only: one re-export there and every probe silently starts
importing pandas.
"""

import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

_CONFIG = os.path.join(_PROJECT_ROOT, 'schedule_config.json')


def should_be_working() -> bool:
    """
    Should the service this probe watches be producing output right now?

    Delegates to `ScheduleManager.should_run_now`, so a probe and the service it
    watches can never disagree about the answer — including about holidays, and
    including when `enabled` is false and the service runs continuously.

    ⚠ ON FAILURE THIS ANSWERS False — it does not manufacture a red.

    A probe that cannot determine the schedule has no basis for strictness, and
    the alternative fails badly: `schedule_config.json` being unreadable would
    turn every container red at once. It is also unnecessary, because the
    services gate on the SAME manager — if that config cannot be read, they fail
    to start, their logs go stale, and the app is visibly broken by other means.
    The probe does not need to be the one shouting about a config problem.

    The reason still reaches stderr, so it is diagnosable rather than silent.
    """
    try:
        from market.scheduler import ScheduleManager
        return ScheduleManager(_CONFIG).should_run_now()
    except Exception as err:
        print(f"Could not determine the schedule ({err}) — not treating silence "
              f"as a fault", file=sys.stderr)
        return False

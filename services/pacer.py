"""
The ONE pacing rule for the engine's Dhan requests. NOT a service — a helper beside
heartbeat.py and bootstrap.py, launched by nothing.

What it rests on — three approved live probes against Dhan on 2026-11-16:

  * latency 135–537 ms, median ~180 ms;
  * the documented 3-second rule is per (instrument, expiry) COMBINATION: the same one
    refused at 0 s and at 1 s, accepted at 3.2 s; different combinations may be mixed
    back-to-back (ten different instruments in 2 s all accepted);
  * a throttle sits ABOVE that rule: one request per second to different combinations
    was refused after ten. Bursts cannot be relied on.
  * and that throttle is the binding one: TEN REQUESTS PER ROLLING WINDOW OF ABOUT 65 s
    for the whole account. The live engine at floors of 3.0, 3.5, 5.0 and 6.0 s alike drew
    exactly 10 accepted requests and then a refusal, each carrying Dhan's "further requests
    may result in the user being blocked" warning (at 6.0 s, sends 6.2 s apart, the 11th
    was refused at 13:25:21 and 13:26:53). The limit is per account, not per token (user,
    stated fact).

So every request is paced at one floor — BASE_RATE_LIMIT_DELAY; the code default is Dhan's
documented 3.0 s and `.env` sets 3.5 s — measured from the previous request's COMPLETION,
exactly as ohlc_engine's limiter does. THE REFUSALS ARE ACCEPTED AS THE PACING MECHANISM
(user's decision, 2026-11-16): a floor wide enough never to be refused (~7 s) passes only
~8.3 requests a minute, while 3.5 s with the back-off below passes ~11.4 — ten accepted per
~53 s cycle, one refusal and a ~10 s pause per cycle. The per-combination rule is satisfied
by construction, including for a retry of the same combination, which the old fixed 2 s
retry wait violated.

What this replaced, and why it had to go: `_adaptive_rate_limit` kept a CUMULATIVE
error count that never reset, so after the first refusal of the day the delay sat at
3.0 × (1 + error_ratio) ≈ 3.3 s for the rest of the process; its per-key no-sleep bypass
needed "no error in the last 60 s", which with a refusal every ~45 s was never true — and
when it did fire, it produced exactly the bursts Dhan refuses. The engine ran at 17.7
minutes per sweep for its whole logged life: 252 requests × 3.3 s plus 84 inter-group
sleeps × 3.3 s.

Back-off is bounded and forgetful on purpose: a 429 doubles the gap up to the ceiling,
every clean call eases it back by 10 %, so a refusal's influence is gone in ~22 clean
calls — about a minute at the floor. There is no count that outlives that.

ohlc_engine keeps its own copy of this shape (floor 1 s, Dhan's quote limit). The two
endpoints have different floors and that module is tested as it stands; unifying them
is a separate change.
"""
import time


class RequestPacer:
    """One floor between any two requests, measured from the previous one's completion."""

    def __init__(self, floor: float, ceiling: float = 10.0,
                 clock=time.monotonic, sleep=time.sleep):
        if floor <= 0:
            raise ValueError(f"pacing floor must be positive, got {floor!r}")
        self.floor = float(floor)
        self.ceiling = float(ceiling)
        self.gap = self.floor                 # the CURRENT gap; never below the floor
        self._clock = clock
        self._sleep = sleep
        self._last_completed = None           # None until the first request completes

    def wait(self) -> float:
        """Sleep until `gap` has elapsed since the previous request completed.

        Returns the time slept, 0.0 when none was needed — the first request, or one
        arriving after a longer pause.
        """
        if self._last_completed is None:
            return 0.0
        remaining = self.gap - (self._clock() - self._last_completed)
        if remaining <= 0:
            return 0.0
        self._sleep(remaining)
        return remaining

    def completed(self) -> None:
        """Stamp the end of a request — called after it returned OR raised."""
        self._last_completed = self._clock()

    def refused(self) -> None:
        """A 429: double the gap, up to the ceiling."""
        self.gap = min(self.ceiling, self.gap * 2)

    def succeeded(self) -> None:
        """A clean call: ease the gap back toward the floor, never below it."""
        self.gap = max(self.floor, self.gap * 0.9)

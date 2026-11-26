"""
services/engine.py::_make_api_request — the sole data producer's only path to Dhan,
never executed by a test before 2026-11-16.

Why it matters: the old limiter held the engine at 17.7-minute sweeps for its whole
logged life with nothing failing, and the fixed 2 s retry wait violated Dhan's rule
that the same (instrument, expiry) may not be requested within 3 s — a documented
source of the log's refusals. Pins:

  * every attempt is paced, from the previous request's completion;
  * a 429 backs the pacer off and retries, with no second sleep;
  * a transport error retries after the floor with NO extra sleep anywhere, and
    gives up after the retry budget;
  * a non-200 is retried; a 200 eases the pacer back;
  * the per-key bypass and the cumulative error count are gone (source-level).

Construction follows tests/test_construction.py: credentials as ARGUMENTS, ZMQ bound
to an ephemeral loopback port, a throwaway database; the socket is closed in teardown.
Importing `services.engine` runs its bootstrap, which attaches a FileHandler to the
real data/logs/engine.log — the same caveat test_construction.py states.

No network, no production database, no real sleeping.

Run:  venv/bin/python -m pytest tests/test_engine_api.py -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import engine as E              # noqa: E402
from services.pacer import RequestPacer        # noqa: E402

PAYLOAD = {'status': 'success', 'data': {'ok': 1}}


class _Response:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or PAYLOAD
        self.text = str(self._payload)

    def json(self):
        return self._payload


class _Clock:
    def __init__(self, start=1000.0):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('ZMQ_BIND_ADDRESS', 'tcp://127.0.0.1:*')
    monkeypatch.setenv('MAX_RETRIES', '3')                     # four attempts, deterministic
    c = E.PersonalDhanClient(client_id='test-client', access_token='test-token',
                             db_path=str(tmp_path / 'options.db'))
    clock = _Clock()
    paced = []                                                 # sleeps the PACER asked for

    def pacer_sleep(seconds):
        paced.append(seconds)
        clock.advance(seconds)

    c.pacer = RequestPacer(3.0, clock=clock, sleep=pacer_sleep)
    c.paced_sleeps = paced
    elsewhere = []                                             # any OTHER sleep is a defect
    monkeypatch.setattr(E.time, 'sleep', lambda s: elsewhere.append(s))
    c.other_sleeps = elsewhere
    try:
        yield c
    finally:
        c.zmq_publisher.close(linger=0)
        c.zmq_context.term()


def _serve(monkeypatch, *responses):
    """Serve the given responses in order (the last one repeats); record every URL."""
    calls = []
    queue = list(responses)

    def fake_post(url, **kwargs):
        calls.append(url)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(E.requests, 'post', fake_post)
    return calls


def _raise_then(monkeypatch, exc, *responses):
    """Raise `exc` on the first call, then serve `responses` (none → raise every time)."""
    calls = []
    queue = list(responses)

    def fake_post(url, **kwargs):
        calls.append(url)
        if len(calls) == 1 or not queue:
            raise exc
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(E.requests, 'post', fake_post)
    return calls


# ============================================================================
# Pacing
# ============================================================================
def test_every_request_is_paced_from_the_previous_completion(client, monkeypatch):
    _serve(monkeypatch, _Response(200))

    assert client._make_api_request('/optionchain', {}) == PAYLOAD
    assert client.paced_sleeps == [], "the first request must not wait"

    assert client._make_api_request('/optionchain', {}) == PAYLOAD
    # The fake clock does not move while the stub answers, so the whole floor is waited.
    assert client.paced_sleeps == [pytest.approx(3.0)]
    assert client.other_sleeps == []


def test_a_clean_call_eases_the_gap_back(client, monkeypatch):
    _serve(monkeypatch, _Response(200))
    client.pacer.gap = 6.0
    client._make_api_request('/optionchain', {})
    assert client.pacer.gap == pytest.approx(5.4)


# ============================================================================
# Refusals
# ============================================================================
def test_a_429_backs_the_pacer_off_and_retries(client, monkeypatch):
    """
    The back-off IS the next wait — there is no separate sleep after a 429. The old
    code slept the doubled delay AND then waited the limiter again on the retry.
    """
    calls = _serve(monkeypatch, _Response(429), _Response(200))

    assert client._make_api_request('/optionchain', {}) == PAYLOAD
    assert len(calls) == 2
    assert client.paced_sleeps == [pytest.approx(6.0)], "the retry waited the doubled gap"
    assert client.other_sleeps == []
    assert client.pacer.gap == pytest.approx(6.0 * 0.9), "the success eased it back one notch"


def test_refusals_on_every_attempt_give_up_without_raising(client, monkeypatch):
    calls = _serve(monkeypatch, _Response(429))
    assert client._make_api_request('/optionchain', {}) is None
    assert len(calls) == client.max_retries + 1


# ============================================================================
# Transport errors and non-200s
# ============================================================================
def test_a_transport_error_retries_after_the_floor_with_NO_extra_sleep(client, monkeypatch):
    """
    ⚠ The old code slept (attempt + 1) × 2 s and retried the SAME combination — 2 s,
    inside Dhan's 3 s per-combination rule, so the retry was refused. The pacer's wait,
    measured from the failed attempt's completion, is the only wait there is now.
    """
    calls = _raise_then(monkeypatch, E.requests.exceptions.ConnectionError("no route"),
                        _Response(200))

    assert client._make_api_request('/optionchain', {}) == PAYLOAD
    assert len(calls) == 2
    assert client.paced_sleeps == [pytest.approx(3.0)]
    assert client.other_sleeps == [], "no sleep outside the pacer"


def test_a_transport_error_on_every_attempt_gives_up_after_the_budget(client, monkeypatch):
    calls = _raise_then(monkeypatch, E.requests.exceptions.ConnectionError("no route"))

    assert client._make_api_request('/optionchain', {}) is None
    assert len(calls) == client.max_retries + 1
    assert client.paced_sleeps == [pytest.approx(3.0)] * client.max_retries


def test_a_non_429_failure_is_retried(client, monkeypatch):
    calls = _serve(monkeypatch, _Response(500), _Response(200))
    assert client._make_api_request('/optionchain', {}) == PAYLOAD
    assert len(calls) == 2


# ============================================================================
# The message the collector publishes
# ============================================================================
def _payload(spot=22050.0):
    """A tiny Dhan option-chain response, in the shape parse_option_chain reads."""
    def leg(oi):
        return {'last_price': 100.0, 'top_bid_price': 99.0, 'top_ask_price': 101.0,
                'volume': 500, 'oi': oi, 'previous_oi': oi - 100,
                'implied_volatility': 20.0,
                'greeks': {'delta': 0.5, 'gamma': 0.001, 'theta': -1.0, 'vega': 2.0}}
    strikes = (21900.0, 22000.0, 22100.0, 22200.0)
    return {'last_price': spot,
            'oc': {f"{s:.6f}": {'ce': leg(1000 + int(s) % 700), 'pe': leg(900 + int(s) % 500)}
                   for s in strikes}}


def test_collect_asset_publishes_the_sweep_role_and_the_delivered_count(client, monkeypatch):
    """
    The role is what the IV layer keys on (calc/cycle_buffer.py); the count keeps its
    delivered meaning on both kinds of sweep. Driven through the REAL parser and the
    REAL store path against the throwaway database; the heartbeat is stubbed so the
    test stamps no liveness file under the real data/logs.
    """
    expiries = ['2026-11-23', '2026-12-29', '2027-01-25']
    monkeypatch.setattr(client, 'get_expiry_list', lambda aid, seg: list(expiries))
    monkeypatch.setattr(client, 'get_option_chain',
                        lambda expiry, aid, seg: client.parse_option_chain(_payload(), aid, seg, expiry))
    monkeypatch.setattr(E.heartbeat, 'touch', lambda path: None)
    sent = []
    monkeypatch.setattr(client.zmq_publisher, 'send_string', lambda msg: sent.append(E.json.loads(msg)))

    assert client.collect_asset(25, 'IDX_I', 3, E.SWEEP_FULL) is True
    assert [m['expiry'] for m in sent] == expiries
    assert all(m['sweep'] == 'full' and m['expiries_in_cycle'] == 3 for m in sent)

    sent.clear()
    assert client.collect_asset(25, 'IDX_I', 1, E.SWEEP_FRONT) is True
    assert [m['expiry'] for m in sent] == expiries[:1]
    assert sent[0]['sweep'] == 'front' and sent[0]['expiries_in_cycle'] == 1


# ============================================================================
# What is gone
# ============================================================================
def test_the_per_key_bypass_and_the_cumulative_count_are_gone():
    """
    Source-level: a reintroduced keyed bypass or error ratio would run perfectly and
    be wrong only in production, as the old one was for its whole life.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, 'services', 'engine.py'), encoding='utf-8') as fh:
        src = fh.read()
    for gone in ('request_key', '_adaptive_rate_limit', '_key_last_request_times',
                 'request_stats', 'adaptive_delay'):
        assert gone not in src, f"{gone} is back in services/engine.py"

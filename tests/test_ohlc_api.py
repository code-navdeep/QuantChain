"""
How the price feed talks to Dhan: which host, and what it does when refused.

`ohlc_engine` had no tests at all, and both properties here fail silently.

  * **The base URL is configurable.** `DHAN_BASE_URL` is honoured by
    `services/engine.py` and `tools/renew_token.py`; this module hardcoded the whole URL, so
    pointing that variable at a sandbox moved OI collection and token renewal
    while the price feed kept calling production. Working requests, wrong host.

  * **A 429 must back off.** There was no 429 handling and no retry: a non-200
    was logged and `None` returned, and `_fetch_loop` simply tried again in five
    seconds, for ever. That is the behaviour that keeps a rate-limited feed
    rate-limited.

⚠ THE FIXTURE STUBS load_dotenv, AND THAT IS LOAD-BEARING. `_load_credentials`
calls it with `override=True`, so without the stub it would read the real `.env`
and overwrite the monkeypatched variables — the test would run against production
credentials and prove nothing about what it set.

No network, no database, no sleeping.

Run:  venv/bin/python -m pytest tests/test_ohlc_api.py -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import ohlc_engine as O  # noqa: E402

GROUPED = {'NSE_EQ': [1, 2], 'IDX_I': [25]}


class _Response:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {'status': 'success', 'data': {'ok': 1}}
        self.text = str(self._payload)

    def json(self):
        return self._payload


@pytest.fixture
def fetcher(monkeypatch):
    monkeypatch.setattr(O, 'load_dotenv', lambda **kw: None)   # see the module docstring
    monkeypatch.setenv('DHAN_ACCESS_TOKEN', 'token')
    monkeypatch.setenv('DHAN_CLIENT_ID', 'client')
    monkeypatch.delenv('DHAN_BASE_URL', raising=False)
    monkeypatch.setattr(O.time, 'sleep', lambda *_: None)      # no real waiting
    return O.DhanQuoteFetcher()


def _capture(monkeypatch, *responses):
    """Serve the given responses in order; record every URL requested."""
    calls = []
    queue = list(responses)

    def fake_post(url, **kwargs):
        calls.append(url)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(O.requests, 'post', fake_post)
    return calls


# ============================================================================
# ⚠ The base URL
# ============================================================================
def test_the_endpoint_is_composed_from_the_default(fetcher, monkeypatch):
    calls = _capture(monkeypatch, _Response(200))
    fetcher.fetch_quotes(GROUPED)

    assert calls == [f"{O.DEFAULT_DHAN_BASE_URL}{O.QUOTE_ENDPOINT}"]


def test_DHAN_BASE_URL_moves_the_price_feed(monkeypatch):
    """
    ⚠ THE ONE TO KEEP. engine.py and renew_token.py already follow this variable;
    if this module does not, setting it splits the system across two hosts with
    nothing raised.
    """
    monkeypatch.setattr(O, 'load_dotenv', lambda **kw: None)
    monkeypatch.setenv('DHAN_ACCESS_TOKEN', 'token')
    monkeypatch.setenv('DHAN_CLIENT_ID', 'client')
    monkeypatch.setenv('DHAN_BASE_URL', 'https://sandbox.example/v9')
    monkeypatch.setattr(O.time, 'sleep', lambda *_: None)

    f = O.DhanQuoteFetcher()
    calls = _capture(monkeypatch, _Response(200))
    f.fetch_quotes(GROUPED)

    assert calls == [f"https://sandbox.example/v9{O.QUOTE_ENDPOINT}"]
    assert 'api.dhan.co' not in calls[0], "the production host is still hardcoded somewhere"


def test_a_trailing_slash_does_not_double_up(monkeypatch):
    monkeypatch.setattr(O, 'load_dotenv', lambda **kw: None)
    monkeypatch.setenv('DHAN_ACCESS_TOKEN', 'token')
    monkeypatch.setenv('DHAN_CLIENT_ID', 'client')
    monkeypatch.setenv('DHAN_BASE_URL', 'https://sandbox.example/v9/')
    monkeypatch.setattr(O.time, 'sleep', lambda *_: None)

    f = O.DhanQuoteFetcher()
    calls = _capture(monkeypatch, _Response(200))
    f.fetch_quotes(GROUPED)

    assert '//marketfeed' not in calls[0]


# ============================================================================
# ⚠ Backoff
# ============================================================================
def test_a_429_backs_off_and_retries(fetcher, monkeypatch):
    """
    ⚠ THE ONE TO KEEP. Before this, a 429 returned None immediately and the
    caller re-issued the identical request five seconds later, indefinitely.
    """
    before = fetcher._delay
    calls = _capture(monkeypatch, _Response(429))

    assert fetcher.fetch_quotes(GROUPED) is None
    assert len(calls) == O.API_MAX_RETRIES + 1, "a 429 must be retried, not abandoned"
    assert fetcher._delay > before, "the inter-request gap did not grow"


def test_the_backoff_stops_at_the_ceiling(fetcher, monkeypatch):
    _capture(monkeypatch, _Response(429))
    for _ in range(10):
        fetcher.fetch_quotes(GROUPED)

    assert fetcher._delay == O.API_MAX_BACKOFF_SECONDS


def test_a_clean_call_decays_back_toward_the_floor(fetcher, monkeypatch):
    """Without decay a single 429 would slow the feed permanently."""
    _capture(monkeypatch, _Response(429))
    fetcher.fetch_quotes(GROUPED)
    raised = fetcher._delay
    assert raised > O.API_RATE_LIMIT_SECONDS

    _capture(monkeypatch, _Response(200))
    fetcher.fetch_quotes(GROUPED)

    assert fetcher._delay < raised


def test_the_gap_never_drops_below_dhans_limit(fetcher, monkeypatch):
    """
    ⚠ The FLOOR was never the problem. Dhan's marketfeed limit is 1/sec —
    correctly different from engine.py's 3.0s option-chain sweep — and decay must
    never undercut it however many clean calls follow.
    """
    _capture(monkeypatch, _Response(200))
    for _ in range(50):
        fetcher.fetch_quotes(GROUPED)

    assert fetcher._delay == pytest.approx(O.API_RATE_LIMIT_SECONDS)


def test_a_network_error_is_retried_then_given_up_on(fetcher, monkeypatch):
    attempts = []

    def boom(url, **kwargs):
        attempts.append(url)
        raise O.requests.exceptions.ConnectionError("no route")

    monkeypatch.setattr(O.requests, 'post', boom)

    assert fetcher.fetch_quotes(GROUPED) is None
    assert len(attempts) == O.API_MAX_RETRIES + 1


def test_a_non_429_failure_is_not_retried(fetcher, monkeypatch):
    """A 500 is not a rate limit; hammering it helps nobody."""
    calls = _capture(monkeypatch, _Response(500))

    assert fetcher.fetch_quotes(GROUPED) is None
    assert len(calls) == 1

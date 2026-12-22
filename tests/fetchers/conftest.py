import pytest

from social_info.fetchers import relay


@pytest.fixture(autouse=True)
def _no_apify_concurrency_wait(monkeypatch):
    """Keep the retry count but drop the real wait between concurrent-run retries."""
    zeros = tuple(0.0 for _ in relay.CONCURRENCY_RETRY_DELAYS_SECS)
    monkeypatch.setattr(relay, "CONCURRENCY_RETRY_DELAYS_SECS", zeros)

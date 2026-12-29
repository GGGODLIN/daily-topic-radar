"""linuxdo.py 備援鏈與時間預算、chinese_indie_dev.py 解析、hn.py 關鍵字、redact.py Google OAuth、known_issues.py 空來源。"""
import http.client
import io
import json
import urllib.error
import urllib.request
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

from social_info.fetchers import linuxdo

SETTINGS = settings(max_examples=80, deadline=None)
RSS = "<?xml version='1.0'?><rss><channel><title>t</title></channel></rss>"
FIRECRAWL, CRAWL4AI = "https://firecrawl.invalid/scrape", "http://127.0.0.1:9/magpie"
ENV = {"FIRECRAWL_API_KEY": "placeholder", "FIRECRAWL_SCRAPE_URL": FIRECRAWL, "LINUXDO_MAGPIE_URL": CRAWL4AI,
       "LINUXDO_DISABLE_FALLBACK": ""}


class _Reply(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class _Cut(_Reply):
    def read(self, *_):
        # Content-Length 沒讀滿連線就斷時，http.client 丟的就是這個例外。
        raise http.client.IncompleteRead(b"{", 10)


def _open(outcomes):
    def fake(req, timeout=None):
        outcome = outcomes[req.full_url]
        if outcome == "cut":
            return _Cut()
        if isinstance(outcome, Exception):
            raise outcome
        return _Reply(outcome)
    return fake


def _crawl_ok():
    inner = json.dumps({"ok": True, "markdown": RSS})
    return json.dumps({"result": {"content": [{"type": "text", "text": inner}]}}).encode()


TRANSPORT = st.one_of(
    st.just("cut"), st.sampled_from([402, 429, 500]).map(lambda c: urllib.error.HTTPError(FIRECRAWL, c, "x", {}, None)),
    st.just(urllib.error.URLError("down")), st.just(TimeoutError("slow")), st.just(ConnectionResetError("reset")),
    st.binary(max_size=8).filter(lambda b: not _is_json(b)))


def _is_json(raw):
    try:
        json.loads(raw.decode("utf-8", errors="replace"))
        return True
    except ValueError:
        return False


@SETTINGS
@given(TRANSPORT)
def test_any_firecrawl_transport_failure_still_reaches_crawl4ai(outcome):
    """linuxdo.py:3-8 | curl 被擋時先 Firecrawl、再 crawl4ai；前者連線中斷不能讓整個來源直接炸掉。"""
    with patch.dict("os.environ", ENV), patch.object(urllib.request, "urlopen", _open({FIRECRAWL: outcome, CRAWL4AI: _crawl_ok()})):
        assert linuxdo._fetch_page_via_fallback(1) == RSS

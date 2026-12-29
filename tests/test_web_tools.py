"""Offline unit tests for WebTools (SSRF, redirect SSRF, RSS/DDG parsing, HTML extraction)."""

from __future__ import annotations

from email.message import Message
import json
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.request

from src.agent.web_tools import (
    WebTools,
    _SafeRedirectHandler,
    extract_html_text,
    parse_bing_rss,
    validate_public_url,
)


class TestWebTools(unittest.TestCase):
    def test_validate_public_url_blocks_private_and_non_http(self) -> None:
        for bad in (
            "file:///etc/passwd",
            "ftp://example.com/a",
            "http://localhost:8000/settings",
            "http://127.0.0.1:8000/status",
            "http://10.0.0.1/internal",
            "http://192.168.1.1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://foo.local/api",
        ):
            with self.assertRaises(ValueError, msg=bad):
                validate_public_url(bad, resolve_dns=False)

        self.assertEqual(
            validate_public_url("https://example.com/docs", resolve_dns=False),
            "https://example.com/docs",
        )

    def test_safe_redirect_handler_blocks_ssrf_redirects(self) -> None:
        handler = _SafeRedirectHandler(resolve_dns=False)
        orig_req = urllib.request.Request("https://example.com/start")

        for evil_target in (
            "http://127.0.0.1:8000/settings",
            "http://localhost:8000/status",
            "http://10.0.0.5/secret",
            "file:///etc/passwd",
        ):
            with self.assertRaises(ValueError, msg=evil_target):
                handler.redirect_request(orig_req, None, 302, "Found", {}, evil_target)

        # 合法公网重定向允许通过
        next_req = handler.redirect_request(orig_req, None, 302, "Found", {}, "https://docs.example.com/page")
        self.assertIsNotNone(next_req)
        assert next_req is not None
        self.assertEqual(next_req.full_url, "https://docs.example.com/page")

    def test_rss_parsing_malformed_fallback_and_html_fetch(self) -> None:
        # 坏 XML 返回空列表而非抛异常
        self.assertEqual(parse_bing_rss("<not valid xml", 5), [])

        rss_xml = (
            '<?xml version="1.0" encoding="utf-8"?><rss><channel><item>'
            "<title>API Gateway Guide</title>"
            "<link>https://example.com/gw</link>"
            "<description>&lt;b&gt;Reverse proxy&lt;/b&gt; and rate limiting.</description>"
            "</item></channel></rss>"
        )
        ddg_html = (
            '<a class="result__a" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fddg">'
            "Fallback Result</a>"
            '<a class="result__snippet">From DDG fallback.</a>'
        )
        page_html = (
            "<html><head><title>Gateway 101</title><style>body{color:red}</style></head>"
            "<body><script>alert(1)</script><nav>menu</nav><h1>API Gateway</h1><p>Routes traffic safely.</p></body></html>"
        )

        # 1) 正常 Bing RSS
        wt = WebTools(
            fetcher=lambda url, _t: ("application/xml", rss_xml) if "format=rss" in url else ("text/html", page_html),
            resolve_dns=False,
        )
        sr = wt.web_search("api gateway", max_results=3)
        self.assertEqual(sr["engine"], "bing_rss")
        self.assertEqual(sr["results"][0]["url"], "https://example.com/gw")
        self.assertEqual(sr["results"][0]["snippet"], "Reverse proxy and rate limiting.")

        # 2) Bing RSS 均返回空/异常时降级到 DuckDuckGo
        wt_fb = WebTools(
            fetcher=lambda url, _t: ("application/xml", "<broken") if "format=rss" in url else ("text/html", ddg_html),
            resolve_dns=False,
        )
        sr_fb = wt_fb.web_search("api gateway", max_results=3)
        self.assertEqual(sr_fb["engine"], "duckduckgo")
        self.assertEqual(sr_fb["results"][0]["url"], "https://example.com/ddg")

        # 3) HTML 正文提取与截断
        title, text = extract_html_text(page_html)
        self.assertEqual(title, "Gateway 101")
        self.assertIn("API Gateway", text)
        self.assertNotIn("alert(1)", text)
        self.assertNotIn("menu", text)

        fr = wt.web_fetch("https://example.com/gw", max_chars=200)
        self.assertEqual(fr["title"], "Gateway 101")
        self.assertIn("Routes traffic safely.", fr["content"])


class _FakeResponse:
    def __init__(self, body: str) -> None:
        self._body = body.encode("utf-8")
        self.headers = Message()
        self.headers["Content-Type"] = "application/json; charset=utf-8"

    def read(self, _n: int = -1) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class TestHnSearch(unittest.TestCase):
    """mock urllib 的 opener.open，走真实默认 fetcher 链路。"""

    def _search(self, **open_kwargs: object) -> tuple[dict[str, object], MagicMock]:
        wt = WebTools(resolve_dns=False)
        with patch("urllib.request.OpenerDirector.open", **open_kwargs) as mocked:
            return wt.hn_search("api gateway", max_results=3), mocked

    def test_normal_hits_parsed_with_web_search_fields(self) -> None:
        body = json.dumps(
            {
                "hits": [
                    {
                        "title": "Building an API gateway",
                        "url": "https://example.com/gw",
                        "points": 120,
                        "num_comments": 45,
                        "created_at": "2024-05-01T12:00:00.000Z",
                        "objectID": "1",
                    },
                    {"title": "Ask HN: Gateway?", "url": None, "points": 3, "num_comments": 2, "objectID": "2"},
                ]
            }
        )
        result, mocked = self._search(return_value=_FakeResponse(body))

        self.assertEqual(result["engine"], "hn_algolia")
        self.assertNotIn("error", result)
        first, second = result["results"]  # type: ignore[misc]
        self.assertEqual(set(first), {"title", "url", "snippet"})
        self.assertEqual(first["url"], "https://example.com/gw")
        self.assertEqual(first["snippet"], "120 points · 45 comments · 2024-05-01")
        self.assertEqual(second["url"], "https://news.ycombinator.com/item?id=2")
        requested = mocked.call_args.args[0].full_url
        self.assertIn("query=api%20gateway&tags=story&hitsPerPage=3", requested)
        self.assertLessEqual(mocked.call_args.kwargs["timeout"], 10)

    def test_empty_hits(self) -> None:
        result, _ = self._search(return_value=_FakeResponse('{"hits": []}'))
        self.assertEqual(result["results"], [])
        self.assertIn("error", result)

    def test_http_error_degrades(self) -> None:
        err = urllib.error.HTTPError("https://hn.algolia.com", 503, "Service Unavailable", Message(), None)
        result, _ = self._search(side_effect=err)
        self.assertEqual(result["results"], [])
        self.assertIn("503", str(result["error"]))

    def test_timeout_degrades(self) -> None:
        result, _ = self._search(side_effect=TimeoutError("timed out"))
        self.assertEqual(result["results"], [])
        self.assertIn("timed out", str(result["error"]))

    def test_invalid_json_degrades(self) -> None:
        result, _ = self._search(return_value=_FakeResponse("<html>not json</html>"))
        self.assertEqual(result["results"], [])
        self.assertIn("error", result)

    def test_registered_in_tools(self) -> None:
        self.assertIn("hn_search", [t.name for t in WebTools().build_tools()])


if __name__ == "__main__":
    unittest.main()

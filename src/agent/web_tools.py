"""轻量只读联网工具（web_search + hn_search + web_fetch），纯标准库实现，带 SSRF 防护。"""

from __future__ import annotations

from collections.abc import Callable
import html
from html.parser import HTMLParser
import ipaddress
import json
import re
import socket
from typing import Any
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlparse
import urllib.request
import xml.etree.ElementTree as ET

from src.agent.llm import ToolSpec

Fetcher = Callable[[str, int], tuple[str, str]]

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "iframe"}
_BLOCK_TAGS = {"p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article"}
_MAX_DOWNLOAD_BYTES = 1_500_000


def _is_disallowed_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_url(url: str, *, resolve_dns: bool = True) -> str:
    """校验 URL 为公网 http/https 地址，拦截本机与内网 IP 防 SSRF。"""
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("unsupported_url_scheme")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("missing_url_host")
    if host in {"localhost"} or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("private_host_blocked")

    # 字面 IP 直接校验
    try:
        ipaddress.ip_address(host)
        if _is_disallowed_ip(host):
            raise ValueError("private_ip_blocked")
        return cleaned
    except ValueError as exc:
        if str(exc) == "private_ip_blocked":
            raise

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        except OSError:
            return cleaned
        for info in infos:
            addr = info[4][0]
            if _is_disallowed_ip(addr):
                raise ValueError("private_ip_blocked")
    return cleaned


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
        elif t in _BLOCK_TAGS and self._skip_depth == 0:
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False
        elif t in _BLOCK_TAGS and self._skip_depth == 0:
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        text = data.strip()
        if text:
            self.chunks.append(text + " ")


def extract_html_text(raw_html: str) -> tuple[str, str]:
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    title = re.sub(r"\s+", " ", "".join(parser.title_parts)).strip()
    joined = "".join(parser.chunks)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in joined.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return title, cleaned


def _strip_tags(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", fragment))).strip()


def _decode_ddg_href(href: str) -> str:
    cleaned = html.unescape(href).strip()
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    parsed = urlparse(cleaned)
    if "duckduckgo.com" in (parsed.hostname or "") and parsed.path.startswith("/l/"):
        uddg = parse_qs(parsed.query).get("uddg")
        if uddg and uddg[0]:
            return unquote(uddg[0])
    return cleaned


def parse_ddg_results(raw_html: str, max_results: int) -> list[dict[str, str]]:
    links = re.findall(
        r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        raw_html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    snippets = re.findall(
        r'class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div|span)>',
        raw_html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    results: list[dict[str, str]] = []
    for idx, (href, title_html) in enumerate(links[:max_results]):
        title = _strip_tags(title_html)
        url = _decode_ddg_href(href)
        snippet = _strip_tags(snippets[idx]) if idx < len(snippets) else ""
        if title and url.startswith(("http://", "https://")):
            results.append({"title": title, "url": url, "snippet": snippet})
    return results


def parse_bing_rss(raw_xml: str, max_results: int) -> list[dict[str, str]]:
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return []
    results: list[dict[str, str]] = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        snippet = _strip_tags(item.findtext("description") or "")
        if title and url.startswith(("http://", "https://")):
            results.append({"title": title, "url": url, "snippet": snippet})
            if len(results) >= max_results:
                break
    return results


def parse_hn_hits(raw_json: str, max_results: int) -> list[dict[str, str]]:
    """解析 HN Algolia 响应；非法 JSON 或结构异常返回空列表。"""
    try:
        data = json.loads(raw_json)
    except ValueError:
        return []
    hits = data.get("hits") if isinstance(data, dict) else None
    if not isinstance(hits, list):
        return []
    results: list[dict[str, str]] = []
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        title = str(hit.get("title") or "").strip()
        object_id = str(hit.get("objectID") or "").strip()
        # Ask HN 等无外链帖子回退到 HN 讨论页
        url = str(hit.get("url") or "").strip()
        if not url and object_id:
            url = f"https://news.ycombinator.com/item?id={object_id}"
        if not title or not url.startswith(("http://", "https://")):
            continue
        created = str(hit.get("created_at") or "")[:10]
        snippet = f"{hit.get('points') or 0} points · {hit.get('num_comments') or 0} comments · {created}"
        results.append({"title": title, "url": url, "snippet": snippet})
        if len(results) >= max_results:
            break
    return results


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """每次 HTTP 重定向都重新校验目标 URL，阻断 302 跳转内网/本机的 SSRF。"""

    max_redirections = 5

    def __init__(self, *, resolve_dns: bool = True) -> None:
        super().__init__()
        self._resolve_dns = resolve_dns

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        validate_public_url(newurl, resolve_dns=self._resolve_dns)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_fetch(url: str, timeout: int, *, resolve_dns: bool = True) -> tuple[str, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/plain;q=0.8,*/*;q=0.5",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    opener = urllib.request.build_opener(_SafeRedirectHandler(resolve_dns=resolve_dns))
    with opener.open(req, timeout=timeout) as resp:
        content_type = resp.headers.get("Content-Type", "")
        raw = resp.read(_MAX_DOWNLOAD_BYTES)
        charset = resp.headers.get_content_charset() or "utf-8"
        text = raw.decode(charset, errors="replace")
        return content_type, text


class WebTools:
    """宿主机只读联网搜索与网页正文提取工具集。"""

    def __init__(
        self,
        *,
        fetcher: Fetcher | None = None,
        timeout_seconds: int = 15,
        resolve_dns: bool = True,
    ) -> None:
        self._fetcher = fetcher or (lambda url, timeout: _default_fetch(url, timeout, resolve_dns=resolve_dns))
        self.timeout_seconds = timeout_seconds
        self.resolve_dns = resolve_dns

    def web_search(self, query: str, max_results: int = 5) -> dict[str, Any]:
        q = (query or "").strip()
        if not q:
            raise ValueError("empty_query")
        limit = max(1, min(int(max_results), 10))
        errors: list[str] = []

        for engine, url, parser in (
            ("bing_rss", f"https://cn.bing.com/search?q={quote_plus(q)}&format=rss", parse_bing_rss),
            ("bing_rss_global", f"https://www.bing.com/search?q={quote_plus(q)}&format=rss", parse_bing_rss),
            ("duckduckgo", f"https://html.duckduckgo.com/html/?q={quote_plus(q)}", parse_ddg_results),
        ):
            try:
                _, body = self._fetcher(url, self.timeout_seconds)
                items = parser(body, limit)
                if items:
                    return {"query": q, "engine": engine, "results": items}
            except Exception as exc:
                errors.append(f"{engine}: {exc}")

        return {"query": q, "engine": "none", "results": [], "error": "; ".join(errors) or "no_results"}

    def hn_search(self, query: str, max_results: int = 5) -> dict[str, Any]:
        """Hacker News（Algolia）技术帖搜索；任何失败都降级为带 error 的空结果，不抛异常。"""
        q = (query or "").strip()
        if not q:
            return {"query": q, "engine": "hn_algolia", "results": [], "error": "empty_query"}
        limit = max(1, min(int(max_results), 10))
        url = f"https://hn.algolia.com/api/v1/search?query={quote(q, safe='')}&tags=story&hitsPerPage={limit}"
        try:
            validate_public_url(url, resolve_dns=self.resolve_dns)
            _, body = self._fetcher(url, min(self.timeout_seconds, 10))
        except Exception as exc:
            return {"query": q, "engine": "hn_algolia", "results": [], "error": str(exc) or type(exc).__name__}
        items = parse_hn_hits(body, limit)
        out: dict[str, Any] = {"query": q, "engine": "hn_algolia", "results": items}
        if not items:
            out["error"] = "no_results_or_invalid_response"
        return out

    def web_fetch(self, url: str, max_chars: int = 8000) -> dict[str, Any]:
        safe_url = validate_public_url(url, resolve_dns=self.resolve_dns)
        limit = max(200, min(int(max_chars), 20000))
        content_type, body = self._fetcher(safe_url, self.timeout_seconds)
        is_html = "html" in content_type.lower() or "<html" in body[:500].lower()
        if is_html:
            title, text = extract_html_text(body)
        else:
            title, text = "", body.strip()
        truncated = len(text) > limit
        return {
            "url": safe_url,
            "title": title,
            "content": text[:limit] + ("\n...(已截断)" if truncated else ""),
            "truncated": truncated,
        }

    def build_tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="web_search",
                description="联网搜索公开网页资料，返回标题、链接与摘要。Bing 源可能返回无关结果，技术类检索请优先用 hn_search。",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "搜索关键词"},
                        "max_results": {"type": "integer", "default": 5},
                    },
                    "required": ["query"],
                },
                handler=self.web_search,
            ),
            ToolSpec(
                name="hn_search",
                description="搜索 Hacker News 技术帖（Algolia），返回标题、链接与摘要（含 points、评论数、发布日期）；技术类检索优先使用，建议用英文关键词。",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "搜索关键词（英文效果更好）"},
                        "max_results": {"type": "integer", "default": 5},
                    },
                    "required": ["query"],
                },
                handler=self.hn_search,
            ),
            ToolSpec(
                name="web_fetch",
                description="直接抓取指定公网 URL 并提取干净的网页正文文本（只读）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "要读取的 http/https 网址"},
                        "max_chars": {"type": "integer", "default": 8000},
                    },
                    "required": ["url"],
                },
                handler=self.web_fetch,
            ),
        ]

from __future__ import annotations

import calendar
import hashlib
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin

import feedparser
import httpx
import lxml.html

from hansbrief.config import (
    RSS_ALLOW_PRIVATE_NETWORK,
    RSS_MAX_RESPONSE_BYTES,
    RSS_TIMEOUT_SECONDS,
    RSS_USER_AGENT,
)
from hansbrief.text_utils import (
    canonicalize_url,
    html_to_text,
    normalize_http_url,
    parse_iso_utc,
    validate_fetch_url,
)

_FEED_MIME_TYPES = {
    "application/rss+xml",
    "application/atom+xml",
    "application/feed+json",
    "application/json",
    "application/rdf+xml",
    "text/xml",
    "application/xml",
}

_DISCOVERY_MIME_TYPES = {
    "application/rss+xml": "rss",
    "application/atom+xml": "atom",
    "application/feed+json": "json",
    "application/rdf+xml": "rdf",
}


class FeedFetchError(RuntimeError):
    pass


@dataclass(frozen=True)
class ParsedEntry:
    entry_uid: str
    title: str
    url: str
    author: str
    content_html: str
    published_at: str
    date_missing: bool = False
    tags: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ParsedFeed:
    feed_url: str
    title: str
    site_url: str
    description: str
    entries: list[ParsedEntry]
    etag: str = ""
    last_modified: str = ""
    not_modified: bool = False


@dataclass(frozen=True)
class DiscoveredFeed:
    url: str
    title: str
    feed_type: str


def _struct_time_to_dt(st: Any) -> datetime | None:
    if not st:
        return None
    try:
        ts = calendar.timegm(st)
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except Exception:
        return None


def _compute_entry_uid(raw_id: str, canonical_url: str, title: str, published_at: str, content_html: str) -> str:
    cleaned_id = (raw_id or "").strip()
    if cleaned_id:
        return cleaned_id[:512]
    if canonical_url:
        return canonical_url[:512]
    plain = html_to_text(content_html)[:200]
    digest = hashlib.sha256(f"{title}\n{published_at}\n{plain}".encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _safe_abs_url(raw_url: str | None, base_url: str) -> str:
    raw = (raw_url or "").strip()
    if not raw:
        return ""
    joined = urljoin(base_url, raw)
    try:
        return normalize_http_url(joined)
    except ValueError:
        return ""


_SHARED_CLIENT_LOCK = threading.Lock()
_SHARED_CLIENT: httpx.Client | None = None


def _get_shared_client() -> httpx.Client:
    global _SHARED_CLIENT
    with _SHARED_CLIENT_LOCK:
        if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed:
            _SHARED_CLIENT = httpx.Client(
                follow_redirects=True,
                max_redirects=5,
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=12),
            )
        return _SHARED_CLIENT


def close_shared_client() -> None:
    global _SHARED_CLIENT
    with _SHARED_CLIENT_LOCK:
        if _SHARED_CLIENT is not None:
            try:
                _SHARED_CLIENT.close()
            finally:
                _SHARED_CLIENT = None


def decode_html_bytes(raw_bytes: bytes, content_type: str = "") -> str:
    charset = "utf-8"
    low = (content_type or "").lower()
    if "charset=" in low:
        charset = low.split("charset=", 1)[1].split(";", 1)[0].strip() or "utf-8"
    try:
        return raw_bytes.decode(charset, errors="replace")
    except LookupError:
        return raw_bytes.decode("utf-8", errors="replace")


def fetch_url_bytes(
    url: str,
    *,
    timeout_seconds: int = 25,
    max_bytes: int = 5 * 1024 * 1024,
    user_agent: str = "HansBrief/2.0",
    headers: dict[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    allow_private_network: bool = True,
) -> tuple[int, bytes, httpx.Headers, str]:
    try:
        safe_url = validate_fetch_url(url, allow_private_network=allow_private_network)
    except ValueError as exc:
        raise FeedFetchError(str(exc)) from exc

    req_headers = {"User-Agent": user_agent}
    if headers:
        req_headers.update(headers)

    def _stream(client: httpx.Client) -> tuple[int, bytes, httpx.Headers, str]:
        with client.stream("GET", safe_url, headers=req_headers, timeout=timeout_seconds) as response:
            final_url = str(response.url)
            if not allow_private_network and final_url != safe_url:
                validate_fetch_url(final_url, allow_private_network=False)
            if response.status_code == 304:
                return 304, b"", response.headers, final_url
            response.raise_for_status()
            content_length = response.headers.get("content-length")
            if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                raise FeedFetchError("页面内容过大，超出限制")
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise FeedFetchError("页面内容过大，超出限制")
                chunks.append(chunk)
            return response.status_code, b"".join(chunks), response.headers, final_url

    try:
        if transport is None:
            return _stream(_get_shared_client())
        with httpx.Client(follow_redirects=True, max_redirects=5, transport=transport) as client:
            return _stream(client)
    except FeedFetchError:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise FeedFetchError("无法访问该链接，请检查地址或网络") from exc


def _looks_like_json_feed(raw_bytes: bytes, content_type: str) -> bool:
    ctype = (content_type or "").lower()
    if "application/feed+json" in ctype or "application/json" in ctype:
        return True
    stripped = raw_bytes.lstrip()
    return stripped.startswith(b"{") and b'"items"' in stripped[:2048]


def _parse_json_feed(raw_bytes: bytes, *, feed_url: str, now_dt: datetime) -> ParsedFeed:
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise FeedFetchError("无法解析该订阅源，请确认链接为有效的 RSS / Atom / JSON Feed") from exc

    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise FeedFetchError("无法解析该订阅源，请确认链接为有效的 RSS / Atom / JSON Feed")

    if not data.get("version") and not data.get("title"):
        raise FeedFetchError("无法解析该订阅源，请确认链接为有效的 RSS / Atom / JSON Feed")

    feed_title = str(data.get("title") or "").strip()
    site_url = _safe_abs_url(data.get("home_page_url"), feed_url)
    description = str(data.get("description") or "").strip()

    entries: list[ParsedEntry] = []
    for item in data["items"]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        item_url = _safe_abs_url(item.get("url") or item.get("external_url"), site_url or feed_url)
        canonical = canonicalize_url(item_url) if item_url else ""

        content_html = str(item.get("content_html") or "").strip()
        if not content_html:
            content_text = str(item.get("content_text") or "").strip()
            summary = str(item.get("summary") or "").strip()
            fallback_text = content_text or summary
            content_html = f"<p>{fallback_text}</p>" if fallback_text and "<" not in fallback_text else fallback_text

        author_names: list[str] = []
        authors = item.get("authors")
        if isinstance(authors, list):
            for a in authors:
                if isinstance(a, dict) and a.get("name"):
                    author_names.append(str(a["name"]).strip())
        elif isinstance(item.get("author"), dict) and item["author"].get("name"):
            author_names.append(str(item["author"]["name"]).strip())
        author = ", ".join(author_names)

        raw_date = item.get("date_published") or item.get("date_modified")
        parsed_pub = parse_iso_utc(str(raw_date) if raw_date else None)
        date_missing = parsed_pub is None
        pub_dt = parsed_pub or now_dt
        pub_iso = pub_dt.isoformat(timespec="seconds")

        raw_tags = item.get("tags")
        tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
        raw_id = str(item.get("id") or "")
        uid = _compute_entry_uid(raw_id, canonical, title, pub_iso, content_html)

        if not title and not content_html and not item_url:
            continue

        entries.append(
            ParsedEntry(
                entry_uid=uid,
                title=title or item_url or uid,
                url=item_url,
                author=author,
                content_html=content_html,
                published_at=pub_iso,
                date_missing=date_missing,
                tags=tags,
            )
        )

    return ParsedFeed(
        feed_url=feed_url,
        title=feed_title,
        site_url=site_url,
        description=description,
        entries=entries,
    )


def _extract_feedparser_content(entry: Any) -> str:
    best_html = ""
    contents = entry.get("content") or []
    if isinstance(contents, list):
        for block in contents:
            if isinstance(block, dict):
                val = str(block.get("value") or "").strip()
                if len(val) > len(best_html):
                    best_html = val
    if best_html:
        return best_html
    summary = str(entry.get("summary") or "").strip()
    if summary:
        return summary
    return str(entry.get("description") or "").strip()


def parse_feed_bytes(
    raw_bytes: bytes,
    *,
    feed_url: str,
    content_type: str = "",
    now: datetime | None = None,
) -> ParsedFeed:
    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if _looks_like_json_feed(raw_bytes, content_type):
        return _parse_json_feed(raw_bytes, feed_url=feed_url, now_dt=now_dt)

    parsed = feedparser.parse(raw_bytes, sanitize_html=False, resolve_relative_uris=False)
    feed_info = parsed.get("feed") or {}
    raw_entries = parsed.get("entries") or []

    if parsed.get("bozo") and not raw_entries and not feed_info.get("title"):
        raise FeedFetchError("无法解析该订阅源，请确认链接为有效的 RSS / Atom / JSON Feed")

    feed_title = str(feed_info.get("title") or "").strip()
    site_url = _safe_abs_url(feed_info.get("link"), feed_url)
    description = str(feed_info.get("subtitle") or feed_info.get("description") or "").strip()

    entries: list[ParsedEntry] = []
    for item in raw_entries:
        title = str(item.get("title") or "").strip()
        base_for_links = site_url or feed_url
        item_url = _safe_abs_url(item.get("link"), base_for_links)
        if not item_url:
            for lnk in item.get("links") or []:
                if isinstance(lnk, dict) and lnk.get("rel") in {None, "", "alternate"} and lnk.get("href"):
                    item_url = _safe_abs_url(lnk.get("href"), base_for_links)
                    if item_url:
                        break
        canonical = canonicalize_url(item_url) if item_url else ""
        content_html = _extract_feedparser_content(item)

        pub_dt = (
            _struct_time_to_dt(item.get("published_parsed"))
            or _struct_time_to_dt(item.get("updated_parsed"))
            or _struct_time_to_dt(item.get("created_parsed"))
        )
        date_missing = pub_dt is None
        pub_iso = (pub_dt or now_dt).isoformat(timespec="seconds")

        author = str(item.get("author") or "").strip()
        if not author and isinstance(item.get("authors"), list):
            names = [str(a.get("name") or "").strip() for a in item["authors"] if isinstance(a, dict)]
            author = ", ".join(n for n in names if n)

        tags: list[str] = []
        for t in item.get("tags") or []:
            if isinstance(t, dict):
                term = str(t.get("term") or t.get("label") or "").strip()
                if term:
                    tags.append(term)

        raw_id = str(item.get("id") or item.get("guid") or "")
        uid = _compute_entry_uid(raw_id, canonical, title, pub_iso, content_html)

        if not title and not content_html and not item_url:
            continue

        entries.append(
            ParsedEntry(
                entry_uid=uid,
                title=title or item_url or uid,
                url=item_url,
                author=author,
                content_html=content_html,
                published_at=pub_iso,
                date_missing=date_missing,
                tags=tags,
            )
        )

    return ParsedFeed(
        feed_url=feed_url,
        title=feed_title,
        site_url=site_url,
        description=description,
        entries=entries,
    )


def fetch_feed(
    feed_url: str,
    *,
    etag: str = "",
    last_modified: str = "",
    transport: httpx.BaseTransport | None = None,
    now: datetime | None = None,
    timeout_seconds: int = RSS_TIMEOUT_SECONDS,
    max_bytes: int = RSS_MAX_RESPONSE_BYTES,
    allow_private_network: bool = RSS_ALLOW_PRIVATE_NETWORK,
) -> ParsedFeed:
    headers: dict[str, str] = {
        "Accept": "application/rss+xml, application/atom+xml, application/feed+json, application/xml, text/xml;q=0.9, */*;q=0.5"
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    status, raw_bytes, resp_headers, final_url = fetch_url_bytes(
        feed_url,
        timeout_seconds=timeout_seconds,
        max_bytes=max_bytes,
        user_agent=RSS_USER_AGENT,
        headers=headers,
        transport=transport,
        allow_private_network=allow_private_network,
    )

    new_etag = resp_headers.get("etag", "").strip()
    new_last_mod = resp_headers.get("last-modified", "").strip()

    if status == 304:
        return ParsedFeed(
            feed_url=feed_url,
            title="",
            site_url="",
            description="",
            entries=[],
            etag=new_etag or etag,
            last_modified=new_last_mod or last_modified,
            not_modified=True,
        )

    content_type = resp_headers.get("content-type", "")
    parsed = parse_feed_bytes(raw_bytes, feed_url=final_url, content_type=content_type, now=now)
    return ParsedFeed(
        feed_url=feed_url,
        title=parsed.title,
        site_url=parsed.site_url,
        description=parsed.description,
        entries=parsed.entries,
        etag=new_etag,
        last_modified=new_last_mod,
        not_modified=False,
    )


def discover_feeds(
    url: str,
    *,
    transport: httpx.BaseTransport | None = None,
    timeout_seconds: int = RSS_TIMEOUT_SECONDS,
    max_bytes: int = RSS_MAX_RESPONSE_BYTES,
    allow_private_network: bool = RSS_ALLOW_PRIVATE_NETWORK,
) -> list[DiscoveredFeed]:
    _, raw_bytes, resp_headers, final_url = fetch_url_bytes(
        url,
        timeout_seconds=timeout_seconds,
        max_bytes=max_bytes,
        user_agent=RSS_USER_AGENT,
        transport=transport,
        allow_private_network=allow_private_network,
    )

    content_type = resp_headers.get("content-type", "").split(";", 1)[0].strip().lower()
    sniff_start = raw_bytes.lstrip()[:256].lower()

    might_be_feed = (
        content_type in _FEED_MIME_TYPES
        or sniff_start.startswith(b"<?xml")
        or b"<rss" in sniff_start
        or b"<feed" in sniff_start
        or b"<rdf:rdf" in sniff_start
        or _looks_like_json_feed(raw_bytes, content_type)
    )
    if might_be_feed:
        try:
            parsed = parse_feed_bytes(raw_bytes, feed_url=final_url, content_type=content_type)
            norm_url = normalize_http_url(final_url)
            return [DiscoveredFeed(url=norm_url, title=parsed.title, feed_type="feed")]
        except FeedFetchError:
            pass

    html_text = decode_html_bytes(raw_bytes, resp_headers.get("content-type", ""))
    if not html_text.strip():
        return []
    try:
        doc = lxml.html.fromstring(html_text)
    except Exception:
        return []

    candidates: list[DiscoveredFeed] = []
    seen: set[str] = set()
    for link in doc.xpath("//link[@rel and @href and @type]"):
        rel = (link.get("rel") or "").lower().split()
        if "alternate" not in rel:
            continue
        mime = (link.get("type") or "").split(";", 1)[0].strip().lower()
        feed_type = _DISCOVERY_MIME_TYPES.get(mime)
        if not feed_type:
            continue
        abs_url = _safe_abs_url(link.get("href"), final_url)
        if not abs_url or abs_url in seen:
            continue
        seen.add(abs_url)
        candidates.append(
            DiscoveredFeed(url=abs_url, title=(link.get("title") or "").strip(), feed_type=feed_type)
        )
    return candidates

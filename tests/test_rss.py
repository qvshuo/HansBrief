from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from hansbrief.rss import FeedFetchError, discover_feeds, fetch_feed, parse_feed_bytes
from hansbrief.text_utils import normalize_http_url


def test_normalize_percent_encoded_idn() -> None:
    norm = normalize_http_url("https://%E3%83%9E%E3%83%AA%E3%82%A6%E3%82%B9.com/index.xml")
    assert norm == "https://xn--gckvb8fzb.com/index.xml"
    assert normalize_http_url("https://example.com:443/feed") == "https://example.com/feed"
    assert normalize_http_url("http://rsshub:1200/test") == "http://rsshub:1200/test"

    with pytest.raises(ValueError, match="端口"):
        normalize_http_url("https://example.com:bad")
    with pytest.raises(ValueError):
        normalize_http_url("javascript:alert(1)")
    with pytest.raises(ValueError):
        normalize_http_url("ftp://example.com/feed")


def test_parse_rss_atom_json_feed_and_relative_links() -> None:
    now = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)

    rss_bytes = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
      <channel>
        <title>Sample RSS</title>
        <link>https://blog.example/</link>
        <description>Desc</description>
        <item>
          <guid>item-1</guid>
          <title>Hello RSS</title>
          <link>/posts/hello-rss</link>
          <pubDate>Mon, 14 Dec 2026 08:30:00 GMT</pubDate>
          <description>Short summary</description>
          <content:encoded><![CDATA[<p>Full encoded HTML body here.</p>]]></content:encoded>
        </item>
      </channel>
    </rss>"""
    parsed_rss = parse_feed_bytes(rss_bytes, feed_url="https://blog.example/rss.xml", now=now)
    assert parsed_rss.title == "Sample RSS"
    assert parsed_rss.entries[0].url == "https://blog.example/posts/hello-rss"
    assert "Full encoded HTML body" in parsed_rss.entries[0].content_html
    assert parsed_rss.entries[0].published_at == "2026-12-14T08:30:00+00:00"

    atom_bytes = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>Sample Atom</title>
      <link href="https://atom.example/" rel="alternate"/>
      <entry>
        <id>urn:uuid:atom-1</id>
        <title>Hello Atom</title>
        <link href="/entries/1" rel="alternate"/>
        <updated>2026-12-14T09:00:00Z</updated>
        <content type="html">&lt;p&gt;Atom content&lt;/p&gt;</content>
      </entry>
    </feed>"""
    parsed_atom = parse_feed_bytes(atom_bytes, feed_url="https://atom.example/atom.xml", now=now)
    assert parsed_atom.title == "Sample Atom"
    assert parsed_atom.entries[0].entry_uid == "urn:uuid:atom-1"
    assert parsed_atom.entries[0].url == "https://atom.example/entries/1"

    jf_bytes = json.dumps(
        {
            "version": "https://jsonfeed.org/version/1.1",
            "title": "Sample JSON Feed",
            "home_page_url": "https://jf.example/",
            "items": [
                {
                    "id": "jf-1",
                    "url": "/p/1",
                    "title": "JSON Post",
                    "content_html": "<p>JSON Feed HTML</p>",
                    "date_published": "2026-12-14T11:00:00Z",
                }
            ],
        }
    ).encode("utf-8")
    parsed_jf = parse_feed_bytes(
        jf_bytes, feed_url="https://jf.example/feed.json", content_type="application/feed+json", now=now
    )
    assert parsed_jf.title == "Sample JSON Feed"
    assert parsed_jf.entries[0].url == "https://jf.example/p/1"

    jf_text_bytes = json.dumps(
        {
            "version": "https://jsonfeed.org/version/1.1",
            "title": "Text JSON Feed",
            "items": [
                {
                    "id": "jf-text-1",
                    "url": "https://jf.example/p/2",
                    "title": "Escaped Text",
                    "content_text": "Use std::vector<int> when a < b.",
                }
            ],
        }
    ).encode("utf-8")
    parsed_text_jf = parse_feed_bytes(
        jf_text_bytes, feed_url="https://jf.example/text.json", content_type="application/feed+json", now=now
    )
    assert parsed_text_jf.entries[0].content_html == "<p>Use std::vector&lt;int&gt; when a &lt; b.</p>"


def test_fetch_conditional_304_max_bytes_and_autodiscover() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/304":
            assert request.headers.get("If-None-Match") == '"v1"'
            return httpx.Response(304, headers={"ETag": '"v1"'})
        if request.url.path == "/huge":
            return httpx.Response(200, content=b"x" * 70000)
        if request.url.path == "/site":
            html = """<!doctype html><html><head>
              <link rel="alternate" type="application/rss+xml" title="Site RSS" href="/rss.xml" />
              <link rel="alternate" type="application/atom+xml" title="Site Atom" href="/atom.xml" />
            </head><body>Home</body></html>"""
            return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    res_304 = fetch_feed("https://example.test/304", etag='"v1"', transport=transport, max_bytes=65536)
    assert res_304.not_modified is True

    with pytest.raises(FeedFetchError, match="超出限制"):
        fetch_feed("https://example.test/huge", transport=transport, max_bytes=65536)

    discovered = discover_feeds("https://example.test/site", transport=transport, max_bytes=65536)
    assert len(discovered) == 2
    assert discovered[0].url == "https://example.test/rss.xml"
    assert discovered[0].feed_type == "rss"
    assert discovered[1].url == "https://example.test/atom.xml"
    assert discovered[1].feed_type == "atom"


def test_html_is_not_an_empty_feed():
    url = "https://example.org/rss"
    with pytest.raises(FeedFetchError):
        parse_feed_bytes(b"<html><title>Login</title><body>Log in</body></html>", feed_url=url)
    empty = b'<rss version="2.0"><channel><title>Empty</title></channel></rss>'
    assert parse_feed_bytes(empty, feed_url=url).entries == []


def test_undated_title_only_uid_is_stable():
    rss = b'<rss version="2.0"><channel><item><title>A</title></item></channel></rss>'
    first, second = [
        parse_feed_bytes(rss, feed_url="https://example.org/rss", now=datetime(2026, 1, day, tzinfo=timezone.utc)).entries[0]
        for day in (1, 2)
    ]
    assert first.published_at != second.published_at
    assert first.entry_uid == second.entry_uid


def test_sanitized_blocks_preserve_boundaries_and_literal_markup():
    from hansbrief.text_utils import html_to_text, sanitize_html, split_html_blocks

    safe = sanitize_html("<div>First</div><section>Second</section>")
    assert html_to_text(safe).split() == ["First", "Second"]
    assert split_html_blocks("&lt;a&gt;<p>B</p>&lt;c&gt;") == ["&lt;a&gt;", "<p>B</p>", "&lt;c&gt;"]

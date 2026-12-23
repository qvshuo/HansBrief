from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

from hansbrief.db import Database, utc_now_iso
from hansbrief.text_utils import normalize_http_url

_HANSBRIEF_NS = "https://hansbrief.local/opml"
_TRUTHY = {"true", "1", "yes"}
_FALSY = {"false", "0", "no"}


@dataclass(frozen=True)
class OPMLFeedItem:
    feed_url: str
    title: str = ""
    site_url: str = ""
    description: str = ""
    fetch_fulltext: bool | None = None
    enabled: bool | None = None


def _local_attrs(elem: ET.Element) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, val in elem.attrib.items():
        local = key.rsplit("}", 1)[-1].lower()
        out[local] = (val or "").strip()
    return out


def _parse_bool(raw: str | None) -> bool | None:
    if not raw:
        return None
    low = raw.strip().lower()
    if low in _TRUTHY:
        return True
    if low in _FALSY:
        return False
    return None


def parse_opml(xml_content: bytes | str) -> tuple[list[OPMLFeedItem], list[str]]:
    try:
        raw_bytes = xml_content.encode("utf-8") if isinstance(xml_content, str) else xml_content
        root = ET.fromstring(raw_bytes)
    except ET.ParseError as exc:
        raise ValueError("无法解析 OPML 文件，请检查格式是否正确") from exc

    body = next((c for c in root if c.tag.rsplit("}", 1)[-1].lower() == "body"), None)
    if body is None:
        raise ValueError("OPML 文件格式不正确")

    items: list[OPMLFeedItem] = []
    errors: list[str] = []

    def _walk(node: ET.Element) -> None:
        for child in node:
            if child.tag.rsplit("}", 1)[-1].lower() != "outline":
                continue
            attrs = _local_attrs(child)
            raw_xml_url = attrs.get("xmlurl", "")
            label = attrs.get("title") or attrs.get("text") or ""

            if raw_xml_url:
                try:
                    feed_url = normalize_http_url(raw_xml_url)
                except ValueError as exc:
                    errors.append(f"{label or raw_xml_url}: {exc}")
                    continue

                site_url = ""
                raw_html_url = attrs.get("htmlurl", "")
                if raw_html_url:
                    try:
                        site_url = normalize_http_url(raw_html_url)
                    except ValueError:
                        site_url = ""

                fetch_fulltext = _parse_bool(attrs.get("fetchfulltext") or attrs.get("crawler"))
                items.append(
                    OPMLFeedItem(
                        feed_url=feed_url,
                        title=label,
                        site_url=site_url,
                        description=attrs.get("description", ""),
                        fetch_fulltext=fetch_fulltext,
                        enabled=_parse_bool(attrs.get("enabled")),
                    )
                )
            else:
                _walk(child)

    _walk(body)
    return items, errors


def import_opml(db: Database, xml_content: bytes | str) -> dict[str, Any]:
    items, errors = parse_opml(xml_content)
    now_iso = utc_now_iso()
    added = 0
    updated = 0
    skipped = 0

    with db.transaction() as conn:
        for item in items:
            existing = conn.execute(
                "SELECT * FROM feeds WHERE feed_url = ?", (item.feed_url,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO feeds (
                        feed_url, title, site_url, description,
                        fetch_fulltext, enabled, created_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.feed_url,
                        item.title,
                        item.site_url,
                        item.description,
                        1 if item.fetch_fulltext else 0,
                        1 if (item.enabled is None or item.enabled) else 0,
                        now_iso,
                        now_iso,
                    ),
                )
                added += 1
            else:
                new_title = existing["title"] or item.title
                new_site = existing["site_url"] or item.site_url
                new_desc = existing["description"] or item.description
                new_ft = (
                    (1 if item.fetch_fulltext else 0)
                    if item.fetch_fulltext is not None
                    else int(existing["fetch_fulltext"])
                )
                new_enabled = (
                    (1 if item.enabled else 0)
                    if item.enabled is not None
                    else int(existing["enabled"])
                )

                changed = any(
                    [
                        new_title != existing["title"],
                        new_site != existing["site_url"],
                        new_desc != existing["description"],
                        new_ft != int(existing["fetch_fulltext"]),
                        new_enabled != int(existing["enabled"]),
                    ]
                )
                if changed:
                    conn.execute(
                        """
                        UPDATE feeds
                        SET title = ?, site_url = ?, description = ?,
                            fetch_fulltext = ?, enabled = ?, last_seen_at = ?
                        WHERE feed_id = ?
                        """,
                        (
                            new_title,
                            new_site,
                            new_desc,
                            new_ft,
                            new_enabled,
                            now_iso,
                            existing["feed_id"],
                        ),
                    )
                    updated += 1
                else:
                    skipped += 1

    return {
        "total": len(items) + len(errors),
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "invalid": len(errors),
        "errors": errors,
    }


def export_opml(db: Database, *, title: str = "HansBrief Subscriptions") -> str:
    with db.read() as conn:
        rows = conn.execute(
            """
            SELECT feed_url, title, site_url, description, fetch_fulltext, enabled
            FROM feeds
            ORDER BY title ASC, feed_id ASC
            """
        ).fetchall()

    root = ET.Element("opml", {"version": "2.0", "xmlns:hansbrief": _HANSBRIEF_NS})
    head = ET.SubElement(root, "head")
    title_el = ET.SubElement(head, "title")
    title_el.text = title
    date_el = ET.SubElement(head, "dateCreated")
    date_el.text = utc_now_iso()
    body = ET.SubElement(root, "body")

    for row in rows:
        label = (row["title"] or row["feed_url"]).strip()
        attrs = {
            "type": "rss",
            "text": label,
            "title": label,
            "xmlUrl": row["feed_url"],
            "hansbrief:fetchFulltext": "true" if row["fetch_fulltext"] else "false",
            "hansbrief:enabled": "true" if row["enabled"] else "false",
        }
        if row["site_url"]:
            attrs["htmlUrl"] = row["site_url"]
        if row["description"]:
            attrs["description"] = row["description"]
        ET.SubElement(body, "outline", attrs)

    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"

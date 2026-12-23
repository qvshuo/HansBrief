from __future__ import annotations

import hashlib
import html
import ipaddress
import re
import socket
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse, urlunparse

import lxml.html
from opencc_pyo3 import OpenCC

_TRACKING_QUERY_KEYS = {
    "fbclid",
    "gclid",
    "igshid",
    "mc_cid",
    "mc_eid",
    "mkt_tok",
    "ref",
    "ref_src",
    "source",
    "spm",
    "yclid",
}

_BLOCK_TAGS = {
    "article",
    "blockquote",
    "br",
    "dd",
    "div",
    "dl",
    "dt",
    "figcaption",
    "figure",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "li",
    "p",
    "pre",
    "section",
    "tr",
}

_SAFE_HTML_TAGS = {
    "a",
    "b",
    "blockquote",
    "br",
    "code",
    "em",
    "figcaption",
    "figure",
    "h1",
    "h2",
    "h3",
    "h4",
    "hr",
    "i",
    "img",
    "li",
    "ol",
    "p",
    "pre",
    "strong",
    "table",
    "tbody",
    "td",
    "th",
    "thead",
    "tr",
    "ul",
}
_VOID_TAGS = {"br", "hr", "img"}
_DROP_CONTENT_TAGS = {"script", "style", "noscript", "svg", "iframe", "object", "embed", "form"}


_RE_LINE_WS = re.compile(r"[ \t\r\f\v]+")
_RE_WS = re.compile(r"\s+")
_RE_TAG = re.compile(r"<[^>]+>")
_RE_URL = re.compile(r"https?://\S+")
_RE_PARA_SPLIT = re.compile(r"\n{2,}")
_RE_LATIN_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-+#]*")
_RE_CJK_RUN = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]+")
_RE_SEARCH_TERM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-+#]*|[\u4e00-\u9fff\u3400-\u4dbf]+")


def parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


_WEEKDAYS_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def format_local_date(val: str | None, tz: Any, *, with_weekday: bool = True) -> str:
    if not val:
        return ""
    if len(val) == 10 and val[4] == "-" and val[7] == "-":
        dt = parse_iso_utc(f"{val}T00:00:00Z")
    else:
        dt = parse_iso_utc(val)
    if not dt:
        return val
    local = dt.astimezone(tz)
    base = f"{local.year}年{local.month}月{local.day}日"
    return f"{base} {_WEEKDAYS_ZH[local.weekday()]}" if with_weekday else base


def format_local_dt(val: str | None, tz: Any) -> str:
    if not val:
        return ""
    dt = parse_iso_utc(val)
    if not dt:
        return val[:16].replace("T", " ")
    local = dt.astimezone(tz)
    return f"{local.year}年{local.month}月{local.day}日 {local.strftime('%H:%M')}"


_IMG_LAZY_ATTRS = ("data-src", "data-original", "data-lazy-src", "data-actualsrc")
_OPENCC_T2S = OpenCC("t2s")
_OPENCC_S2T = OpenCC("s2t")


def _is_safe_http_url(url: str) -> bool:
    raw = (url or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw)
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _resolve_http_url(raw: str, base_url: str = "") -> str:
    candidate = (raw or "").strip()
    if not candidate:
        return ""
    low = candidate.lower()
    if low.startswith("data:") or low.startswith("javascript:") or low.startswith("vbscript:"):
        return ""
    resolved = urljoin(base_url, candidate) if base_url else candidate
    return resolved if _is_safe_http_url(resolved) else ""


def _pick_img_src(attr_map: dict[str, str], base_url: str = "") -> str:
    for key in _IMG_LAZY_ATTRS:
        resolved = _resolve_http_url(attr_map.get(key, ""), base_url)
        if resolved:
            return resolved
    direct = _resolve_http_url(attr_map.get("src", ""), base_url)
    if direct:
        return direct
    for key in ("data-srcset", "srcset"):
        raw_srcset = attr_map.get(key, "").strip()
        if not raw_srcset:
            continue
        for entry in raw_srcset.split(","):
            tokens = entry.strip().split()
            if not tokens:
                continue
            resolved = _resolve_http_url(tokens[0], base_url)
            if resolved:
                return resolved
    return ""


def _extract_text_lxml(raw_html: str) -> str:
    root = lxml.html.fragment_fromstring(raw_html, create_parent="div")
    for elem in list(root.iter()):
        tag = elem.tag
        if not isinstance(tag, str):
            continue
        lower = tag.lower()
        if lower in _DROP_CONTENT_TAGS:
            elem.drop_tree()
        elif lower == "li":
            elem.text = f"\n- {elem.text or ''}"
            elem.tail = f"\n{elem.tail or ''}"
        elif lower in _BLOCK_TAGS:
            elem.text = f"\n{elem.text or ''}"
            elem.tail = f"\n{elem.tail or ''}"
    raw = root.text_content()
    lines = [_RE_LINE_WS.sub(" ", line).strip() for line in raw.splitlines()]
    compacted: list[str] = []
    blank_run = 0
    for line in lines:
        if not line:
            blank_run += 1
            if blank_run <= 1 and compacted:
                compacted.append("")
        else:
            blank_run = 0
            compacted.append(line)
    return "\n".join(compacted).strip()


def html_to_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    if "<" not in raw_html and "&" not in raw_html:
        return _RE_LINE_WS.sub(" ", raw_html).strip()
    try:
        text = _extract_text_lxml(raw_html)
        if text:
            return text
    except Exception:
        pass
    fallback = _RE_TAG.sub(" ", raw_html)
    return _RE_WS.sub(" ", html.unescape(fallback)).strip()


class _HTMLSanitizer(HTMLParser):
    def __init__(self, *, base_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._drop_depth = 0
        self._base_url = (base_url or "").strip()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _DROP_CONTENT_TAGS:
            self._drop_depth += 1
            return
        if self._drop_depth or lower not in _SAFE_HTML_TAGS:
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        safe_attrs: list[str] = []
        if lower == "a":
            href = _resolve_http_url(attr_map.get("href", ""), self._base_url)
            if href:
                safe_attrs.extend(
                    (f'href="{html.escape(href, quote=True)}"', 'target="_blank"', 'rel="noopener noreferrer"')
                )
        elif lower == "img":
            src = _pick_img_src(attr_map, self._base_url)
            if not src:
                return
            safe_attrs.append(f'src="{html.escape(src, quote=True)}"')
            alt = attr_map.get("alt", "").strip()
            if alt:
                safe_attrs.append(f'alt="{html.escape(alt, quote=True)}"')
            safe_attrs.extend(('loading="lazy"', 'referrerpolicy="no-referrer"'))
        attr_str = (" " + " ".join(safe_attrs)) if safe_attrs else ""
        self._out.append(f"<{lower}{attr_str} />" if lower in _VOID_TAGS else f"<{lower}{attr_str}>")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _DROP_CONTENT_TAGS:
            if self._drop_depth > 0:
                self._drop_depth -= 1
            return
        if self._drop_depth or lower not in _SAFE_HTML_TAGS or lower in _VOID_TAGS:
            return
        self._out.append(f"</{lower}>")

    def handle_data(self, data: str) -> None:
        if not self._drop_depth:
            self._out.append(html.escape(data, quote=False))

    def get_html(self) -> str:
        return "".join(self._out).strip()


def sanitize_html(raw_html: str, *, base_url: str = "") -> str:
    if not raw_html:
        return ""
    parser = _HTMLSanitizer(base_url=base_url)
    parser.feed(raw_html)
    parser.close()
    return parser.get_html()


def split_html_blocks(safe_html: str) -> list[str]:
    if not safe_html or not safe_html.strip():
        return []
    root = lxml.html.fragment_fromstring(safe_html, create_parent="div")
    blocks: list[str] = []
    if root.text and root.text.strip():
        blocks.append(root.text.strip())
    for child in root:
        if isinstance(child.tag, str):
            chunk = lxml.html.tostring(child, encoding="unicode", with_tail=False).strip()
            if chunk:
                blocks.append(chunk)
        if child.tail and child.tail.strip():
            blocks.append(child.tail.strip())
    return blocks


class _BlockedHostError(ValueError):
    pass


def normalize_http_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        raise ValueError("请输入链接")
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("链接格式不正确，需以 http:// 或 https:// 开头")

    decoded_host = unquote(parsed.hostname).strip().rstrip(".")
    if not decoded_host:
        raise ValueError("链接域名格式不正确")
    try:
        ascii_host = decoded_host.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError("链接域名格式不正确") from exc

    if ":" in ascii_host and not ascii_host.startswith("["):
        host_part = f"[{ascii_host}]"
    else:
        host_part = ascii_host

    port = parsed.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = f"{host_part}:{port}" if port is not None else host_part

    return urlunparse((scheme, netloc, parsed.path or "/", parsed.params, parsed.query, parsed.fragment))


def validate_fetch_url(url: str, *, allow_private_network: bool = True) -> str:
    normalized = normalize_http_url(url)
    if allow_private_network:
        return normalized

    parsed = urlparse(normalized)
    host = (parsed.hostname or "").lower()
    if host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
        raise _BlockedHostError("不允许访问内网或本地地址")

    def _check_ip(addr: str) -> None:
        ip = ipaddress.ip_address(addr)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise _BlockedHostError("不允许访问内网或本地地址")

    try:
        _check_ip(host)
        return normalized
    except _BlockedHostError:
        raise
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror:
        return normalized

    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            _check_ip(str(sockaddr[0]))

    return normalized


def canonicalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return raw
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]

    filtered_qs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_QUERY_KEYS
    ]
    filtered_qs.sort()
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"

    return urlunparse((scheme, netloc, path, "", urlencode(filtered_qs), ""))


def compute_content_hash(title: str, plain_text: str) -> str:
    norm_title = _RE_WS.sub(" ", (title or "").strip().lower())
    norm_body = _RE_WS.sub(" ", (plain_text or "").strip().lower())
    return hashlib.sha256(f"{norm_title}\n{norm_body}".encode("utf-8")).hexdigest()


def is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF


def _is_kana_or_hangul(ch: str) -> bool:
    code = ord(ch)
    return 0x3040 <= code <= 0x30FF or 0xAC00 <= code <= 0xD7AF


def _classify_text_language(text: str, *, is_title: bool) -> str:
    if not text:
        return "other"
    plain = _RE_TAG.sub("", text)
    plain = _RE_URL.sub("", plain)
    plain = _RE_WS.sub("", plain)
    if not plain:
        return "other"
    if len(plain) > 600:
        plain = plain[:350] + plain[-250:]
    if sum(1 for ch in plain if _is_kana_or_hangul(ch)) >= (2 if is_title else 5):
        return "other"
    cjk_only = "".join(ch for ch in plain if is_cjk_char(ch))
    cjk_count = len(cjk_only)
    ratio = cjk_count / len(plain)
    if (is_title and (cjk_count < 2 or ratio < 0.15)) or (not is_title and (cjk_count < 10 or ratio < 0.08)):
        return "other"
    to_simp = sum(1 for a, b in zip(cjk_only, _OPENCC_T2S.convert(cjk_only)) if a != b)
    to_trad = sum(1 for a, b in zip(cjk_only, _OPENCC_S2T.convert(cjk_only)) if a != b)
    if to_simp > to_trad and to_simp >= (1 if is_title else 2):
        return "zh-Hant"
    return "zh"


def is_simplified_chinese_text(text: str, is_title: bool = False) -> bool:
    return _classify_text_language(text, is_title=is_title) == "zh"


def detect_language(title: str, plain_text: str) -> str:
    body_lang = _classify_text_language(plain_text, is_title=False)
    title_lang = _classify_text_language(title, is_title=True)
    if body_lang == "zh-Hant" or title_lang == "zh-Hant":
        return "zh-Hant"
    if body_lang == "zh":
        return "zh"
    if not (plain_text or "").strip() and title_lang == "zh":
        return "zh"
    if len((plain_text or "").strip()) < 40 and title_lang == "zh":
        return "zh"
    return "other"


def prepare_analysis_text(plain_text: str, max_chars: int) -> tuple[str, bool]:
    text = (plain_text or "").strip()
    if not text or max_chars <= 0 or len(text) <= max_chars:
        return text, False
    sep = "\n\n[... 中段已节选 ...]\n\n"
    budget = max(0, max_chars - len(sep))
    head_len = int(budget * 0.65)
    tail_len = budget - head_len
    head = text[:head_len].rstrip()
    tail = text[-tail_len:].lstrip() if tail_len > 0 else ""
    return (f"{head}{sep}{tail}" if tail else head)[:max_chars], True


def split_into_chunks(text: str, chunk_size: int = 3800) -> list[str]:
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= chunk_size:
        return [cleaned]

    paragraphs = [p.strip() for p in _RE_PARA_SPLIT.split(cleaned) if p.strip()]
    if len(paragraphs) <= 1:
        paragraphs = [p.strip() for p in cleaned.splitlines() if p.strip()]

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for para in paragraphs:
        if len(para) > chunk_size:
            if current:
                chunks.append("\n\n".join(current))
                current = []
                current_len = 0
            for start in range(0, len(para), chunk_size):
                chunks.append(para[start : start + chunk_size])
            continue

        sep = 2 if current else 0
        if current_len + sep + len(para) > chunk_size:
            chunks.append("\n\n".join(current))
            current = [para]
            current_len = len(para)
        else:
            current.append(para)
            current_len += sep + len(para)

    if current:
        chunks.append("\n\n".join(current))
    return chunks


def tokenize_for_search(text: str) -> str:
    if not text:
        return ""
    tokens: list[str] = [w.lower() for w in _RE_LATIN_WORD.findall(text)]
    for run in _RE_CJK_RUN.findall(text):
        tokens.extend(run)
        if len(run) > 1:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return " ".join(dict.fromkeys(tokens))


def build_fts_query(query: str) -> str:
    cleaned = (query or "").strip()
    if not cleaned:
        return ""

    clauses: list[str] = []
    for word in _RE_LATIN_WORD.findall(cleaned):
        safe = word.lower().replace('"', "")
        if safe:
            clauses.append(f'"{safe}"')

    for run in _RE_CJK_RUN.findall(cleaned):
        if len(run) == 1:
            clauses.append(f'"{run}"')
        else:
            bigrams = [f'"{run[i : i + 2]}"' for i in range(len(run) - 1)]
            clauses.append("(" + " AND ".join(bigrams) + ")")

    return " AND ".join(clauses)


def build_highlight_snippet(text: str, query: str, max_len: int = 220) -> str:
    clean = _RE_WS.sub(" ", (text or "").strip())
    if not clean:
        return ""

    terms = sorted((t for t in _RE_SEARCH_TERM.findall(query) if t.strip()), key=len, reverse=True)

    match_pos = -1
    if terms:
        pattern = re.compile("|".join(re.escape(t) for t in terms), re.IGNORECASE)
        m = pattern.search(clean)
        if m:
            match_pos = m.start()
    else:
        pattern = None

    if match_pos == -1 or len(clean) <= max_len:
        excerpt = clean[:max_len] + ("…" if len(clean) > max_len else "")
    else:
        start = max(0, match_pos - max_len // 3)
        end = min(len(clean), start + max_len)
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(clean) else ""
        excerpt = prefix + clean[start:end].strip() + suffix

    escaped = html.escape(excerpt, quote=False)
    if not pattern:
        return escaped

    escaped_terms = [re.escape(html.escape(t, quote=False)) for t in terms]
    highlight_re = re.compile("|".join(escaped_terms), re.IGNORECASE)
    return highlight_re.sub(lambda m: f"<mark>{m.group(0)}</mark>", escaped)

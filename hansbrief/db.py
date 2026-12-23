from __future__ import annotations

import json
import queue
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from hansbrief.text_utils import build_fts_query, tokenize_for_search

_SCHEMA_VERSION = 1


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SCHEMA_TABLE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS sync_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        last_sync_at TEXT
    )
    """,
    "INSERT OR IGNORE INTO sync_state (id) VALUES (1)",
    """
    CREATE TABLE IF NOT EXISTS feeds (
        feed_id INTEGER PRIMARY KEY AUTOINCREMENT,
        feed_url TEXT NOT NULL UNIQUE,
        title TEXT NOT NULL DEFAULT '',
        site_url TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '',
        fetch_fulltext INTEGER NOT NULL DEFAULT 0,
        enabled INTEGER NOT NULL DEFAULT 1,
        etag TEXT NOT NULL DEFAULT '',
        last_modified TEXT NOT NULL DEFAULT '',
        last_checked_at TEXT,
        next_check_at TEXT,
        consecutive_errors INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS editions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        edition_no INTEGER NOT NULL UNIQUE,
        title TEXT NOT NULL DEFAULT '',
        lead TEXT NOT NULL DEFAULT '',
        snapshot_json TEXT NOT NULL,
        item_count INTEGER NOT NULL DEFAULT 0,
        estimated_minutes INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        feed_id INTEGER NOT NULL REFERENCES feeds(feed_id) ON DELETE CASCADE,
        entry_uid TEXT NOT NULL,
        feed_title TEXT NOT NULL DEFAULT '',
        author TEXT NOT NULL DEFAULT '',
        url TEXT NOT NULL DEFAULT '',
        canonical_url TEXT NOT NULL DEFAULT '',
        raw_title TEXT NOT NULL DEFAULT '',
        raw_content_html TEXT NOT NULL DEFAULT '',
        plain_text TEXT NOT NULL DEFAULT '',
        content_hash TEXT NOT NULL DEFAULT '',
        language TEXT NOT NULL DEFAULT 'unknown',
        fulltext_status TEXT NOT NULL DEFAULT 'none',
        zh_title TEXT NOT NULL DEFAULT '',
        zh_full_translation TEXT NOT NULL DEFAULT '',
        briefed_edition_id INTEGER REFERENCES editions(id) ON DELETE SET NULL,
        status TEXT NOT NULL DEFAULT 'inbox' CHECK (status IN ('inbox', 'briefed', 'archived')),
        published_at TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        raw_meta_json TEXT NOT NULL DEFAULT '{}',
        UNIQUE(feed_id, entry_uid)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS seen_uids (
        feed_id INTEGER NOT NULL REFERENCES feeds(feed_id) ON DELETE CASCADE,
        entry_uid TEXT NOT NULL,
        seen_at TEXT NOT NULL,
        PRIMARY KEY (feed_id, entry_uid)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS llm_cache (
        cache_key TEXT PRIMARY KEY,
        task_name TEXT NOT NULL,
        model TEXT NOT NULL,
        prompt_version TEXT NOT NULL,
        response_text TEXT NOT NULL,
        parsed_json TEXT,
        prompt_tokens INTEGER,
        completion_tokens INTEGER,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(
        doc_type UNINDEXED,
        doc_id UNINDEXED,
        title_tokens,
        body_tokens,
        meta_tokens,
        tokenize='unicode61'
    )
    """,
)

SCHEMA_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_feeds_next_check ON feeds(enabled, next_check_at)",
    "CREATE INDEX IF NOT EXISTS idx_editions_no ON editions(edition_no DESC)",
    "CREATE INDEX IF NOT EXISTS idx_entries_status_pub ON entries(status, published_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_entries_published ON entries(published_at DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_entries_untranslated ON entries(published_at DESC, id DESC) WHERE language != 'zh' AND zh_full_translation = '' AND plain_text != ''",
    "CREATE INDEX IF NOT EXISTS idx_entries_canonical_url ON entries(canonical_url)",
    "CREATE INDEX IF NOT EXISTS idx_entries_content_hash ON entries(content_hash)",
    "CREATE INDEX IF NOT EXISTS idx_entries_feed_id ON entries(feed_id)",
    "CREATE INDEX IF NOT EXISTS idx_llm_cache_created_at ON llm_cache(created_at)",
)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _drop_columns(conn: sqlite3.Connection, table: str, cols: tuple[str, ...]) -> None:
    existing = _table_columns(conn, table)
    for col in cols:
        if col in existing:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {col}")


def _migrate_legacy_schema(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TABLE IF EXISTS schema_migrations")

    entry_cols = _table_columns(conn, "entries")
    if "status" not in entry_cols:
        conn.execute("DROP INDEX IF EXISTS idx_entries_pool")
        conn.execute("ALTER TABLE entries ADD COLUMN status TEXT NOT NULL DEFAULT 'inbox'")
        if "discarded" in entry_cols:
            conn.execute(
                """
                INSERT OR IGNORE INTO seen_uids (feed_id, entry_uid, seen_at)
                SELECT feed_id, entry_uid, fetched_at
                FROM entries
                WHERE briefed_edition_id IS NULL
                  AND discarded = 1
                  AND raw_meta_json LIKE '%"skip_reason"%'
                """
            )
            conn.execute(
                """
                DELETE FROM search_index
                WHERE doc_type = 'entry'
                  AND doc_id IN (
                      SELECT CAST(id AS TEXT)
                      FROM entries
                      WHERE briefed_edition_id IS NULL
                        AND discarded = 1
                        AND raw_meta_json LIKE '%"skip_reason"%'
                  )
                """
            )
            conn.execute(
                """
                DELETE FROM entries
                WHERE briefed_edition_id IS NULL
                  AND discarded = 1
                  AND raw_meta_json LIKE '%"skip_reason"%'
                """
            )
            conn.execute(
                "UPDATE entries SET status = 'briefed' WHERE briefed_edition_id IS NOT NULL"
            )
            conn.execute(
                """
                UPDATE entries
                SET status = 'archived'
                WHERE briefed_edition_id IS NULL AND discarded = 1
                """
            )

    entry_cols = _table_columns(conn, "entries")
    if "zh_full_translation_source" in entry_cols:
        conn.execute(
            """
            UPDATE entries
            SET zh_full_translation = ''
            WHERE zh_full_translation_source = 'original_zh'
            """
        )
        conn.execute("ALTER TABLE entries DROP COLUMN zh_full_translation_source")
    if "discarded" in entry_cols:
        conn.execute("DROP INDEX IF EXISTS idx_entries_pool")
        conn.execute("ALTER TABLE entries DROP COLUMN discarded")

    _drop_columns(conn, "entries", ("feed_site_url", "fulltext_fetched_at"))
    feed_cols = _table_columns(conn, "feeds")
    if "fetch_fulltext" not in feed_cols:
        conn.execute(
            "ALTER TABLE feeds ADD COLUMN fetch_fulltext INTEGER NOT NULL DEFAULT 0"
        )
    _drop_columns(conn, "feeds", ("weight", "category", "total_entries", "selected_entries"))
    _drop_columns(conn, "editions", ("published_date", "pool_count"))
    _drop_columns(
        conn,
        "sync_state",
        ("last_feeds_checked", "last_feeds_failed", "last_inserted", "last_error", "updated_at"),
    )
    idx_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_entries_untranslated'"
    ).fetchone()
    if idx_row and idx_row[0] and "plain_text" not in idx_row[0]:
        conn.execute("DROP INDEX idx_entries_untranslated")


class Database:
    def __init__(self, db_path: Path) -> None:
        self.path = Path(db_path)
        self._write_lock = threading.RLock()
        self._write_conn: sqlite3.Connection | None = None
        self._read_pool: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue(maxsize=16)
        self._closed = False

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-16000;")
        return conn

    def _get_write_conn(self) -> sqlite3.Connection:
        if self._write_conn is None:
            self._write_conn = self._open()
        return self._write_conn

    def _borrow_read_conn(self) -> sqlite3.Connection:
        try:
            return self._read_pool.get_nowait()
        except queue.Empty:
            return self._open()

    def _return_read_conn(self, conn: sqlite3.Connection, *, broken: bool = False) -> None:
        if broken or self._closed:
            try:
                conn.close()
            except Exception:
                pass
            return
        if conn.in_transaction:
            try:
                conn.rollback()
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                return
        try:
            self._read_pool.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        self._closed = True
        with self._write_lock:
            if self._write_conn is not None:
                try:
                    self._write_conn.close()
                finally:
                    self._write_conn = None
        while True:
            try:
                conn = self._read_pool.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except Exception:
                pass

    def initialize(self) -> None:
        with self.transaction() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version >= _SCHEMA_VERSION:
                return
            has_existing_entries = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'entries'"
                ).fetchone()
                is not None
            )
            for stmt in SCHEMA_TABLE_STATEMENTS:
                conn.execute(stmt)
            if has_existing_entries:
                _migrate_legacy_schema(conn)
            for stmt in SCHEMA_INDEX_STATEMENTS:
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._borrow_read_conn()
        broken = False
        try:
            yield conn
        except Exception:
            broken = True
            raise
        finally:
            self._return_read_conn(conn, broken=broken)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            conn = self._get_write_conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def backup_to(self, dest_path: Path) -> Path:
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._write_lock:
            src = self._get_write_conn()
            dst = sqlite3.connect(str(dest))
            try:
                src.backup(dst)
            finally:
                dst.close()
        return dest

    def maintenance(self, *, cache_ttl_days: int = 60) -> dict[str, int]:
        now = datetime.now(timezone.utc)
        cache_cutoff = (now - timedelta(days=cache_ttl_days)).isoformat(timespec="seconds")
        with self.transaction() as conn:
            pruned_cache = conn.execute(
                "DELETE FROM llm_cache WHERE created_at < ?", (cache_cutoff,)
            ).rowcount
        with self._write_lock:
            self._get_write_conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return {"pruned_cache": pruned_cache}

    def delete_feed(self, feed_id: int) -> bool:
        with self.transaction() as conn:
            conn.execute(
                """
                DELETE FROM search_index
                WHERE doc_type = 'entry'
                  AND doc_id IN (SELECT CAST(id AS TEXT) FROM entries WHERE feed_id = ?)
                """,
                (feed_id,),
            )
            cur = conn.execute("DELETE FROM feeds WHERE feed_id = ?", (feed_id,))
            return cur.rowcount > 0

    def index_entry(
        self,
        conn: sqlite3.Connection,
        entry_id: int,
        *,
        raw_title: str | None = None,
        zh_title: str | None = None,
        plain_text: str | None = None,
        feed_title: str | None = None,
        author: str | None = None,
        is_new: bool = False,
    ) -> None:
        if raw_title is None or plain_text is None:
            row = conn.execute(
                "SELECT raw_title, zh_title, plain_text, feed_title, author FROM entries WHERE id = ?",
                (entry_id,),
            ).fetchone()
            if not row:
                return
            raw_title = row["raw_title"]
            zh_title = row["zh_title"]
            plain_text = row["plain_text"]
            feed_title = row["feed_title"]
            author = row["author"]
        rt = (raw_title or "").strip()
        zt = (zh_title or "").strip()
        title_index = f"{zt} {rt}".strip() if zt and zt != rt else rt
        meta_index = f"{feed_title or ''} {author or ''}".strip()
        self.upsert_search_doc(
            conn,
            "entry",
            entry_id,
            title_index,
            (plain_text or "")[:4000],
            meta_index,
            is_new=is_new,
        )

    def upsert_search_doc(
        self,
        conn: sqlite3.Connection,
        doc_type: str,
        doc_id: int | str,
        title: str,
        body: str,
        meta: str = "",
        *,
        is_new: bool = False,
    ) -> None:
        doc_id_str = str(doc_id)
        if not is_new:
            conn.execute(
                "DELETE FROM search_index WHERE doc_type = ? AND doc_id = ?",
                (doc_type, doc_id_str),
            )
        conn.execute(
            """
            INSERT INTO search_index (doc_type, doc_id, title_tokens, body_tokens, meta_tokens)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                doc_type,
                doc_id_str,
                tokenize_for_search(title),
                tokenize_for_search(body),
                tokenize_for_search(meta),
            ),
        )

    def search(
        self, query: str, doc_type: str | None = None, limit: int = 30
    ) -> list[dict[str, Any]]:
        fts_expr = build_fts_query(query)
        if not fts_expr:
            return []

        params: list[Any] = [fts_expr]
        type_clause = ""
        if doc_type and doc_type in {"entry", "edition"}:
            type_clause = "AND s.doc_type = ?"
            params.append(doc_type)
        params.append(limit)

        with self.read() as conn:
            rows = conn.execute(
                f"""
                SELECT s.doc_type, s.doc_id, bm25(search_index, 4.0, 1.5, 1.0) AS rank
                FROM search_index s
                WHERE search_index MATCH ?
                {type_clause}
                ORDER BY rank ASC
                LIMIT ?
                """,
                params,
            ).fetchall()

            entry_ids = [int(r["doc_id"]) for r in rows if r["doc_type"] == "entry"]
            edition_ids = [int(r["doc_id"]) for r in rows if r["doc_type"] == "edition"]

            entries_map: dict[int, dict[str, Any]] = {}
            if entry_ids:
                ph = ",".join("?" for _ in entry_ids)
                for r in conn.execute(
                    f"""
                    SELECT id, feed_id, raw_title, zh_title, feed_title, url, published_at, plain_text
                    FROM entries WHERE id IN ({ph})
                    """,
                    entry_ids,
                ).fetchall():
                    entries_map[int(r["id"])] = {
                        "doc_type": "entry",
                        "doc_id": str(r["id"]),
                        "feed_id": int(r["feed_id"]),
                        "title": r["zh_title"] or r["raw_title"],
                        "subtitle": (
                            r["raw_title"]
                            if r["zh_title"] and r["zh_title"] != r["raw_title"]
                            else ""
                        ),
                        "snippet_source": r["plain_text"] or "",
                        "feed_title": r["feed_title"] or "",
                        "date": r["published_at"],
                        "external_url": r["url"] or "",
                    }

            editions_map: dict[int, dict[str, Any]] = {}
            if edition_ids:
                ph = ",".join("?" for _ in edition_ids)
                for r in conn.execute(
                    f"""
                    SELECT id, edition_no, created_at, title, lead,
                           item_count, estimated_minutes, snapshot_json
                    FROM editions WHERE id IN ({ph})
                    """,
                    edition_ids,
                ).fetchall():
                    snap = json_loads(r["snapshot_json"], {})
                    items_text = " ".join(
                        f"{it.get('title', '')} {it.get('summary', '')}"
                        for grp in snap.get("groups", [])
                        for it in grp.get("items", [])
                    )
                    editions_map[int(r["id"])] = {
                        "doc_type": "edition",
                        "doc_id": str(r["id"]),
                        "edition_no": int(r["edition_no"]),
                        "title": r["title"] or "",
                        "snippet_source": f"{r['lead'] or ''} {items_text}".strip(),
                        "item_count": int(r["item_count"]),
                        "estimated_minutes": int(r["estimated_minutes"]),
                        "date": r["created_at"],
                    }

        results: list[dict[str, Any]] = []
        for row in rows:
            did = int(row["doc_id"])
            item = entries_map.get(did) if row["doc_type"] == "entry" else editions_map.get(did)
            if item:
                results.append(item)
        return results


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default

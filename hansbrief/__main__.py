from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import uvicorn

from hansbrief.config import (
    default_config_path,
    default_db_path,
    load_config,
)
from hansbrief.db import Database
from hansbrief.edition import generate_edition
from hansbrief.llm import LLMClient
from hansbrief.opml import export_opml, import_opml
from hansbrief.prompts import PromptLoader
from hansbrief.sync import add_feed, sync_feed, sync_feeds
from hansbrief.web import create_app


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


def main(argv: list[str] | None = None) -> int:
    _setup_logging()
    parser = argparse.ArgumentParser(prog="hansbrief", description="HansBrief CLI")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json")
    parser.add_argument("--db", type=Path, default=None, help="Path to SQLite database")

    sub = parser.add_subparsers(dest="command")

    serve_cmd = sub.add_parser("serve", help="Run Web UI and editorial scheduler")
    serve_cmd.add_argument("--host", default="127.0.0.1")
    serve_cmd.add_argument("--port", type=int, default=5835)

    sync_cmd = sub.add_parser("sync", help="Fetch due RSS/Atom/JSON feeds")
    sync_cmd.add_argument("--feed-id", type=int, default=None, help="Sync a single feed by ID")
    sync_cmd.add_argument("--force", action="store_true", help="Ignore next_check_at and ETag")

    feeds_cmd = sub.add_parser("feeds", help="Manage RSS feeds")
    feeds_sub = feeds_cmd.add_subparsers(dest="feeds_action", required=True)
    feeds_sub.add_parser("list", help="List configured feeds")
    feed_add = feeds_sub.add_parser("add", help="Add a new feed")
    feed_add.add_argument("url", help="RSS/Atom/JSON Feed URL")
    feed_add.add_argument("--title", default="", help="Optional feed title")

    opml_cmd = sub.add_parser("opml", help="Import or export OPML subscriptions")
    opml_sub = opml_cmd.add_subparsers(dest="opml_action", required=True)
    opml_imp = opml_sub.add_parser("import", help="Import feeds from an OPML file")
    opml_imp.add_argument("path", type=Path, help="OPML file path")
    opml_exp = opml_sub.add_parser("export", help="Export feeds to an OPML file")
    opml_exp.add_argument("path", type=Path, help="Output OPML file path")

    edition_cmd = sub.add_parser("edition", help="Commit unbriefed entries into a new edition")
    edition_cmd.add_argument("--sync", action="store_true", help="Sync feeds before generating")

    backup_cmd = sub.add_parser("backup", help="Create a consistent SQLite backup")
    backup_cmd.add_argument("dest", type=Path, help="Destination .db file path")

    args = parser.parse_args(argv)
    cmd = args.command or "serve"
    config_path = (args.config or default_config_path()).resolve()
    db_path = (args.db or default_db_path()).resolve()

    db = Database(db_path)
    db.initialize()

    try:
        if cmd == "serve":
            db.close()
            app = create_app(db_path=db_path, config_path=config_path)
            host = getattr(args, "host", "127.0.0.1")
            port = getattr(args, "port", 5835)
            uvicorn.run(app, host=host, port=port, log_level="info")
            return 0

        config = load_config(config_path)

        if cmd == "sync":
            if args.feed_id is not None:
                result = sync_feed(db, args.feed_id, force=True)
            else:
                result = sync_feeds(db, force=args.force)
            print(json.dumps(result.__dict__, ensure_ascii=False, indent=2))
            return 0

        if cmd == "feeds":
            if args.feeds_action == "list":
                with db.read() as conn:
                    rows = conn.execute(
                        """
                        SELECT f.feed_id, f.title, f.feed_url, f.enabled, f.last_error,
                               COUNT(e.id) AS entry_count
                        FROM feeds f
                        LEFT JOIN entries e ON e.feed_id = f.feed_id
                        GROUP BY f.feed_id
                        ORDER BY f.feed_id ASC
                        """
                    ).fetchall()
                print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=2))
                return 0
            if args.feeds_action == "add":
                try:
                    feed = add_feed(
                        db,
                        feed_url=args.url,
                        title=args.title,
                    )
                    print(json.dumps(feed, ensure_ascii=False, indent=2))
                    return 0
                except ValueError as exc:
                    print(str(exc), file=sys.stderr)
                    return 1

        if cmd == "opml":
            if args.opml_action == "import":
                xml_bytes = args.path.read_bytes()
                res = import_opml(db, xml_bytes)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.opml_action == "export":
                xml_text = export_opml(db)
                args.path.parent.mkdir(parents=True, exist_ok=True)
                args.path.write_text(xml_text, encoding="utf-8")
                print(f"Exported OPML to {args.path}")
                return 0

        if cmd == "edition":
            if args.sync:
                sync_feeds(db, force=True)
            llm = LLMClient(db, config)
            try:
                res = generate_edition(db, config, llm, PromptLoader())
                print(json.dumps(res, ensure_ascii=False, indent=2))
            finally:
                llm.close()
            return 0

        if cmd == "backup":
            out = db.backup_to(args.dest)
            print(f"Backed up SQLite database to {out}")
            return 0
    finally:
        db.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

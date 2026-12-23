from __future__ import annotations

from hansbrief.config import AppConfig
from hansbrief.db import Database
from hansbrief.opml import export_opml, import_opml


def test_import_real_user_opml_idn_and_roundtrip(tmp_db: Database, app_config: AppConfig) -> None:
    sample_opml = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0" xmlns:miniflux="https://miniflux.app/opml">
  <head><title>Miniflux</title></head>
  <body>
    <outline text="All">
      <outline title="Fedora Magazine" text="Fedora Magazine" xmlUrl="https://fedoramagazine.org/feed/" htmlUrl="https://fedoramagazine.org/" type="rss"></outline>
      <outline title="Phoronix" text="Phoronix" xmlUrl="https://www.phoronix.com/rss.php" htmlUrl="https://www.phoronix.com/" miniflux:crawler="true" type="rss"></outline>
      <outline title="マリウス" text="マリウス" xmlUrl="https://%E3%83%9E%E3%83%AA%E3%82%A6%E3%82%B9.com/index.xml" htmlUrl="https://xn--gckvb8fzb.com/" type="rss"></outline>
      <outline title="少数派" text="少数派" xmlUrl="https://sspai.com/feed" htmlUrl="https://sspai.com" miniflux:crawler="true" type="rss"></outline>
    </outline>
  </body>
</opml>"""
    res = import_opml(tmp_db, sample_opml)
    assert res["added"] == 4
    assert res["invalid"] == 0

    exported = export_opml(tmp_db)
    assert "xmlns:hansbrief=" in exported
    assert 'hansbrief:fetchFulltext="true"' in exported
    assert 'hansbrief:fetchFulltext="false"' in exported
    assert '<outline text="All"' not in exported
    assert "Phoronix" in exported
    assert "xn--gckvb8fzb.com" in exported

    res_again = import_opml(tmp_db, exported)
    assert res_again["added"] == 0
    assert res_again["skipped"] == 4


def test_import_opml_nested_folders_flattened_and_invalid_urls(tmp_db: Database, app_config: AppConfig) -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <opml version="2.0"><body>
      <outline text="Tech"><outline text="Linux">
        <outline text="Good" xmlUrl="https://good.example/rss.xml" type="rss"/>
        <outline text="Bad" xmlUrl="javascript:alert(1)" type="rss"/>
      </outline></outline>
    </body></opml>"""
    res = import_opml(tmp_db, xml)
    assert res["added"] == 1
    assert res["invalid"] == 1
    exported = export_opml(tmp_db)
    assert '<outline text="Tech"' not in exported
    assert 'xmlUrl="https://good.example/rss.xml"' in exported

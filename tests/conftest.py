from __future__ import annotations

from pathlib import Path

import pytest

from hansbrief.config import AppConfig, save_config
from hansbrief.db import Database


@pytest.fixture()
def tmp_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "hansbrief.db")
    db.initialize()
    yield db
    db.close()


@pytest.fixture()
def tmp_config_path(tmp_path: Path) -> Path:
    cfg = AppConfig()
    cfg.llm.general.base_url = "https://api.openai.com/v1"
    cfg.llm.general.model = "gpt-6-luna"
    cfg.llm.general.api_key = "test-llm-secret-key"
    path = tmp_path / "config.json"
    save_config(cfg, path)
    return path


@pytest.fixture()
def app_config() -> AppConfig:
    cfg = AppConfig()
    cfg.llm.general.base_url = "https://api.openai.com/v1"
    cfg.llm.general.model = "gpt-6-luna"
    cfg.llm.general.api_key = "test-llm-secret-key"
    return cfg

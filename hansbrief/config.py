from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator

RSS_POLL_INTERVAL_MINUTES = 30
RSS_FETCH_CONCURRENCY = 6
RSS_TIMEOUT_SECONDS = 25
RSS_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
RSS_USER_AGENT = "HansBrief/2.0 (+https://github.com/qvshuo/HansBrief)"
RSS_INITIAL_LOOKBACK_HOURS = 168
RSS_MAX_ENTRIES_INITIAL = 8
RSS_MAX_ARTICLE_AGE_DAYS = 14
RSS_ALLOW_PRIVATE_NETWORK = True

FULLTEXT_TIMEOUT_SECONDS = 20
FULLTEXT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

LLM_RETRY_LIMIT = 2
TRANSLATE_CHUNK_CONCURRENCY = 4
TRANSLATE_ARTICLE_CONCURRENCY = 2
EDITION_MEMORY_COUNT = 10
EDITION_MAX_POOL = 80
EDITION_MAX_ITEMS = 16
CACHE_TTL_DAYS = 60


def default_data_dir() -> Path:
    return Path("data").resolve()


def default_config_path() -> Path:
    return default_data_dir() / "config.json"


def default_db_path() -> Path:
    return default_data_dir() / "hansbrief.db"


class LLMProfile(BaseModel):
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    extra_params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("base_url")
    @classmethod
    def _clean_base_url(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @field_validator("api_key", "model")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        return value.strip()

    def resolve_api_key(self) -> str:
        return self.api_key.strip()


_TRANSLATE_TASKS = frozenset({"translate_content", "translate_title"})


def _default_general_profile() -> LLMProfile:
    return LLMProfile(
        base_url="",
        api_key="",
        model="",
        temperature=0.2,
    )


def _default_translate_profile() -> LLMProfile:
    return LLMProfile(
        base_url="",
        api_key="",
        model="",
        temperature=0.1,
    )


class LLMConfig(BaseModel):
    general: LLMProfile = Field(default_factory=_default_general_profile)
    translate: LLMProfile = Field(default_factory=_default_translate_profile)

    @field_validator("general")
    @classmethod
    def _validate_general(cls, profile: LLMProfile) -> LLMProfile:
        if not (profile.base_url or profile.model or profile.resolve_api_key()):
            return profile
        if not profile.base_url:
            raise ValueError("通用模型接口地址不能为空")
        if not profile.model:
            raise ValueError("通用模型名称不能为空")
        return profile

    def has_dedicated_translate_model(self) -> bool:
        return bool(
            self.translate.base_url.strip()
            and self.translate.model.strip()
            and self.translate.resolve_api_key()
        )

    def get_profile(self, task_name: str | None = None) -> LLMProfile:
        if task_name in _TRANSLATE_TASKS and self.has_dedicated_translate_model():
            return self.translate
        return self.general

    def translate_concurrency(self) -> tuple[int, int]:
        if self.has_dedicated_translate_model():
            return TRANSLATE_CHUNK_CONCURRENCY, TRANSLATE_ARTICLE_CONCURRENCY
        return 1, 1


class EditorialConfig(BaseModel):
    excludes: list[str] = Field(default_factory=list)

    @field_validator("excludes")
    @classmethod
    def _clean_excludes(cls, items: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in items:
            s = raw.strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out


class EditionConfig(BaseModel):
    timezone: str = "Asia/Shanghai"
    schedule_time: str = "08:00"

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        cleaned = (value or "").strip() or "Asia/Shanghai"
        try:
            ZoneInfo(cleaned)
        except (ZoneInfoNotFoundError, Exception) as exc:
            raise ValueError("时区格式无效，例如 Asia/Shanghai") from exc
        return cleaned

    @field_validator("schedule_time")
    @classmethod
    def _validate_schedule_time(cls, value: str) -> str:
        cleaned = value.strip()
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", cleaned):
            raise ValueError("生成时间格式应为 24 小时制，例如 08:00")
        return cleaned


class AppConfig(BaseModel):
    llm: LLMConfig = Field(default_factory=LLMConfig)
    editorial: EditorialConfig = Field(default_factory=EditorialConfig)
    edition: EditionConfig = Field(default_factory=EditionConfig)

    def secret_status(self) -> dict[str, bool]:
        return {
            "general": bool(self.llm.general.resolve_api_key()),
            "translate": bool(self.llm.translate.resolve_api_key()),
        }

    def storage_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def is_llm_ready(self, task_name: str | None = None) -> bool:
        profile = self.llm.get_profile(task_name)
        return bool(profile.base_url and profile.model and profile.resolve_api_key())


_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE: dict[Path, tuple[tuple[int, int], AppConfig]] = {}


@lru_cache(maxsize=16)
def get_zoneinfo(tz_name: str) -> ZoneInfo:
    return ZoneInfo(tz_name)


def _load_config_unlocked(target: Path) -> AppConfig:
    try:
        st = target.stat()
    except FileNotFoundError:
        return AppConfig()
    sig = (st.st_mtime_ns, st.st_size)
    cached = _CONFIG_CACHE.get(target)
    if cached and cached[0] == sig:
        return cached[1]
    data = json.loads(target.read_text(encoding="utf-8"))
    cfg = AppConfig.model_validate(data)
    _CONFIG_CACHE[target] = (sig, cfg)
    return cfg


def _save_config_unlocked(config: AppConfig, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config.storage_dict(), ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    st = target.stat()
    _CONFIG_CACHE[target] = ((st.st_mtime_ns, st.st_size), config)
    return target


def load_config(path: Path | None = None) -> AppConfig:
    target = (path or default_config_path()).resolve()
    with _CONFIG_CACHE_LOCK:
        return _load_config_unlocked(target)


def save_config(config: AppConfig, path: Path | None = None) -> Path:
    target = (path or default_config_path()).resolve()
    with _CONFIG_CACHE_LOCK:
        return _save_config_unlocked(config, target)


def update_config(mutator: Callable[[AppConfig], None], path: Path | None = None) -> AppConfig:
    target = (path or default_config_path()).resolve()
    with _CONFIG_CACHE_LOCK:
        current = _load_config_unlocked(target)
        draft = current.model_copy(deep=True)
        mutator(draft)
        validated = AppConfig.model_validate(draft.storage_dict())
        _save_config_unlocked(validated, target)
        return validated

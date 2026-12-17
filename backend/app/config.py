"""Application configuration loaded from environment + .env."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import List

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    openai_model: str = Field(default="gpt-4o", alias="OPENAI_MODEL")
    openai_vision_model: str = Field(default="gpt-4o", alias="OPENAI_VISION_MODEL")
    # File-direct path (Responses API with input_file) — sends the whole
    # contract to the model in one shot, no rasterisation.
    openai_model_mini: str = Field(
        default="gpt-5.4-mini", alias="OPENAI_MODEL_MINI"
    )

    # "parsed": send our own addressed text view (Excel grid / Docling)
    # with the file; "raw": send the file only (pre-Nov-2026 behaviour,
    # kept for A/B comparison in eval/run_eval.py).
    # "auto" (default): local reader, plus Azure layout for images, scanned
    # or picture pages and price tables without lines, when Azure is
    # configured. "azure": every PDF/image to Azure. "parsed": never Azure.
    reader_mode: str = Field(default="auto", alias="READER_MODE")
    # Off: read with the light readers only, exactly as on a server without
    # Docling (Render). Used to benchmark the live reading path locally.
    use_docling: bool = Field(default=True, alias="USE_DOCLING")

    azure_document_endpoint: str = Field(default="", alias="AZURE_DOCUMENT_ENDPOINT")
    azure_document_key: str = Field(default="", alias="AZURE_DOCUMENT_KEY")
    azure_document_timeout: int = Field(default=180, alias="AZURE_DOCUMENT_TIMEOUT")
    # On: any unresolved source finding withholds the import files until a
    # reviewer confirms every field. Off (default): findings are review
    # notes, and only hard problems (see bundle.review_required) withhold.
    strict_source_validation: bool = Field(default=False, alias="STRICT_SOURCE_VALIDATION")
    local_page_fallback: bool = Field(default=True, alias="LOCAL_PAGE_FALLBACK")
    local_fallback_max_pages: int = Field(default=64, ge=1, le=256, alias="LOCAL_FALLBACK_MAX_PAGES")
    local_ocr_language: str = Field(default="eng", alias="LOCAL_OCR_LANGUAGE")
    local_ocr_timeout: int = Field(default=20, ge=1, le=120, alias="LOCAL_OCR_TIMEOUT")
    review_approval_key: str = Field(default="", alias="REVIEW_APPROVAL_KEY")
    source_evidence_retry: bool = Field(default=False, alias="SOURCE_EVIDENCE_RETRY")

    database_url: str = Field(default="sqlite:///./hotel.db", alias="DATABASE_URL")
    storage_dir: str = Field(default="./storage", alias="STORAGE_DIR")

    child_column_mode: str = Field(default="dynamic_review", alias="CHILD_COLUMN_MODE")
    preserve_child_positions: bool = Field(default=True, alias="PRESERVE_CHILD_POSITIONS")

    prompt_version: str = Field(default="v1", alias="PROMPT_VERSION")
    parser_version: str = Field(default="v1", alias="PARSER_VERSION")

    # Background bundle jobs (upload returns at once; the page polls).
    max_upload_mb: int = Field(default=25, alias="MAX_UPLOAD_MB")
    # Extractions held in memory at the same time. Each one can use a few
    # hundred MB, so keep this small on a 512 MB instance; extra jobs wait.
    max_concurrent_jobs: int = Field(default=2, alias="MAX_CONCURRENT_JOBS")
    # Finished ZIPs (and their job records) are deleted after this long.
    bundle_retention_hours: int = Field(default=24, alias="BUNDLE_RETENTION_HOURS")

    allowed_origins: str = Field(
        default="http://localhost:5173,http://127.0.0.1:5173",
        alias="ALLOWED_ORIGINS",
    )

    @property
    def origins(self) -> List[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]

    @property
    def storage_path(self) -> Path:
        p = Path(self.storage_dir).resolve()
        (p / "uploads").mkdir(parents=True, exist_ok=True)
        (p / "exports").mkdir(parents=True, exist_ok=True)
        return p


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]

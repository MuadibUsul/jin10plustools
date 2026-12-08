"""服务配置，全部来自环境变量（前缀 PLUS_），见 .env.example"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PLUS_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://plus:plus@localhost:5432/plus"
    #: JWT 签名密钥，生产环境必须设置为随机长字符串
    jwt_secret: str = Field(default="dev-only-change-me", min_length=16)
    jwt_expire_hours: int = 24 * 90
    #: Independently managed encryption secret; required for stateless Supabase storage.
    team_key_secret: str = ''
    #: 工作台显示窗口；业务原文、编辑和图片永久归档，不据此硬删除
    retention_days: int = 7
    #: 素材图片、生成的 PPT 等文件存放目录
    storage_dir: Path = Path("data/storage")
    storage_backend: Literal['local', 'supabase'] = 'local'
    supabase_url: str = ''
    supabase_storage_bucket: str = 'plus-files'
    supabase_service_role_key: str = ''
    external_worker_mode: bool = False
    cron_secret: str = Field(default='', validation_alias=AliasChoices('CRON_SECRET', 'PLUS_CRON_SECRET'))
    vercel_api_token: str = ''
    vercel_project_id: str = ''
    vercel_team_id: str = ''
    database_pool_size: int = 10
    database_max_overflow: int = 20
    #: 单张图片上限
    max_asset_bytes: int = 15 * 1024 * 1024
    #: 反馈示意图上限
    max_feedback_bytes: int = 5 * 1024 * 1024
    #: 单次同步最多条数
    max_sync_batch: int = 50

    # —— AI 分析（TypeSafe JEV：只做栏目分类与重要度评分，不改写任何文字）——
    jev_api_key: str = ""
    jev_model: str = "jev-latest"
    jev_base_url: str = "https://api.typesafe.ai"
    #: 后台分析线程；未配置 JEV Key 时自动关闭
    ai_worker_enabled: bool = True
    ai_worker_interval_seconds: float = 5.0
    ai_worker_batch: int = 10
    #: 单条素材最多尝试次数，超过后标记为 failed
    ai_max_attempts: int = 3

    # Fixed briefs use a separate optional provider and a separate worker.
    briefs_deepseek_api_key: str = ''
    briefs_deepseek_model: str = ''
    # OpenAI-compatible chat2api node (internal address, prefix and API key).
    chat2api_url: str = 'http://chat2api:5005'
    chat2api_prefix: str = ''
    chat2api_key: str = ''
    chat2api_model: str = 'gpt-4o-mini'
    # Optional official OpenAI-compatible endpoint for models the web node cannot reach.
    openai_api_key: str = ''
    openai_model: str = 'gpt-4o-mini'
    # AI polishing for the five fixed-brief text-Skill previews. Tests set false.
    briefs_skill_ai_enabled: bool = True
    # GPU editorial pilot: shadow adds an offline comparison without replacing copy.
    briefs_gpu_editorial_mode: Literal['off', 'shadow', 'active'] = 'shadow'
    # All fixed briefs; off disables every pilot, active still requires reviewed packs.
    briefs_editorial_mode: Literal['off', 'shadow', 'active'] = 'shadow'

    # Isolated News Skill OS preview. No worker or database writes when disabled.
    news_skill_os_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices('NEWS_SKILL_OS_ENABLED', 'PLUS_NEWS_SKILL_OS_ENABLED'),
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()

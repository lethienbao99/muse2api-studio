"""Runtime configuration, loaded from environment variables (prefix ``MUSE2API_``) and ``.env``."""

from __future__ import annotations

import secrets
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DriverName = Literal["mock", "browser", "http"]
PoolStrategyName = Literal["round_robin", "lru", "affinity"]

# Ad/analytics pixels and payment telemetry a muse.ai page embeds; none is needed to chat.
DEFAULT_BLOCK_HOSTS = ",".join((
    "fbthirdpartypixel.com", "connect.facebook.net", "facebook.com",
    "googletagmanager.com", "google-analytics.com", "doubleclick.net",
    "googleadservices.com", "googlesyndication.com",
    "analytics.tiktok.com", "snap.licdn.com", "px.ads.linkedin.com", "bat.bing.com",
    "static.ads-twitter.com", "ads-twitter.com", "redditstatic.com", "sc-static.net",
    "stripe.network", "js.stripe.com",
))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MUSE2API_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- server ---
    host: str = "127.0.0.1"
    port: int = 18610
    log_level: str = "INFO"
    public_base: str = Field(
        default="",
        description="Externally reachable base URL used when building media links. "
        "Empty means derive from the incoming request.",
    )

    # --- auth ---
    api_key: str = Field(default="", description="Bearer key for /v1/*. Auto-generated if empty.")
    admin_key: str = Field(default="", description="Bearer key for /admin/*. Falls back to api_key.")

    # --- storage ---
    data_dir: Path = Path("data")
    request_log_retention_days: float = Field(
        default=14, description="Days of /v1/* request history kept in data/requests.db.",
    )
    media_retention_days: float = Field(
        default=14, description="Days generated media files are kept in data/media. "
        "0 disables automatic cleanup.",
    )

    # --- upstream driver ---
    driver: DriverName = "mock"
    site_url: str = "https://muse.ai"

    # browser driver
    chromium_path: str = ""
    cdp_port: int = 19210
    headless: bool = True
    browser_proxy: str = Field(
        default="",
        description="Proxy for the browser only, e.g. socks5://127.0.0.1:10808 or http://10.144.1.10:8080. "
        "Python's own calls (session renewal) follow http_proxy/https_proxy instead.",
    )
    wireproxy_path: str = Field(
        default="",
        description="wireproxy program for WireGuard entries of the proxy pool; empty looks "
        "in data/bin and then on PATH.",
    )
    browser_block_hosts: str = Field(
        default=DEFAULT_BLOCK_HOSTS,
        description="Comma-separated hosts the browser never loads (subdomains included). "
        "muse.ai pages pull in a dozen ad/analytics pixel iframes and payment telemetry, "
        "each a separate renderer process per tab; blocking them saves memory and CPU. "
        "Empty disables.",
    )
    browser_site_isolation: bool = Field(
        default=True,
        description="Chromium site isolation. False runs a tab's cross-site iframes in the "
        "tab's own renderer instead of one process each, saving memory; the browser only "
        "ever visits muse.ai.",
    )
    browser_profile_dir: Path | None = None
    page_ready_timeout: float = 45.0
    warm_threads: int = Field(
        default=2,
        description="Pre-started muse.ai threads kept per account. A new thread takes muse.ai "
        "20-40s to answer its first message, a started one about 5s, so a chat that opens a new "
        "thread goes into a warm one instead. Each costs one extra short message of quota. "
        "Needs MUSE2API_ACCOUNT_MAX_CONCURRENCY of at least 2; 0 disables.",
    )
    warm_prompt: str = Field(default="Hi", description="Message that starts a warm thread.")

    # --- timeouts (seconds) ---
    chat_timeout: float = 300.0
    first_token_timeout: float = 75.0
    stream_heartbeat_interval: float = Field(
        default=0.0,
        description="SSE ': keepalive' comment interval while waiting for the first "
        "stream token; 0 disables. Keeps idle clients/proxies from timing out.",
    )
    image_timeout: float = 240.0
    video_timeout: float = 600.0

    # --- account pool ---
    pool_strategy: PoolStrategyName = "affinity"
    pool_acquire_timeout: float = 60.0
    account_max_concurrency: int = 4
    account_cooldown: float = 120.0
    quota_block_hours: float = 24.0
    """How long an account out of quota for one kind (video) is kept off that kind when its
    reset date cannot be read; normally the block ends on that date."""
    max_failover: int = 2

    # --- background removal (images with background="transparent") ---
    matting_model: str = Field(
        default="birefnet-general",
        description="rembg model used to cut out the subject, e.g. birefnet-general "
        "(best) or birefnet-general-lite (faster).",
    )

    # --- keepalive (session renewal) ---
    keepalive_enabled: bool = True
    keepalive_interval: float = 600

    # --- film maker (dashboard "Làm phim") ---
    ffmpeg_path: str = Field(
        default="",
        description="ffmpeg executable. Empty = 'ffmpeg' on PATH, else the binary bundled "
        "with the imageio-ffmpeg package (pip install -e '.[film]').",
    )
    music_dir: Path | None = Field(
        default=None,
        description="Folder of background music (mp3/wav/m4a/ogg) the film maker picks "
        "from; empty = data/music.",
    )
    film_max_parallel: int = Field(
        default=2,
        description="Image/video generations one film runs at once. Each one holds an "
        "account slot, so keep it at or below MUSE2API_ACCOUNT_MAX_CONCURRENCY.",
    )
    batch_max_parallel: int = Field(
        default=0, ge=0,
        description="Images/videos one batch makes at once. 0 = work it out from the number of "
        "images and of accounts ready (up to 2 images or 1 video per account, 10 in all).",
    )
    youtube_api_key: str = Field(
        default="",
        description="YouTube Data API v3 key. With it 'Tìm ý tưởng' measures how crowded each "
        "idea is on YouTube; without it that is only the chat model's guess.",
    )
    tts_narrator_voice: str = Field(default="Thiện Minh",
                                    description="VieNeu-TTS preset voice for the narrator.")

    @field_validator("music_dir", mode="before")
    @classmethod
    def _blank_music_dir_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("browser_profile_dir", mode="before")
    @classmethod
    def _blank_profile_dir_is_unset(cls, value: object) -> object:
        """``.env.example`` ships ``MUSE2API_BROWSER_PROFILE_DIR=``; ``Path("")`` would be the
        working directory, so Chrome would scatter its profile across the repo root."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def block_hosts(self) -> tuple[str, ...]:
        """``browser_block_hosts`` as clean, de-duplicated host names."""
        seen: dict[str, None] = {}
        for raw in self.browser_block_hosts.split(","):
            host = raw.strip().lower().lstrip("*.").strip(".")
            if host:
                seen[host] = None
        return tuple(seen)

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def accounts_file(self) -> Path:
        return self.data_dir / "accounts.json"

    @property
    def tasks_file(self) -> Path:
        return self.data_dir / "tasks.json"

    @property
    def key_file(self) -> Path:
        return self.data_dir / "api_key"

    @property
    def keys_file(self) -> Path:
        return self.data_dir / "keys.json"

    @property
    def requests_db(self) -> Path:
        return self.data_dir / "requests.db"

    @property
    def profile_dir(self) -> Path:
        return self.browser_profile_dir or (self.data_dir / "browser-profile")

    @property
    def films_dir(self) -> Path:
        return self.data_dir / "films"

    @property
    def batches_dir(self) -> Path:
        return self.data_dir / "batches"

    @property
    def ideas_dir(self) -> Path:
        return self.data_dir / "ideas"

    @property
    def music_root(self) -> Path:
        return self.music_dir or (self.data_dir / "music")

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.media_dir, self.films_dir, self.batches_dir, self.ideas_dir):
            d.mkdir(parents=True, exist_ok=True)

    def resolve_api_key(self) -> str:
        """Return the configured key, or load/generate a persistent one under ``data_dir``."""
        if self.api_key:
            return self.api_key
        self.ensure_dirs()
        if self.key_file.is_file():
            key = self.key_file.read_text(encoding="utf-8").strip()
            if key:
                self.api_key = key
                return key
        key = "m2a-" + secrets.token_urlsafe(24)
        self.key_file.write_text(key + "\n", encoding="utf-8")
        self.key_file.chmod(0o600)
        self.api_key = key
        return key

    @property
    def effective_admin_key(self) -> str:
        return self.admin_key or self.api_key


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

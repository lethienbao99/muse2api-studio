"""Service container wired once at startup and stored on ``app.state.services``."""

from __future__ import annotations

from dataclasses import dataclass

from ..accounts.pool import AccountPool
from ..accounts.store import JsonAccountStore
from ..auth.keys import KeyStore
from ..batch import BatchMaker
from ..config import Settings
from ..core.matting import Matting
from ..core.media import MediaStore
from ..drivers.base import MuseDriver
from ..drivers.registry import create_driver
from ..film.pipeline import FilmMaker
from ..ideas import IdeaFinder
from ..proxies import ProxyPool
from .clips import ClipLog
from .gateway import Gateway
from .request_log import RequestLog, current_record
from .tasks import Task, TaskManager


@dataclass
class Services:
    settings: Settings
    driver: MuseDriver
    pool: AccountPool
    gateway: Gateway
    tasks: TaskManager
    media: MediaStore
    matting: Matting
    keys: KeyStore
    requests: RequestLog
    films: FilmMaker
    batches: BatchMaker
    ideas: IdeaFinder
    proxies: ProxyPool
    clips: ClipLog

    @classmethod
    def build(cls, settings: Settings, driver: MuseDriver | None = None) -> Services:
        settings.ensure_dirs()
        driver = driver or create_driver(settings)
        proxies = ProxyPool(settings.data_dir, settings.wireproxy_path)
        driver.proxies = proxies
        pool = AccountPool(
            JsonAccountStore(settings.accounts_file),
            strategy=settings.pool_strategy,
            max_concurrency=settings.account_max_concurrency,
            cooldown=settings.account_cooldown,
            acquire_timeout=settings.pool_acquire_timeout,
            quota_block=settings.quota_block_hours * 3600,
        )
        requests = RequestLog(settings.requests_db)

        async def record_outcome(task: Task) -> None:
            record = current_record.get()
            await requests.finish_task(task.id, task.status.value, task.updated_at,
                                       (task.error or {}).get("message"),
                                       record.get("account_id") if record else None)

        clips = ClipLog(settings.data_dir / "clips.jsonl")
        gateway = Gateway(pool, driver, max_failover=settings.max_failover, clips=clips)
        return cls(
            settings=settings,
            driver=driver,
            pool=pool,
            gateway=gateway,
            tasks=TaskManager(settings.tasks_file, on_finish=record_outcome),
            media=MediaStore(settings.media_dir),
            matting=Matting(settings.matting_model),
            keys=KeyStore(settings.keys_file),
            requests=requests,
            films=FilmMaker(settings, gateway),
            batches=BatchMaker(settings, gateway),
            ideas=IdeaFinder(settings, gateway),
            proxies=proxies,
            clips=clips,
        )

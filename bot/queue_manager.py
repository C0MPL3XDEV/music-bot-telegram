from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Coroutine, Dict, List, Optional

from .mornye_service import DownloadResult, MornyeService

logger = logging.getLogger(__name__)


@dataclass
class DownloadJob:
    job_id: str
    url: str
    label: str
    user_id: int
    services: List[str]
    quality: str
    status: str = "in coda"
    result: Optional[DownloadResult] = None


class DownloadQueueManager:
    """Gestisce una coda asincrona di download con concorrenza controllata."""

    def __init__(
        self,
        mornye: MornyeService,
        download_root: Path,
        max_concurrent: int = 2,
    ) -> None:
        self.mornye = mornye
        self.download_root = download_root
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self.active_jobs: Dict[str, DownloadJob] = {}
        self.completed_count: int = 0
        self.failed_count: int = 0

    def list_active(self) -> List[DownloadJob]:
        return list(self.active_jobs.values())

    async def enqueue_and_run(
        self,
        url: str,
        label: str,
        user_id: int,
        services: List[str],
        quality: str,
        on_update: Callable[[str], Coroutine[object, object, None]],
    ) -> DownloadResult:
        job_id = uuid.uuid4().hex[:8]
        job_dir = self.download_root / f"job_{job_id}"
        job = DownloadJob(
            job_id=job_id,
            url=url,
            label=label,
            user_id=user_id,
            services=services,
            quality=quality,
        )
        self.active_jobs[job_id] = job

        await on_update(f"In coda (#{job_id}): {label}")

        try:
            async with self._semaphore:
                job.status = "in download"

                async def _progress(msg: str) -> None:
                    await on_update(f"Download (#{job_id}): {label}\n{msg}")

                result = await self.mornye.download_url(
                    url=url,
                    output_dir=job_dir,
                    services=services,
                    quality=quality,
                    progress_cb=_progress,
                )
                job.result = result

                if result.ok:
                    self.completed_count += 1
                    job.status = "completato"
                else:
                    self.failed_count += 1
                    job.status = "errore"

                return result
        finally:
            self.active_jobs.pop(job_id, None)

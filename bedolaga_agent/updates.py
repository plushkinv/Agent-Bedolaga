"""Agent update discovery/admission; managed Bedolaga is outside this module."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path

from bedolaga_agent.configuration import Config, atomic_write, private_dir
from bedolaga_agent.processes import run
from bedolaga_agent.storage import Store
from bedolaga_agent.locking import FileLock
from bedolaga_agent.diagnostics import event
from bedolaga_agent.update_retention import DEFAULT_BACKUP_COUNT, prune_updates, read_job

logger = logging.getLogger(__name__)


class Updates:
    def __init__(self, config: Config, config_path: Path, store: Store, requests=None):
        self.config, self.config_path, self.store, self.requests = config, config_path.resolve(), store, requests
        self.lock = asyncio.Lock()

    async def check(self) -> list[dict]:
        if await self.store.get("update_pending"):
            raise ValueError("Обновление уже выполняется.")
        try:
            guard = FileLock(self.config.state_dir / "update.lock", blocking=False)
            guard.__enter__()
        except OSError:
            raise ValueError("Обновление уже выполняется.") from None
        try:
            return await self._check_locked()
        finally:
            guard.__exit__()

    async def _check_locked(self) -> list[dict]:
        repository = self.config.code_dir / "repository"
        if not repository.is_dir():
            raise ValueError("Обновление доступно после установки агента через install.sh.")
        origin = await run(["git", "-C", str(repository), "remote", "get-url", "origin"], timeout=10)
        if origin.code:
            raise ValueError("Не удалось прочитать источник обновления.")
        if origin.output.strip() != self.config.github_repo_url:
            changed = await run(["git", "-C", str(repository), "remote", "set-url", "origin", self.config.github_repo_url], timeout=10)
            if changed.code:
                raise ValueError("Не удалось изменить источник обновления.")
        fetch = await run(["git", "-C", str(repository), "fetch", "--prune", "origin", "main"], timeout=60)
        if fetch.code:
            raise ValueError("Не удалось получить список обновлений.")
        current = await run(["git", "-C", str(self.config.code_dir / "current"), "rev-parse", "HEAD"], timeout=10)
        if current.code:
            raise ValueError("Не удалось определить установленный коммит.")
        history = await run(["git", "-C", str(repository), "log", "--format=%H%x09%s", current.output.strip() + "..origin/main"], timeout=10)
        if history.code or history.truncated:
            raise ValueError("Не удалось проверить историю обновлений.")
        targets = []
        for line in history.output.splitlines():
            sha, _, subject = line.partition("\t")
            if re.fullmatch(r"[0-9a-f]{40}", sha):
                targets.append({"sha": sha, "subject": subject[:200], "beta": subject.startswith("?"),
                                "repository": self.config.github_repo_url})
        await self.store.set("update_targets", targets)
        event(logger, "updates_checked", count=len(targets))
        return targets

    async def prepare(self, sha: str, *, beta_confirmed: bool = False) -> Path:
        async with self.lock:
            try:
                guard = FileLock(self.config.state_dir / "admission.lock", blocking=False)
                guard.__enter__()
            except OSError:
                raise ValueError("Идёт передача обращения. Повторите установку после её завершения.") from None
            try:
                return await self._prepare(sha, beta_confirmed=beta_confirmed)
            finally:
                guard.__exit__()

    async def _prepare(self, sha: str, *, beta_confirmed: bool) -> Path:
            if self.requests:
                if self.requests.submitting or self.requests.updating or self.requests.executors.running:
                    raise ValueError("Сначала дождитесь завершения всех обращений.")
                self.requests.updating = True
            try:
                if await self.store.active() or await self.store.get("update_pending") or await self.store.prefix("uncertain:"):
                    raise ValueError("Сначала дождитесь завершения всех обращений.")
                targets = await self.store.get("update_targets", [])
                selected = next((t for t in targets if t["sha"] == sha), None)
                if not selected or (selected["beta"] and not beta_confirmed):
                    raise ValueError("Выберите проверенную версию; бета требует явного выбора.")
                if selected.get("repository") != self.config.github_repo_url:
                    raise ValueError("Источник обновления изменился. Повторите проверку обновлений.")
                try:
                    update_guard = FileLock(self.config.state_dir / "update.lock", blocking=False)
                    update_guard.__enter__()
                except OSError:
                    raise ValueError("Идёт обслуживание файлов обновления. Повторите установку после его завершения.") from None
                try:
                    code = self.config.code_dir
                    previous = (code / "current").resolve()
                    if not previous.is_relative_to((code / "releases").resolve()):
                        raise ValueError("Нестандартная установка: указатель текущей версии не распознан.")
                    job_id = uuid.uuid4().hex
                    directory = self.config.state_dir / "updates" / job_id
                    private_dir(directory)
                    job = {"id": job_id, "sha": sha, "previous": str(previous), "config": str(self.config_path),
                           "repository": self.config.github_repo_url, "code_dir": str(code.resolve()),
                           "state_dir": str(self.config.state_dir.resolve()),
                           "phase": "prepared", "notified": False, "created_at": datetime.now().astimezone().isoformat()}
                    atomic_write(directory / "job.json", json.dumps(job).encode())
                    atomic_write(directory / "runner.py", Path(__file__).with_name("update_worker.py").read_bytes(), 0o700)
                    await self.store.set("update_pending", job_id)
                finally:
                    update_guard.__exit__()
                result = await run(["systemctl", "start", "--no-block", f"bedolaga-agent-updater@{job_id}.service"], timeout=10)
                if result.code:
                    await self.store.set("update_pending", None)
                    raise ValueError("Не удалось запустить отдельный процесс обновления.")
                event(logger, "update_started", job_id=job_id, sha=sha)
                return directory / "job.json"
            except BaseException:
                if self.requests:
                    self.requests.updating = False
                raise

    async def prune(self) -> dict:
        try:
            count = await self.store.get("update_backup_count", DEFAULT_BACKUP_COUNT)
            result = await asyncio.to_thread(prune_updates, self.config, count)
            event(logger, "update_retention", level=logging.WARNING if result["failed"] else logging.INFO, **result)
            return result
        except (ValueError, OSError) as exc:
            event(logger, "update_retention_failed", level=logging.WARNING, exc=exc)
            return {"removed": 0, "failed": 1}

    def _receipt(self, path: Path, *, acknowledge: str | None = None) -> dict:
        # Do not publish or overwrite a transient terminal phase while a worker
        # still owns the gate. No network operation takes place under this lock.
        with FileLock(self.config.state_dir / "update.lock", blocking=False):
            job = read_job(path)
            if acknowledge is not None and job["phase"] == acknowledge:
                job["notified"] = True
                atomic_write(path, json.dumps(job).encode())
            return job

    async def receipts(self, send) -> None:
        while True:
            completed = False
            for path in (self.config.state_dir / "updates").glob("*/job.json"):
                if not re.fullmatch(r"[0-9a-f]{32}", path.parent.name):
                    continue
                try:
                    job = self._receipt(path)
                    if job.get("notified") or job.get("phase") not in {"complete", "rolled_back", "not_started", "recovery_failed"}:
                        continue
                    labels = {"complete": "Агент обновлён", "rolled_back": "Обновление не удалось; восстановлена предыдущая версия агента",
                              "not_started": "Обновление не выполнено; прежняя версия агента сохранена",
                              "recovery_failed": "Автоматическое восстановление агента не завершено. Требуется локальная диагностика"}
                    event(logger, "update_finished", level=logging.INFO if job["phase"] == "complete" else logging.ERROR,
                          job_id=job.get("id"), sha=job["sha"], phase=job["phase"])
                    for chat in self.config.admin_ids:
                        await send(chat, labels[job["phase"]] + ". Коммит: " + job["sha"])
                    self._receipt(path, acknowledge=job["phase"])
                    completed = True
                    if self.requests and job["phase"] != "recovery_failed":
                        self.requests.updating = False
                except BlockingIOError:
                    continue
                except Exception as exc:
                    event(logger, "update_receipt_deferred", level=logging.WARNING, exc=exc)
                    continue
            if completed:
                await self.prune()
            await asyncio.sleep(15)

    async def schedule(self, notify) -> None:
        while True:
            now = datetime.now().astimezone()
            enabled = await self.store.get("update_notifications", True)
            check_time = await self.store.get("update_check_time", "12:00")
            date = now.date().isoformat()
            if now.strftime("%H:%M") >= check_time and await self.store.get("update_checked_date") != date:
                try:
                    targets = await self.check()
                    stable = next((t for t in targets if not t["beta"]), None)
                    if enabled and stable and stable["sha"] != await self.store.get("update_notified_sha"):
                        await notify(stable)
                        await self.store.set("update_notified_sha", stable["sha"])
                except (ValueError, OSError) as exc:
                    event(logger, "update_check_failed", level=logging.WARNING, exc=exc)
                await self.store.set("update_checked_date", date)
            await asyncio.sleep(30)

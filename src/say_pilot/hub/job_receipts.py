"""跨进程认领云端作业，等待服务端确认后才清理回执。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from typing import Any, Iterator

from ..voice.auto import pid_alive
from .config import HubConfig


class JobReceipts:
    def __init__(self, cfg: HubConfig) -> None:
        scope = f"{cfg.cloud_url.rstrip('/')}\n{cfg.host_id}"
        name = hashlib.sha256(scope.encode()).hexdigest()[:24]
        self.path = cfg.state_dir / f"cloud-jobs-{name}.sqlite3"

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5.0)) as conn, conn:
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, owner INTEGER, "
                "payload TEXT, delivered INTEGER DEFAULT 0)"
            )
            yield conn

    def claim(self, job_id: str) -> tuple[bool, dict[str, Any] | None]:
        with self._open() as conn:
            inserted = conn.execute(
                "INSERT OR IGNORE INTO jobs(id, owner) VALUES (?, ?)", (job_id, os.getpid())
            )
            if inserted.rowcount:
                return True, None
            owner, payload, delivered = conn.execute(
                "SELECT owner, payload, delivered FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if delivered:
                return False, None
            if payload:
                return False, json.loads(payload)
            if pid_alive(owner):
                return False, None
            # 执行器中途退出，无法判定外部操作是否生效，不能自动重做。
            return False, {
                "job_id": job_id, "ok": False, "error": "JOB_INTERRUPTED",
                "message": "执行进程已退出，请核实任务结果后再决定是否重试。",
            }

    def save(self, payload: dict[str, Any]) -> None:
        with self._open() as conn:
            conn.execute(
                "UPDATE jobs SET payload = ? WHERE id = ? AND payload IS NULL",
                (json.dumps(payload, ensure_ascii=False), payload["job_id"]),
            )

    def pending(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self._open() as conn:
            rows = conn.execute(
                "SELECT payload FROM jobs WHERE delivered = 0 AND payload IS NOT NULL "
                "ORDER BY rowid LIMIT 20"
            )
            return [json.loads(row[0]) for row in rows]

    def acknowledge(self, job_id: str) -> None:
        with self._open() as conn:
            conn.execute("UPDATE jobs SET delivered = 1 WHERE id = ?", (job_id,))
            conn.execute(
                "DELETE FROM jobs WHERE rowid IN (SELECT rowid FROM jobs "
                "WHERE delivered = 1 ORDER BY rowid DESC LIMIT -1 OFFSET 200)"
            )

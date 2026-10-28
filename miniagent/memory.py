"""checkpoint 持久化：每步落库，进程重启后从断点续跑（interrupt/resume 语义）。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path


class CheckpointStore:
    """SQLite checkpoint 存储。

    state 是 Agent 循环在"某一步执行完"时刻的完整快照：
    messages（含到当前步的全部上下文）+ step 序号 + 任务描述。
    恢复时从快照重建循环，而不是重放事件。
    """

    def __init__(self, db_path: str | Path = "checkpoints.db"):
        self._conn = sqlite3.connect(str(db_path))
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS checkpoints (
                run_id TEXT NOT NULL,
                step INTEGER NOT NULL,
                state TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (run_id, step)
            )"""
        )
        self._conn.commit()

    def save(self, run_id: str, step: int, state: dict) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO checkpoints (run_id, step, state) VALUES (?, ?, ?)",
            (run_id, step, json.dumps(state, ensure_ascii=False)),
        )
        self._conn.commit()

    def load_latest(self, run_id: str) -> dict | None:
        """取该 run 的最新快照；不存在返回 None（全新任务）。"""
        row = self._conn.execute(
            "SELECT state FROM checkpoints WHERE run_id = ? ORDER BY step DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def list_runs(self) -> list[str]:
        rows = self._conn.execute("SELECT DISTINCT run_id FROM checkpoints").fetchall()
        return [r[0] for r in rows]

    def close(self) -> None:
        self._conn.close()

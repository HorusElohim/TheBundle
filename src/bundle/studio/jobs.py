# Copyright 2026 HorusElohim
#
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""The one typed generation-job lifecycle and its durable SQLite store.

queued → submitted → running → succeeded | failed | interrupted | cancelled. A job only moves along these arrows;
every move is written before anyone is told about it.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from bundle.core.data import Data, Field

JobState = Literal["queued", "submitted", "running", "succeeded", "failed", "interrupted", "cancelled"]
Provider = Literal["comfyui", "higgsfield"]

FINAL_STATES: frozenset[str] = frozenset({"succeeded", "failed", "interrupted", "cancelled"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"submitted", "failed", "interrupted", "cancelled"}),
    "submitted": frozenset({"running"} | FINAL_STATES),
    "running": FINAL_STATES,
}
SUMMARY_EXCLUDE = frozenset({"prompt", "graph"})


def now() -> datetime:
    return datetime.now(timezone.utc)


class Asset(Data):
    """An output where the provider wrote it, relative to the output root; never copied."""

    path: str
    media_type: str | None = None
    size: int | None = None  # None: the file was missing when the job finished
    sha256: str | None = None


class Progress(Data):
    """Live execution progress as ComfyUI reports it; held in memory, never persisted or estimated."""

    node: str | None = None
    label: str | None = None
    value: int | None = None
    max: int | None = None


class Job(Data):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    workflow: str | None = None
    provider: Provider = "comfyui"
    provider_job_id: str | None = None
    state: JobState = "queued"
    prompt: dict[str, Any]
    graph: dict[str, Any] | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)  # requested control values; a seed of -1 is random
    seeds: dict[str, int] = Field(default_factory=dict)  # the seeds actually submitted
    created_at: datetime = Field(default_factory=now)
    submitted_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    cancel_requested: bool = False
    error: str | None = None
    assets: list[Asset] = Field(default_factory=list)

    @property
    def finished(self) -> bool:
        return self.state in FINAL_STATES

    def moved(self, state: JobState, **changes: Any) -> Job:
        """This job in `state`; an arrow the lifecycle does not have is a programming error."""
        if state != self.state and state not in TRANSITIONS.get(self.state, ()):
            raise ValueError(f"job {self.id}: {self.state} → {state} is not a lifecycle transition")
        if state in FINAL_STATES and "finished_at" not in changes and self.finished_at is None:
            changes["finished_at"] = now()
        return self.model_copy(update={"state": state, **changes})

    def summary(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude=set(SUMMARY_EXCLUDE))


class JobStore:
    """Jobs in one SQLite file: one row per job, the typed record as JSON next to the columns queries filter on."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, state TEXT NOT NULL, created_at TEXT NOT NULL,"
            " record TEXT NOT NULL)"
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS jobs_created ON jobs (created_at)")

    def close(self) -> None:
        self._db.close()

    def put(self, job: Job) -> Job:
        self._db.execute(
            "INSERT INTO jobs (id, state, created_at, record) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (id) DO UPDATE SET state = excluded.state, record = excluded.record",
            (job.id, job.state, job.created_at.isoformat(), job.model_dump_json()),
        )
        return job

    def get(self, job_id: str) -> Job | None:
        row = self._db.execute("SELECT record FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return Job.model_validate_json(row[0]) if row else None

    def recent(self, states: set[str] | None = None, limit: int = 100) -> list[Job]:
        """Newest first, optionally only in the given states."""
        query, parameters = "SELECT record FROM jobs", []
        if states:
            query += f" WHERE state IN ({', '.join('?' * len(states))})"
            parameters.extend(sorted(states))
        rows = self._db.execute(query + " ORDER BY created_at DESC LIMIT ?", (*parameters, limit)).fetchall()
        return [Job.model_validate_json(row[0]) for row in rows]

    def unfinished(self) -> list[Job]:
        return self.recent(set(TRANSITIONS), limit=-1)

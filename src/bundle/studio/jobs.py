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

"""The one typed generation-job lifecycle and its durable SQLite store, with the paid-spend ledger beside it.

[awaiting_approval →] queued → submitted → running → succeeded | failed | interrupted | cancelled. A paid job starts
awaiting the owner's approval; every other job starts queued. A job only moves along these arrows, and every move is
written before anyone is told about it.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import computed_field

from bundle.core.data import Data, Field

from .budget import Budget, LedgerEntry

JobState = Literal["awaiting_approval", "queued", "submitted", "running", "succeeded", "failed", "interrupted", "cancelled"]
Provider = Literal["comfyui", "higgsfield", "download", "analysis", "render", "production"]
Origin = Literal["studio", "comfyui"]  # who queued the job: Studio, or ComfyUI's own page (or a script) on its own

FINAL_STATES: frozenset[str] = frozenset({"succeeded", "failed", "interrupted", "cancelled"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "awaiting_approval": frozenset({"queued", "cancelled"}),
    "queued": frozenset({"submitted", "failed", "interrupted", "cancelled"}),
    "submitted": frozenset({"running"} | FINAL_STATES),
    "running": FINAL_STATES,
}
SUMMARY_EXCLUDE = frozenset({"prompt", "graph"})
BUDGET_KEY = "budget"


def now() -> datetime:
    return datetime.now(timezone.utc)


def _instant(moment: datetime) -> str:
    """One text form for every stored instant (UTC, ISO 8601), so stored instants order as text."""
    return moment.astimezone(timezone.utc).isoformat()


class Asset(Data):
    """An output inside the output root, by relative path: where ComfyUI wrote it, or where Studio downloaded a
    paid provider's output (which has no local source); never copied."""

    path: str
    media_type: str | None = None
    size: int | None = None  # None: the file was missing when the job finished
    sha256: str | None = None


class Progress(Data):
    """Live progress as the provider reports it (ComfyUI's nodes and steps, or a model download's bytes); held in
    memory, never persisted or estimated."""

    node: str | None = None
    label: str | None = None
    value: int | None = None
    max: int | None = None
    rate: float | None = None  # a download's bytes per second over the last measured interval
    done: int | None = None  # a ComfyUI job's prompt nodes finished (or cached) of its `total`
    total: int | None = None

    @computed_field
    @property
    def fraction(self) -> float | None:
        """How far along, 0 to 1: the finished nodes plus the current node's steps over all nodes, or a download's
        bytes over its size; None when the provider reports nothing countable."""
        step = self.value / self.max if self.value is not None and self.max else None
        if self.total:
            return min(1.0, ((self.done or 0) + (step or 0)) / self.total)
        return None if step is None else min(1.0, step)


class Quote(Data):
    """A paid provider's price for a job's exact request, as it answered at `at`; Studio never prices anything."""

    usd: Decimal
    at: datetime


class Checkpoint(Data):
    """A production stage on record: `started` once it started a job of its own (named in `result`), `done` with
    what it made, under `key`, over the stage's version and the configuration and inputs it read."""

    stage: str
    key: str | None = None
    state: Literal["started", "done"]
    result: dict[str, Any] = Field(default_factory=dict)
    at: datetime = Field(default_factory=now)


class Job(Data):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    workflow: str | None = None
    provider: Provider = "comfyui"
    origin: Origin = "studio"
    model: str | None = None  # the paid model endpoint, the catalog entry a download installs, the media analysed,
    # the montage rendered
    shot: str | None = None  # the storyboard shot this job is an attempt of
    provider_job_id: str | None = None
    state: JobState = "queued"
    prompt: dict[str, Any]  # exactly what is sent to the provider
    graph: dict[str, Any] | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)  # requested control values; a seed of -1 is random
    seeds: dict[str, int] = Field(default_factory=dict)  # the seeds actually submitted
    quote: Quote | None = None
    created_at: datetime = Field(default_factory=now)
    submitted_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    cancel_requested: bool = False
    error: str | None = None
    assets: list[Asset] = Field(default_factory=list)
    checkpoints: list[Checkpoint] = Field(default_factory=list)  # a production's stages, in the order they finished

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
    """Jobs in one SQLite file: one row per job, the typed record as JSON next to the columns queries filter on;
    the paid-spend ledger and the owner's budget live in the same file, so a job and its money move together."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, state TEXT NOT NULL, created_at TEXT NOT NULL,"
            " record TEXT NOT NULL)"
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS jobs_created ON jobs (created_at)")
        self._db.execute("CREATE INDEX IF NOT EXISTS jobs_shot ON jobs (json_extract(record, '$.shot'))")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS ledger (job_id TEXT PRIMARY KEY, model TEXT NOT NULL, usd TEXT NOT NULL,"
            " state TEXT NOT NULL, reserved_at TEXT NOT NULL, closed_at TEXT)"
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS ledger_reserved ON ledger (reserved_at)")
        self._db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self._db
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def _write(self, job: Job) -> None:
        """Upsert the job; a finished job holds no reservation: success settles it, any other end releases it."""
        self._db.execute(
            "INSERT INTO jobs (id, state, created_at, record) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (id) DO UPDATE SET state = excluded.state, record = excluded.record",
            (job.id, job.state, _instant(job.created_at), job.model_dump_json()),
        )
        if job.finished:
            self._db.execute(
                "UPDATE ledger SET state = ?, closed_at = ? WHERE job_id = ? AND state = 'reserved'",
                ("settled" if job.state == "succeeded" else "released", _instant(job.finished_at or now()), job.id),
            )

    def put(self, job: Job) -> Job:
        with self._transaction():
            self._write(job)
        return job

    def reserve(self, job: Job, entry: LedgerEntry) -> Job:
        """Write the approved job and its reservation in one step: neither exists without the other."""
        with self._transaction() as db:
            db.execute(
                "INSERT INTO ledger (job_id, model, usd, state, reserved_at) VALUES (?, ?, ?, 'reserved', ?)",
                (entry.job_id, entry.model, str(entry.usd), _instant(entry.reserved_at)),
            )
            self._write(job)
        return job

    def get(self, job_id: str) -> Job | None:
        row = self._db.execute("SELECT record FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return Job.model_validate_json(row[0]) if row else None

    def holds(self, provider_job_id: str) -> bool:
        """Whether a job already stands for this provider request (a ComfyUI prompt_id, a Higgsfield request id)."""
        query = "SELECT 1 FROM jobs WHERE json_extract(record, '$.provider_job_id') = ? LIMIT 1"
        return self._db.execute(query, (provider_job_id,)).fetchone() is not None

    def recent(self, states: set[str] | None = None, limit: int = 100, providers: set[str] | None = None) -> list[Job]:
        """Newest first, optionally only in the given states and of the given providers."""
        wanted = [
            (column, values)
            for column, values in (("state", states), ("json_extract(record, '$.provider')", providers))
            if values
        ]
        query, parameters = "SELECT record FROM jobs", [value for _, values in wanted for value in sorted(values)]
        if wanted:
            query += " WHERE " + " AND ".join(f"{column} IN ({', '.join('?' * len(values))})" for column, values in wanted)
        rows = self._db.execute(query + " ORDER BY created_at DESC LIMIT ?", (*parameters, limit)).fetchall()
        return [Job.model_validate_json(row[0]) for row in rows]

    def attempts(self, shot_id: str) -> list[Job]:
        """The jobs submitted for storyboard shot `shot_id`, oldest first."""
        query = "SELECT record FROM jobs WHERE json_extract(record, '$.shot') = ? ORDER BY created_at"
        return [Job.model_validate_json(row[0]) for row in self._db.execute(query, (shot_id,)).fetchall()]

    def renders(self, project_id: str, provider: Provider = "render") -> list[Job]:
        """The render (or production) jobs of Montage project `project_id`, newest first."""
        query = (
            "SELECT record FROM jobs WHERE json_extract(record, '$.provider') = ?"
            " AND json_extract(record, '$.parameters.project') = ? ORDER BY created_at DESC"
        )
        return [Job.model_validate_json(row[0]) for row in self._db.execute(query, (provider, project_id)).fetchall()]

    def bridge_attempt(self, key: str) -> Job | None:
        row = self._db.execute(
            "SELECT record FROM jobs WHERE json_extract(record, '$.parameters.bridge_key') = ?"
            " ORDER BY created_at DESC LIMIT 1",
            (key,),
        ).fetchone()
        return Job.model_validate_json(row[0]) if row else None

    def render_children(self, job_id: str) -> list[Job]:
        return [job for job in self.unfinished() if job.parameters.get("bridge_render") == job_id]

    def unfinished(self) -> list[Job]:
        return self.recent(set(TRANSITIONS), limit=-1)

    # Budget and ledger

    def budget(self) -> Budget:
        row = self._db.execute("SELECT value FROM settings WHERE key = ?", (BUDGET_KEY,)).fetchone()
        return Budget.model_validate_json(row[0]) if row else Budget()

    def save_budget(self, budget: Budget) -> Budget:
        self._db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (BUDGET_KEY, budget.model_dump_json()),
        )
        return budget

    def committed_since(self, start: datetime) -> Decimal:
        """Reserved plus settled spend of the jobs approved at or after `start`."""
        rows = self._db.execute(
            "SELECT usd FROM ledger WHERE state != 'released' AND reserved_at >= ?", (_instant(start),)
        ).fetchall()
        return sum((Decimal(row[0]) for row in rows), Decimal(0))

    def ledger(self, job_id: str | None = None, limit: int = 100) -> list[LedgerEntry]:
        """Newest first; only `job_id`'s entry when given."""
        query, parameters = "SELECT job_id, model, usd, state, reserved_at, closed_at FROM ledger", []
        if job_id is not None:
            query, parameters = query + " WHERE job_id = ?", [job_id]
        rows = self._db.execute(query + " ORDER BY reserved_at DESC LIMIT ?", (*parameters, limit)).fetchall()
        fields = ("job_id", "model", "usd", "state", "reserved_at", "closed_at")
        return [LedgerEntry.model_validate(dict(zip(fields, row, strict=True))) for row in rows]

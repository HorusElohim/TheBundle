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

"""Storyboards: named boards of shots in an explicit order, each shot a library workflow with its inputs.

A shot only plans a run. The operator submits it, as a job through the job service like any other run, and the job
names its shot (`Job.shot`) from its first write; a shot's attempts and their verified outputs are the jobs that name
it, so a retry adds an attempt and loses none, and no second record of them can drift.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from bundle.core.data import Data, Field

from .jobs import now

NAME_LENGTH = 120


class StoryboardError(Exception):
    """A storyboard request Studio refuses; `status` is the HTTP status that says why."""

    status = 422


class StoryboardNotFound(StoryboardError):
    status = 404


class StoryboardConflict(StoryboardError):
    status = 409


def _new_id() -> str:
    return uuid.uuid4().hex


def board_name(text: str) -> str:
    name = text.strip()
    if not 0 < len(name) <= NAME_LENGTH:
        raise StoryboardError(f"A storyboard name has 1 to {NAME_LENGTH} characters.")
    return name


class Shot(Data):
    id: str = Field(default_factory=_new_id)
    title: str = ""
    notes: str = ""
    workflow: str | None = None  # a workflow of the library, run with `values` for its detected inputs
    values: dict[str, Any] = Field(default_factory=dict)


class Storyboard(Data):
    id: str = Field(default_factory=_new_id)
    name: str
    created_at: datetime = Field(default_factory=now)
    updated_at: datetime = Field(default_factory=now)
    shots: list[Shot] = Field(default_factory=list)  # in the board's order

    def shot(self, shot_id: str) -> Shot:
        if (shot := next((shot for shot in self.shots if shot.id == shot_id), None)) is None:
            raise StoryboardNotFound(f"Storyboard {self.name!r} has no shot {shot_id}")
        return shot

    def renamed(self, name: str) -> Storyboard:
        return self.model_copy(update={"name": board_name(name)})

    def with_shots(self, shots: list[Shot]) -> Storyboard:
        return self.model_copy(update={"shots": shots})

    def replaced(self, shot: Shot) -> Storyboard:
        self.shot(shot.id)
        return self.with_shots([shot if old.id == shot.id else old for old in self.shots])

    def without(self, shot_id: str) -> Storyboard:
        self.shot(shot_id)
        return self.with_shots([shot for shot in self.shots if shot.id != shot_id])

    def reordered(self, order: list[str]) -> Storyboard:
        """The same shots in `order`, which names every shot of the board exactly once."""
        if len(order) != len(self.shots) or set(order) != {shot.id for shot in self.shots}:
            raise StoryboardConflict("The order must name every shot of the board exactly once; reload the board.")
        return self.with_shots([self.shot(shot_id) for shot_id in order])


class StoryboardStore:
    """Storyboards in one SQLite file: one row per board, the typed record (shots in order) as JSON."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS storyboards (id TEXT PRIMARY KEY, updated_at TEXT NOT NULL, record TEXT NOT NULL)"
        )

    def close(self) -> None:
        self._db.close()

    def _read(self, board_id: str) -> Storyboard:
        row = self._db.execute("SELECT record FROM storyboards WHERE id = ?", (board_id,)).fetchone()
        if row is None:
            raise StoryboardNotFound(f"No storyboard {board_id}")
        return Storyboard.model_validate_json(row[0])

    def _write(self, board: Storyboard) -> Storyboard:
        self._db.execute(
            "INSERT INTO storyboards (id, updated_at, record) VALUES (?, ?, ?)"
            " ON CONFLICT (id) DO UPDATE SET updated_at = excluded.updated_at, record = excluded.record",
            (board.id, board.updated_at.isoformat(), board.model_dump_json()),
        )
        return board

    def boards(self) -> list[Storyboard]:
        """Most recently changed first."""
        rows = self._db.execute("SELECT record FROM storyboards ORDER BY updated_at DESC").fetchall()
        return [Storyboard.model_validate_json(row[0]) for row in rows]

    def get(self, board_id: str) -> Storyboard:
        return self._read(board_id)

    def create(self, name: str) -> Storyboard:
        return self._write(Storyboard(name=board_name(name)))

    def change(self, board_id: str, edit: Callable[[Storyboard], Storyboard]) -> Storyboard:
        """Apply `edit` to the stored board and write the result in one transaction; a refused edit writes nothing."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            board = self._write(edit(self._read(board_id)).model_copy(update={"updated_at": now()}))
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")
        return board

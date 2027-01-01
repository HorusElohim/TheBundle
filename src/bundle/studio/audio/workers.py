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

"""Who does the heavy work, and how much of it at once: whatever the owner asks for, only so many downloads, conversions and
beat searches run together, and the rest wait in the order they came. The computer stays free for music and rekordbox."""

from __future__ import annotations

import asyncio
import os

DOWNLOADS = 3  # more would not come faster, and YouTube refuses who asks too much


class Stage:
    """The workers of one kind of work: `async with stage` waits for a free one."""

    def __init__(self, size: int) -> None:
        self.size, self.busy = size, 0
        self._turns = asyncio.Semaphore(size)

    async def __aenter__(self) -> None:
        await self._turns.acquire()
        self.busy += 1

    async def __aexit__(self, *_: object) -> None:
        self.busy -= 1
        self._turns.release()


class Workers:
    """`cores` decides about the work the processor does; downloads only wait for the network."""

    def __init__(self, cores: int | None = None) -> None:
        cores = cores or os.cpu_count() or 1
        self.search = Stage(2)  # a link lookup must not wait behind a long download
        self.get = Stage(DOWNLOADS)
        self.convert = Stage(max(1, min(2, cores // 4)))
        self.beat = Stage(max(1, min(3, cores // 4)))  # each holds a whole song in memory

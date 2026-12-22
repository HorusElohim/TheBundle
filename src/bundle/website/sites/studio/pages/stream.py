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

"""Send a queue to a listening WebSocket client until either side ends."""

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect


async def _send(websocket: WebSocket, queue: asyncio.Queue, encode: Callable[[Any], str]) -> None:
    while True:
        await websocket.send_text(encode(await queue.get()))


async def _until_closed(websocket: WebSocket) -> None:
    """The client only listens; its next message is the close, which must end the stream at once."""
    while (await websocket.receive())["type"] != "websocket.disconnect":
        pass


async def stream(websocket: WebSocket, queue: asyncio.Queue, encode: Callable[[Any], str]) -> None:
    tasks = [asyncio.create_task(_send(websocket, queue, encode)), asyncio.create_task(_until_closed(websocket))]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
    for task in done:
        error = task.exception()
        if error is not None and not isinstance(error, (WebSocketDisconnect, OSError)):
            raise error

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

"""DJ controllers Studio understands, each described by one JSON file here: where its controls are, what they send, how
they light up and what they are for. A new device is a new file; the pages and the MIDI decoder read it as data."""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Literal

from bundle.core.data import Data, Field, model_validator

ADDRESS = r"^[89AB][0-9A-F] [0-7][0-9A-F]$"  # a MIDI message's status and first data byte, in hex
Role = Literal[
    "press", "shift", "hold", "touch",  # on or off
    "value",  # 0 to 1; with `fine`, 14 bits over two messages
    "turn", "side", "search",  # a jog wheel's steps around 0x40: its top, its edge, its top with SHIFT
    "step", "step_shift",  # an endless knob's steps: up from 0x01, down from 0x7F
    "pad", "pad_shift",  # on or off; each pad mode adds 0x10 to the address
    "position",  # a switch's position, on or off
]  # fmt: skip


class Message(Data):
    on: str = Field(pattern=ADDRESS)
    role: Role
    fine: str | None = Field(default=None, pattern=ADDRESS)
    position: str | None = None


class Control(Data):
    id: str
    label: str
    short: str | None = None  # what is printed beside it, when that is not the label; "" for nothing
    kind: Literal["button", "pad", "knob", "fader", "slider", "encoder", "jog", "switch", "meter"]
    deck: Literal[1, 2] | None = None
    x: float
    y: float
    w: float
    h: float
    help: str
    messages: list[Message]
    light: str | None = Field(default=None, pattern=ADDRESS)  # what Studio sends to light it


class Device(Data):
    id: str
    name: str
    maker: str
    port: str  # what the name of its MIDI port contains
    width: float
    height: float
    pad_modes: list[str] = Field(default_factory=list, max_length=8)
    source: str  # the document its messages come from
    controls: list[Control]

    @model_validator(mode="after")
    def one_control_per_message(self) -> Device:
        heard: dict[str, str] = {}
        for control in self.controls:
            for message in control.messages:
                status, data = message.on.split()
                modes = len(self.pad_modes) if message.role.startswith("pad") else 1
                addresses = [f"{status} {int(data, 16) + 16 * mode:02X}" for mode in range(modes)]
                for address in [*addresses, *([message.fine] if message.fine else [])]:
                    if address in heard:
                        raise ValueError(f"{address} belongs to both {heard[address]} and {control.id}")
                    heard[address] = control.id
        return self


@cache
def devices() -> dict[str, Device]:
    found = (Device.model_validate_json(file.read_bytes()) for file in sorted(Path(__file__).parent.glob("*.json")))
    return {device.id: device for device in found}

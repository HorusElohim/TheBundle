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

import pytest
from test_montage import FakeReceiver

from bundle.studio import exchange


@pytest.fixture(autouse=True)
def studio_home(tmp_path, monkeypatch):
    """Studio keeps its jobs and workflow library under the home directory by default: never the real one in tests."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


@pytest.fixture
def receiver(tmp_path, monkeypatch) -> FakeReceiver:
    """Montage's receiver, as the fake the media tests transfer through."""
    fake = FakeReceiver(tmp_path / "receiver")
    monkeypatch.setattr(exchange, "open_receiver", lambda root, output, share: fake)
    return fake

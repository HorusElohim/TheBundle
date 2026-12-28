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

"""The device descriptions, as the shipped site serves them to the browser that talks to the controller."""

import pytest
from fastapi.testclient import TestClient

from bundle.studio import StudioSettings
from bundle.studio.devices import Device, devices
from bundle.website.core.app import create_app
from bundle.website.sites.studio import site_manifest


def test_the_flx4_is_described_with_one_control_per_message(tmp_path):
    settings = StudioSettings(gpu_command=("true",), comfy_port=9, workflow_seeds=None, data_dir=tmp_path / "studio")
    with TestClient(create_app(site_manifest(settings))) as app:
        (flx4,) = app.get("/api/devices").json()
        page, unknown = app.get("/devices/ddj-flx4"), app.get("/devices/nothing")
    assert page.status_code == 200 and "DDJ-FLX4" in page.text and unknown.status_code == 404
    controls = {control["id"]: control for control in flx4["controls"]}
    assert controls["low_2"]["messages"] == [{"on": "B1 0F", "role": "value", "fine": "B1 2F", "position": None}]
    assert controls["play_1"]["light"] == "90 0B"
    assert all(control["help"] for control in controls.values())
    inside = [c for c in flx4["controls"] if 0 <= c["x"] <= flx4["width"] - c["w"] and 0 <= c["y"] <= flx4["height"] - c["h"]]
    assert len(inside) == len(flx4["controls"])

    twin = devices()["ddj-flx4"].model_dump(mode="json")
    twin["controls"][1]["messages"].append({"on": "97 41", "role": "press"})  # pad 2 of deck 1 in keyboard mode
    with pytest.raises(ValueError, match="97 41 belongs to both"):
        Device.model_validate(twin)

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

from http import HTTPStatus


def test_excalidraw_page_and_assets(client):
    response = client.get("/excalidraw")
    assert response.status_code == HTTPStatus.OK
    assert "Excalidraw" in response.text
    assert "excalidraw-embed" in response.text

    script = client.get("/excalidraw/app.js")
    assert script.status_code == HTTPStatus.OK
    assert "excalidraw-web/index.html" in script.text


def test_excalidraw_loads_its_drawing_assets_from_the_cdn(client):
    response = client.get("/excalidraw")

    assert "https://excalidraw.nyc3.cdn.digitaloceanspaces.com" in response.headers["Content-Security-Policy"]

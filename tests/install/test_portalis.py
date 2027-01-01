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

"""`bundle install portalis` through the shipped command, with stand-ins for `gh` and `uv` on the PATH."""

import hashlib
import sys

import pytest
from click.testing import CliRunner

from bundle.cli import main
from bundle.install import portalis

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the stand-ins are shell scripts")


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A computer whose `gh` delivers `wheel` and whose `uv` writes down what it was asked."""
    tools = tmp_path / "bin"
    tools.mkdir()
    scripts = {
        "gh": f'echo "$@" > {tmp_path}/gh.txt; for last; do :; done; printf wheel > "$last/{{name}}"',
        "uv": f'echo "$@" > {tmp_path}/uv.txt',
    }
    monkeypatch.setattr(portalis.platform, "system", lambda: "Linux")
    monkeypatch.setattr(portalis.platform, "machine", lambda: "x86_64")
    for name, script in scripts.items():
        (tools / name).write_text("#!/bin/sh\n" + script.replace("{name}", portalis.wheel()[0]) + "\n")
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    return tmp_path


def run():
    return CliRunner().invoke(main, ["install", "portalis"])


def test_the_pinned_wheel_is_installed_into_the_running_environment(host, monkeypatch):
    digest = hashlib.sha256(b"wheel").hexdigest()
    monkeypatch.setitem(portalis.WHEELS, ("Linux", "x86_64"), ("linux_x86_64", digest))
    result = run()
    assert result.exit_code == 0, result.output
    assert f"release download {portalis.RELEASE} --repo {portalis.REPOSITORY}" in (host / "gh.txt").read_text()
    asked = (host / "uv.txt").read_text()
    assert f"--python {sys.executable}" in asked and "linux_x86_64.whl" in asked


def test_a_file_with_another_digest_is_never_installed(host):
    result = run()
    assert result.exit_code != 0 and "nothing was installed" in result.output
    assert not (host / "uv.txt").exists()


def test_a_platform_without_a_build_is_told_so(host, monkeypatch):
    monkeypatch.setattr(portalis.platform, "machine", lambda: "riscv64")
    result = run()
    assert result.exit_code != 0 and "no build for Linux riscv64" in result.output
    assert not (host / "gh.txt").exists()

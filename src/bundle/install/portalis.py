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

"""The `portalis-peer` binding: a prebuilt wheel per platform, from a release of the private PortalisApp repository.

The GitHub CLI downloads it with the user's own login. Its digest is pinned here, and only a file that matches it is
installed, into the environment this command runs in.
"""

import hashlib
import platform
import shutil
import sys
import tempfile
from pathlib import Path

from bundle.core.process import Process, ProcessError

REPOSITORY = "HorusElohim/PortalisApp"
VERSION = "0.2.0"
RELEASE = f"portalis-peer-v{VERSION}"
# (system, machine) -> the wheel's platform tag and SHA-256.
WHEELS = {
    ("Linux", "x86_64"): ("linux_x86_64", "3ac91533a026a58d47ccdfa61650253cc5bb4807adb2083d9e204cb63458fffa"),
    ("Linux", "aarch64"): ("linux_aarch64", "5ada83f1c54ab21a76d447d20375b101817f997d7799b7227062baad51f02ee6"),
    ("Darwin", "arm64"): ("macosx_11_0_arm64", "4b439dcf6083b92ac97c5fae0cfe189cee3d1a6df50cc52de2a1d41555cac4cf"),
}
QR_CODES = "segno"  # Studio's own dependency for the share link's QR code, missing where only its code was updated


class InstallError(Exception):
    """Why nothing was installed, in words for the user."""


async def install() -> None:
    """Download this platform's wheel, check it, and install it for the running Python."""
    name, digest = wheel()
    with tempfile.TemporaryDirectory(prefix="portalis-peer-") as folder:
        path = await download(name, Path(folder))
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise InstallError(f"{name} is not the file TheBundle expects; nothing was installed.")
        await run([*installer(), str(path), QR_CODES], "The installation failed")


def wheel() -> tuple[str, str]:
    """The file name and digest of the wheel for this computer."""
    host = platform.system(), platform.machine()
    if host not in WHEELS:
        raise InstallError(f"Portalis has no build for {' '.join(host)} yet.")
    tag, digest = WHEELS[host]
    return f"portalis_peer-{VERSION}-cp310-abi3-{tag}.whl", digest


async def download(name: str, folder: Path) -> Path:
    gh = shutil.which("gh")
    if gh is None:
        raise InstallError("Portalis is downloaded with the GitHub CLI: install gh, then run `gh auth login`.")
    command = [gh, "release", "download", RELEASE, "--repo", REPOSITORY, "--pattern", name, "--dir", str(folder)]
    await run(command, "The download failed; `gh auth login` must use an account that can read PortalisApp")
    return folder / name


def installer() -> list[str]:
    """uv where there is one: an environment uv made has no pip."""
    uv = shutil.which("uv")
    if uv:
        return [uv, "pip", "install", "--python", sys.executable]
    return [sys.executable, "-m", "pip", "install"]


async def run(command: list[str], failure: str) -> None:
    try:
        await Process()(command)
    except ProcessError as error:
        raise InstallError(f"{failure}: {error.result.stderr.strip()}") from None

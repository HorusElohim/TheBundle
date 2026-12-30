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

import rich_click as click

from bundle.core import logger, tracer

from . import portalis as peer

log = logger.get_logger(__name__)


@click.group()
@tracer.Sync.decorator.call_raise
async def install() -> None:
    """Install the native companions PyPI does not carry."""


@install.command()
@tracer.Sync.decorator.call_raise
async def portalis() -> None:
    """Add Portalis to this environment, so Studio can receive and share files."""
    try:
        await peer.install()
    except peer.InstallError as error:
        raise click.ClickException(str(error)) from None
    log.info("Portalis %s is installed. Restart Studio, then open its Portalis page.", peer.VERSION)

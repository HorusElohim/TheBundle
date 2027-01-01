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

"""The owner's limits on paid generation, and the one rule that admits a paid request.

A paid job reserves its estimate when the owner approves it; the reservation settles when the provider completes
the job and is released when it ends any other way. Committed spend is what is reserved plus what is settled.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from bundle.core.data import Data, Field

LedgerState = Literal["reserved", "settled", "released"]


class Budget(Data):
    """The owner's switch and caps in USD; paid generation starts switched off."""

    paid_enabled: bool = False
    per_job_usd: Decimal = Field(default=Decimal("2"), ge=0)
    daily_usd: Decimal = Field(default=Decimal("10"), ge=0)
    monthly_usd: Decimal = Field(default=Decimal("50"), ge=0)


class LedgerEntry(Data):
    """One approved paid job: its estimate, reserved at approval and then settled or released, never both."""

    job_id: str
    model: str
    usd: Decimal
    state: LedgerState = "reserved"
    reserved_at: datetime
    closed_at: datetime | None = None


class Spend(Data):
    """Committed spend (reserved + settled) of the current local day and month."""

    today: Decimal
    month: Decimal


def period_starts(moment: datetime) -> tuple[datetime, datetime]:
    """The start of `moment`'s day and month in the host's local time zone."""
    local = moment.astimezone()
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return day, day.replace(day=1)


def remaining(budget: Budget, spend: Spend) -> dict[str, Decimal]:
    """What one more job may still cost under each cap."""
    return {
        "per_job": budget.per_job_usd,
        "today": max(budget.daily_usd - spend.today, Decimal(0)),
        "month": max(budget.monthly_usd - spend.month, Decimal(0)),
    }


def refusal(budget: Budget, spend: Spend, usd: Decimal | None) -> str | None:
    """Why a paid job estimated at `usd` may not be sent now, or None when every limit admits it.

    A cap admits a job that reaches it exactly and refuses one that would pass it."""
    if not budget.paid_enabled:
        return "Paid generation is switched off. Turn it on in Budget."
    if usd is None:
        return "This job has no estimate. Estimate it again."
    if usd > budget.per_job_usd:
        return f"The estimate ${usd} is above the per-job cap of ${budget.per_job_usd}."
    if spend.today + usd > budget.daily_usd:
        return f"${usd} more would pass today's cap of ${budget.daily_usd} (${spend.today} committed)."
    if spend.month + usd > budget.monthly_usd:
        return f"${usd} more would pass this month's cap of ${budget.monthly_usd} (${spend.month} committed)."
    return None

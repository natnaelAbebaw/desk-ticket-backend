"""The interface to a company's own systems: payouts, devices, orders.

This is live data. It changes every minute and belongs to one customer, so it is never
copied into the knowledge base. The agent reads it through tools (app/agent/tools.py)
at the moment a draft is written.
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol


class LiveDataError(Exception):
    """The system could not be reached or failed. Not the customer's fault, and not
    something the model can fix by asking differently."""


class NotFound(Exception):
    """No such record in this customer's account. A normal answer: the model is told,
    and can say so or try another order number."""


@dataclass(frozen=True)
class AccountScope:
    """Whose data a lookup may see. Built by our code from the logged-in staff member's
    workspace and the ticket's requester. Never from anything the model writes: a model
    that is talked into asking for another account has no way to name it.
    """

    workspace_id: uuid.UUID
    # Real connectors pick the company's API credentials by workspace; the demo picks
    # its data by slug, which is stable across `make seed-reset` (ids are not).
    workspace_slug: str
    account_ref: str


@dataclass(frozen=True)
class Payout:
    id: str
    amount: Decimal
    currency: str
    created: date
    status: str  # paid, in_transit, on_hold
    arrives: date | None = None
    hold_reason: str | None = None


@dataclass(frozen=True)
class Device:
    id: str
    kind: str  # "K2 reader", "K2 Go reader", "receipt printer", "kitchen display"
    status: str  # online, offline, locked
    last_seen: datetime
    firmware: str | None = None
    network: str | None = None
    last_error: str | None = None


@dataclass(frozen=True)
class Order:
    id: str
    created: date
    channel: str  # in_person, online
    items: str
    total: Decimal
    currency: str
    status: str  # paid, refunded, partially_refunded, disputed
    fee: Decimal
    refunded: Decimal = Decimal("0")
    fee_returned: Decimal = Decimal("0")
    dispute: str | None = None


class LiveData(Protocol):
    """Read-only on purpose. Milestone 7 has no tools that change anything: an agent
    talked into misbehaving can then, at worst, read what this customer could see
    anyway."""

    async def payouts(self, scope: AccountScope, *, status: str | None) -> list[Payout]:
        """Newest first. Raises NotFound if the account does not exist here."""
        ...

    async def devices(self, scope: AccountScope) -> list[Device]: ...

    async def order(self, scope: AccountScope, order_id: str) -> Order:
        """Raises NotFound unless the order belongs to this account."""
        ...

    async def aclose(self) -> None: ...

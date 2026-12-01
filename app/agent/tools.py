"""The tools the agent may ask for, and how each one runs.

A tool is three things:

- what the model reads: a name, a description, and its arguments;
- how its arguments are checked: a Pydantic model. The model's arguments are user input,
  as untrusted as a form field, and are validated the same way;
- what it does: a function of (live data, scope, checked arguments) that returns text.

Note what is NOT an argument: the workspace and the customer. Those come in `scope`,
built by our code from the login and the ticket. The model can only fill in business
details (which order, which payout status), so no wording in a ticket can point a tool
at another customer's data.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator

from app.live import AccountScope, Device, LiveData, Order, Payout

# Payouts listed per lookup. The newest are what support questions are about, and a
# long list would push the rules out of a small model's attention.
PAYOUT_LIMIT = 5


class _Args(BaseModel):
    # Unknown keys are dropped, not rejected. The step schema shares one "args" object
    # between all tools, so a model may send get_order a leftover "status"; and a model
    # that adds "account_id" gets nothing from it, because nothing reads it.
    model_config = ConfigDict(extra="ignore")


class NoArgs(_Args):
    pass


class PayoutArgs(_Args):
    status: Literal["paid", "in_transit", "on_hold"] | None = None


class OrderArgs(_Args):
    order_id: str

    @field_validator("order_id")
    @classmethod
    def normalize(cls, value: str) -> str:
        # Customers write "#5531", "ord-5531", or "5531"; the system knows "ORD-5531".
        digits = value.strip().upper().removeprefix("#").removeprefix("ORD-").removeprefix("ORD")
        digits = digits.strip()
        if not digits.isdigit() or len(digits) > 10:
            raise ValueError("an order number looks like ORD-5531")
        return f"ORD-{digits}"


Run = Callable[[LiveData, AccountScope, Any], Awaitable[str]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args: type[_Args]
    # JSON schema of the arguments, for the step schema. Written out by hand rather than
    # generated: what constrained decoding supports varies, and plain enums and strings
    # work everywhere. The Pydantic model above is what is enforced.
    properties: dict[str, Any]
    run: Run


# ------------------------------------------------------------------- formatting
# Results are plain sentences, not JSON. The model reads them, and the answer's quotes
# are checked against them word for word, so they must read naturally: "status on
# hold" can be quoted, {"status": "on_hold"} cannot.


def _money(amount: Decimal, currency: str) -> str:
    return f"{amount:.2f} {currency}"


def _payout(payout: Payout) -> str:
    status = payout.status.replace("_", " ")
    text = f"Payout {payout.id}: {_money(payout.amount, payout.currency)}, created "
    text += f"{payout.created.isoformat()}, status {status}."
    if payout.arrives:
        verb = "arrived" if payout.status == "paid" else "expected to arrive"
        text += f" {verb.capitalize()} {payout.arrives.isoformat()}."
    if payout.hold_reason:
        text += f" Hold reason: {payout.hold_reason}."
    return text


def _device(device: Device) -> str:
    seen = device.last_seen.strftime("%Y-%m-%d %H:%M UTC")
    text = f"{device.kind} {device.id}: {device.status}, last seen {seen}."
    if device.firmware:
        text += f" Firmware {device.firmware}."
    if device.network:
        text += f" Network {device.network}."
    if device.last_error:
        text += f" Last error: {device.last_error}."
    return text


def _order(order: Order) -> str:
    def money(amount: Decimal) -> str:
        return _money(amount, order.currency)

    status = order.status.replace("_", " ")
    channel = order.channel.replace("_", " ")
    text = (
        f"Order {order.id}: {order.items}, {money(order.total)}, {channel}, created "
        f"{order.created.isoformat()}, status {status}. Fee charged {money(order.fee)}."
    )
    if order.refunded:
        kept = order.fee - order.fee_returned
        text += (
            f" Refunded {money(order.refunded)}. Fee returned {money(order.fee_returned)}, "
            f"fee kept {money(kept)}."
        )
    if order.dispute:
        text += f" Dispute: {order.dispute}."
    return text


# ------------------------------------------------------------------- the tools


async def _get_payouts(live: LiveData, scope: AccountScope, args: PayoutArgs) -> str:
    payouts = (await live.payouts(scope, status=args.status))[:PAYOUT_LIMIT]
    if not payouts:
        which = f" with status {args.status.replace('_', ' ')}" if args.status else ""
        return f"No payouts{which} in this customer's account."
    return "\n".join(_payout(payout) for payout in payouts)


async def _get_devices(live: LiveData, scope: AccountScope, args: NoArgs) -> str:
    devices = await live.devices(scope)
    if not devices:
        return "No devices are registered to this customer's account."
    return "\n".join(_device(device) for device in devices)


async def _get_order(live: LiveData, scope: AccountScope, args: OrderArgs) -> str:
    return _order(await live.order(scope, args.order_id))


TOOLS: dict[str, Tool] = {
    tool.name: tool
    for tool in (
        Tool(
            "get_payouts",
            "The customer's latest payouts: amount, dates, status, and why one is on "
            "hold. For questions about missing, late, or held money.",
            PayoutArgs,
            {"status": {"type": "string", "enum": ["paid", "in_transit", "on_hold"]}},
            _get_payouts,
        ),
        Tool(
            "get_devices",
            "The customer's card readers, printers, and kitchen displays: online or "
            "offline, last seen, firmware, network, last error. For hardware problems.",
            NoArgs,
            {},
            _get_devices,
        ),
        Tool(
            "get_order",
            "One order by its number (like ORD-5531): items, total, fee, refunds, "
            "disputes. Only for an order number written in the ticket.",
            OrderArgs,
            {"order_id": {"type": "string"}},
            _get_order,
        ),
    )
}

# The step that ends the lookups. Not a tool: nothing runs.
FINISH = "finish"

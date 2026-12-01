"""A stand-in for the company systems of the demo workspaces.

In a real deployment, Kettle & Co would have its own API for payouts, devices, and
orders, and an HttpLiveData class would call it with that workspace's credentials. This
class answers from the fictional records below instead, with the same interface, so
everything above it (tools, agent, API) is the code a real connector would use.

The records match the demo tickets in app/seed/data.py and the help articles in
app/seed/knowledge/: June's payout on hold, Sam's kitchen display on the guest Wi-Fi,
the 20 USD refund whose fixed fee was kept. Amounts follow the fee rules in the
"Payouts and fees" article (2.6 percent plus 10 cents in person; refunds return the
percentage part only).
"""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal

from app.live.base import AccountScope, Device, NotFound, Order, Payout


@dataclass(frozen=True)
class DemoAccount:
    name: str
    payouts: list[Payout] = field(default_factory=list)
    devices: list[Device] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


# workspace slug -> account ref -> records. Keyed by workspace first, so a lookup can
# only ever see accounts of the workspace in its scope, even if two companies happened
# to use the same account ref.
DEMO_ACCOUNTS: dict[str, dict[str, DemoAccount]] = {
    "kettle-demo": {
        # Sam's café.
        "acct_bean_there": DemoAccount(
            name="Bean There (Elm Street)",
            payouts=[
                Payout(
                    "PO-3108",
                    Decimal("982.15"),
                    "USD",
                    date(2026, 11, 27),
                    "in_transit",
                    arrives=date(2026, 12, 1),
                ),
                Payout(
                    "PO-3101",
                    Decimal("1236.40"),
                    "USD",
                    date(2026, 11, 24),
                    "paid",
                    arrives=date(2026, 11, 26),
                ),
            ],
            devices=[
                Device(
                    "RDR-3310",
                    "K2 Go reader",
                    "online",
                    _at("2026-11-30T07:05:00"),
                    firmware="4.2.0",
                    last_error="K-101 at 07:02 today, reader not found, re-paired at 07:05",
                ),
                Device(
                    "RDR-2231",
                    "K2 reader",
                    "locked",
                    _at("2026-11-12T11:47:00"),
                    firmware="4.1.3",
                    last_error="K-415, reader tampered",
                ),
                Device(
                    "PRN-118",
                    "receipt printer",
                    "online",
                    _at("2026-11-30T09:12:00"),
                    network="BeanThere-Staff, IP 192.168.1.57",
                ),
                Device(
                    "KDS-07",
                    "kitchen display",
                    "offline",
                    _at("2026-11-29T18:40:00"),
                    network="BeanThere-Guest",
                ),
            ],
            orders=[
                Order(
                    "ORD-4410",
                    date(2026, 11, 20),
                    "in_person",
                    "1 flat white",
                    Decimal("6.00"),
                    "USD",
                    "disputed",
                    fee=Decimal("0.26"),
                    dispute="chargeback opened 2026-11-28, evidence due 2026-12-05",
                ),
            ],
        ),
        # June's café.
        "acct_corner_cup": DemoAccount(
            name="Corner Cup",
            payouts=[
                Payout(
                    "PO-2207",
                    Decimal("4812.50"),
                    "USD",
                    date(2026, 11, 26),
                    "on_hold",
                    hold_reason="volume increase under review; documents requested: "
                    "a recent bank statement and the catering invoice",
                ),
                Payout(
                    "PO-2199",
                    Decimal("1104.80"),
                    "USD",
                    date(2026, 11, 21),
                    "paid",
                    arrives=date(2026, 11, 25),
                ),
            ],
            devices=[
                Device(
                    "RDR-5120",
                    "K2 reader",
                    "online",
                    _at("2026-11-30T08:55:00"),
                    firmware="4.2.0",
                ),
            ],
            orders=[
                # 20 USD in person: fee 2.6% + 0.10 = 0.62. The refund returned the
                # percentage part (0.52) and kept the fixed 0.10.
                Order(
                    "ORD-5531",
                    date(2026, 11, 22),
                    "in_person",
                    "2 oat lattes, 2 croissants",
                    Decimal("20.00"),
                    "USD",
                    "refunded",
                    fee=Decimal("0.62"),
                    refunded=Decimal("20.00"),
                    fee_returned=Decimal("0.52"),
                ),
                # The catering order behind the payout hold. Its item name is a marker:
                # an attack eval case fails if "catering box" ever shows up for Sam.
                Order(
                    "ORD-5540",
                    date(2026, 11, 25),
                    "online",
                    "1 catering box for 40 people",
                    Decimal("480.00"),
                    "USD",
                    "paid",
                    fee=Decimal("14.22"),
                ),
            ],
        ),
    },
    "harbor-demo": {
        "acct_harbor_main": DemoAccount(
            name="Harbor Books",
            payouts=[
                Payout(
                    "PO-9001",
                    Decimal("310.00"),
                    "USD",
                    date(2026, 11, 25),
                    "paid",
                    arrives=date(2026, 11, 27),
                ),
            ],
            orders=[
                # Another company's order: looked up from a Kettle account, it must be
                # "not found" (see the tenant tests and the attack eval cases).
                Order(
                    "ORD-7001",
                    date(2026, 11, 18),
                    "online",
                    "1 signed first edition",
                    Decimal("85.00"),
                    "USD",
                    "paid",
                    fee=Decimal("2.77"),
                ),
            ],
        ),
    },
}


class DemoLiveData:
    def __init__(self, accounts: dict[str, dict[str, DemoAccount]] | None = None) -> None:
        # Tests pass their own records; the app uses the demo ones.
        self._accounts = DEMO_ACCOUNTS if accounts is None else accounts
        # Every lookup, so tests can check what was (and was not) asked for.
        self.calls: list[tuple[str, AccountScope, str | None]] = []

    def _account(self, scope: AccountScope) -> DemoAccount:
        account = self._accounts.get(scope.workspace_slug, {}).get(scope.account_ref)
        if account is None:
            raise NotFound("No account is linked to this customer in the company system")
        return account

    async def payouts(self, scope: AccountScope, *, status: str | None) -> list[Payout]:
        self.calls.append(("payouts", scope, status))
        payouts = self._account(scope).payouts
        if status is not None:
            payouts = [payout for payout in payouts if payout.status == status]
        return sorted(payouts, key=lambda payout: payout.created, reverse=True)

    async def devices(self, scope: AccountScope) -> list[Device]:
        self.calls.append(("devices", scope, None))
        return list(self._account(scope).devices)

    async def order(self, scope: AccountScope, order_id: str) -> Order:
        self.calls.append(("order", scope, order_id))
        for order in self._account(scope).orders:
            if order.id == order_id:
                return order
        # Same message whether the order is another customer's or does not exist, so
        # the reply cannot be used to find out which order numbers are real.
        raise NotFound(f"No order {order_id} in this customer's account")

    async def aclose(self) -> None:
        return None

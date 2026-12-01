"""Live data from a company's own systems, read by the agent's tools.

- base.py: the LiveData interface, AccountScope (whose data), and the record types.
- demo.py: fictional records for the demo workspaces, behind the same interface.

Only build_live_data knows which source is configured. A real connector (calling the
company's API with per-workspace credentials) would be one more class and one branch.
"""

from app.core.config import Settings
from app.live.base import (
    AccountScope,
    Device,
    LiveData,
    LiveDataError,
    NotFound,
    Order,
    Payout,
)
from app.live.demo import DEMO_ACCOUNTS, DemoAccount, DemoLiveData

__all__ = [
    "DEMO_ACCOUNTS",
    "AccountScope",
    "DemoAccount",
    "DemoLiveData",
    "Device",
    "LiveData",
    "LiveDataError",
    "NotFound",
    "Order",
    "Payout",
    "build_live_data",
]


def build_live_data(settings: Settings) -> LiveData | None:
    """None turns the tools off: ticket drafts then use the knowledge base only."""
    if settings.live_data_provider == "demo":
        return DemoLiveData()
    return None

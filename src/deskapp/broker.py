"""Reads the owner's Interactive Brokers account. It never sends an order, and connects as read-only.

TWS or IB Gateway has to run on this computer, signed in by the owner. No password or key comes here.
"""

import asyncio
from datetime import UTC, datetime

from ib_async import IB, StartupFetch

from tradingdesk.config import BrokerConfig
from tradingdesk.tables import BrokerReading

NAME = "Interactive Brokers"


class BrokerError(RuntimeError):
    pass


def read(config: BrokerConfig, make: type = IB) -> list[BrokerReading]:
    """One reading per account. Call it from a worker thread, because it runs its own event loop."""
    return asyncio.run(_read(config, make))


async def _read(config: BrokerConfig, make: type) -> list[BrokerReading]:
    for port in config.ports:
        ib = make()
        try:
            await ib.connectAsync(config.host, port, clientId=config.client_id, timeout=config.timeout_seconds, readonly=True,
                                  fetchFields=StartupFetch.POSITIONS | StartupFetch.ACCOUNT_UPDATES | StartupFetch.SUB_ACCOUNT_UPDATES)
        except OSError:  # nothing listens there. A TimeoutError is one too
            ib.disconnect()
            continue
        try:
            accounts = [a for a in ib.managedAccounts() if a]
            if not accounts:
                raise BrokerError(f"{NAME} answered but named no account. Is it signed in?")
            return [_reading(ib, account) for account in accounts]
        finally:
            ib.disconnect()
    raise BrokerError("Nothing answered. Check that TWS or IB Gateway is open and signed in, and that "
                      "Enable ActiveX and Socket Clients is ticked.")


def _reading(ib: IB, account: str) -> BrokerReading:
    values = {v.tag: v for v in ib.accountValues(account) if v.tag in ("NetLiquidation", "TotalCashValue") and v.currency != "BASE"}
    try:
        equity, cash = (float(values[tag].value) for tag in ("NetLiquidation", "TotalCashValue"))
    except (KeyError, ValueError) as e:
        raise BrokerError(f"{NAME} did not send the account's value. Try again in a minute.") from e
    positions = []
    for item in ib.portfolio(account):
        if not item.position:
            continue
        each = item.contract
        positions.append({
            "ticker": each.symbol, "kind": each.secType, "currency": each.currency, "quantity": float(item.position),
            # A missing number stays missing.
            **{name: None if value is None else round(float(value), 4) for name, value in (
                ("price", item.marketPrice), ("value", item.marketValue), ("paid", item.averageCost), ("gain", item.unrealizedPNL))}})
    return BrokerReading(
        broker=NAME, account=account[-3:], practice=account.startswith("D"), read_at=datetime.now(UTC),
        currency=values["NetLiquidation"].currency, equity=equity, cash=cash,
        positions=sorted(positions, key=lambda p: -abs(p["value"] or 0)))

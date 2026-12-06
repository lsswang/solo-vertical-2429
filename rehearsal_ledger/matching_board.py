"""Matching board for the small joint desk (撮合盘).

The board keeps three things apart, exactly as the drill requires:

* **buyer max prices** (买方最高价) -- each buy order's limit;
* **seller existing service shares** (卖方现有服务份额) -- each sell order's
  offered units and ask;
* **traded paper orders** (已经成交的纸面单) -- the recorded trades.

An order is only *matched* against the **effective reference price** of the
index station: the execution price is the reference in force at the trade
moment, not the order's own limit.  A buy order participates only when its
limit covers the reference; a sell order only when its ask is at or below it.
Local sell orders are deducted (their remaining shares drop) as they fill.

The board also records, on every trade, the exact reference **version** and a
frozen **sample snapshot**, so an executed order can be audited later by its
trade id without depending on any later mutation of the station.  Because those
credentials live on the immutable reference/trade, a seller share may be
cancelled afterwards without disturbing the index evidence.

Buyers are served in **written queue order** (submission sequence).  A buyer
whose limit does not cover the reference is skipped; the next eligible buyer
takes the remaining share.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .index_station import IndexStation, ReferencePrice

OPEN = "open"
FILLED = "filled"
CANCELLED = "cancelled"


class BoardError(Exception):
    pass


@dataclass
class BuyOrder:
    order_id: str
    party: str
    limit_units: int          # 买方最高价
    units: int
    remaining_units: int
    seq: int                  # written queue position
    submitted_at: str
    status: str = OPEN

    def as_record(self) -> dict:
        return {
            "order_id": self.order_id, "side": "buy", "party": self.party,
            "limit_units": self.limit_units, "units": self.units,
            "remaining_units": self.remaining_units, "seq": self.seq,
            "submitted_at": self.submitted_at, "status": self.status,
        }


@dataclass
class SellOrder:
    order_id: str
    seller: str
    ask_units: int            # minimum acceptable price
    units: int                # existing service share
    remaining_units: int
    seq: int
    submitted_at: str
    status: str = OPEN

    def as_record(self) -> dict:
        return {
            "order_id": self.order_id, "side": "sell", "seller": self.seller,
            "ask_units": self.ask_units, "units": self.units,
            "remaining_units": self.remaining_units, "seq": self.seq,
            "submitted_at": self.submitted_at, "status": self.status,
        }


@dataclass(frozen=True)
class Trade:
    trade_id: str
    buyer: str
    buy_order_id: str
    seller_order_ids: Tuple[str, ...]
    units: int
    price_units: int                  # true execution price = reference price
    reference_version: int
    reference_committed_at: str
    sample_snapshot: Tuple[Tuple[str, str, int, int], ...]  # frozen credentials
    at: str

    def as_record(self) -> dict:
        return {
            "trade_id": self.trade_id, "buyer": self.buyer,
            "buy_order_id": self.buy_order_id,
            "seller_order_ids": list(self.seller_order_ids), "units": self.units,
            "price_units": self.price_units,
            "reference_version": self.reference_version,
            "reference_committed_at": self.reference_committed_at,
            "at": self.at,
        }


class MatchingBoard:
    """Order book + matching engine for the small joint desk."""

    def __init__(self, station: IndexStation):
        self.station = station
        self._buys: Dict[str, BuyOrder] = {}
        self._sells: Dict[str, SellOrder] = {}
        self._trades: Dict[str, Trade] = {}
        self._seq = 0

    # -- order entry -----------------------------------------------------

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def submit_buy(self, party: str, limit_units: int, units: int,
                   at: str, *, order_id: Optional[str] = None) -> BuyOrder:
        if units <= 0:
            raise BoardError("buy units must be positive")
        oid = order_id or f"B{len(self._buys) + 1}"
        if oid in self._buys:
            raise BoardError(f"duplicate buy order {oid!r}")
        order = BuyOrder(oid, party, limit_units, units, units,
                         self._next_seq(), at)
        self._buys[oid] = order
        return order

    def submit_sell(self, seller: str, ask_units: int, units: int,
                    at: str, *, order_id: Optional[str] = None) -> SellOrder:
        if units <= 0:
            raise BoardError("sell units must be positive")
        oid = order_id or f"S{len(self._sells) + 1}"
        if oid in self._sells:
            raise BoardError(f"duplicate sell order {oid!r}")
        order = SellOrder(oid, seller, ask_units, units, units,
                          self._next_seq(), at)
        self._sells[oid] = order
        return order

    # -- matching --------------------------------------------------------

    def match(self, at: str, *, max_units: Optional[int] = None,
              reference_version: Optional[int] = None) -> List[Trade]:
        """Match open orders against the reference in force at `at`.

        Execution price is the reference price itself.  Buyers are served in
        written queue order; a buyer only participates if its limit covers the
        price, a seller only if its ask does not exceed it.
        """
        ref = (self.station.reference(reference_version)
               if reference_version is not None
               else self.station.effective_reference(at))
        price = ref.price_units
        budget = max_units

        remaining_alloc = {oid: o.remaining_units for oid, o in self._sells.items()}
        new_trades: List[Trade] = []

        for buy in sorted(self._buys.values(), key=lambda o: o.seq):
            if budget is not None and budget <= 0:
                break
            if buy.status != OPEN or buy.remaining_units <= 0:
                continue
            if buy.limit_units < price:
                continue  # limit does not cover the effective reference
            want = buy.remaining_units
            if budget is not None:
                want = min(want, budget)

            allocations: List[Tuple[str, int]] = []
            for sell in sorted(self._sells.values(), key=lambda o: o.seq):
                if want <= 0:
                    break
                if sell.status != OPEN:
                    continue
                avail = remaining_alloc.get(sell.order_id, 0)
                if avail <= 0 or sell.ask_units > price:
                    continue
                take = min(want, avail)
                remaining_alloc[sell.order_id] -= take
                allocations.append((sell.order_id, take))
                want -= take

            filled = sum(u for _, u in allocations)
            if filled <= 0:
                continue

            for sell_id, take in allocations:
                sell = self._sells[sell_id]
                sell.remaining_units = remaining_alloc[sell_id]
                if sell.remaining_units == 0:
                    sell.status = FILLED
            buy.remaining_units -= filled
            if buy.remaining_units == 0:
                buy.status = FILLED

            trade = Trade(
                trade_id=f"T{len(self._trades) + len(new_trades) + 1}",
                buyer=buy.party,
                buy_order_id=buy.order_id,
                seller_order_ids=tuple(sid for sid, _ in allocations),
                units=filled,
                price_units=price,
                reference_version=ref.version,
                reference_committed_at=ref.committed_at,
                sample_snapshot=ref.sample_snapshot,
                at=at,
            )
            new_trades.append(trade)
            if budget is not None:
                budget -= filled

        for tr in new_trades:
            self._trades[tr.trade_id] = tr
        return new_trades

    # -- seller share cancellation --------------------------------------

    def cancel_sell(self, order_id: str) -> SellOrder:
        """Remove a seller's still-unfilled share (leaves index evidence intact)."""
        try:
            sell = self._sells[order_id]
        except KeyError:
            raise BoardError(f"unknown sell order {order_id!r}")
        if sell.status == CANCELLED:
            raise BoardError(f"sell order {order_id!r} already cancelled")
        sell.status = CANCELLED
        sell.remaining_units = 0
        return sell

    # -- read back -------------------------------------------------------

    def buyer_max(self, party: str) -> Optional[int]:
        """The highest limit among a party's open buy orders (买方最高价)."""
        limits = [o.limit_units for o in self._buys.values()
                  if o.party == party and o.status == OPEN]
        return max(limits) if limits else None

    def order(self, order_id: str):
        if order_id in self._buys:
            return self._buys[order_id]
        if order_id in self._sells:
            return self._sells[order_id]
        raise BoardError(f"unknown order {order_id!r}")

    def query_trade(self, trade_id: str) -> Trade:
        """Read a settled paper order back by its trade id (idempotent)."""
        try:
            return self._trades[trade_id]
        except KeyError:
            raise BoardError(f"unknown trade {trade_id!r}")

    def samples_used_by_trade(self, trade_id: str) -> List[dict]:
        """Audit which samples a trade's reference was built from, by trade id."""
        tr = self.query_trade(trade_id)
        return [
            {"sample_id": sid, "status": status,
             "price_units": price, "units": units}
            for sid, status, price, units in tr.sample_snapshot
        ]

    def orders(self) -> List[dict]:
        return ([o.as_record() for o in self._buys.values()]
                + [o.as_record() for o in self._sells.values()])

    def trades(self) -> List[dict]:
        return [t.as_record() for t in self._trades.values()]

    def market_snapshot(self) -> dict:
        """A single market entrance: orders and execution prices, in order."""
        return {
            "orders": self.orders(),
            "trades": self.trades(),
        }

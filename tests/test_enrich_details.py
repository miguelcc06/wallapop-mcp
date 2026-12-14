"""enrich_with_details: un 404 o un timeout no abortan el ranking."""

from __future__ import annotations

import asyncio

import pytest

from wallapop_intel.client import WallapopError
from wallapop_intel.models import ItemCard
from wallapop_intel.tools import common


def _cards(n: int) -> list[ItemCard]:
    return [ItemCard(id=f"id{i}", title=f"t{i}", price_eur=10.0) for i in range(n)]


class _FakeClient:
    def __init__(self, bad: set[str], slow: set[str] = frozenset()) -> None:
        self.bad, self.slow = bad, slow

    async def get_item_cached(self, item_id: str) -> dict:
        if item_id in self.slow:
            await asyncio.sleep(5)
        if item_id in self.bad:
            raise WallapopError("404")
        return {"id": item_id, "title": f"detail {item_id}", "price": {"amount": 10, "currency": "EUR"}}


def test_failed_detail_keeps_listing_card(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "client", lambda: _FakeClient({"id1"}))
    cards = _cards(4)
    out, stats = asyncio.run(common.enrich_with_details(cards, 3))
    assert [c.id for c in out] == [c.id for c in cards]
    assert out[1] is cards[1]
    assert (stats["ok"], stats["failed"], stats["timed_out"]) == (2, 1, 0)
    assert "1 de 3" in common.detail_note(stats)


def test_budget_cancels_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "client", lambda: _FakeClient(set(), {"id0"}))
    out, stats = asyncio.run(common.enrich_with_details(_cards(2), 2, budget_s=0.2))
    assert stats["timed_out"] == 1 and stats["ok"] == 1
    assert out[0].id == "id0"


def test_item_cache_and_inflight_dedupe() -> None:
    from wallapop_intel.client import WallapopClient
    from wallapop_intel.config import Settings

    calls: list[str] = []

    async def run() -> None:
        client = WallapopClient(Settings.from_env())

        async def fake(path: str, params=None):
            calls.append(path)
            await asyncio.sleep(0.05)
            return {"id": "x1"}

        client.request_json = fake  # type: ignore[method-assign]
        a, b = await asyncio.gather(client.get_item_cached("x1"), client.get_item_cached("x1"))
        c = await client.get_item_cached("x1")
        assert a is b is c

    asyncio.run(run())
    assert calls == ["/items/x1"]


def test_cancelled_waiter_returns_bucket_slot() -> None:
    from wallapop_intel.client import TokenBucket

    async def run() -> float:
        bucket = TokenBucket(1.0, 1.0, 0.0)
        await bucket.wait()
        task = asyncio.ensure_future(bucket.wait())
        await asyncio.sleep(0.05)
        before = bucket._next
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return before - bucket._next

    assert asyncio.run(run()) == pytest.approx(1.0, abs=0.05)

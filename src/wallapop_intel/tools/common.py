"""Helpers de tools: errores, resumen markdown y snapshots."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from fastmcp.exceptions import ToolError

from wallapop_intel.client import WallapopError, extract_cursor, extract_items
from wallapop_intel.context import client, store
from wallapop_intel.db import utcnow
from wallapop_intel.insights import apply_engagement
from wallapop_intel.models import ItemCard, ResponseFormat
from wallapop_intel.normalize import to_card, within_timeframe


def fail(exc: Exception) -> None:
    if isinstance(exc, ToolError):
        raise exc
    if isinstance(exc, WallapopError):
        raise ToolError(str(exc)) from exc
    raise ToolError(
        f"Error inesperado ({type(exc).__name__}): {exc}. "
        "Si es de red, reintenta una vez; si es 403, configura WALLAPOP_PROXY."
    ) from exc


def missing_user() -> None:
    raise ToolError(
        "Falta WALLAPOP_USER_ID. Pon tu id hash de Wallapop (p. ej. 'nzx5y8xd2562') o la URL completa "
        "de tu perfil (es.wallapop.com/user/<nombre>-<número>) y reinicia el servidor. "
        "Esta tool solo lee el perfil público; no inicia sesión."
    )


def render(fmt: ResponseFormat, summary: str, payload: Any) -> Any:
    if fmt == ResponseFormat.json:
        return payload
    return payload.model_copy(update={"summary": summary}) if hasattr(payload, "model_copy") else payload


def snapshot_card(card: ItemCard, keyword: str | None, method: str | None, reliability: str | None) -> None:
    store().add_snapshot(
        {
            "item_id": card.id,
            "captured_at": utcnow(),
            "keyword": (keyword or "").lower() or None,
            "title": card.title,
            "price_amount": card.price_eur,
            "currency": card.currency,
            "available": 0 if card.reserved else 1,
            "reserved": 1 if card.reserved else 0,
            "views": card.views,
            "favorites": card.favorites,
            "conversations": card.conversations,
            "metrics_method": method,
            "reliability": reliability,
            "seller_id": card.user_id,
            "category_id": card.category_id,
        }
    )


def cards_from_search(payload: dict[str, Any], timeframe: str, limit: int) -> tuple[list[ItemCard], str | None]:
    raw_items = extract_items(payload)
    cards: list[ItemCard] = []
    for raw in raw_items:
        if not within_timeframe(raw, timeframe):
            continue
        card = apply_engagement(to_card(raw))
        cards.append(card)
        if len(cards) >= limit:
            break
    return cards, extract_cursor(payload)


def bullets(cards: list[ItemCard]) -> str:
    lines = []
    for card in cards:
        price = f"{card.price_eur:.0f} {card.currency or 'EUR'}" if card.price_eur is not None else "s/p"
        extra = ""
        if card.views is not None or card.favorites is not None:
            extra = f" · {card.views or 0} visitas · {card.favorites or 0} fav"
        lines.append(f"- {card.title} ({card.id}) — {price} — {card.city or 'ubicación n/d'}{extra}")
    return "\n".join(lines) or "_Sin anuncios._"


_log = logging.getLogger(__name__)
DETAIL_CONCURRENCY = 3
DETAIL_BUDGET_S = 25.0


async def enrich_with_details(
    cards: list[ItemCard],
    cap: int,
    *,
    concurrency: int = DETAIL_CONCURRENCY,
    budget_s: float = DETAIL_BUDGET_S,
    on_detail: Callable[[ItemCard], None] | None = None,
) -> tuple[list[ItemCard], dict[str, int]]:
    """Pide la ficha de los primeros `cap` anuncios sin que uno roto aborte el resto.

    Un anuncio vendido o borrado (404) o cualquier error puntual deja la tarjeta del
    listado. Concurrencia acotada y tope de tiempo total: al agotarse se cancelan las
    fichas pendientes y se devuelve lo conseguido. Conserva el orden de entrada.
    """
    gate = asyncio.Semaphore(max(1, concurrency))
    result = list(cards)
    stats = {"requested": 0, "ok": 0, "failed": 0, "timed_out": 0}

    async def fetch(index: int) -> None:
        async with gate:
            raw = await client().get_item_cached(cards[index].id)
        rich = apply_engagement(to_card(raw))
        result[index] = rich
        if on_detail:
            on_detail(rich)

    indexes = list(range(min(cap, len(cards))))
    stats["requested"] = len(indexes)
    tasks = {asyncio.ensure_future(fetch(i)): i for i in indexes}
    if tasks:
        done, pending = await asyncio.wait(tasks, timeout=budget_s)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        stats["timed_out"] = len(pending)
        for task in done:
            exc = None if task.cancelled() is False and task.exception() is None else (
                WallapopError("cancelada") if task.cancelled() else task.exception()
            )
            if exc is None:
                stats["ok"] += 1
            else:
                stats["failed"] += 1
                _log.warning("Ficha %s no disponible: %s", cards[tasks[task]].id, exc)
    return result, stats


def detail_note(stats: dict[str, int]) -> str:
    skipped = stats["failed"] + stats["timed_out"]
    if not skipped:
        return ""
    return (
        f" {skipped} de {stats['requested']} fichas no se pudieron leer "
        f"({stats['failed']} con error o anuncio ya no disponible, {stats['timed_out']} por tiempo); "
        "se usa el dato del listado."
    )

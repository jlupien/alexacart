"""
Order flow routes:
1. GET /order/ — landing page
2. POST /order/start — fetch Alexa list, begin matching & searching
3. GET /order/progress/{session_id} — SSE stream for search progress
4. GET /order/review/{session_id} — review page with proposals
5. GET /order/search — search Instacart for a product (for product picker)
6. POST /order/commit — add items to Instacart cart and check off Alexa list
"""

import asyncio
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from html import escape as html_escape

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse
from sse_starlette.sse import EventSourceResponse
from sqlalchemy.orm import Session

from alexacart.app import templates
from alexacart.config import settings
from alexacart.db import SessionLocal, get_db
from alexacart.matching.duplicates import ItemIndex, find_similar_items, product_key
from alexacart.matching.matcher import (
    add_alias,
    add_preferred_product,
    create_grocery_item,
    find_match,
    normalize_text,
)
from alexacart.models import Alias, GroceryItem, OrderLog

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/order", tags=["order"])

# In-memory store for active order sessions
_sessions: dict[str, "OrderSession"] = {}


class OrderStatus(str, Enum):
    STARTING = "starting"
    LOGGING_IN = "logging_in"
    SEARCHING = "searching"
    READY = "ready"
    ERROR = "error"


@dataclass
class _PrefSnapshot:
    """Plain-Python snapshot of a PreferredProduct row.

    Why: the DB session must close before we make network calls, otherwise
    parallel searches exhaust the SQLAlchemy connection pool while holding
    connections across long Instacart API awaits.
    """
    id: int
    product_name: str
    product_url: str
    brand: str | None
    image_url: str | None
    size: str | None


@dataclass
class ProductOption:
    product_name: str
    product_url: str | None = None
    brand: str | None = None
    price: str | None = None
    image_url: str | None = None
    in_stock: bool = True
    item_id: str | None = None
    size: str | None = None
    source: str | None = None  # "preference" or "search"
    previously_purchased: bool = False


@dataclass
class ProposalItem:
    index: int
    alexa_text: str
    alexa_item_id: str = ""
    alexa_list_id: str = ""
    alexa_item_version: int = 1
    grocery_item_id: int | None = None
    grocery_item_name: str | None = None
    product_name: str | None = None
    product_url: str | None = None
    brand: str | None = None
    price: str | None = None
    image_url: str | None = None
    item_id: str | None = None  # Instacart item ID (e.g. "items_7395-24123650")
    size: str | None = None
    status: str = "Pending"  # Matched, Substituted, New item, Error
    status_class: str = "new"  # matched, substituted, new, error
    in_stock: bool = True
    alternatives: list[ProductOption] = field(default_factory=list)
    extra_alexa_items: list[dict] = field(default_factory=list)
    # Saved grocery items this row might be a duplicate of (see _attach_similar_items)
    similar_items: list[dict] = field(default_factory=list)
    _raw_alexa_item: dict = field(default_factory=dict, repr=False)  # Raw API dict for mark_complete


@dataclass
class OrderSession:
    session_id: str
    proposals: list[ProposalItem] = field(default_factory=list)
    total_items: int = 0
    searched_count: int = 0
    status: OrderStatus = OrderStatus.STARTING
    error: str | None = None
    active_searches: set = field(default_factory=set)
    # Commit state (queue-based for reliable SSE delivery)
    commit_queue: asyncio.Queue | None = None
    commit_items_data: dict = field(default_factory=dict)
    active_commits: set = field(default_factory=set)
    # Instacart API client (shared between search and commit)
    instacart_client: object | None = None
    # Detailed status text shown during logging_in phase
    status_detail: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


_SESSION_MAX_AGE_HOURS = 24


def _gc_sessions():
    """Remove sessions older than 24 hours."""
    cutoff = datetime.now(UTC).timestamp() - _SESSION_MAX_AGE_HOURS * 3600
    stale = [sid for sid, s in _sessions.items() if s.created_at.timestamp() < cutoff]
    for sid in stale:
        _sessions.pop(sid, None)


@router.get("/")
async def index(request: Request):
    _gc_sessions()
    active = [
        s for s in _sessions.values()
        if s.status in (OrderStatus.LOGGING_IN, OrderStatus.SEARCHING, OrderStatus.READY)
    ]
    return templates.TemplateResponse("index.html", {"request": request, "active_sessions": active})


@router.delete("/session/{session_id}")
async def delete_session(request: Request, session_id: str):
    """Delete an in-progress order session."""
    _sessions.pop(session_id, None)
    active = [
        s for s in _sessions.values()
        if s.status in (OrderStatus.LOGGING_IN, OrderStatus.SEARCHING, OrderStatus.READY)
    ]
    return templates.TemplateResponse(
        "partials/active_sessions.html",
        {"request": request, "active_sessions": active},
    )


@router.post("/start")
async def start_order(request: Request):
    """Start the order flow. Launches browser, checks logins, fetches Alexa list, searches."""
    session_id = str(uuid.uuid4())
    session = OrderSession(session_id=session_id)
    session.status = OrderStatus.LOGGING_IN
    _sessions[session_id] = session

    # Everything runs in the background task — logins, Alexa fetch, Instacart search
    asyncio.create_task(_run_order(session))

    return HTMLResponse(
        f'<div id="search-progress" '
        f'sse-connect="/order/progress/{session_id}" '
        f'sse-swap="progress" '
        f'sse-close="close" '
        f'hx-swap="innerHTML">'
        f'<div class="progress-container">'
        f'<div class="progress-bar"><div class="progress-fill" style="width: 0%"></div></div>'
        f'<p class="progress-text">Starting up...</p>'
        f"</div></div>"
    )


async def _run_order(session: OrderSession):
    """Background task: check logins, fetch Alexa list, then search Instacart."""
    from alexacart.alexa.auth import extract_cookies_via_nodriver, refresh_cookies_via_token, validate_alexa_cookies
    from alexacart.alexa.client import AlexaClient
    from alexacart.instacart.auth import ensure_valid_session, extract_session_via_nodriver
    from alexacart.instacart.client import InstacartClient

    try:
        # Step 1: Parallel auth — Instacart via cached cookies, Amazon via token refresh or nodriver.
        session.status = OrderStatus.LOGGING_IN
        session.status_detail = "Checking logins..."

        on_status = lambda msg: setattr(session, "status_detail", msg)

        # Log cookie state at start for diagnostics
        from alexacart.alexa.auth import load_cookies as _diag_load
        _diag = _diag_load()
        if _diag:
            _reg = _diag.get("registration", {})
            logger.info(
                "ORDER START — Amazon cookie state: source=%s, has_refresh_token=%s, "
                "registered_at=%s, cookie_count=%d",
                _diag.get("source", "unknown"),
                bool(_reg.get("refresh_token")),
                _reg.get("registered_at", "n/a"),
                len(_diag.get("cookies", {})),
            )
        else:
            logger.info("ORDER START — No Amazon cookies on disk")

        # Try fast token refresh first for Amazon (no browser needed, ~1s)
        token_cookie_data = await refresh_cookies_via_token()

        if token_cookie_data:
            logger.info("Amazon cookies refreshed via token, skipping nodriver")
            on_status("Amazon cookies refreshed via token")
            # Get Instacart session (cached or via nodriver)
            instacart_data = await ensure_valid_session()
            cookie_data = token_cookie_data
        else:
            # Check if we have existing cookies that might still be valid.
            # The AlexaClient handles 401 retries with cookie refresh callbacks,
            # so we only need nodriver upfront if there are NO cookies at all.
            from alexacart.alexa.auth import load_cookies

            existing_cookies = load_cookies()
            if existing_cookies:
                on_status("Validating cached Amazon cookies...")
                cookies_valid = await validate_alexa_cookies(existing_cookies)
                if cookies_valid:
                    logger.info("Existing Amazon cookies are valid (no refresh token)")
                    on_status("Using cached Amazon cookies")
                    instacart_data = await ensure_valid_session()
                    cookie_data = existing_cookies
                else:
                    logger.info("Existing Amazon cookies are stale, going to nodriver")
                    on_status("Cookies expired — re-authenticating...")
                    existing_cookies = None  # fall through to nodriver path below
            if not existing_cookies:
                # No cookies at all (or stale) — need nodriver for initial login
                logger.info("No Amazon cookies available, using nodriver for auth")
                on_status("Authenticating...")
                instacart_result, amazon_result = await asyncio.gather(
                    ensure_valid_session(),
                    extract_cookies_via_nodriver(on_status=on_status),
                    return_exceptions=True,
                )

                if isinstance(instacart_result, Exception):
                    logger.error("Instacart auth failed: %s", instacart_result, exc_info=True)
                    session.error = f"Instacart login failed: {instacart_result}"
                    session.status = OrderStatus.ERROR
                    return
                instacart_data = instacart_result

                if isinstance(amazon_result, Exception):
                    logger.error("nodriver cookie extraction failed: %s", amazon_result, exc_info=True)
                    session.error = f"Amazon authentication failed: {amazon_result}"
                    session.status = OrderStatus.ERROR
                    return
                cookie_data = amazon_result
                if not cookie_data or not cookie_data.get("cookies"):
                    session.error = "Could not extract Amazon cookies. Please try again."
                    session.status = OrderStatus.ERROR
                    return

        # Create Instacart client
        client = InstacartClient(instacart_data)
        session.instacart_client = client
        try:
            await client.init_session()
        except Exception as e:
            logger.warning("Instacart session init warning: %s", e)

        # Step 2: Fetch Alexa shopping list
        session.status_detail = "Fetching your Alexa shopping list..."
        alexa_client = AlexaClient(
            cookie_refresh_fn=lambda: extract_cookies_via_nodriver(on_status=on_status),
            interactive_cookie_refresh_fn=lambda: extract_cookies_via_nodriver(
                on_status=on_status,
                force_relogin=True,
            ),
        )
        try:
            try:
                items = await alexa_client.get_items()
            except Exception as e:
                error_str = str(e)
                logger.error("Alexa list fetch failed: %s", error_str, exc_info=True)
                if "401" in error_str:
                    session.error = (
                        "Amazon session not authorized for Shopping List API. "
                        "Please log into amazon.com in the browser window and try again."
                    )
                elif "503" in error_str or "502" in error_str:
                    session.error = "Amazon servers are temporarily unavailable. Please try again in a minute."
                else:
                    session.error = f"Failed to fetch Alexa list: {error_str}"
                session.status = OrderStatus.ERROR
                return

            if not items:
                list_label = ", ".join(f'"{n}"' for n in settings.alexa_list_names)
                session.error = f"No items found on your Alexa list ({list_label}). Add some items via Alexa and try again."
                session.status = OrderStatus.ERROR
                return

            # Deduplicate items: group by grocery_item_id (known) or normalized text (unknown)
            with SessionLocal() as db:
                groups: dict[str | int, list] = {}
                for item in items:
                    normalized = normalize_text(item.text)
                    alias = db.query(Alias).filter(Alias.alias == normalized).first()
                    if alias:
                        key = alias.grocery_item_id
                    else:
                        key = f"_unknown:{normalized}"
                    groups.setdefault(key, []).append(item)

            for i, group_items in enumerate(groups.values()):
                primary = group_items[0]
                extras = group_items[1:]
                session.proposals.append(
                    ProposalItem(
                        index=i,
                        alexa_text=primary.text,
                        alexa_item_id=primary.item_id,
                        alexa_list_id=primary.list_id,
                        alexa_item_version=primary.version,
                        extra_alexa_items=[
                            {"item_id": e.item_id, "text": e.text, "list_id": e.list_id, "version": e.version, "_raw": e._raw}
                            for e in extras
                        ],
                        _raw_alexa_item=primary._raw,
                    )
                )
            session.total_items = len(session.proposals)

            # Step 4: Search Instacart for each item
            await _search_items(session, client)
        finally:
            await alexa_client.close()

    except Exception as e:
        logger.exception("Order flow failed")
        session.error = str(e)
        session.status = OrderStatus.ERROR
        if session.instacart_client:
            await session.instacart_client.close()
            session.instacart_client = None


async def _apply_search_results(
    proposal: ProposalItem, client, query: str, status: str, status_class: str
):
    """Search Instacart and apply the best result to a proposal."""
    results = await client.search_products(query)
    in_stock = [r for r in results if r.in_stock] if results else []
    if in_stock:
        best = in_stock[0]
        proposal.product_name = best.product_name
        proposal.product_url = best.product_url
        proposal.brand = best.brand
        proposal.price = best.price
        proposal.image_url = best.image_url
        proposal.item_id = best.item_id
        proposal.size = best.size
        proposal.status = status
        proposal.status_class = status_class
        proposal.in_stock = True
        proposal.alternatives = [
            ProductOption(
                product_name=r.product_name,
                product_url=r.product_url,
                brand=r.brand,
                price=r.price,
                image_url=r.image_url,
                in_stock=r.in_stock,
                item_id=r.item_id,
                size=r.size,
                source="search",
                previously_purchased=r.previously_purchased,
            )
            for r in in_stock
        ]
    else:
        proposal.status = "No results"
        proposal.status_class = "error"


async def _auto_checkoff_alexa(alexa_client, proposal: ProposalItem):
    """Check off a proposal's primary + duplicate Alexa items. Returns True if all succeeded."""
    from alexacart.alexa.client import AlexaListItem

    if not proposal.alexa_item_id or settings.skip_alexa_checkoff:
        if settings.skip_alexa_checkoff:
            logger.info("Skipping Alexa check-off for '%s' (SKIP_ALEXA_CHECKOFF=true)", proposal.alexa_text)
        return True

    alexa_item = AlexaListItem(
        item_id=proposal.alexa_item_id,
        text=proposal.alexa_text,
        list_id=proposal.alexa_list_id,
        version=proposal.alexa_item_version,
        _raw=proposal._raw_alexa_item,
    )
    checked_off = await alexa_client.mark_complete(alexa_item)
    if not checked_off:
        logger.warning("Could not check off '%s' on Alexa list", proposal.alexa_text)

    for extra in proposal.extra_alexa_items:
        extra_item = AlexaListItem(
            item_id=extra["item_id"],
            text=extra["text"],
            list_id=extra["list_id"],
            version=extra["version"],
            _raw=extra.get("_raw", {}),
        )
        extra_ok = await alexa_client.mark_complete(extra_item)
        if not extra_ok:
            checked_off = False
            logger.warning("Could not check off duplicate '%s' on Alexa list", extra["text"])

    return checked_off


async def _search_single_item(
    session: OrderSession, proposal: ProposalItem, client,
):
    """Search Instacart for a single item using the API client.

    For known items with preferences: fetches all preference details AND search
    results in parallel, then combines them (preferences first, de-duped search after).
    For unknown items: just runs a search.
    """
    session.active_searches.add(proposal.alexa_text)
    try:
        # Snapshot DB state under a short-lived session. The connection MUST be
        # released before any network I/O — otherwise N parallel searches hold
        # N connections across long Instacart awaits and exhaust the pool.
        with SessionLocal() as db:
            match = find_match(db, proposal.alexa_text)
            proposal.grocery_item_id = match.grocery_item_id
            proposal.grocery_item_name = match.grocery_item_name
            is_known = match.is_known
            pref_snapshots = [
                _PrefSnapshot(
                    id=p.id,
                    product_name=p.product_name,
                    product_url=p.product_url,
                    brand=p.brand,
                    image_url=p.image_url,
                    size=p.size,
                )
                for p in match.preferred_products
            ]

        if is_known and pref_snapshots:
            # Fetch ALL preference details + search results in parallel
            async def _fetch_pref(pref: _PrefSnapshot):
                """Fetch current details for a single preferred product."""
                if not pref.product_url:
                    return None
                for attempt in range(2):
                    try:
                        result = await client.get_product_details(pref.product_url)
                        if result:
                            return ProductOption(
                                product_name=result.product_name,
                                product_url=result.product_url or pref.product_url,
                                brand=result.brand or pref.brand,
                                price=result.price,
                                image_url=result.image_url or pref.image_url,
                                in_stock=result.in_stock,
                                item_id=result.item_id,
                                size=result.size or pref.size,
                                source="preference",
                            )
                    except Exception as e:
                        logger.warning(
                            "Failed to fetch pref '%s' (attempt %d): %s",
                            pref.product_name, attempt + 1, e,
                        )
                return None

            # Launch all fetches in parallel: each preference + one search
            pref_tasks = [_fetch_pref(pref) for pref in pref_snapshots]
            all_results = await asyncio.gather(
                *pref_tasks,
                client.search_products(proposal.alexa_text),
                return_exceptions=True,
            )

            # Split results: preferences (first N) and search (last one)
            pref_results = all_results[:-1]
            search_results_raw = all_results[-1]

            # Index search results by product_id for fast lookup when promoting
            # failed prefs that happened to appear in search results anyway.
            search_by_product_id: dict[str, object] = {}
            if isinstance(search_results_raw, list):
                for sr in search_results_raw:
                    if sr.product_id:
                        search_by_product_id[sr.product_id] = sr

            def _product_id_from_url(url: str | None) -> str | None:
                """Extract the numeric product ID from an Instacart product URL."""
                if not url:
                    return None
                slug = url.rstrip("/").split("/")[-1].split("?")[0]
                part = slug.split("-")[0]
                return part if part.isdigit() else None

            # Build preference options (in-stock only, preserve rank order, skip None/errors)
            pref_options = []
            pref_ids = set()  # for de-duping search results
            in_stock_pref_ids: list[int] = []
            for snap, r in zip(pref_snapshots, pref_results):
                if isinstance(r, Exception) or r is None:
                    # Pref fetch failed — check if this product appeared in search
                    # results anyway and promote it to the preferences section.
                    pid = _product_id_from_url(snap.product_url)
                    sr = search_by_product_id.get(pid) if pid else None
                    if sr and sr.in_stock:
                        promoted = ProductOption(
                            product_name=sr.product_name or snap.product_name,
                            product_url=sr.product_url or snap.product_url,
                            brand=sr.brand or snap.brand,
                            price=sr.price,
                            image_url=sr.image_url or snap.image_url,
                            in_stock=True,
                            item_id=sr.item_id,
                            size=sr.size or snap.size,
                            source="preference",
                            previously_purchased=sr.previously_purchased,
                        )
                        pref_options.append(promoted)
                        in_stock_pref_ids.append(snap.id)
                        if sr.item_id:
                            pref_ids.add(sr.item_id)
                        if sr.product_url:
                            pref_ids.add(sr.product_url)
                    elif snap.product_url:
                        pref_ids.add(snap.product_url)
                    continue
                pref_ids.add(r.item_id)
                if r.product_url:
                    pref_ids.add(r.product_url)
                if r.in_stock:
                    pref_options.append(r)
                    in_stock_pref_ids.append(snap.id)

            # Persist last_seen_in_stock in a fresh short-lived session.
            if in_stock_pref_ids:
                from alexacart.models import PreferredProduct
                with SessionLocal() as db:
                    db.query(PreferredProduct).filter(
                        PreferredProduct.id.in_(in_stock_pref_ids)
                    ).update(
                        {"last_seen_in_stock": datetime.now(UTC)},
                        synchronize_session=False,
                    )
                    db.commit()

            # Build search options, de-duped against preferences, in-stock only
            search_options = []
            if isinstance(search_results_raw, list):
                for r in search_results_raw:
                    if not r.in_stock:
                        continue
                    if r.item_id in pref_ids or (r.product_url and r.product_url in pref_ids):
                        continue
                    search_options.append(ProductOption(
                        product_name=r.product_name,
                        product_url=r.product_url,
                        brand=r.brand,
                        price=r.price,
                        image_url=r.image_url,
                        in_stock=r.in_stock,
                        item_id=r.item_id,
                        size=r.size,
                        source="search",
                        previously_purchased=r.previously_purchased,
                    ))

            # Combine: in-stock preferences → in-stock search results
            all_options = pref_options + search_options

            if all_options:
                best = all_options[0]
                proposal.product_name = best.product_name
                proposal.product_url = best.product_url
                proposal.brand = best.brand
                proposal.price = best.price
                proposal.image_url = best.image_url
                proposal.item_id = best.item_id
                proposal.size = best.size
                proposal.in_stock = best.in_stock
                proposal.alternatives = all_options

                if pref_options:
                    proposal.status = "Matched"
                    proposal.status_class = "matched"
                else:
                    proposal.status = "Substituted"
                    proposal.status_class = "substituted"
            else:
                proposal.status = "No results"
                proposal.status_class = "error"
        else:
            await _apply_search_results(
                proposal, client, proposal.alexa_text, "New item", "new",
            )

    except Exception as e:
        logger.error("Search failed for '%s': %s", proposal.alexa_text, e)
        proposal.status = f"Error: {e}"
        proposal.status_class = "error"
    finally:
        session.active_searches.discard(proposal.alexa_text)
        session.searched_count += 1


def _attach_similar_items(proposals: list[ProposalItem]) -> None:
    """Flag rows that look like duplicates of other saved grocery items."""
    with SessionLocal() as db:
        idx = ItemIndex(db)
        for proposal in proposals:
            texts = [proposal.alexa_text] + [e["text"] for e in proposal.extra_alexa_items]
            result_keys = None
            if proposal.grocery_item_id is None:
                # Only for new items: a known item's search results are full of its own prefs
                result_keys = [
                    product_key(a.product_url, a.product_name)
                    for a in proposal.alternatives
                    if a.source == "search" and a.product_url
                ]
            similar = find_similar_items(
                idx, texts, item_id=proposal.grocery_item_id, result_product_keys=result_keys,
            )
            proposal.similar_items = [
                {
                    "id": s.item.id,
                    "name": s.item.name,
                    "likely": s.score >= 3,
                    "reasons": s.reasons,
                    "top_product": s.item.preferred_products[0].product_name if s.item.preferred_products else None,
                    "top_image": s.item.preferred_products[0].image_url if s.item.preferred_products else None,
                    "product_count": len(s.item.preferred_products),
                }
                for s in similar
            ]


async def _search_items(session: OrderSession, client):
    """Search Instacart for each item in the session — in parallel via API."""
    session.status = OrderStatus.SEARCHING

    try:
        logger.info("Searching %d items via Instacart API", len(session.proposals))

        # Launch all searches concurrently — API handles parallelism
        results = await asyncio.gather(
            *[
                _search_single_item(session, proposal, client)
                for proposal in session.proposals
            ],
            return_exceptions=True,
        )

        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error("Parallel search task %d failed: %s", i, result)

        try:
            _attach_similar_items(session.proposals)
        except Exception:
            logger.exception("Duplicate suggestion lookup failed")

        session.status = OrderStatus.READY

    except Exception as e:
        logger.exception("Search task failed")
        session.error = str(e)
        session.status = OrderStatus.READY


@router.get("/progress/{session_id}")
async def progress_stream(session_id: str):
    """SSE stream for search progress updates."""

    async def generate():
        session = _sessions.get(session_id)
        if not session:
            yield {"event": "progress", "data": '<div class="status-message status-error">Session not found</div>'}
            yield {"event": "close", "data": ""}
            return

        while session.status == OrderStatus.LOGGING_IN:
            detail = html_escape(session.status_detail or "Starting up...")
            yield {
                "event": "progress",
                "data": (
                    '<div class="progress-container">'
                    f'<p class="progress-text">{detail}</p>'
                    '</div>'
                ),
            }
            await asyncio.sleep(2)

        if session.status == OrderStatus.ERROR:
            yield {
                "event": "progress",
                "data": f'<div class="status-message status-error">{html_escape(session.error or "")}</div>',
            }
            yield {"event": "close", "data": ""}
            _sessions.pop(session_id, None)
            return

        while session.status == OrderStatus.SEARCHING:
            pct = (
                int(session.searched_count / session.total_items * 100)
                if session.total_items > 0
                else 0
            )
            active = list(session.active_searches)

            html = (
                f'<div class="progress-container">'
                f'<div class="progress-bar">'
                f'<div class="progress-fill" style="width: {pct}%"></div>'
                f"</div>"
                f'<p class="progress-text">'
                f"Searched {session.searched_count} of {session.total_items} items ({pct}%)"
                f"</p>"
            )
            if active:
                items_str = ", ".join(html_escape(a) for a in active)
                html += f'<p class="progress-text">Searching: {items_str}...</p>'
            html += "</div>"

            yield {"event": "progress", "data": html}
            await asyncio.sleep(2)

        # Search complete — redirect to review page
        if session.error:
            yield {
                "event": "progress",
                "data": (
                    f'<div class="status-message status-error">Search error: {html_escape(session.error or "")}</div>'
                    f'<a href="/order/review/{session_id}" class="btn btn-primary">Review Partial Results</a>'
                ),
            }
        else:
            yield {
                "event": "progress",
                "data": (
                    f'<div class="status-message status-success">'
                    f"All {session.total_items} items searched!</div>"
                    f'<script>window.location.href="/order/review/{session_id}";</script>'
                ),
            }

        yield {"event": "close", "data": ""}

    return EventSourceResponse(generate())


@router.get("/review/{session_id}")
async def review_page(request: Request, session_id: str):
    """Display the order review page."""
    session = _sessions.get(session_id)
    if not session:
        return templates.TemplateResponse(
            "index.html",
            {
                "request": request,
                "error": "Session not found. Please start a new order.",
            },
        )

    return templates.TemplateResponse(
        "review.html",
        {
            "request": request,
            "session_id": session_id,
            "proposals": session.proposals,
            "instacart_store": settings.instacart_store.lower(),
        },
    )


def _find_proposal(session: OrderSession, index: int) -> ProposalItem | None:
    return next((p for p in session.proposals if p.index == index), None)


async def _research_row(session: OrderSession, proposal: ProposalItem) -> None:
    """Reset a row and run its Instacart search again (picks up alias/merge changes)."""
    from alexacart.instacart.auth import ensure_valid_session
    from alexacart.instacart.client import InstacartClient

    client = session.instacart_client
    if client is None:
        client = InstacartClient(await ensure_valid_session())
        await client.init_session()
        session.instacart_client = client

    for attr in ("grocery_item_id", "grocery_item_name", "product_name", "product_url",
                 "brand", "price", "image_url", "item_id", "size"):
        setattr(proposal, attr, None)
    proposal.alternatives = []
    proposal.in_stock = True
    proposal.status, proposal.status_class = "Pending", "new"
    await _search_single_item(session, proposal, client)
    _attach_similar_items([proposal])


def _parse_quantity(value) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


def _find_fold_target(
    session: OrderSession, proposal: ProposalItem, grocery_item_id: int, form,
) -> ProposalItem | None:
    """
    Another row in this order that already covers grocery_item_id.

    Only rows that will actually be ordered qualify: folding into a skipped or
    product-less row would silently drop the linked item from the order.
    """
    if session.commit_queue is not None:  # commit already started
        return None
    for other in session.proposals:
        if other is proposal or other.grocery_item_id != grocery_item_id:
            continue
        prefix = f"items[{other.index}]"
        if form.get(f"{prefix}[item_id]") and form.get(f"{prefix}[skip]") != "1":
            return other
    return None


def _fold_row(
    request: Request, session: OrderSession, proposal: ProposalItem, target: ProposalItem, form,
) -> HTMLResponse:
    """
    Move a row's Alexa items onto another row and drop it from the order.

    The target row isn't re-rendered, so the product picked there is kept; only
    its Alexa text list (and quantity, if the folded row's was larger) is updated.
    """
    target.extra_alexa_items.append({
        "item_id": proposal.alexa_item_id,
        "text": proposal.alexa_text,
        "list_id": proposal.alexa_list_id,
        "version": proposal.alexa_item_version,
        "_raw": proposal._raw_alexa_item,
    })
    target.extra_alexa_items.extend(proposal.extra_alexa_items)
    session.proposals.remove(proposal)

    quantity = _parse_quantity(form.get(f"items[{proposal.index}][quantity]"))
    target_quantity = _parse_quantity(form.get(f"items[{target.index}][quantity]"))
    return HTMLResponse(
        templates.get_template("partials/review_row_folded.html").render({
            "request": request,
            "folded": proposal,
            "item": target,
            "new_quantity": quantity if quantity > target_quantity else None,
        })
    )


def _render_row(request: Request, proposal: ProposalItem) -> HTMLResponse:
    return HTMLResponse(
        templates.get_template("partials/review_row.html").render(
            {"request": request, "item": proposal, "instacart_store": settings.instacart_store.lower()}
        )
    )


def _row_error(index: int, message: str) -> HTMLResponse:
    # Retarget into the row's error slot instead of replacing the whole <tr>
    return HTMLResponse(
        f'<div class="status-message status-error">{html_escape(message)}</div>',
        headers={"HX-Retarget": f"#row-err-{index}", "HX-Reswap": "innerHTML"},
    )


@router.post("/rows/{index}/link")
async def link_row_to_item(
    request: Request,
    index: int,
    session_id: str = Form(...),
    grocery_item_id: int = Form(...),
):
    """
    "Same thing": make this row's Alexa text(s) aliases of an existing grocery
    item, then re-search the row so it uses that item's saved preferences.
    If that item already has a row in this order, fold this row into it instead.
    """
    form = await request.form()
    session = _sessions.get(session_id)
    proposal = _find_proposal(session, index) if session else None
    if not proposal:
        return _row_error(index, "Order session expired. Please start a new order.")

    with SessionLocal() as db:
        if not db.get(GroceryItem, grocery_item_id):
            return _row_error(index, "That saved item no longer exists.")
        texts = [proposal.alexa_text] + [e["text"] for e in proposal.extra_alexa_items]
        all_linked = True
        for text in texts:
            try:
                add_alias(db, grocery_item_id, text)
            except ValueError:
                # Already an alias of a different item; leave it alone
                all_linked = False
                logger.info("Not re-pointing alias '%s': belongs to another item", text)
        db.commit()

    # No awaits between picking the target and folding, so concurrent requests can't interleave
    target = _find_fold_target(session, proposal, grocery_item_id, form) if all_linked else None
    if target:
        return _fold_row(request, session, proposal, target, form)

    try:
        await _research_row(session, proposal)
    except Exception as e:
        logger.exception("Row re-search failed")
        return _row_error(index, f"Linked, but re-searching failed: {e}")
    return _render_row(request, proposal)


@router.post("/rows/{index}/refresh")
async def refresh_row(request: Request, index: int, session_id: str = Form(...)):
    """Re-run a row's search (e.g. after merging its item in another tab)."""
    session = _sessions.get(session_id)
    proposal = _find_proposal(session, index) if session else None
    if not proposal:
        return _row_error(index, "Order session expired. Please start a new order.")
    try:
        await _research_row(session, proposal)
    except Exception as e:
        logger.exception("Row refresh failed")
        return _row_error(index, f"Refresh failed: {e}")
    return _render_row(request, proposal)


@router.get("/merge-done")
async def merge_done(request: Request, merged: int = Query(0), removed: int = Query(0)):
    """Landing page for a merge started from the review page (opened in its own tab)."""
    return templates.TemplateResponse(
        "merge_done.html", {"request": request, "merged": merged, "removed": removed}
    )


@router.get("/search")
async def search_products(request: Request, q: str = Query(...), index: int = Query(0)):
    """Search Instacart for a product (used by the product picker)."""
    from alexacart.instacart.auth import ensure_valid_session
    from alexacart.instacart.client import InstacartClient

    client = InstacartClient(await ensure_valid_session())
    try:
        await client.init_session()
        results = await client.search_products(q)
        product_dicts = [
            {
                "product_name": r.product_name,
                "product_url": r.product_url,
                "brand": r.brand,
                "price": r.price,
                "image_url": r.image_url,
                "item_id": r.item_id,
                "size": r.size,
                "previously_purchased": r.previously_purchased,
            }
            for r in results
        ]
        return HTMLResponse(
            templates.get_template("partials/product_picker.html").render(
                {"request": request, "query": q, "index": index, "results": product_dicts}
            )
        )
    except Exception as e:
        logger.error("Product search failed: %s", e)
        return HTMLResponse(
            f'<div class="status-message status-error">Search failed: {html_escape(str(e))}</div>'
        )
    finally:
        await client.close()


@router.post("/fetch-url")
async def fetch_product_url(
    request: Request,
    url: str = Form(...),
    index: int = Form(0),
    session_id: str = Form(""),
):
    """Fetch product details from a custom Instacart URL."""
    from alexacart.instacart.auth import ensure_valid_session
    from alexacart.instacart.client import InstacartClient

    # Reuse the session's client if available, otherwise create a temporary one
    session = _sessions.get(session_id) if session_id else None
    client = None
    owned = False

    if session and session.instacart_client:
        client = session.instacart_client
    else:
        client = InstacartClient(await ensure_valid_session())
        await client.init_session()
        owned = True

    try:
        result = await client.get_product_details(url)
        if result:
            return HTMLResponse(
                f'<script>'
                f'selectProduct({index}, {json.dumps(result.product_name)}, '
                f'{json.dumps(result.price or "")}, {json.dumps(result.image_url or "")}, '
                f'{json.dumps(url)}, {json.dumps(result.brand or "")}, '
                f'{json.dumps(result.item_id or "")}, {json.dumps(result.size or "")})'
                f'</script>'
            )
        return HTMLResponse(
            '<div class="status-message status-error" style="margin-top:0.5rem">'
            'Could not find a product at that URL.</div>'
        )
    except Exception as e:
        logger.error("URL fetch failed: %s", e)
        return HTMLResponse(
            f'<div class="status-message status-error" style="margin-top:0.5rem">'
            f'Error: {html_escape(str(e))}</div>'
        )
    finally:
        if owned and client:
            await client.close()


@router.post("/commit")
async def commit_order(request: Request):
    """Start the commit flow: parse form, launch background task, return SSE progress."""
    form = await request.form()
    session_id = form.get("session_id", "")

    session = _sessions.get(session_id)
    if not session:
        return HTMLResponse(
            '<div class="status-message status-error">Session expired. Please start a new order.</div>'
        )

    # Parse form data — items are sent as items[0][product_name], items[0][alexa_text], etc.
    items_data = {}
    for key, value in form.items():
        m = re.match(r"items\[(\d+)\]\[(\w+)\]", key)
        if m:
            idx, field_name = int(m.group(1)), m.group(2)
            if idx not in items_data:
                items_data[idx] = {}
            items_data[idx][field_name] = value

    session.commit_items_data = items_data
    session.commit_queue = asyncio.Queue()

    asyncio.create_task(_run_commit(session))

    return HTMLResponse(
        f'<div id="commit-progress">'
        f'<div class="progress-container">'
        f'<p class="progress-text">Starting...</p>'
        f"</div></div>"
        f"<script>"
        f"(function(){{"
        f'var form=document.getElementById("review-form");'
        f'if(form)form.querySelectorAll("input,button,details").forEach(function(x){{x.disabled=true}});'
        f'if(form)form.querySelectorAll(".skip-option,.custom-url-section").forEach(function(x){{x.style.display="none"}});'
        f'var src=new EventSource("/order/commit-progress/{session_id}");'
        f'var el=document.getElementById("commit-progress");'
        f'src.addEventListener("progress",function(e){{'
        f"el.innerHTML=e.data;"
        f'el.querySelectorAll("script").forEach(function(s){{eval(s.textContent)}});'
        f"}});"
        f'src.addEventListener("close",function(){{src.close()}});'
        f'src.addEventListener("error",function(){{src.close()}});'
        f"}})();"
        f"</script>"
    )


def _resolve_grocery_item_id(grocery_item_id: str, alexa_text: str) -> str:
    """
    The row's grocery item may have been merged away (or linked) since the
    search ran. Fall back to the alias lookup so we never write preferences
    for an item that no longer exists.
    """
    with SessionLocal() as db:
        if grocery_item_id and db.get(GroceryItem, int(grocery_item_id)):
            return grocery_item_id
        match = find_match(db, alexa_text) if alexa_text else None
        if match and match.grocery_item_id:
            return str(match.grocery_item_id)
    return ""


class _CartAdds:
    """
    Adds each distinct Instacart product to the cart once per commit.

    Instacart rejects concurrent adds of the same product (cartItemNotUnique),
    so rows that share one await a single add. Its quantity is the largest of
    the rows' rather than the sum: they're usually one request worded two ways.
    """

    def __init__(self, client, items_data: dict):
        self._client = client
        self._rows: dict[str, list[dict]] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        for _, data in sorted(items_data.items()):
            if data.get("skip") != "1" and data.get("product_name") and data.get("item_id"):
                self._rows.setdefault(data["item_id"], []).append(data)

    async def add(self, item_id: str) -> bool:
        if item_id not in self._tasks:
            quantity = max(_parse_quantity(d.get("quantity")) for d in self._rows[item_id])
            self._tasks[item_id] = asyncio.create_task(
                self._client.add_to_cart(item_id, quantity=quantity)
            )
        return await self._tasks[item_id]

    def shared_with(self, data: dict) -> str | None:
        """Alexa text of the first row with this product, if that's a different row."""
        first = self._rows[data["item_id"]][0]
        return None if first is data else first.get("alexa_text", "")


async def _commit_single_item(
    session: OrderSession,
    idx: int,
    data: dict,
    cart: _CartAdds,
    alexa_client,
    q: asyncio.Queue,
    total: int,
    commit_counter: list,
) -> dict:
    """Add a single item to Instacart cart and check off Alexa list."""
    product_name = data.get("product_name", "")
    alexa_text = data.get("alexa_text", "")
    grocery_item_id = _resolve_grocery_item_id(data.get("grocery_item_id", ""), alexa_text)
    item_id = data.get("item_id", "")

    if data.get("skip") == "1":
        with SessionLocal() as db:
            proposal = None
            for p in session.proposals:
                if p.index == idx:
                    proposal = p
                    break
            log_entry = OrderLog(
                session_id=session.session_id,
                alexa_text=alexa_text,
                matched_grocery_item_id=int(grocery_item_id) if grocery_item_id else None,
                proposed_product=proposal.product_name if proposal else None,
                skipped=True,
            )
            db.add(log_entry)
            db.commit()
        await q.put(("skip", idx, alexa_text, commit_counter[0], total))
        return {"text": alexa_text, "success": True, "reason": "Skipped", "skipped": True}

    if not product_name or not item_id:
        commit_counter[0] += 1
        reason = "No product selected" if not product_name else "No item ID"
        await q.put(("done", idx, alexa_text, False, reason, commit_counter[0], total))
        return {"text": alexa_text, "success": False, "reason": reason}

    session.active_commits.add(alexa_text)
    try:
        logger.info("Commit: pushing 'active' for idx=%s text=%s", idx, alexa_text)
        await q.put(("active", idx, alexa_text, commit_counter[0], total))

        proposal = None
        for p in session.proposals:
            if p.index == idx:
                proposal = p
                break

        product_url = data.get("product_url", "")
        added = await cart.add(item_id)
        checked_off = True

        if added and proposal:
            checked_off = await _auto_checkoff_alexa(alexa_client, proposal)

        was_corrected = False
        if proposal and proposal.product_name and proposal.product_name != product_name:
            was_corrected = True

        with SessionLocal() as db:
            log_entry = OrderLog(
                session_id=session.session_id,
                alexa_text=alexa_text,
                matched_grocery_item_id=int(grocery_item_id) if grocery_item_id else None,
                proposed_product=proposal.product_name if proposal else None,
                final_product=product_name,
                was_corrected=was_corrected,
                added_to_cart=added,
            )
            db.add(log_entry)

            if added and product_url:
                image_url = data.get("image_url") or (proposal.image_url if proposal else None)
                size = data.get("size") or (proposal.size if proposal else None)
                _learn_from_result(
                    db,
                    alexa_text=alexa_text,
                    grocery_item_id=int(grocery_item_id) if grocery_item_id else None,
                    final_product=product_name,
                    product_url=product_url,
                    brand=data.get("brand"),
                    image_url=image_url,
                    size=size or None,
                )

            db.commit()

        reason = ""
        if not added:
            reason = "Failed to add to cart"
        elif not checked_off:
            reason = "Added but could not check off Alexa list"
        elif shared_with := cart.shared_with(data):
            reason = f'Same product as "{shared_with}" (added once)'

        result = {
            "text": alexa_text,
            "product": product_name,
            "success": added,
            "reason": reason,
        }
        commit_counter[0] += 1
        logger.info("Commit: pushing 'done' for idx=%s text=%s added=%s", idx, alexa_text, added)
        await q.put(("done", idx, alexa_text, added, reason, commit_counter[0], total))
        return result

    except Exception as e:
        logger.error("Commit failed for '%s': %s", alexa_text, e)
        commit_counter[0] += 1
        await q.put(("done", idx, alexa_text, False, str(e), commit_counter[0], total))
        return {"text": alexa_text, "success": False, "reason": str(e)}
    finally:
        session.active_commits.discard(alexa_text)


async def _run_commit(session: OrderSession):
    """Background task: add items to Instacart cart and check off Alexa list — in parallel."""
    from alexacart.alexa.auth import extract_cookies_via_nodriver, refresh_cookies_via_token
    from alexacart.alexa.client import AlexaClient
    from alexacart.instacart.auth import ensure_valid_session
    from alexacart.instacart.client import InstacartClient

    client = session.instacart_client
    if client is None:
        logger.warning("Instacart client not found on session — creating fresh client")
        client = InstacartClient(await ensure_valid_session())
        session.instacart_client = client
        await client.init_session()

    alexa_client = AlexaClient(
        cookie_refresh_fn=lambda: extract_cookies_via_nodriver(),
        interactive_cookie_refresh_fn=lambda: extract_cookies_via_nodriver(
            force_relogin=True,
        ),
    )
    q = session.commit_queue
    total = sum(1 for d in session.commit_items_data.values() if d.get("skip") != "1")
    commit_counter = [0]  # mutable counter shared across parallel tasks
    cart = _CartAdds(client, session.commit_items_data)

    try:
        logger.info("Committing %d items via Instacart API", len(session.commit_items_data))

        # Launch all commits concurrently
        results = await asyncio.gather(
            *[
                _commit_single_item(
                    session, idx, data, cart, alexa_client, q, total, commit_counter,
                )
                for idx, data in sorted(session.commit_items_data.items())
            ],
            return_exceptions=True,
        )

        commit_results = []
        for r in results:
            if isinstance(r, Exception):
                logger.error("Commit task failed: %s", r)
                commit_results.append({"text": "?", "success": False, "reason": str(r)})
            else:
                commit_results.append(r)

        added_count = sum(1 for r in commit_results if r["success"] and not r.get("skipped"))
        skipped_count = sum(1 for r in commit_results if r.get("skipped"))
        failed_count = sum(
            1 for r in commit_results
            if not r["success"] and not r.get("skipped")
        )
        await q.put(("complete", added_count, skipped_count, failed_count, len(commit_results)))

    except Exception as e:
        logger.exception("Error during commit")
        await q.put(("error", str(e)))
    finally:
        await alexa_client.close()
        # Close the client — commit is the final phase
        if session.instacart_client:
            await session.instacart_client.close()
            session.instacart_client = None


@router.get("/commit-progress/{session_id}")
async def commit_progress_stream(session_id: str):
    """SSE stream for commit progress — uses queue for reliable event delivery."""

    async def generate():
        session = _sessions.get(session_id)
        if not session or not session.commit_queue:
            logger.warning("Commit SSE: session %s not found or no queue", session_id)
            yield {"event": "progress", "data": '<div class="status-message status-error">Session not found</div>'}
            yield {"event": "close", "data": ""}
            return

        q = session.commit_queue
        logger.info("Commit SSE: connected for session %s", session_id)

        while True:
            try:
                event = await asyncio.wait_for(q.get(), timeout=600)
            except asyncio.TimeoutError:
                yield {
                    "event": "progress",
                    "data": '<div class="status-message status-error">Commit timed out.</div>',
                }
                yield {"event": "close", "data": ""}
                _sessions.pop(session_id, None)
                return

            event_type = event[0]
            logger.info("Commit SSE: sending event type=%s", event_type)

            if event_type == "complete":
                _, added_count, skipped_count, failed_count, total_count = event
                store_slug = settings.instacart_store.lower()
                summary = (
                    f'<div class="results-summary card">'
                    f"<h3>Order Complete</h3>"
                    f'<p class="muted" style="margin-bottom:1rem">'
                    f"{added_count} of {total_count} items added to cart"
                )
                if skipped_count:
                    summary += f", {skipped_count} skipped"
                if failed_count:
                    summary += f", {failed_count} failed"
                summary += (
                    f"</p>"
                    f'<div style="display:flex;gap:0.75rem;justify-content:center">'
                    f'<a href="https://www.instacart.com/store/{store_slug}/storefront" '
                    f'target="_blank" class="btn btn-primary">Review Cart on Instacart</a>'
                    f'<a href="/order/" class="btn btn-outline">Start New Order</a>'
                    f"</div></div>"
                )
                yield {"event": "progress", "data": summary}
                yield {"event": "close", "data": ""}
                _sessions.pop(session_id, None)
                return

            if event_type == "error":
                _, error_msg = event
                yield {
                    "event": "progress",
                    "data": f'<div class="status-message status-error">Error: {html_escape(error_msg)}</div>',
                }
                yield {"event": "close", "data": ""}
                _sessions.pop(session_id, None)
                return

            active = list(session.active_commits)

            if event_type == "skip":
                _, idx, alexa_text, count, total = event
                script = _row_update_script(idx, "badge-substituted", "&mdash; Skipped")
                yield {"event": "progress", "data": _commit_progress_bar(count, total, active) + script}

            elif event_type == "active":
                _, idx, alexa_text, count, total = event
                script = _row_update_script(idx, "badge-new commit-pulse", "Adding...")
                yield {"event": "progress", "data": _commit_progress_bar(count, total, active) + script}

            elif event_type == "done":
                _, idx, alexa_text, success, reason, count, total = event
                if success:
                    badge_html = "&#10003; Added"
                    extra = ""
                    if reason:
                        extra = f'<span class="muted" style="font-size:0.75rem;display:block">{html_escape(reason)}</span>'
                    script = _row_update_script(idx, "badge-matched", badge_html, extra)
                else:
                    badge_html = f"&#10007; {html_escape(reason or 'Failed')}"
                    script = _row_update_script(idx, "badge-error", badge_html)
                yield {"event": "progress", "data": _commit_progress_bar(count, total, active) + script}

    return EventSourceResponse(generate())


def _row_update_script(idx: int, badge_class: str, badge_html: str, extra: str = "") -> str:
    """Return a <script> tag that updates a row's status badge via JS."""
    return (
        f'<script>'
        f'(function(){{'
        f'var el=document.getElementById("status-{idx}");'
        f'if(el)el.innerHTML=\'<span class="badge {badge_class}">{badge_html}</span>{extra}\';'
        f'}})();'
        f'</script>'
    )


def _commit_progress_bar(count: int, total: int, active_items: list[str] | None = None) -> str:
    """Render the commit progress bar HTML, optionally showing active items."""
    pct = int(count / total * 100) if total > 0 else 0
    html = (
        f'<div class="progress-container">'
        f'<div class="progress-bar">'
        f'<div class="progress-fill" style="width: {pct}%"></div>'
        f"</div>"
        f'<p class="progress-text">Added {count} of {total}</p>'
    )
    if active_items:
        items_str = ", ".join(html_escape(a) for a in active_items[:4])
        if len(active_items) > 4:
            items_str += f" +{len(active_items) - 4} more"
        html += f'<p class="progress-text">Adding: {items_str}...</p>'
    html += "</div>"
    return html


def _learn_from_result(
    db: Session,
    alexa_text: str,
    grocery_item_id: int | None,
    final_product: str,
    product_url: str | None,
    brand: str | None,
    image_url: str | None,
    size: str | None = None,
):
    """Learn from the user's choices to improve future proposals."""
    if grocery_item_id:
        # Known item
        # Ensure product is in preferences (dedup by URL then name); new entries go to last place
        add_preferred_product(db, grocery_item_id, final_product, product_url=product_url, brand=brand, image_url=image_url, size=size)
    else:
        # Unknown item — create new grocery item + alias + preferred product
        item = create_grocery_item(db, alexa_text)
        add_preferred_product(db, item.id, final_product, product_url=product_url, brand=brand, image_url=image_url, rank=1, size=size)


@router.delete("/history/{session_id}")
async def delete_history_session(session_id: str, db: Session = Depends(get_db)):
    """Delete all order log entries for a single session."""
    db.query(OrderLog).filter(OrderLog.session_id == session_id).delete()
    db.commit()
    return HTMLResponse("")


@router.delete("/history")
async def delete_all_history(db: Session = Depends(get_db)):
    """Delete all order history."""
    db.query(OrderLog).delete()
    db.commit()
    return HTMLResponse(
        '<div class="empty-state"><p>No order history yet. Complete an order to see it here.</p></div>'
    )


@router.get("/history")
async def order_history(request: Request, db: Session = Depends(get_db)):
    """View past orders."""
    logs = (
        db.query(OrderLog)
        .order_by(OrderLog.created_at.desc())
        .limit(500)
        .all()
    )

    # Group by session_id, preserving order
    sessions = []
    seen = set()
    for log in logs:
        if log.session_id not in seen:
            seen.add(log.session_id)
            session_logs = [l for l in logs if l.session_id == log.session_id]
            sessions.append((log.session_id, session_logs))

    return templates.TemplateResponse(
        "history.html",
        {
            "request": request,
            "sessions": sessions,
            "instacart_store": settings.instacart_store.lower(),
        },
    )

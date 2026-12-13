import html
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session, selectinload

from alexacart.app import templates
from alexacart.db import get_db
from alexacart.matching.duplicates import find_duplicate_candidates, pair_key, product_key
from alexacart.matching.matcher import (
    add_alias,
    add_preferred_product,
    create_grocery_item,
    normalize_text,
    promote_product,
)
from alexacart.matching.merge import (
    MergeError,
    default_merge_order,
    delete_dismissals_for_item,
    merge_grocery_items,
)
from alexacart.models import Alias, DuplicateDismissal, GroceryItem, PreferredProduct

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/preferences", tags=["preferences"])


def _render_item(request: Request, item: GroceryItem, **extra) -> str:
    """Render a single preference item card partial."""
    return templates.get_template("partials/preference_item.html").render(
        {"request": request, "item": item, **extra}
    )


def _render_all_items(request: Request, db: Session) -> str:
    """Render all preference item cards (used after create/merge)."""
    items = (
        db.query(GroceryItem)
        .options(selectinload(GroceryItem.aliases), selectinload(GroceryItem.preferred_products))
        .order_by(GroceryItem.name)
        .all()
    )
    return "\n".join(_render_item(request, item) for item in items)


@router.get("/")
async def preferences_page(request: Request, db: Session = Depends(get_db)):
    items = (
        db.query(GroceryItem)
        .options(selectinload(GroceryItem.aliases), selectinload(GroceryItem.preferred_products))
        .order_by(GroceryItem.name)
        .all()
    )
    duplicate_count = len(find_duplicate_candidates(db))
    return templates.TemplateResponse(
        "preferences.html",
        {
            "request": request,
            "items": items,
            "duplicate_count": duplicate_count,
            "merged_id": request.query_params.get("merged"),
        },
    )


@router.post("/backfill", response_class=HTMLResponse)
async def backfill_product_data(request: Request, db: Session = Depends(get_db)):
    """Refresh product data (size, image, brand, etc.) from Instacart for all preferred products."""
    from alexacart.instacart.auth import ensure_valid_session
    from alexacart.instacart.client import InstacartClient

    products = (
        db.query(PreferredProduct)
        .filter(PreferredProduct.size.is_(None), PreferredProduct.product_url.isnot(None))
        .all()
    )

    if not products:
        return HTMLResponse(_render_all_items(request, db))

    session_data = await ensure_valid_session()
    client = InstacartClient(session_data)
    try:
        await client.init_session()
        location_id = client._location_id

        # Build item_ids from product URLs
        product_map: dict[str, list[PreferredProduct]] = {}  # item_id -> products
        for product in products:
            pid = InstacartClient._extract_product_id_from_url(product.product_url)
            if pid and location_id:
                item_id = f"items_{location_id}-{pid}"
                product_map.setdefault(item_id, []).append(product)

        # Batch fetch in groups of 20
        all_item_ids = list(product_map.keys())
        updated = 0
        for i in range(0, len(all_item_ids), 20):
            batch = all_item_ids[i : i + 20]
            fetched = await client.fetch_items_by_id(batch)
            for result in fetched:
                if result.item_id and result.item_id in product_map:
                    for pp in product_map[result.item_id]:
                        if result.product_name:
                            pp.product_name = result.product_name
                        if result.product_url:
                            pp.product_url = result.product_url
                        if result.brand:
                            pp.brand = result.brand
                        if result.image_url:
                            pp.image_url = result.image_url
                        if result.size:
                            pp.size = result.size
                        if result.in_stock:
                            pp.last_seen_in_stock = datetime.now(UTC)
                        updated += 1

        db.commit()
        logger.info("Backfill updated %d preferred products", updated)
    except Exception as e:
        logger.error("Backfill failed: %s", e)
    finally:
        await client.close()

    return HTMLResponse(_render_all_items(request, db))


@router.post("/items", response_class=HTMLResponse)
async def create_item(request: Request, name: str = Form(...), db: Session = Depends(get_db)):
    """Create a new grocery item (with its name as initial alias)."""
    create_grocery_item(db, name)
    db.commit()
    return HTMLResponse(_render_all_items(request, db))


@router.get("/items/{item_id}/fragment", response_class=HTMLResponse)
async def item_fragment(request: Request, item_id: int, db: Session = Depends(get_db)):
    """Return a single preference item card (used by htmx after updates)."""
    item = db.get(GroceryItem, item_id)
    if not item:
        return HTMLResponse("")
    return HTMLResponse(_render_item(request, item))


@router.delete("/items/{item_id}", response_class=HTMLResponse)
async def delete_item(item_id: int, db: Session = Depends(get_db)):
    """Delete a grocery item and all its aliases/products."""
    item = db.get(GroceryItem, item_id)
    if item:
        delete_dismissals_for_item(db, item_id)
        db.delete(item)
        db.commit()
    return HTMLResponse("")


@router.post("/items/{item_id}/aliases", response_class=HTMLResponse)
async def add_item_alias(
    request: Request,
    item_id: int,
    alias: str = Form(...),
    db: Session = Depends(get_db),
):
    """Add an alias to a grocery item."""
    try:
        add_alias(db, item_id, alias)
        db.commit()
    except ValueError:
        pass  # Alias already exists elsewhere
    item = db.get(GroceryItem, item_id)
    return HTMLResponse(_render_item(request, item))


@router.delete("/aliases/{alias_id}", response_class=HTMLResponse)
async def delete_alias(request: Request, alias_id: int, db: Session = Depends(get_db)):
    """Delete an alias."""
    alias = db.get(Alias, alias_id)
    if alias:
        grocery_item_id = alias.grocery_item_id
        db.delete(alias)
        db.commit()
        item = db.get(GroceryItem, grocery_item_id)
        if item:
            return HTMLResponse(_render_item(request, item))
    return HTMLResponse("")


@router.post("/items/{item_id}/products/from-url", response_class=HTMLResponse)
async def add_product_from_url(
    request: Request,
    item_id: int,
    url: str = Form(...),
    db: Session = Depends(get_db),
):
    """Add a preferred product by fetching details from an Instacart URL."""
    from alexacart.instacart.auth import ensure_valid_session
    from alexacart.instacart.client import InstacartClient

    item = db.get(GroceryItem, item_id)
    if not item:
        return HTMLResponse('<div class="status-message status-error">Item not found</div>', status_code=404)

    client = InstacartClient(await ensure_valid_session())
    try:
        await client.init_session()
        result = await client.get_product_details(url)
        if not result:
            return HTMLResponse(
                _render_item(request, item, url_error="Could not find a product at that URL.")
            )
        add_preferred_product(
            db, item_id, result.product_name,
            product_url=result.product_url or url,
            brand=result.brand,
            image_url=result.image_url,
            size=result.size,
        )
        db.commit()
        item = db.get(GroceryItem, item_id)
        return HTMLResponse(_render_item(request, item))
    except Exception as e:
        logger.error("URL fetch failed for preferences: %s", e)
        return HTMLResponse(
            _render_item(request, item, url_error=f"Error fetching URL: {e}")
        )
    finally:
        await client.close()


@router.post("/products/{product_id}/move-up", response_class=HTMLResponse)
async def move_product_up(
    request: Request, product_id: int, db: Session = Depends(get_db)
):
    """Move a preferred product up one rank."""
    product = db.get(PreferredProduct, product_id)
    if product:
        promote_product(db, product_id)
        db.commit()
        item = db.get(GroceryItem, product.grocery_item_id)
        return HTMLResponse(_render_item(request, item))
    return HTMLResponse("")


@router.delete("/products/{product_id}", response_class=HTMLResponse)
async def delete_product(request: Request, product_id: int, db: Session = Depends(get_db)):
    """Delete a preferred product."""
    product = db.get(PreferredProduct, product_id)
    if product:
        grocery_item_id = product.grocery_item_id
        db.delete(product)
        db.commit()
        # Re-number remaining products
        remaining = (
            db.query(PreferredProduct)
            .filter(PreferredProduct.grocery_item_id == grocery_item_id)
            .order_by(PreferredProduct.rank)
            .all()
        )
        for i, p in enumerate(remaining, 1):
            p.rank = i
        db.commit()
        item = db.get(GroceryItem, grocery_item_id)
        if item:
            return HTMLResponse(_render_item(request, item))
    return HTMLResponse("")


# ---------------------------------------------------------------------------
# Duplicate detection + merging
# ---------------------------------------------------------------------------


def _safe_next(next_url: str | None, default: str = "/preferences/") -> str:
    """Only allow local redirects."""
    if next_url and next_url.startswith("/") and not next_url.startswith("//"):
        return next_url
    return default


def _resolve_item(db: Session, ref: str | None) -> GroceryItem | None:
    """Find a grocery item by id, exact name, or alias."""
    if not ref:
        return None
    ref = ref.strip()
    if ref.isdigit():
        item = db.get(GroceryItem, int(ref))
        if item:
            return item
    normalized = normalize_text(ref)
    item = db.query(GroceryItem).filter(GroceryItem.name == normalized).first()
    if item:
        return item
    alias = db.query(Alias).filter(Alias.alias == normalized).first()
    return alias.grocery_item if alias else None


@router.get("/duplicates")
async def duplicates_page(request: Request, db: Session = Depends(get_db)):
    candidates = find_duplicate_candidates(db)
    dismissals = db.query(DuplicateDismissal).order_by(DuplicateDismissal.created_at.desc()).all()
    names = {i.id: i.name for i in db.query(GroceryItem).all()}
    dismissed = [
        {"id": d.id, "a": names[d.item_a_id], "b": names[d.item_b_id]}
        for d in dismissals
        # skip pairs whose item was deleted elsewhere (e.g. by an older app version sharing the DB)
        if d.item_a_id in names and d.item_b_id in names
    ]
    return templates.TemplateResponse(
        "duplicates.html",
        {"request": request, "candidates": candidates, "dismissed": dismissed},
    )


@router.post("/duplicates/dismiss", response_class=HTMLResponse)
async def dismiss_duplicate(
    a_id: int = Form(...), b_id: int = Form(...), db: Session = Depends(get_db)
):
    """Mark two items as definitely NOT duplicates so they stop being suggested."""
    a, b = pair_key(a_id, b_id)
    exists = db.query(DuplicateDismissal).filter_by(item_a_id=a, item_b_id=b).first()
    if not exists and a != b and db.get(GroceryItem, a) and db.get(GroceryItem, b):
        db.add(DuplicateDismissal(item_a_id=a, item_b_id=b))
        db.commit()
    return HTMLResponse("")


@router.delete("/duplicates/dismissals/{dismissal_id}", response_class=HTMLResponse)
async def undo_dismissal(dismissal_id: int, db: Session = Depends(get_db)):
    d = db.get(DuplicateDismissal, dismissal_id)
    if d:
        db.delete(d)
        db.commit()
    return HTMLResponse("")


def _default_keep(a: GroceryItem, b: GroceryItem) -> tuple[GroceryItem, GroceryItem]:
    """Pick which item to keep by default: the more established one."""
    def weight(i: GroceryItem):
        return (len(i.preferred_products), len(i.aliases), -i.id)
    return (a, b) if weight(a) >= weight(b) else (b, a)


@router.get("/merge")
async def merge_page(
    request: Request,
    a: str = Query(...),
    b: str | None = Query(None),
    next: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Side-by-side merge preview with an editable combined product ranking."""
    item_a = _resolve_item(db, a)
    item_b = _resolve_item(db, b)
    error = None
    if not item_a:
        error = f'Could not find grocery item "{a}".'
    elif not b:
        error = "Pick an item to merge with."
    elif not item_b:
        error = f'Could not find a grocery item or alias named "{b}".'
    elif item_a.id == item_b.id:
        error = f'"{b}" is already part of "{item_a.name}".'
    if error:
        return templates.TemplateResponse(
            "merge.html",
            {"request": request, "error": error, "next": _safe_next(next)},
            status_code=400,
        )

    keep, other = _default_keep(item_a, item_b)
    # product key -> every rank it holds in that item (an item can list the
    # same Instacart product twice, e.g. after Instacart renamed it)
    a_ranks: dict[str, list[int]] = {}
    b_ranks: dict[str, list[int]] = {}
    for p in keep.preferred_products:
        a_ranks.setdefault(product_key(p.product_url, p.product_name), []).append(p.rank)
    for p in other.preferred_products:
        b_ranks.setdefault(product_key(p.product_url, p.product_name), []).append(p.rank)

    def richness(p: PreferredProduct) -> int:
        return sum(1 for v in (p.image_url, p.size, p.brand) if v)

    # One row per distinct product; when both items have it, use the copy with more data
    by_key: dict[str, PreferredProduct] = {}
    for p in default_merge_order(keep, other):
        by_key[product_key(p.product_url, p.product_name)] = p
    for p in list(keep.preferred_products) + list(other.preferred_products):
        k = product_key(p.product_url, p.product_name)
        if richness(p) > richness(by_key[k]):
            by_key[k] = p
    # Other names the same Instacart product was saved under (Instacart renames products)
    other_names: dict[str, list[str]] = {}
    for p in list(keep.preferred_products) + list(other.preferred_products):
        k = product_key(p.product_url, p.product_name)
        if p.product_name != by_key[k].product_name and p.product_name not in other_names.get(k, []):
            other_names.setdefault(k, []).append(p.product_name)
    rows = [
        {
            "product": p,
            "key": k,
            "a_ranks": a_ranks.get(k, []),
            "b_ranks": b_ranks.get(k, []),
            "other_names": other_names.get(k, []),
        }
        for k, p in by_key.items()
    ]
    key_by_id = {
        p.id: product_key(p.product_url, p.product_name)
        for p in list(keep.preferred_products) + list(other.preferred_products)
    }
    shared_count = sum(1 for r in rows if r["a_ranks"] and r["b_ranks"])
    repeat_count = sum(1 for r in rows if len(r["a_ranks"]) > 1 or len(r["b_ranks"]) > 1)

    aliases = sorted({x.alias for x in keep.aliases} | {x.alias for x in other.aliases} | {keep.name, other.name})

    return templates.TemplateResponse(
        "merge.html",
        {
            "request": request,
            "a": keep,
            "b": other,
            "rows": rows,
            "key_by_id": key_by_id,
            "shared_count": shared_count,
            "repeat_count": repeat_count,
            "aliases": aliases,
            "next": _safe_next(next),
        },
    )


@router.post("/merge")
async def do_merge(
    keep_id: int = Form(...),
    remove_id: int = Form(...),
    product_order: str = Form(""),
    next: str = Form("/preferences/"),
    db: Session = Depends(get_db),
):
    try:
        order = [int(x) for x in product_order.split(",") if x.strip()]
        keep = merge_grocery_items(db, keep_id, remove_id, order)
        db.commit()
    except (MergeError, ValueError) as e:
        db.rollback()
        return HTMLResponse(f'<div class="status-message status-error">Merge failed: {html.escape(str(e))}</div>', status_code=400)
    dest = _safe_next(next)
    if dest.rstrip("/") == "/preferences":
        dest = f"/preferences/?merged={keep.id}#pref-{keep.id}"
    elif dest.startswith("/order/merge-done"):
        dest = f"/order/merge-done?merged={keep.id}&removed={remove_id}"
    return RedirectResponse(dest, status_code=303)

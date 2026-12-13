"""
Merge two grocery items into one, with an explicit, user-chosen product ranking.
"""

import logging

from sqlalchemy import or_
from sqlalchemy.orm import Session

from alexacart.matching.duplicates import pair_key, product_key
from alexacart.models import Alias, DuplicateDismissal, GroceryItem, OrderLog, PreferredProduct

logger = logging.getLogger(__name__)


class MergeError(ValueError):
    pass


def default_merge_order(keep: GroceryItem, remove: GroceryItem) -> list[PreferredProduct]:
    """
    Default product ranking for a merge: the kept item's products in their
    current order, then the other item's products that aren't already present.
    When both items have the same product, the kept item's copy is used.
    """
    order: list[PreferredProduct] = []
    seen: set[str] = set()
    for p in list(keep.preferred_products) + list(remove.preferred_products):
        k = product_key(p.product_url, p.product_name)
        if k in seen:
            continue
        seen.add(k)
        order.append(p)
    return order


def merge_grocery_items(
    db: Session,
    keep_id: int,
    remove_id: int,
    product_order: list[int],
) -> GroceryItem:
    """
    Merge grocery item `remove_id` into `keep_id`.

    - `product_order` is the full desired ranking of PreferredProduct IDs
      (from either item). Products of either item NOT in the list are deleted.
      If two listed products are the same Instacart product, only the first is kept.
    - All aliases of the removed item (including its name) move to the kept item.
    - Order history and "not duplicate" dismissals are re-pointed to the kept item.
    - The removed item is deleted.

    Does not commit.
    """
    if keep_id == remove_id:
        raise MergeError("Cannot merge an item with itself")
    keep = db.get(GroceryItem, keep_id)
    remove = db.get(GroceryItem, remove_id)
    if not keep or not remove:
        raise MergeError("Item not found")

    all_products = {p.id: p for p in list(keep.preferred_products) + list(remove.preferred_products)}
    unknown = [pid for pid in product_order if pid not in all_products]
    if unknown:
        raise MergeError(f"Products {unknown} don't belong to either item")
    if len(set(product_order)) != len(product_order):
        raise MergeError("Product order lists a product more than once")

    # Resolve the final list, collapsing same-product duplicates (first wins)
    final: list[PreferredProduct] = []
    seen_keys: set[str] = set()
    for pid in product_order:
        p = all_products[pid]
        k = product_key(p.product_url, p.product_name)
        if k in seen_keys:
            continue
        seen_keys.add(k)
        final.append(p)
    final_ids = {p.id for p in final}

    # Delete unlisted products
    for p in all_products.values():
        if p.id not in final_ids:
            db.delete(p)
    db.flush()

    # Re-rank. Park everything on negative ranks first so the
    # (grocery_item_id, rank) unique constraint never trips mid-update.
    for i, p in enumerate(final, 1):
        p.grocery_item_id = keep_id
        p.rank = -i
    db.flush()
    for i, p in enumerate(final, 1):
        p.rank = i
    db.flush()

    # Move aliases (aliases are globally unique, so no conflicts possible)
    for alias in db.query(Alias).filter(Alias.grocery_item_id == remove_id).all():
        alias.grocery_item_id = keep_id
    # The removed item's name is normally already one of its aliases, but make sure
    if not db.query(Alias).filter(Alias.alias == remove.name).first():
        db.add(Alias(grocery_item_id=keep_id, alias=remove.name))

    # Re-point order history
    db.query(OrderLog).filter(OrderLog.matched_grocery_item_id == remove_id).update(
        {OrderLog.matched_grocery_item_id: keep_id}, synchronize_session=False
    )

    # Re-point dismissals: "remove is not a dup of X" now means "keep is not a dup of X"
    existing_keys = {
        (d.item_a_id, d.item_b_id) for d in db.query(DuplicateDismissal).all()
    }
    for d in (
        db.query(DuplicateDismissal)
        .filter(or_(DuplicateDismissal.item_a_id == remove_id, DuplicateDismissal.item_b_id == remove_id))
        .all()
    ):
        other = d.item_b_id if d.item_a_id == remove_id else d.item_a_id
        new_key = pair_key(keep_id, other)
        if other == keep_id or new_key in existing_keys:
            db.delete(d)
        else:
            existing_keys.discard((d.item_a_id, d.item_b_id))
            d.item_a_id, d.item_b_id = new_key
            existing_keys.add(new_key)
    db.flush()

    remove_name, keep_name = remove.name, keep.name
    db.expire(remove)  # drop stale collections so the delete cascade can't touch moved rows
    db.delete(remove)
    db.flush()
    db.expire(keep)

    logger.info(
        "Merged grocery item '%s' (id=%d) into '%s' (id=%d); %d products",
        remove_name, remove_id, keep_name, keep_id, len(final),
    )
    return keep


def delete_dismissals_for_item(db: Session, item_id: int) -> None:
    db.query(DuplicateDismissal).filter(
        or_(DuplicateDismissal.item_a_id == item_id, DuplicateDismissal.item_b_id == item_id)
    ).delete(synchronize_session=False)


def collapse_duplicate_products(db: Session) -> int:
    """
    Within each grocery item, collapse preferred products that are the same
    Instacart product (e.g. saved once with "?retailerSlug=..." and once without).
    The best-ranked copy is kept; missing details are filled in from the others.
    Ranks are re-compacted. Returns the number of rows removed. Does not commit.
    """
    products = db.query(PreferredProduct).order_by(
        PreferredProduct.grocery_item_id, PreferredProduct.rank
    ).all()
    by_item: dict[int, list[PreferredProduct]] = {}
    for p in products:
        by_item.setdefault(p.grocery_item_id, []).append(p)

    removed = 0
    for item_products in by_item.values():
        kept: dict[str, PreferredProduct] = {}
        dropped: list[PreferredProduct] = []
        for p in item_products:  # rank order, so the first copy is the best-ranked
            k = product_key(p.product_url, p.product_name)
            if k not in kept:
                kept[k] = p
                continue
            keep = kept[k]
            keep.brand = keep.brand or p.brand
            keep.image_url = keep.image_url or p.image_url
            keep.size = keep.size or p.size
            if p.last_seen_in_stock and (
                not keep.last_seen_in_stock or p.last_seen_in_stock > keep.last_seen_in_stock
            ):
                keep.last_seen_in_stock = p.last_seen_in_stock
            dropped.append(p)
        if not dropped:
            continue
        for p in dropped:
            db.delete(p)
        db.flush()
        survivors = list(kept.values())
        for i, p in enumerate(survivors, 1):
            p.rank = -i
        db.flush()
        for i, p in enumerate(survivors, 1):
            p.rank = i
        db.flush()
        removed += len(dropped)
    return removed

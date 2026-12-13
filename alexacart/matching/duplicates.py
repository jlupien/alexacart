"""
Heuristic detection of grocery items that are probably the same thing.

Signals, strongest first:
  - The two items share a preferred product (same Instacart product ID).
  - A name/alias of one equals a name/alias of the other after loose
    normalization (punctuation, "&" vs "and", simple plurals).
  - A name/alias of one is a near-identical spelling of the other's
    (e.g. "lesser eagle popcorn" vs "lester eagle popcorn").

Pairs the user has marked "not duplicates" (DuplicateDismissal) are excluded.
"""

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import combinations

from sqlalchemy.orm import Session, selectinload

from alexacart.models import DuplicateDismissal, GroceryItem

_PRODUCT_ID_RE = re.compile(r"/products/(\d+)")

# Similarity (0-1) at or above which two names count as "nearly the same spelling".
_SIMILAR_THRESHOLD = 0.88
# Don't fuzzy-match very short strings: "ham" vs "jam" are not duplicates.
_MIN_FUZZY_LEN = 6


def product_key(product_url: str | None, product_name: str | None = None) -> str:
    """Stable identity for a preferred product: Instacart product ID if present, else the URL/name."""
    if product_url:
        m = _PRODUCT_ID_RE.search(product_url)
        if m:
            return f"pid:{m.group(1)}"
        return f"url:{product_url.split('?')[0].rstrip('/')}"
    return f"name:{(product_name or '').strip().lower()}"


def _singular(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def loose_normalize(text: str) -> str:
    """Normalize a name for duplicate comparison (more aggressive than alias matching)."""
    t = text.lower()
    t = t.replace("&", " and ")
    t = re.sub(r"[‘’'`.]", "", t)  # drop apostrophes/periods: "frank's" -> "franks", "o.j." -> "oj"
    t = re.sub(r"[^a-z0-9%]+", " ", t)  # everything else separates words
    return " ".join(_singular(w) for w in t.split())


def pair_key(a_id: int, b_id: int) -> tuple[int, int]:
    return (a_id, b_id) if a_id < b_id else (b_id, a_id)


@dataclass
class DuplicateCandidate:
    item_a: GroceryItem
    item_b: GroceryItem
    score: float
    reasons: list[str] = field(default_factory=list)


def _names(item: GroceryItem) -> set[str]:
    return {item.name} | {a.alias for a in item.aliases}


def _score_pair(
    a_names: dict[str, str], b_names: dict[str, str], shared_products: list[str]
) -> tuple[float, list[str]]:
    """a_names/b_names map loose-normalized form -> original text."""
    score = 0.0
    reasons: list[str] = []

    if shared_products:
        score += 3.0
        n = len(shared_products)
        reasons.append(f"Share {n} product{'s' if n != 1 else ''}: {', '.join(shared_products[:3])}")

    same = sorted(set(a_names) & set(b_names))
    if same:
        score += 3.0
        an, bn = a_names[same[0]], b_names[same[0]]
        reasons.append(f'Same name: "{an}" / "{bn}"' if an != bn else f'Same name: "{an}"')
        return score, reasons

    best_ratio, best_pair = 0.0, None
    for na, orig_a in a_names.items():
        if len(na) < _MIN_FUZZY_LEN:
            continue
        for nb, orig_b in b_names.items():
            if len(nb) < _MIN_FUZZY_LEN:
                continue
            # Cheap length pre-filter before the more expensive ratio
            if abs(len(na) - len(nb)) / max(len(na), len(nb)) > 1 - _SIMILAR_THRESHOLD:
                continue
            r = SequenceMatcher(None, na, nb).ratio()
            if r > best_ratio:
                best_ratio, best_pair = r, (orig_a, orig_b)
    if best_ratio >= _SIMILAR_THRESHOLD and best_pair:
        score += 2.0
        reasons.append(f'Similar names: "{best_pair[0]}" / "{best_pair[1]}"')
        return score, reasons

    # Weakest signal: every word of a multi-word name appears in the other's name
    # ("unsalted butter" / "unsalted butter sticks"). Single words are too noisy
    # ("orange" would match every orange-flavored item).
    for na, orig_a in a_names.items():
        ta = set(na.split())
        for nb, orig_b in b_names.items():
            tb = set(nb.split())
            small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
            if len(small) >= 2 and small < big:
                score += 1.0
                reasons.append(f'Name contained in other: "{orig_a}" / "{orig_b}"')
                return score, reasons

    return score, reasons


def find_duplicate_candidates(
    db: Session, include_dismissed: bool = False
) -> list[DuplicateCandidate]:
    """Return likely-duplicate pairs of grocery items, most likely first."""
    items = (
        db.query(GroceryItem)
        .options(selectinload(GroceryItem.aliases), selectinload(GroceryItem.preferred_products))
        .order_by(GroceryItem.name)
        .all()
    )
    dismissed: set[tuple[int, int]] = set()
    if not include_dismissed:
        dismissed = {
            (d.item_a_id, d.item_b_id) for d in db.query(DuplicateDismissal).all()
        }

    normed: dict[int, dict[str, str]] = {}
    products: dict[int, dict[str, str]] = {}  # item id -> product key -> product name
    for item in items:
        normed[item.id] = {loose_normalize(n): n for n in _names(item)}
        products[item.id] = {
            product_key(p.product_url, p.product_name): p.product_name for p in item.preferred_products
        }

    candidates: list[DuplicateCandidate] = []
    for a, b in combinations(items, 2):
        if pair_key(a.id, b.id) in dismissed:
            continue
        shared = [products[a.id][k] for k in products[a.id].keys() & products[b.id].keys()]
        score, reasons = _score_pair(normed[a.id], normed[b.id], shared)
        if score > 0:
            candidates.append(DuplicateCandidate(item_a=a, item_b=b, score=score, reasons=reasons))

    candidates.sort(key=lambda c: (-c.score, c.item_a.name, c.item_b.name))
    return candidates

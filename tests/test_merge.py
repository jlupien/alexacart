import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from alexacart.matching.duplicates import find_duplicate_candidates, loose_normalize, pair_key
from alexacart.matching.matcher import add_alias, add_preferred_product, create_grocery_item
from alexacart.matching.merge import MergeError, default_merge_order, merge_grocery_items
from alexacart.models import Alias, Base, DuplicateDismissal, GroceryItem, OrderLog, PreferredProduct


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _url(pid: int) -> str:
    return f"https://www.instacart.com/products/{pid}-thing?retailerSlug=wegmans"


def _item(db, name, products=(), aliases=()):
    item = create_grocery_item(db, name)
    for pid in products:
        add_preferred_product(db, item.id, f"Product {pid}", product_url=_url(pid))
    for a in aliases:
        add_alias(db, item.id, a)
    db.flush()
    return item


def _ranked(db, item_id):
    return [
        (p.rank, p.product_name)
        for p in db.query(PreferredProduct)
        .filter(PreferredProduct.grocery_item_id == item_id)
        .order_by(PreferredProduct.rank)
    ]


def test_merge_uses_explicit_order(db):
    a = _item(db, "lucky charms", products=[1, 2], aliases=["charms"])
    b = _item(db, "lucky charm", products=[3, 4])
    pa = {p.product_name: p.id for p in a.preferred_products}
    pb = {p.product_name: p.id for p in b.preferred_products}
    order = [pb["Product 3"], pa["Product 1"], pb["Product 4"], pa["Product 2"]]
    a_id, b_id = a.id, b.id

    merge_grocery_items(db, a_id, b_id, order)
    db.commit()

    assert _ranked(db, a_id) == [
        (1, "Product 3"), (2, "Product 1"), (3, "Product 4"), (4, "Product 2"),
    ]
    assert db.get(GroceryItem, b_id) is None
    aliases = {x.alias for x in db.query(Alias).filter(Alias.grocery_item_id == a_id)}
    assert aliases == {"lucky charms", "charms", "lucky charm"}


def test_merge_drops_unlisted_products_and_collapses_same_product(db):
    a = _item(db, "a", products=[1, 2])
    b = _item(db, "b", products=[2, 3])  # product 2 in both
    a_p = {p.product_name: p.id for p in a.preferred_products}
    b_p = {p.product_name: p.id for p in b.preferred_products}
    # b's copy of product 2 listed first -> a's copy dropped; product 1 omitted -> deleted
    order = [b_p["Product 2"], a_p["Product 2"], b_p["Product 3"]]
    a_id = a.id

    merge_grocery_items(db, a_id, b.id, order)
    db.commit()

    assert _ranked(db, a_id) == [(1, "Product 2"), (2, "Product 3")]
    assert db.query(PreferredProduct).count() == 2


def test_merge_repoints_history_and_dismissals(db):
    a = _item(db, "a")
    b = _item(db, "b")
    c = _item(db, "c")
    d = _item(db, "d")
    db.add(OrderLog(session_id="s", alexa_text="b", matched_grocery_item_id=b.id))
    for x, y in [(b.id, c.id), (a.id, b.id), (a.id, d.id), (b.id, d.id)]:
        k = pair_key(x, y)
        db.add(DuplicateDismissal(item_a_id=k[0], item_b_id=k[1]))
    db.flush()

    merge_grocery_items(db, a.id, b.id, [])
    db.commit()

    assert db.query(OrderLog).one().matched_grocery_item_id == a.id
    pairs = {(x.item_a_id, x.item_b_id) for x in db.query(DuplicateDismissal)}
    assert pairs == {pair_key(a.id, c.id), pair_key(a.id, d.id)}


def test_merge_rejects_foreign_products(db):
    a = _item(db, "a", products=[1])
    b = _item(db, "b", products=[2])
    c = _item(db, "c", products=[3])
    with pytest.raises(MergeError):
        merge_grocery_items(db, a.id, b.id, [c.preferred_products[0].id])
    with pytest.raises(MergeError):
        merge_grocery_items(db, a.id, a.id, [])


def test_default_merge_order_prefers_kept_item(db):
    a = _item(db, "a", products=[1, 2])
    b = _item(db, "b", products=[2, 3])
    order = default_merge_order(a, b)
    assert [p.product_name for p in order] == ["Product 1", "Product 2", "Product 3"]
    assert all(p.grocery_item_id == a.id for p in order[:2])


def test_loose_normalize():
    assert loose_normalize("Frank's Red Hot") == loose_normalize("franks red hot")
    assert loose_normalize("mac & cheese") == loose_normalize("mac and cheese")
    assert loose_normalize("Lucky Charms") == loose_normalize("lucky charm")
    assert loose_normalize("cherries") == loose_normalize("cherry")


def test_find_duplicates_and_dismissal(db):
    _item(db, "lucky charms")
    _item(db, "lucky charm")
    _item(db, "lesser eagle popcorn")
    _item(db, "lester eagle popcorn")
    _item(db, "pepperoni bagel bites", products=[9])
    _item(db, "cheese bagel bites", products=[9])
    _item(db, "ham")
    _item(db, "jam")
    _item(db, "orange")
    _item(db, "orange juice")

    names = lambda cs: {frozenset((c.item_a.name, c.item_b.name)) for c in cs}  # noqa: E731
    found = names(find_duplicate_candidates(db))
    assert found == {
        frozenset(("lucky charms", "lucky charm")),
        frozenset(("lesser eagle popcorn", "lester eagle popcorn")),
        frozenset(("pepperoni bagel bites", "cheese bagel bites")),
    }

    p = db.query(GroceryItem).filter_by(name="pepperoni bagel bites").one().id
    c = db.query(GroceryItem).filter_by(name="cheese bagel bites").one().id
    k = pair_key(p, c)
    db.add(DuplicateDismissal(item_a_id=k[0], item_b_id=k[1]))
    db.flush()
    found = names(find_duplicate_candidates(db))
    assert frozenset(("pepperoni bagel bites", "cheese bagel bites")) not in found
    assert len(found) == 2

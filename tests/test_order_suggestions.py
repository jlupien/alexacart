"""Order review: duplicate suggestions, linking a row to a saved item, merge round-trip."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from alexacart.config import settings
from alexacart.instacart.client import ProductResult


def _url(pid):
    return f"https://www.instacart.com/products/{pid}-thing"


class FakeInstacart:
    """Search for "cheerioats" returns saved product 100 first; details echo the URL's product."""

    async def search_products(self, query):
        pids = (100, 101, 102) if query == "cheerioats" else (200, 201, 202)
        return [
            ProductResult(product_name=f"Result {pid}", product_url=_url(pid), product_id=str(pid),
                          item_id=f"items_1-{pid}", in_stock=True)
            for pid in pids
        ]

    async def get_product_details(self, url):
        pid = url.split("/products/")[1].split("-")[0]
        return ProductResult(product_name=f"Saved {pid}", product_url=url, product_id=pid,
                             item_id=f"items_1-{pid}", in_stock=True)

    async def close(self):
        pass


@pytest.fixture(scope="module")
def app_client():
    assert "Dropbox" not in str(settings.resolved_data_dir)
    from alexacart.app import create_app

    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def seeded(app_client):
    from alexacart.db import SessionLocal
    from alexacart.matching.matcher import add_alias, add_preferred_product, create_grocery_item
    from alexacart.models import Alias, DuplicateDismissal, GroceryItem, OrderLog, PreferredProduct

    with SessionLocal() as db:
        for m in (OrderLog, DuplicateDismissal, PreferredProduct, Alias, GroceryItem):
            db.query(m).delete()
        charms = create_grocery_item(db, "lucky charms")
        add_preferred_product(db, charms.id, "Lucky Charms Family Size", product_url=_url(7))
        cheerios = create_grocery_item(db, "cheerios")
        add_preferred_product(db, cheerios.id, "Cheerios", product_url=_url(100))
        waffles = create_grocery_item(db, "mini eggo waffles")
        add_preferred_product(db, waffles.id, "Eggo Minis", product_url=_url(55))
        waffle = create_grocery_item(db, "mini eggo waffle")
        add_preferred_product(db, waffle.id, "Eggo Minis", product_url=_url(55))
        add_alias(db, cheerios.id, "cheerio")
        db.commit()
        return {"charms": charms.id, "cheerios": cheerios.id, "waffles": waffles.id, "waffle": waffle.id}


def _make_session(texts):
    from alexacart.routes import order

    session = order.OrderSession(session_id="test-session")
    session.instacart_client = FakeInstacart()
    session.proposals = [order.ProposalItem(index=i, alexa_text=t) for i, t in enumerate(texts)]
    session.total_items = len(texts)
    asyncio.run(order._search_items(session, session.instacart_client))
    order._sessions[session.session_id] = session
    return session


def test_suggestions_attached(seeded):
    s = _make_session(["lucky charm", "cheerioats", "mini eggo waffle", "bananas"])
    by_text = {p.alexa_text: p for p in s.proposals}

    # Unknown row, similar name
    assert [x["name"] for x in by_text["lucky charm"].similar_items] == ["lucky charms"]
    assert by_text["lucky charm"].similar_items[0]["likely"]
    # Unknown row, top search result is another item's saved product
    sim = by_text["cheerioats"].similar_items
    assert sim[0]["name"] == "cheerios"
    assert "Top search result" in sim[0]["reasons"][0]
    # Known row, duplicate of another known item
    assert by_text["mini eggo waffle"].grocery_item_id == seeded["waffle"]
    assert [x["name"] for x in by_text["mini eggo waffle"].similar_items] == ["mini eggo waffles"]
    # Nothing similar
    assert by_text["bananas"].similar_items == [] or all(
        x["name"] != "bananas" for x in by_text["bananas"].similar_items
    )


def test_review_page_and_link_row(app_client, seeded):
    from alexacart.db import SessionLocal
    from alexacart.models import Alias

    s = _make_session(["lucky charm"])
    html = app_client.get(f"/order/review/{s.session_id}").text
    assert "Maybe the same as a saved item?" in html
    assert "use its preferences" in html

    r = app_client.post(
        "/order/rows/0/link",
        data={"session_id": s.session_id, "grocery_item_id": seeded["charms"]},
    )
    assert r.status_code == 200
    assert 'id="row-0"' in r.text
    assert "Saved 7" in r.text  # now proposes the saved preference
    assert "Maybe the same as" not in r.text
    p = s.proposals[0]
    assert p.grocery_item_id == seeded["charms"] and p.status == "Matched"
    with SessionLocal() as db:
        assert db.query(Alias).filter_by(alias="lucky charm").one().grocery_item_id == seeded["charms"]


def test_link_row_errors_retarget(app_client, seeded):
    r = app_client.post("/order/rows/0/link", data={"session_id": "nope", "grocery_item_id": 1})
    assert r.headers.get("HX-Retarget") == "#row-err-0"


def test_merge_from_order_then_refresh_and_commit_resolution(app_client, seeded):
    from alexacart.routes.order import _resolve_grocery_item_id

    s = _make_session(["mini eggo waffle"])
    p = s.proposals[0]
    html = app_client.get(f"/order/review/{s.session_id}").text
    assert f"/preferences/merge?a={seeded['waffle']}&b={seeded['waffles']}&next=/order/merge-done" in html

    merge_page = app_client.get(f"/preferences/merge?a={seeded['waffle']}&b={seeded['waffles']}&next=/order/merge-done")
    assert merge_page.status_code == 200
    r = app_client.post(
        "/preferences/merge",
        data={"keep_id": seeded["waffles"], "remove_id": seeded["waffle"], "product_order": "", "next": "/order/merge-done"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == f"/order/merge-done?merged={seeded['waffles']}&removed={seeded['waffle']}"
    assert "BroadcastChannel" in app_client.get(r.headers["location"]).text

    # The row still points at the merged-away item; commit must re-resolve by alias
    assert _resolve_grocery_item_id(str(seeded["waffle"]), "mini eggo waffle") == str(seeded["waffles"])

    r = app_client.post("/order/rows/0/refresh", data={"session_id": s.session_id})
    assert r.status_code == 200
    assert p.grocery_item_id == seeded["waffles"]
    assert p.similar_items == []


def test_merge_page_shows_other_saved_names(app_client, seeded):
    from alexacart.db import SessionLocal
    from alexacart.matching.matcher import add_preferred_product, create_grocery_item

    with SessionLocal() as db:
        a = create_grocery_item(db, "core power elite protein shakes")
        add_preferred_product(db, a.id, "Core Power Chocolate 42g", product_url=_url(19755998))
        b = create_grocery_item(db, "chocolate protein drinks")
        add_preferred_product(db, b.id, "Core Power Chocolate Milk Shake", product_url=_url(19755998))
        db.commit()
        a_id, b_id = a.id, b.id
    html = app_client.get(f"/preferences/merge?a={a_id}&b={b_id}").text
    assert "Also saved as &ldquo;Core Power Chocolate Milk Shake&rdquo;" in html
    assert "saved in both items" in html

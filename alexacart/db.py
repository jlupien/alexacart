import logging
import sqlite3
import time

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from alexacart.config import settings
from alexacart.models import Base

logger = logging.getLogger(__name__)

# The DB file lives in a Dropbox-synced folder (to share it between machines).
# Dropbox's macOS File Provider layer occasionally denies a write for a
# moment even with nothing actively syncing, which SQLite surfaces as
# "attempt to write a readonly database". If that denial is in effect at the
# exact moment a connection is first opened, SQLite silently falls back to
# opening it read-only (no exception -- it just can't write for the rest of
# that connection's life). NullPool means we never reuse a connection across
# requests, so a connection that got unlucky like that is used once and
# discarded, rather than poisoning every write until the app is restarted.
engine = create_engine(settings.database_url, echo=False, poolclass=NullPool)
SessionLocal = sessionmaker(bind=engine)

# For the more common case -- the connection opened fine, but a write mid-
# session hits a transient denial -- retry the exact statement here, below
# SQLAlchemy's ORM layer. Nothing has been flushed/committed yet at this
# point, so there's no session state that a retry could lose.
_READONLY_RETRY_ATTEMPTS = 6


def _retry_transient_readonly(run):
    for attempt in range(1, _READONLY_RETRY_ATTEMPTS + 1):
        try:
            return run()
        except sqlite3.OperationalError as e:
            if "readonly database" not in str(e).lower() or attempt == _READONLY_RETRY_ATTEMPTS:
                raise
            logger.warning(
                "DB write hit a transient readonly error (attempt %d/%d), retrying: %s",
                attempt, _READONLY_RETRY_ATTEMPTS, e,
            )
            time.sleep(0.3 * attempt)


@event.listens_for(engine, "do_execute")
def _do_execute(cursor, statement, parameters, context):
    _retry_transient_readonly(lambda: cursor.execute(statement, parameters))
    return True


@event.listens_for(engine, "do_execute_no_params")
def _do_execute_no_params(cursor, statement, context):
    _retry_transient_readonly(lambda: cursor.execute(statement))
    return True


@event.listens_for(engine, "do_executemany")
def _do_executemany(cursor, statement, parameters, context):
    _retry_transient_readonly(lambda: cursor.executemany(statement, parameters))
    return True


def init_db() -> None:
    settings.resolved_data_dir.mkdir(parents=True, exist_ok=True)
    settings.resolved_local_data_dir.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(engine)
    _migrate_order_log()
    _migrate_preferred_products()
    _cleanup_urlless_preferences()
    _collapse_duplicate_products()


def _migrate_order_log() -> None:
    """Add columns introduced after initial schema."""
    insp = inspect(engine)
    if "order_log" not in insp.get_table_names():
        return
    columns = {c["name"] for c in insp.get_columns("order_log")}
    with engine.begin() as conn:
        if "skipped" not in columns:
            logger.info("Migrating order_log: adding 'skipped' column")
            conn.execute(text("ALTER TABLE order_log ADD COLUMN skipped BOOLEAN DEFAULT 0"))


def _migrate_preferred_products() -> None:
    """Add columns introduced after initial schema."""
    insp = inspect(engine)
    if "preferred_products" not in insp.get_table_names():
        return
    columns = {c["name"] for c in insp.get_columns("preferred_products")}
    with engine.begin() as conn:
        if "size" not in columns:
            logger.info("Migrating preferred_products: adding 'size' column")
            conn.execute(text("ALTER TABLE preferred_products ADD COLUMN size TEXT"))


def _cleanup_urlless_preferences() -> None:
    """Delete preferred products with no URL and re-compact ranks."""
    with Session(engine) as db:
        from alexacart.models import PreferredProduct

        urlless = (
            db.query(PreferredProduct)
            .filter(
                (PreferredProduct.product_url.is_(None))
                | (PreferredProduct.product_url == "")
            )
            .all()
        )
        if not urlless:
            return

        affected_item_ids = {p.grocery_item_id for p in urlless}
        for p in urlless:
            db.delete(p)
        db.flush()

        # Re-compact ranks for affected grocery items
        for item_id in affected_item_ids:
            remaining = (
                db.query(PreferredProduct)
                .filter(PreferredProduct.grocery_item_id == item_id)
                .order_by(PreferredProduct.rank)
                .all()
            )
            for i, p in enumerate(remaining, 1):
                p.rank = i

        db.commit()
        logger.info(
            "Cleaned up %d URL-less preferred products for %d grocery items",
            len(urlless),
            len(affected_item_ids),
        )


def _collapse_duplicate_products() -> None:
    """Merge preferred products saved twice under one item (same Instacart product ID)."""
    from alexacart.matching.merge import collapse_duplicate_products

    with Session(engine) as db:
        removed = collapse_duplicate_products(db)
        if removed:
            db.commit()
            logger.info("Collapsed %d duplicate preferred products", removed)


def get_db() -> Session:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

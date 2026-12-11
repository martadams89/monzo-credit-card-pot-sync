import logging

from sqlalchemy import inspect, text

from app.models import (  # noqa: F401 - registers these tables for create_all
    excluded_transaction,
    passkey,
    sync_run,
)

# Columns added to account_model after its first release, added in place on
# existing databases. NULL keeps the previous behaviour for every one of them.
ACCOUNT_COLUMNS = {
    "include_pending_credits": "BOOLEAN",
    "cooldown_hours": "INTEGER",
    "consent_expires_at": "INTEGER",
    "consent_reminder_sent_at": "INTEGER",
    "balance_unavailable_since": "INTEGER",
    "balance_unavailable_notified_at": "INTEGER",
}

# Columns added to excluded_transaction after its first release.
EXCLUSION_COLUMNS = {
    "partial_amount": "INTEGER",
}

log = logging.getLogger("migrations")


def migrate_database(db) -> None:
    """Apply the small, backwards-compatible schema changes used by the app.

    The project predates a migration framework and existing deployments use a
    persistent SQLite volume. ``create_all`` creates fresh databases but does
    not add columns to an existing table, so add the provider column in place
    and populate it from the legacy account name.
    """
    db.create_all()

    inspector = inspect(db.engine)
    tables = inspector.get_table_names()
    if "excluded_transaction" in tables:
        exclusion_columns = {column["name"] for column in inspector.get_columns("excluded_transaction")}
        for column, column_type in EXCLUSION_COLUMNS.items():
            if column not in exclusion_columns:
                log.info(f"Adding excluded_transaction.{column}")
                with db.engine.begin() as connection:
                    connection.execute(text(f"ALTER TABLE excluded_transaction ADD COLUMN {column} {column_type}"))

    if "account_model" not in tables:
        return

    columns = {column["name"] for column in inspector.get_columns("account_model")}
    if "provider" not in columns:
        log.info("Adding provider metadata to existing account connections")
        with db.engine.begin() as connection:
            connection.execute(
                text("ALTER TABLE account_model ADD COLUMN provider VARCHAR(50)")
            )

    for column, column_type in ACCOUNT_COLUMNS.items():
        if column not in columns:
            log.info(f"Adding account_model.{column}")
            with db.engine.begin() as connection:
                connection.execute(
                    text(f"ALTER TABLE account_model ADD COLUMN {column} {column_type}")
                )

    # Also repairs a partially-completed migration without changing any
    # connection names, tokens, pot mappings, or balance state.
    with db.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE account_model SET provider = type "
                "WHERE provider IS NULL OR provider = ''"
            )
        )

    # ``cooldown_ref_card_balance`` used to default to 0 and was never written, so
    # existing rows carry a 0 that the sync reads as "the card was empty when the
    # cooldown started". That ends every cooldown on the next run and lets the pot be
    # refilled while a card payment is still pending. A cooldown can only start while
    # the card balance is above the pot, so a stored 0 is never a real reference.
    with db.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE account_model SET cooldown_ref_card_balance = NULL "
                "WHERE cooldown_ref_card_balance = 0"
            )
        )

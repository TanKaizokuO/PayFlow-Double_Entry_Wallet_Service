"""ledger: wallets, transactions, ledger_entries and the database-level invariants

Revision ID: 0003
Revises: 0002
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE: tuple[str, ...] = (
    "CREATE TYPE wallet_kind AS ENUM ('user', 'system')",
    "CREATE TYPE transaction_kind AS ENUM ('topup', 'transfer', 'reversal')",
    "CREATE TYPE transaction_status AS ENUM ('pending', 'posted', 'failed', 'reversed')",
    # A system wallet funds top-ups, so it is the only kind that may go below zero (D-06).
    """
    CREATE TABLE wallets (
        id uuid NOT NULL,
        user_id uuid NULL,
        kind wallet_kind NOT NULL,
        currency char(3) NOT NULL,
        balance_minor bigint NOT NULL DEFAULT 0,
        version bigint NOT NULL DEFAULT 0,
        created_at timestamptz NOT NULL,
        CONSTRAINT pk_wallets PRIMARY KEY (id),
        CONSTRAINT fk_wallets_user_id_users FOREIGN KEY (user_id) REFERENCES users (id),
        CONSTRAINT uq_wallets_user_id_currency UNIQUE (user_id, currency),
        CONSTRAINT uq_wallets_id_currency UNIQUE (id, currency),
        CONSTRAINT wallet_balance_non_negative CHECK (kind = 'system' OR balance_minor >= 0),
        CONSTRAINT wallet_system_has_no_user CHECK ((kind = 'system') = (user_id IS NULL))
    )
    """,
    "CREATE UNIQUE INDEX uq_wallets_system_currency ON wallets (kind, currency)"
    " WHERE kind = 'system'",
    """
    CREATE TABLE transactions (
        id uuid NOT NULL,
        kind transaction_kind NOT NULL,
        status transaction_status NOT NULL,
        amount_minor bigint NOT NULL,
        currency char(3) NOT NULL,
        initiated_by uuid NOT NULL,
        from_wallet_id uuid NOT NULL,
        to_wallet_id uuid NOT NULL,
        reverses_transaction_id uuid NULL,
        reversed_by uuid NULL,
        failure_code text NULL,
        request_id text NULL,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL,
        CONSTRAINT pk_transactions PRIMARY KEY (id),
        CONSTRAINT fk_transactions_initiated_by_users
            FOREIGN KEY (initiated_by) REFERENCES users (id),
        CONSTRAINT fk_transactions_from_wallet_id_wallets
            FOREIGN KEY (from_wallet_id) REFERENCES wallets (id),
        CONSTRAINT fk_transactions_to_wallet_id_wallets
            FOREIGN KEY (to_wallet_id) REFERENCES wallets (id),
        CONSTRAINT fk_transactions_reverses_transaction_id_transactions
            FOREIGN KEY (reverses_transaction_id) REFERENCES transactions (id),
        CONSTRAINT fk_transactions_reversed_by_transactions
            FOREIGN KEY (reversed_by) REFERENCES transactions (id),
        CONSTRAINT uq_transactions_reverses_transaction_id UNIQUE (reverses_transaction_id),
        CONSTRAINT transaction_amount_positive CHECK (amount_minor > 0),
        CONSTRAINT transaction_wallets_differ CHECK (from_wallet_id <> to_wallet_id),
        CONSTRAINT transaction_reversal_has_original
            CHECK ((kind = 'reversal') = (reverses_transaction_id IS NOT NULL)),
        CONSTRAINT transaction_reversed_has_reversal
            CHECK ((status = 'reversed') = (reversed_by IS NOT NULL))
    )
    """,
    """
    CREATE TABLE ledger_entries (
        id bigint GENERATED ALWAYS AS IDENTITY,
        transaction_id uuid NOT NULL,
        wallet_id uuid NOT NULL,
        currency char(3) NOT NULL,
        amount_minor bigint NOT NULL,
        created_at timestamptz NOT NULL,
        CONSTRAINT pk_ledger_entries PRIMARY KEY (id),
        CONSTRAINT fk_ledger_entries_transaction_id_transactions
            FOREIGN KEY (transaction_id) REFERENCES transactions (id),
        CONSTRAINT fk_ledger_entries_wallet_id_currency_wallets
            FOREIGN KEY (wallet_id, currency) REFERENCES wallets (id, currency),
        CONSTRAINT ledger_entry_amount_non_zero CHECK (amount_minor <> 0)
    )
    """,
    # No (wallet_id, created_at, id) index yet: it is the measured optimization (D-13).
    "CREATE INDEX ix_ledger_entries_transaction_id ON ledger_entries (transaction_id)",
    "CREATE INDEX ix_ledger_entries_wallet_id ON ledger_entries (wallet_id)",
    # Checked at COMMIT, so the entries of one transaction may arrive one by one.
    """
    CREATE FUNCTION ledger_check_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        entry_count bigint;
        entry_sum numeric;
    BEGIN
        SELECT COUNT(*), SUM(amount_minor) INTO entry_count, entry_sum
        FROM ledger_entries WHERE transaction_id = NEW.transaction_id;
        IF entry_count < 2 OR entry_sum <> 0 THEN
            RAISE EXCEPTION USING
                ERRCODE = '23514',
                CONSTRAINT = 'ledger_txn_balanced',
                MESSAGE = 'ledger transaction ' || NEW.transaction_id
                    || ' is not balanced: ' || entry_count || ' entries, sum ' || entry_sum;
        END IF;
        RETURN NULL;
    END
    $$
    """,
    """
    CREATE CONSTRAINT TRIGGER ledger_txn_balanced
    AFTER INSERT ON ledger_entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_check_balanced()
    """,
    # Every column is immutable unless listed, so columns added later are protected too.
    # idempotency_key_id (0004) may only be cleared, by its ON DELETE SET NULL.
    """
    CREATE FUNCTION transactions_check_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        mutable CONSTANT text[] := ARRAY['status', 'reversed_by', 'failure_code', 'updated_at'];
        old_row jsonb := to_jsonb(OLD) - mutable;
        new_row jsonb := to_jsonb(NEW) - mutable;
    BEGIN
        IF new_row ->> 'idempotency_key_id' IS NULL THEN
            old_row := old_row - 'idempotency_key_id';
            new_row := new_row - 'idempotency_key_id';
        END IF;
        IF old_row IS DISTINCT FROM new_row THEN
            RAISE EXCEPTION USING
                ERRCODE = '23514',
                CONSTRAINT = 'transactions_immutable',
                MESSAGE = 'transaction ' || OLD.id || ' is immutable except for its status';
        END IF;
        RETURN NEW;
    END
    $$
    """,
    """
    CREATE TRIGGER transactions_immutable
    BEFORE UPDATE ON transactions
    FOR EACH ROW EXECUTE FUNCTION transactions_check_immutable()
    """,
    "REVOKE UPDATE, DELETE, TRUNCATE ON ledger_entries FROM payflow_app",
    "REVOKE DELETE, TRUNCATE ON transactions FROM payflow_app",
    "REVOKE DELETE, TRUNCATE ON wallets FROM payflow_app",
)

DOWNGRADE: tuple[str, ...] = (
    "DROP TABLE ledger_entries",
    "DROP TABLE transactions",
    "DROP TABLE wallets",
    "DROP FUNCTION transactions_check_immutable()",
    "DROP FUNCTION ledger_check_balanced()",
    "DROP TYPE transaction_status",
    "DROP TYPE transaction_kind",
    "DROP TYPE wallet_kind",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)

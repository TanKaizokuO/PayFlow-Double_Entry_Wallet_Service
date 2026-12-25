-- The wallet history query (repositories/ledger.py, first page) for the first load wallet.
ANALYZE ledger_entries, transactions;
EXPLAIN (ANALYZE, BUFFERS)
SELECT t.*, e.id AS entry_id, e.amount_minor AS entry_amount_minor,
       e.created_at AS entry_created_at
FROM ledger_entries e
JOIN transactions t ON e.transaction_id = t.id
WHERE e.wallet_id = '10ad0000-0000-4000-8000-000000000001'
ORDER BY e.created_at DESC, e.id DESC
LIMIT 51;

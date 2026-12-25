# History checker verdicts

Written by `make verify`. Each seed runs concurrent clients against a real server with injected
delays, errors and crashes (`tests/history/runner.py`). The recorded history is then checked
against the ledger (`tests/history/checker.py`). The counts are events, retries included. "Unknown"
means a timeout, a broken connection, a 5xx or a key still in progress.

| Seed | Ops | Transfers ok | Refused | Unknown | Reads ok | Crashes | Violations | Verdict |
|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | 734 | 364 | 55 | 234 | 79 | 3 | 0 | ok |
| 2 | 726 | 334 | 59 | 226 | 101 | 4 | 0 | ok |
| 3 | 704 | 364 | 41 | 204 | 95 | 3 | 0 | ok |
| 4 | 763 | 375 | 45 | 263 | 78 | 3 | 0 | ok |
| 5 | 769 | 377 | 36 | 269 | 82 | 4 | 0 | ok |

# Rate limiter benchmark

Limit 100 per 10 s. Burst phase: 1000 keys, 100 requests each, 50 concurrent. Accuracy phase: 3 windows, seed 1234.
Latency is measured by the client, so it includes the round trip and event loop queueing.

| Algorithm | p50 ms | p99 ms | bytes/key | burst allowed (exact 100000) | steady allowed | exact log | error % | decisions that differ |
|---|---|---|---|---|---|---|---|---|
| token bucket | 1.39 | 6.52 | 112 | 100000 | 359 | 260 | +38.1 | 177/500 |
| sliding log | 1.56 | 5.60 | 7247 | 100000 | 260 | 260 | +0.0 | 0/500 |
| sliding counter | 1.32 | 5.26 | 119 | 100000 | 264 | 260 | +1.5 | 144/500 |

The token bucket refills while the burst runs, so it may allow more than the burst total.
It also allows a full burst plus the refill within one window, unlike a sliding log.

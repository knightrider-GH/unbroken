# Replay measurements

Measured on 26 December 2026 on one shared Linux x86-64 host using Python 3.12.16, Django 5.2.20 and unbroken 1.0.2. PostgreSQL ran locally on version 17.12 with SQLAlchemy 2.0.59 and psycopg 3.3.11. Both runs used the same example code.

| Backend | Clean checks | Requests per check | Median time per check |
| --- | ---: | ---: | ---: |
| SQLite | 12 | 2 | 572.2 ms |
| PostgreSQL | 12 | 2 | 1010.8 ms |

Each sample measures the wall time of one unbroken CLI check including Python startup, worker startup, reset, one replay of the two-request scenario, database snapshots and reporting. Initial recording, deliberate regressions and PostgreSQL database creation and removal are excluded. These numbers describe this tiny scenario on one host. They do not measure web request latency or predict application throughput.

## SQLite transcript

```text
PASS baseline: two requests unchanged
PASS response type: HTTP 200 -> 200, changed ['body.stock']
PASS missing write: HTTP 200 -> 200, changed ['db.products']
PASS restored: two requests unchanged
12 clean two-request CLI checks, milliseconds including process startup
Samples: 593.4, 520.1, 578.3, 562.2, 543.1, 569.7, 574.8, 509.3, 434.1, 612.4, 654.1, 585.2
Median: 572.2 ms
```

## PostgreSQL transcript

```text
PASS baseline: two requests unchanged
PASS response type: HTTP 200 -> 200, changed ['body.stock']
PASS missing write: HTTP 200 -> 200, changed ['db.products']
PASS restored: two requests unchanged
12 clean two-request CLI checks, milliseconds including process startup
Samples: 993.8, 1027.8, 1274.0, 1211.5, 946.0, 945.7, 1092.1, 1223.8, 970.5, 934.6, 978.1, 1229.7
Median: 1010.8 ms
```

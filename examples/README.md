# Examples

Try unbroken with any of these three small apps. Each includes a script that calls the API as a client would.

## [Django orders](django_orders/) (WSGI, SQLite or PostgreSQL)

What if a reservation returns `200 OK` but the stock count never changes? This demo records two
requests, simulates two bugs and checks that unbroken flags the exact response field or database
table that changed. It works in a temporary directory and restores the original app for a final check.

From the `examples` directory, using an activated Python 3.12 virtual environment, run

```bash
cd django_orders
python -m pip install -r requirements.txt
python demo.py
```

SQLite runs without a database server. For a local PostgreSQL run, follow the
[PostgreSQL setup](django_orders/README.md#optional-postgresql-run).
See [replay measurements](django_orders/RESULTS.md) for both databases.

## Flask notes (WSGI, SQLite with plain `sqlite3`)

```bash
cd flask_notes
pip install flask unbroken
unbroken record walkthrough --run "python scenario.py"
```

Now try changing `app.py` the way a refactor might: return `row["pinned"]` instead of `bool(row["pinned"])`,
drop `count` from the list response, or change the `ORDER BY`. Then:

```bash
unbroken check
```

## FastAPI shop (ASGI, SQLAlchemy, UUID ids)

```bash
cd fastapi_shop
pip install fastapi sqlalchemy "unbroken[asgi]"
unbroken record checkout --run "sh scenario.sh"
```

Order ids are random UUIDs and every order has timestamps, yet `unbroken check` stays quiet until behaviour
really changes. Try removing `product.stock -= body.quantity`, or returning `str(p.price)` instead of a number.

To record the Flask or FastAPI app by hand, run `unbroken record NAME`, call the API from your browser,
curl or Postman, and press Ctrl+C when you're done.

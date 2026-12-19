# Examples

Two small apps to try unbroken on. Each has a script that uses the API the way a client would.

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

Both apps can also be recorded by hand: run `unbroken record NAME`, call the API from your browser,
curl or Postman, and press Ctrl+C when you're done.

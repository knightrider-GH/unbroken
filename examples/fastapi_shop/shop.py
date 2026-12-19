"""A small FastAPI + SQLAlchemy shop, used to show unbroken on an async app.

Run it normally with `uvicorn shop:app --reload`, or record it with `unbroken record`.
"""

import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import ForeignKey, Numeric, String, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship

DATABASE_URL = os.environ.get("SHOP_DATABASE_URL", "sqlite:///shop.db")
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})


class Base(DeclarativeBase):
    pass


class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    stock: Mapped[int]


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    quantity: Mapped[int]
    total: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(timezone.utc))
    product: Mapped[Product] = relationship()


def seed(session: Session) -> None:
    if session.scalar(select(Product).limit(1)) is None:
        session.add_all(
            [
                Product(id=1, name="Notebook", price=Decimal("120.00"), stock=10),
                Product(id=2, name="Gel pen", price=Decimal("25.50"), stock=3),
            ]
        )
        session.commit()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        seed(session)
    yield


app = FastAPI(title="Shop", lifespan=lifespan)


def get_session():
    with Session(engine) as session:
        yield session


class OrderIn(BaseModel):
    product_id: int
    quantity: int = Field(gt=0)


@app.get("/products")
def list_products(session: Session = Depends(get_session)):
    products = session.scalars(select(Product).order_by(Product.id)).all()
    return [{"id": p.id, "name": p.name, "price": float(p.price), "in_stock": p.stock > 0} for p in products]


@app.post("/orders", status_code=201)
def place_order(body: OrderIn, session: Session = Depends(get_session)):
    product = session.get(Product, body.product_id)
    if product is None:
        raise HTTPException(404, "No such product")
    if product.stock < body.quantity:
        raise HTTPException(409, f"Only {product.stock} left")
    product.stock -= body.quantity
    order = Order(product_id=product.id, quantity=body.quantity, total=product.price * body.quantity)
    session.add(order)
    session.commit()
    return {
        "id": order.id,
        "total": float(order.total),
        "created_at": order.created_at.isoformat(),
        "deliver_by": (order.created_at + timedelta(days=3)).date().isoformat(),
    }


@app.get("/orders/{order_id}")
def get_order(order_id: str, session: Session = Depends(get_session)):
    order = session.get(Order, order_id)
    if order is None:
        raise HTTPException(404, "No such order")
    return {"id": order.id, "product": order.product.name, "quantity": order.quantity, "total": float(order.total)}

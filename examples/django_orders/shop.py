"""A local Django WSGI fixture. No users, external services or real orders."""

import os
import re
from pathlib import Path

from django.conf import settings
from django.core.wsgi import get_wsgi_application
from django.db import connection, models
from django.http import JsonResponse
from django.urls import path
from django.views.decorators.http import require_GET, require_POST


def database():
    name = os.environ.get("ORDERS_DEMO_DB")
    if not name:
        return {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": Path(__file__).with_name("orders.db"),
        }
    if not re.fullmatch(r"ub_orders_[a-f0-9]{16}", name):
        raise ValueError("Expected a disposable database created by demo.py")
    return {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": "127.0.0.1",
        "PORT": os.environ["PGPORT"],
        "USER": os.environ["PGUSER"],
        "NAME": name,
    }


settings.configure(
    SECRET_KEY="local-demo-only",
    ROOT_URLCONF=__name__,
    ALLOWED_HOSTS=["127.0.0.1", "localhost", "testserver"],
    DATABASES={"default": database()},
    INSTALLED_APPS=[],
    MIDDLEWARE=[],
)
application = get_wsgi_application()


class Product(models.Model):
    sku = models.CharField(max_length=30, primary_key=True)
    stock = models.IntegerField()

    class Meta:
        app_label = "orders"
        db_table = "products"


def seed():
    """Called only in an isolated sandbox. Each replay starts with two units."""
    if Product._meta.db_table not in connection.introspection.table_names():
        with connection.schema_editor() as editor:
            editor.create_model(Product)
    Product.objects.update_or_create(sku="BOOK", defaults={"stock": 2})
    connection.close()


@require_GET
def inventory(request):
    item = Product.objects.get(pk="BOOK")
    return JsonResponse({"stock": item.stock})


@require_POST
def reserve(request):
    item = Product.objects.get(pk="BOOK")
    if item.stock < 1:
        return JsonResponse({"reserved": False}, status=409)
    item.stock -= 1
    item.save(update_fields=["stock"])
    return JsonResponse({"reserved": True})


urlpatterns = [path("inventory/", inventory), path("reserve/", reserve)]

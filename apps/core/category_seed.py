"""Structured sample product categories for local seeding."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, List
from urllib.parse import quote_plus

from django.db import transaction

from apps.core.models import Category, Product


CATEGORY_PRODUCT_CATALOG: Dict[str, List[str]] = {
    "Electronics": [
        "Smartphone",
        "Laptop",
        "Smart TV",
        "Bluetooth Speaker",
        "Tablet",
        "Smartwatch",
        "Headphones",
        "Power Bank",
        "Camera",
        "Home Theater System",
    ],
    "Home & Kitchen Appliances": [
        "Refrigerator",
        "Washing Machine",
        "Microwave Oven",
        "Mixer Grinder",
        "Induction Cooktop",
        "Dishwasher",
        "Electric Kettle",
        "Air Fryer",
        "Chimney",
        "Water Purifier",
    ],
    "Computer Accessories": [
        "Keyboard",
        "Mouse",
        "Monitor",
        "External Hard Drive",
        "USB Flash Drive",
        "Laptop Cooling Pad",
        "Webcam",
        "Printer",
        "WiFi Router",
        "Graphics Card",
    ],
    "Office Products": [
        "Office Chair",
        "Desk Table",
        "Printer Paper",
        "File Folder",
        "Stapler",
        "Whiteboard",
        "Marker Pens",
        "Calculator",
        "Paper Shredder",
        "Notebook",
    ],
    "Beauty": [
        "Face Wash",
        "Moisturizer",
        "Lipstick",
        "Foundation",
        "Eyeliner",
        "Shampoo",
        "Conditioner",
        "Face Serum",
        "Sunscreen",
        "Perfume",
    ],
    "Apparels": [
        "T-Shirt",
        "Jeans",
        "Shirt",
        "Dress",
        "Jacket",
        "Saree",
        "Kurti",
        "Hoodie",
        "Shorts",
        "Track Pants",
    ],
    "Grocery": [
        "Rice",
        "Wheat Flour",
        "Cooking Oil",
        "Sugar",
        "Salt",
        "Milk",
        "Eggs",
        "Bread",
        "Tea Powder",
        "Coffee",
    ],
    "Stationery": [
        "Pen",
        "Pencil",
        "Eraser",
        "Sharpener",
        "Notebook",
        "Highlighter",
        "Sticky Notes",
        "Glue",
        "Scale",
        "Sketch Pens",
    ],
    "Home Improvement": [
        "LED Bulb",
        "Ceiling Fan",
        "Extension Board",
        "Switch Board",
        "Door Lock",
        "Wall Paint",
        "Drill Machine",
        "Hammer",
        "Screwdriver Set",
        "Water Pump",
    ],
    "Health & Personal Care": [
        "Toothpaste",
        "Toothbrush",
        "Hand Sanitizer",
        "Face Mask",
        "Body Lotion",
        "Hair Oil",
        "Soap",
        "Shaving Cream",
        "Razor",
        "Multivitamins",
    ],
    "Toys & Games": [
        "Action Figure",
        "Board Game",
        "Puzzle",
        "Toy Car",
        "Doll",
        "Building Blocks",
        "Remote Control Car",
        "Video Game Console",
        "Playing Cards",
        "Cricket Bat (Kids)",
    ],
}


@dataclass
class CategorySeedSummary:
    categories_created: int = 0
    products_created: int = 0
    products_updated: int = 0

    def as_dict(self) -> Dict[str, int]:
        return {
            "categories_created": self.categories_created,
            "products_created": self.products_created,
            "products_updated": self.products_updated,
        }


_CATEGORY_BASE_PRICE_MAP = {
    "Electronics": Decimal("14999.00"),
    "Home & Kitchen Appliances": Decimal("6999.00"),
    "Computer Accessories": Decimal("1499.00"),
    "Office Products": Decimal("799.00"),
    "Beauty": Decimal("299.00"),
    "Apparels": Decimal("899.00"),
    "Grocery": Decimal("149.00"),
    "Stationery": Decimal("99.00"),
    "Home Improvement": Decimal("599.00"),
    "Health & Personal Care": Decimal("199.00"),
    "Toys & Games": Decimal("499.00"),
}


def _sample_price_for(category_name: str, item_index: int) -> Decimal:
    base_price = _CATEGORY_BASE_PRICE_MAP.get(category_name, Decimal("499.00"))
    return base_price + (Decimal(item_index) * Decimal("125.00"))


def _sample_marketplace_url(product_name: str) -> str:
    return f"https://www.amazon.in/s?k={quote_plus(product_name)}"


@transaction.atomic
def seed_category_products() -> Dict[str, int]:
    """Create missing categories and category-linked sample products."""

    summary = CategorySeedSummary()

    for category_name, product_names in CATEGORY_PRODUCT_CATALOG.items():
        category, created = Category.objects.get_or_create(
            name=category_name,
            defaults={"level": 0, "parent": None},
        )
        if created:
            summary.categories_created += 1

        for item_index, product_name in enumerate(product_names, start=1):
            sample_price = _sample_price_for(category_name, item_index)
            sample_url = _sample_marketplace_url(product_name)
            product = Product.objects.filter(name=product_name, category=category).first()
            if product is None:
                Product.objects.create(
                    name=product_name,
                    category=category,
                    description=f"Sample {product_name} entry under {category_name}.",
                    amazon_price=sample_price,
                    amazon_url=sample_url,
                )
                summary.products_created += 1
                continue

            changed = False
            if not product.description:
                product.description = f"Sample {product_name} entry under {category_name}."
                changed = True
            if product.amazon_price is None:
                product.amazon_price = sample_price
                changed = True
            if not product.amazon_url:
                product.amazon_url = sample_url
                changed = True
            if changed:
                update_fields = []
                if product.description:
                    update_fields.append("description")
                if product.amazon_price is not None:
                    update_fields.append("amazon_price")
                if product.amazon_url:
                    update_fields.append("amazon_url")
                product.save(update_fields=update_fields)
                summary.products_updated += 1

    return summary.as_dict()

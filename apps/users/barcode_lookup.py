from __future__ import annotations

import hashlib
import json
import math
import random
import re
from decimal import Decimal
from typing import Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen

from django.db.models import Q

from apps.core.models import Product
from utils.validators import validate_barcode


class BarcodeLookup:
    """Lookup helper for the barcode scanner dashboard flow."""

    FOOD_FACTS_ENDPOINT = "https://world.openfoodfacts.org/api/v0/product/{barcode}.json"
    BEAUTY_FACTS_ENDPOINT = "https://world.openbeautyfacts.org/api/v0/product/{barcode}.json"

    CATEGORY_KEYWORDS = {
        "Groceries": [
            "food",
            "foods",
            "snack",
            "snacks",
            "drink",
            "drinks",
            "beverage",
            "beverages",
            "grocery",
            "groceries",
            "tea",
            "coffee",
            "juice",
            "biscuit",
            "cereal",
            "rice",
            "milk",
            "bread",
            "chocolate",
        ],
        "Apparel": [
            "shirt",
            "t-shirt",
            "jeans",
            "dress",
            "kurti",
            "hoodie",
            "jacket",
            "fashion",
            "wear",
            "shoe",
            "shoes",
            "sandal",
            "apparel",
            "beauty",
            "cosmetic",
            "makeup",
            "cream",
            "lotion",
            "shampoo",
            "conditioner",
            "serum",
            "perfume",
        ],
        "Stationery": [
            "pen",
            "pencil",
            "notebook",
            "paper",
            "eraser",
            "marker",
            "stapler",
            "folder",
            "stationery",
            "office",
            "printer",
            "ink",
            "calculator",
            "glue",
        ],
        "Electronics": [
            "phone",
            "smartphone",
            "laptop",
            "tablet",
            "speaker",
            "camera",
            "headphone",
            "charger",
            "smartwatch",
            "television",
            "tv",
            "router",
            "mouse",
            "keyboard",
            "power bank",
            "electronic",
        ],
    }

    MOCK_PRODUCT_NAMES = {
        "Electronics": [
            "Bluetooth Speaker",
            "Wireless Earbuds",
            "Smartwatch",
            "Power Bank",
            "USB Keyboard",
        ],
        "Groceries": [
            "Organic Oats",
            "Instant Coffee",
            "Green Tea Pack",
            "Protein Snack Bar",
            "Whole Wheat Pasta",
        ],
        "Apparel": [
            "Running T-Shirt",
            "Casual Hoodie",
            "Slim Fit Jeans",
            "Training Shoes",
            "Cotton Kurti",
        ],
        "Stationery": [
            "Premium Notebook",
            "Gel Pen Set",
            "Marker Pack",
            "Office File Folder",
            "Sketch Pencil Kit",
        ],
    }

    MOCK_BRANDS = {
        "Electronics": ["NovaTech", "ByteWave", "Pulse", "Voltify"],
        "Groceries": ["FreshKart", "Daily Harvest", "NutriVale", "Pure Basket"],
        "Apparel": ["Urban Weave", "ModeMax", "Streetline", "Velvet Bay"],
        "Stationery": ["WritePro", "OfficeNest", "PaperTrail", "NoteLab"],
    }

    @staticmethod
    def _money(value) -> Decimal:
        return Decimal(str(value)).quantize(Decimal("0.01"))

    @staticmethod
    def _seed(*parts: str) -> int:
        digest = hashlib.sha256("::".join(str(part or "") for part in parts).encode("utf-8")).hexdigest()
        return int(digest[:16], 16)

    @classmethod
    def _rng(cls, *parts: str) -> random.Random:
        return random.Random(cls._seed(*parts))

    @staticmethod
    def _svg_placeholder(product_name: str, category: str) -> str:
        safe_name = (
            str(product_name or "Product")[:26]
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        safe_category = (
            str(category or "General").upper()
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        svg = (
            "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 420 280'>"
            "<defs><linearGradient id='g' x1='0%' y1='0%' x2='100%' y2='100%'>"
            "<stop offset='0%' stop-color='#eff6ff'/>"
            "<stop offset='100%' stop-color='#dcfce7'/>"
            "</linearGradient></defs>"
            "<rect width='420' height='280' rx='28' fill='url(#g)'/>"
            "<rect x='24' y='24' width='146' height='34' rx='17' fill='white' opacity='0.92'/>"
            f"<text x='40' y='46' font-family='Segoe UI, Arial, sans-serif' font-size='16' font-weight='700' fill='#475569'>{safe_category}</text>"
            "<rect x='104' y='78' width='212' height='126' rx='28' fill='white' opacity='0.96'/>"
            "<path d='M150 120 L210 98 L270 120 L252 174 L168 174 Z' fill='#4f46e5' opacity='0.18'/>"
            "<path d='M150 120 L210 152 L270 120' fill='none' stroke='#4f46e5' stroke-width='10' stroke-linecap='round' opacity='0.72'/>"
            "<rect x='26' y='222' width='248' height='32' rx='16' fill='white' opacity='0.92'/>"
            f"<text x='42' y='243' font-family='Segoe UI, Arial, sans-serif' font-size='18' font-weight='700' fill='#0f172a'>{safe_name}</text>"
            "</svg>"
        )
        return f"data:image/svg+xml;utf8,{quote(svg)}"

    @classmethod
    def _normalized_category(cls, category_text: Optional[str]) -> str:
        raw = (category_text or "").strip().lower()
        if not raw:
            return "Electronics"
        for category, keywords in cls.CATEGORY_KEYWORDS.items():
            if any(keyword in raw for keyword in keywords):
                return category
        return "Electronics"

    @classmethod
    def _basket_category(cls, category_text: Optional[str]) -> str:
        normalized = cls._normalized_category(category_text)
        if normalized in {"Electronics", "Groceries", "Stationery", "Apparel"}:
            return normalized
        return "Electronics"

    @staticmethod
    def _safe_json_response(url: str) -> Optional[Dict]:
        try:
            with urlopen(url, timeout=8) as response:
                return json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError, ValueError, json.JSONDecodeError):
            return None

    @classmethod
    def fetch_from_open_food_facts(cls, barcode: str) -> Optional[Dict]:
        payload = cls._safe_json_response(cls.FOOD_FACTS_ENDPOINT.format(barcode=barcode))
        if not payload or payload.get("status") != 1:
            return None

        product = payload.get("product") or {}
        product_name = (
            product.get("product_name")
            or product.get("product_name_en")
            or product.get("generic_name")
            or ""
        ).strip()
        if not product_name:
            return None

        category_text = (
            product.get("categories")
            or product.get("categories_en")
            or ", ".join(product.get("categories_tags") or [])
        )

        return {
            "barcode": barcode,
            "product_name": product_name,
            "brand": (product.get("brands") or "").split(",")[0].strip() or "Open Food Facts",
            "category": cls._normalized_category(category_text),
            "image_url": (
                product.get("image_front_small_url")
                or product.get("image_front_url")
                or product.get("image_url")
                or None
            ),
            "matched_product": None,
            "matched_product_id": None,
            "local_offer_available": False,
        }

    @classmethod
    def _fetch_from_open_beauty_facts(cls, barcode: str) -> Optional[Dict]:
        payload = cls._safe_json_response(cls.BEAUTY_FACTS_ENDPOINT.format(barcode=barcode))
        if not payload or payload.get("status") != 1:
            return None

        product = payload.get("product") or {}
        product_name = (product.get("product_name") or product.get("generic_name") or "").strip()
        if not product_name:
            return None

        category_text = (
            product.get("categories")
            or product.get("categories_en")
            or "Beauty"
        )

        return {
            "barcode": barcode,
            "product_name": product_name,
            "brand": (product.get("brands") or "").split(",")[0].strip() or "Open Beauty Facts",
            "category": cls._normalized_category(category_text),
            "image_url": (
                product.get("image_front_small_url")
                or product.get("image_front_url")
                or product.get("image_url")
                or None
            ),
            "matched_product": None,
            "matched_product_id": None,
            "local_offer_available": False,
        }

    @staticmethod
    def _distance_km(user, merchant) -> Optional[float]:
        if not user or not merchant:
            return None
        if user.location_lat is None or user.location_lng is None:
            return None
        if merchant.location_lat is None or merchant.location_lng is None:
            return None

        user_lat = math.radians(float(user.location_lat))
        user_lng = math.radians(float(user.location_lng))
        merchant_lat = math.radians(float(merchant.location_lat))
        merchant_lng = math.radians(float(merchant.location_lng))

        lat_delta = merchant_lat - user_lat
        lng_delta = merchant_lng - user_lng
        a = (
            math.sin(lat_delta / 2) ** 2
            + math.cos(user_lat) * math.cos(merchant_lat) * math.sin(lng_delta / 2) ** 2
        )
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        return round(6371 * c, 1)

    @classmethod
    def _best_local_offer(cls, product: Product, user=None):
        offers = list(product.offers.filter(is_active=True).select_related("merchant").order_by("price", "delivery_time_hours"))
        if not offers:
            return None

        def offer_key(offer):
            distance = cls._distance_km(user, offer.merchant)
            return (
                not bool(getattr(offer.merchant, "verified", False)),
                distance if distance is not None else 999.0,
                float(offer.price),
                int(offer.delivery_time_hours or 0),
            )

        return min(offers, key=offer_key)

    @classmethod
    def _match_local_product(cls, product_name: str, brand: Optional[str], category: Optional[str]):
        tokens = [token for token in re.findall(r"[A-Za-z0-9]+", (product_name or "").lower()) if len(token) > 2][:5]
        if not tokens:
            return None

        queryset = Product.objects.select_related("category", "brand").prefetch_related("offers__merchant")
        if brand:
            queryset = queryset.filter(Q(brand__name__icontains=brand) | Q(brand__isnull=True))

        candidates = list(queryset[:80])
        best_product = None
        best_score = 0
        normalized_category = cls._normalized_category(category)

        for candidate in candidates:
            name = (candidate.name or "").lower()
            score = sum(18 for token in tokens if token in name)
            if brand and candidate.brand and brand.lower() in candidate.brand.name.lower():
                score += 25
            if candidate.category and cls._normalized_category(candidate.category.name) == normalized_category:
                score += 16
            if score > best_score:
                best_product = candidate
                best_score = score

        if best_score < 20:
            return None
        return best_product

    @classmethod
    def _mock_product_data(cls, barcode: str) -> Dict:
        randomizer = cls._rng(barcode, "mock-product")
        categories = ["Electronics", "Groceries", "Apparel", "Stationery"]
        category = categories[randomizer.randrange(len(categories))]
        product_name = randomizer.choice(cls.MOCK_PRODUCT_NAMES[category])
        brand = randomizer.choice(cls.MOCK_BRANDS[category])
        return {
            "barcode": barcode,
            "product_name": product_name,
            "brand": brand,
            "category": category,
            "image_url": None,
            "matched_product": None,
            "matched_product_id": None,
            "local_offer_available": False,
        }

    @classmethod
    def fetch_product_data(cls, barcode: str) -> Dict:
        barcode = validate_barcode(barcode)

        product = Product.objects.filter(barcode=barcode).select_related("category", "brand").prefetch_related("offers__merchant").first()
        if product:
            return {
                "barcode": barcode,
                "product_name": product.name,
                "brand": product.brand.name if product.brand else "",
                "category": product.category.name if product.category else "Electronics",
                "image_url": product.image_url or cls._svg_placeholder(product.name, product.category.name if product.category else "Electronics"),
                "matched_product": product,
                "matched_product_id": product.id,
                "local_offer_available": product.offers.filter(is_active=True).exists(),
            }

        product_data = cls.fetch_from_open_food_facts(barcode) or cls._fetch_from_open_beauty_facts(barcode) or cls._mock_product_data(barcode)
        matched_product = cls._match_local_product(
            product_data.get("product_name", ""),
            product_data.get("brand"),
            product_data.get("category"),
        )
        if matched_product:
            product_data["matched_product"] = matched_product
            product_data["matched_product_id"] = matched_product.id
            product_data["local_offer_available"] = matched_product.offers.filter(is_active=True).exists()
            if not product_data.get("image_url") and matched_product.image_url:
                product_data["image_url"] = matched_product.image_url
            if not product_data.get("brand") and matched_product.brand:
                product_data["brand"] = matched_product.brand.name

        if not product_data.get("image_url"):
            product_data["image_url"] = cls._svg_placeholder(product_data["product_name"], product_data["category"])

        return product_data

    @classmethod
    def _generated_market_prices(cls, barcode: str, product_name: str, category: str) -> Dict:
        randomizer = cls._rng(barcode, product_name, category, "market")
        normalized_category = cls._normalized_category(category)

        if normalized_category == "Electronics":
            amazon_price = cls._money(randomizer.uniform(1000, 80000))
            flipkart_price = cls._money(float(amazon_price) * randomizer.uniform(0.98, 1.06))
            local_price = cls._money(float(min(amazon_price, flipkart_price)) * randomizer.uniform(1.08, 1.15))
        elif normalized_category == "Groceries":
            local_price = cls._money(randomizer.uniform(20, 800))
            amazon_price = cls._money(float(local_price) * randomizer.uniform(1.10, 1.20))
            flipkart_price = cls._money(float(local_price) * randomizer.uniform(1.12, 1.22))
        elif normalized_category == "Apparel":
            amazon_price = cls._money(randomizer.uniform(300, 8000))
            flipkart_price = cls._money(float(amazon_price) * randomizer.uniform(0.95, 1.08))
            local_price = cls._money(float(min(amazon_price, flipkart_price)) * randomizer.uniform(0.96, 1.10))
        else:
            local_price = cls._money(randomizer.uniform(10, 600))
            amazon_price = cls._money(float(local_price) * randomizer.uniform(0.96, 1.08))
            flipkart_price = cls._money(float(local_price) * randomizer.uniform(0.97, 1.09))

        return {
            "amazon_price": amazon_price,
            "flipkart_price": flipkart_price,
            "local_price": local_price,
            "distance_km": round(randomizer.uniform(0.4, 4.8), 1),
            "local_store_name": randomizer.choice(
                ["Metro Mart", "QuickBuy Store", "Daily Needs Hub", "Verified Local Store", "Smart Buy"]
            ),
            "local_verified": True,
            "local_delivery": "Instant",
        }

    @classmethod
    def get_price_comparison(cls, barcode: str, product_name: str, category: str, *, matched_product=None, user=None) -> List[Dict]:
        market = cls._generated_market_prices(barcode, product_name, category)

        amazon_price = market["amazon_price"]
        flipkart_price = market["flipkart_price"]
        local_price = market["local_price"]
        local_store_name = market["local_store_name"]
        distance_km = market["distance_km"]
        local_verified = market["local_verified"]
        local_delivery = market["local_delivery"]

        if matched_product:
            if matched_product.amazon_price is not None:
                amazon_price = cls._money(matched_product.amazon_price)
            if matched_product.flipkart_price is not None:
                flipkart_price = cls._money(matched_product.flipkart_price)

            best_offer = cls._best_local_offer(matched_product, user=user)
            if best_offer:
                local_price = cls._money(best_offer.price)
                local_store_name = best_offer.merchant.shop_name
                local_verified = bool(best_offer.merchant.verified)
                distance_km = cls._distance_km(user, best_offer.merchant) or distance_km
                local_delivery = "Instant" if int(best_offer.delivery_time_hours or 0) <= 2 else f"{int(best_offer.delivery_time_hours)} hrs"

        comparison_rows = [
            {
                "source": "Amazon",
                "price": float(amazon_price),
                "delivery": "2 days",
                "type": "online",
                "logo": "🛒",
                "distance_km": None,
                "source_name": "Amazon",
                "verified": True,
            },
            {
                "source": "Flipkart",
                "price": float(flipkart_price),
                "delivery": "3 days",
                "type": "online",
                "logo": "🛒",
                "distance_km": None,
                "source_name": "Flipkart",
                "verified": True,
            },
            {
                "source": "Local Store",
                "price": float(local_price),
                "delivery": local_delivery,
                "type": "local",
                "logo": "🏪",
                "distance_km": distance_km,
                "source_name": local_store_name,
                "verified": local_verified,
            },
        ]
        return comparison_rows

    @staticmethod
    def get_best_deal(price_list: List[Dict]) -> Dict:
        best_row = min(price_list, key=lambda row: float(row["price"]))
        highest_price = max(float(row["price"]) for row in price_list)
        local_row = next((row for row in price_list if row["type"] == "local"), None)
        local_price = float(local_row["price"]) if local_row else float(best_row["price"])
        savings = round(max(highest_price - float(best_row["price"]), 0), 2)
        savings_vs_local = round(max(local_price - float(best_row["price"]), 0), 2)
        recommendation = "Buy Locally" if best_row["type"] == "local" else "Buy Online"
        return {
            "source": best_row["source"],
            "price": round(float(best_row["price"]), 2),
            "savings": savings,
            "savings_vs_local": savings_vs_local,
            "recommendation": recommendation,
        }

    @staticmethod
    def determine_showrooming_alert(online_best: Optional[float], local_price: Optional[float]) -> Dict:
        if online_best is not None and local_price and local_price > 0:
            savings = round(max(float(local_price) - float(online_best), 0), 2)
            if savings > 0 and (savings / float(local_price)) > 0.10:
                return {
                    "type": "warning",
                    "message": f"Save Rs.{savings:.2f} by ordering online instead of buying here in-store!",
                }

        return {
            "type": "success",
            "message": "Great Local Deal! This store is offering a competitive price.",
        }

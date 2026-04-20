from __future__ import annotations

import hashlib
import math
from decimal import Decimal
from typing import Iterable

from django.db.models import Q

from apps.core.models import Offer, Product


class BasketOptimizer:
    PRICE_WEIGHT = 0.40
    PROXIMITY_WEIGHT = 0.25
    SPEED_WEIGHT = 0.20
    RELIABILITY_WEIGHT = 0.15

    CATEGORY_ALIASES = {
        "electronics": "Electronics",
        "grocery": "Groceries",
        "groceries": "Groceries",
        "stationery": "Stationery",
        "apparel": "Apparel",
        "apparels": "Apparel",
        "fashion": "Apparel",
    }

    PROJECT_CATEGORY_MAP = {
        "Electronics": {"Electronics"},
        "Groceries": {"Grocery", "Groceries"},
        "Stationery": {"Stationery", "Office Products"},
        "Apparel": {"Apparels", "Apparel"},
    }

    @classmethod
    def normalize_category(cls, value: str | None) -> str:
        normalized = (value or "").strip().lower()
        return cls.CATEGORY_ALIASES.get(normalized, "Electronics")

    @staticmethod
    def calculate_price_score(online_price, local_price):
        online_price = float(online_price)
        local_price = float(local_price)
        lowest_price = min(online_price, local_price)
        highest_price = max(online_price, local_price)

        if highest_price == lowest_price:
            return {"Online": 100.0, "Local": 100.0}

        def _score(candidate_price: float) -> float:
            score = 100 - (((candidate_price - lowest_price) / highest_price) * 100)
            return round(max(0.0, min(score, 100.0)), 2)

        return {
            "Online": _score(online_price),
            "Local": _score(local_price),
        }

    @staticmethod
    def calculate_proximity_score(distance_km):
        if distance_km is None:
            return 0.0
        if distance_km <= 0:
            return 100.0
        if distance_km >= 5:
            return 0.0
        return round(max(0.0, 100 - ((float(distance_km) / 5.0) * 100)), 2)

    @classmethod
    def calculate_speed_score(cls, category, source):
        category = cls.normalize_category(category)
        if source == "Local":
            return 90.0 if category == "Groceries" else 70.0
        return 50.0

    @staticmethod
    def calculate_reliability_score(source):
        if source == "Amazon":
            return 95.0
        if source == "Myntra":
            return 90.0
        if source == "Flipkart":
            return 92.0
        if source == "Local Verified":
            return 80.0
        if source == "Local Unverified":
            return 60.0
        return 70.0

    @staticmethod
    def _deterministic_seed(product_name: str, category: str) -> int:
        token = f"{product_name.strip().lower()}::{category.strip().lower()}"
        return int(hashlib.sha256(token.encode("utf-8")).hexdigest()[:12], 16)

    @classmethod
    def get_mock_prices(cls, product_name, category):
        category = cls.normalize_category(category)
        seed = cls._deterministic_seed(product_name, category)

        def _price(min_value: int, max_value: int, offset: int = 0) -> Decimal:
            span = max_value - min_value
            value = min_value + ((seed + offset) % max(span, 1))
            return Decimal(str(round(value, 2)))

        if category == "Electronics":
            online_price = _price(500, 50000)
            local_price = (online_price * Decimal(str(1.05 + ((seed % 10) / 100)))).quantize(Decimal("0.01"))
            online_source_name = "Amazon" if seed % 2 == 0 else "Flipkart"
            local_store_name = "Metro Electronics"
        elif category == "Groceries":
            local_price = _price(20, 500)
            online_price = (local_price * Decimal(str(1.10 + ((seed % 10) / 100)))).quantize(Decimal("0.01"))
            online_source_name = "Amazon"
            local_store_name = "Fresh Basket Market"
        elif category == "Apparel":
            online_price = _price(300, 5000)
            local_multiplier = Decimal(str(0.95 + ((seed % 12) / 100)))
            local_price = (online_price * local_multiplier).quantize(Decimal("0.01"))
            online_source_name = "Myntra"
            local_store_name = "City Fashion Hub"
        else:
            local_price = _price(10, 500)
            online_multiplier = Decimal(str(0.98 + ((seed % 12) / 100)))
            online_price = (local_price * online_multiplier).quantize(Decimal("0.01"))
            online_source_name = "Amazon"
            local_store_name = "Nearby Stationery Store"

        distance_km = round(0.5 + ((seed % 45) / 10), 1)
        local_verified = (seed % 3) != 0
        return {
            "matched_product_id": None,
            "matched_product_name": product_name,
            "online_price": online_price,
            "online_source_name": online_source_name,
            "online_delivery_time": "2-day delivery",
            "local_price": local_price,
            "local_source_name": local_store_name,
            "local_delivery_time": "Today pickup",
            "distance_km": distance_km,
            "local_verified": local_verified,
            "used_mock": True,
        }

    @staticmethod
    def _distance_km(user, merchant):
        user_lat = getattr(user, "location_lat", None)
        user_lng = getattr(user, "location_lng", None)
        merchant_lat = getattr(merchant, "location_lat", None)
        merchant_lng = getattr(merchant, "location_lng", None)
        if None in {user_lat, user_lng, merchant_lat, merchant_lng}:
            return None

        lat1 = math.radians(float(user_lat))
        lng1 = math.radians(float(user_lng))
        lat2 = math.radians(float(merchant_lat))
        lng2 = math.radians(float(merchant_lng))
        d_lat = lat2 - lat1
        d_lng = lng2 - lng1
        a = math.sin(d_lat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(d_lng / 2) ** 2
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(max(1 - a, 0)))
        return round(6371 * c, 2)

    @classmethod
    def _product_queryset(cls, product_name: str, category: str):
        tokens = [token for token in product_name.split() if token][:5]
        queryset = Product.objects.select_related("category").prefetch_related("offers__merchant")
        category_names = cls.PROJECT_CATEGORY_MAP.get(category, set())
        if category_names:
            queryset = queryset.filter(category__name__in=category_names)

        query = Q(name__iexact=product_name.strip())
        for token in tokens:
            query |= Q(name__icontains=token)
        return queryset.filter(query).distinct()

    @classmethod
    def _find_catalog_product(cls, product_name: str, category: str):
        queryset = cls._product_queryset(product_name, category)
        best_product = None
        best_score = -1
        normalized_name = product_name.strip().lower()
        for product in queryset[:25]:
            exact_bonus = 50 if product.name.strip().lower() == normalized_name else 0
            overlap_bonus = sum(1 for token in normalized_name.split() if token and token in product.name.lower())
            source_bonus = sum(
                1 for price in [product.amazon_price, product.flipkart_price, product.myntra_price] if price is not None
            ) * 2
            local_bonus = product.offers.filter(is_active=True).count()
            score = exact_bonus + overlap_bonus + source_bonus + local_bonus
            if score > best_score:
                best_score = score
                best_product = product
        return best_product

    @classmethod
    def _real_market_data(cls, product_name: str, category: str, user=None):
        product = cls._find_catalog_product(product_name, category)
        if not product:
            return None

        online_options = []
        if product.amazon_price is not None:
            online_options.append(
                {
                    "price": Decimal(str(product.amazon_price)),
                    "source_name": "Amazon",
                }
            )
        if product.flipkart_price is not None:
            online_options.append(
                {
                    "price": Decimal(str(product.flipkart_price)),
                    "source_name": "Flipkart",
                }
            )
        if product.myntra_price is not None:
            online_options.append(
                {
                    "price": Decimal(str(product.myntra_price)),
                    "source_name": "Myntra",
                }
            )

        best_online = min(online_options, key=lambda item: item["price"]) if online_options else None

        local_options = []
        offers = Offer.objects.filter(product=product, is_active=True).select_related("merchant").order_by("price")
        for offer in offers:
            distance_km = cls._distance_km(user, offer.merchant) if user else None
            local_options.append(
                {
                    "price": Decimal(str(offer.price)),
                    "source_name": offer.merchant.shop_name,
                    "verified": bool(offer.merchant.verified),
                    "distance_km": distance_km,
                    "delivery_time": f"{max(int(offer.delivery_time_hours or 2), 1)} hour pickup",
                }
            )

        if local_options:
            if any(option["distance_km"] is not None for option in local_options):
                best_local = min(
                    local_options,
                    key=lambda item: (
                        item["distance_km"] if item["distance_km"] is not None else 999,
                        item["price"],
                    ),
                )
            else:
                best_local = min(local_options, key=lambda item: item["price"])
        else:
            best_local = None

        if not best_online and not best_local:
            return None

        data = {
            "matched_product_id": product.id,
            "matched_product_name": product.name,
            "online_price": best_online["price"] if best_online else None,
            "online_source_name": best_online["source_name"] if best_online else None,
            "online_delivery_time": "2-day delivery",
            "local_price": best_local["price"] if best_local else None,
            "local_source_name": best_local["source_name"] if best_local else None,
            "local_delivery_time": best_local["delivery_time"] if best_local else "Today pickup",
            "distance_km": best_local["distance_km"] if best_local else None,
            "local_verified": best_local["verified"] if best_local else False,
            "used_mock": False,
        }
        return data

    @classmethod
    def get_market_data(cls, product_name: str, category: str, user=None):
        category = cls.normalize_category(category)
        real_data = cls._real_market_data(product_name, category, user=user) or {}
        mock_data = cls.get_mock_prices(product_name, category)
        market_data = {**mock_data, **{key: value for key, value in real_data.items() if value not in (None, "", [])}}

        if market_data.get("online_price") is None:
            market_data["online_price"] = mock_data["online_price"]
            market_data["online_source_name"] = mock_data["online_source_name"]
        if market_data.get("local_price") is None:
            market_data["local_price"] = mock_data["local_price"]
            market_data["local_source_name"] = mock_data["local_source_name"]
            market_data["local_verified"] = mock_data["local_verified"]
            market_data["distance_km"] = mock_data["distance_km"]

        if market_data.get("distance_km") is None:
            market_data["distance_km"] = mock_data["distance_km"]
        return market_data

    @classmethod
    def get_recommendation(
        cls,
        category,
        online_price,
        local_price,
        distance_km,
        *,
        online_source_name="Amazon",
        local_verified=True,
    ):
        category = cls.normalize_category(category)
        online_price = Decimal(str(online_price))
        local_price = Decimal(str(local_price))
        price_scores = cls.calculate_price_score(online_price, local_price)

        online_score = (
            (price_scores["Online"] * cls.PRICE_WEIGHT)
            + (35.0 * cls.PROXIMITY_WEIGHT)
            + (cls.calculate_speed_score(category, "Online") * cls.SPEED_WEIGHT)
            + (cls.calculate_reliability_score(online_source_name) * cls.RELIABILITY_WEIGHT)
        )
        local_score = (
            (price_scores["Local"] * cls.PRICE_WEIGHT)
            + (cls.calculate_proximity_score(distance_km) * cls.PROXIMITY_WEIGHT)
            + (cls.calculate_speed_score(category, "Local") * cls.SPEED_WEIGHT)
            + (
                cls.calculate_reliability_score("Local Verified" if local_verified else "Local Unverified")
                * cls.RELIABILITY_WEIGHT
            )
        )

        if category == "Groceries":
            local_score += 12
        elif category == "Electronics":
            online_score += 12
        elif category == "Apparel":
            if online_price < local_price:
                online_score += 8
            elif local_price < online_price:
                local_score += 8
        elif category == "Stationery":
            if distance_km is not None and float(distance_km) < 2:
                local_score += 10
            else:
                online_score += 10

        online_score = round(min(100.0, online_score), 2)
        local_score = round(min(100.0, local_score), 2)

        if local_score > online_score:
            recommended_source = "Local"
            best_price = local_price
            source_name = "Local Store"
            delivery_time = "Today pickup" if category == "Groceries" else "Same-day local pickup"
            score = local_score
        else:
            recommended_source = "Online"
            best_price = online_price
            source_name = online_source_name
            delivery_time = "2-day delivery"
            score = online_score

        savings = max(online_price, local_price) - best_price
        return {
            "source": recommended_source,
            "price": best_price.quantize(Decimal("0.01")),
            "score": score,
            "savings": savings.quantize(Decimal("0.01")),
            "delivery_time": delivery_time,
            "price_scores": price_scores,
            "online_score": online_score,
            "local_score": local_score,
        }

    @classmethod
    def optimize_basket(cls, items: Iterable, total_budget=None, *, user=None):
        normalized_items = []
        for item in items:
            if hasattr(item, "product_name"):
                normalized_items.append(
                    {
                        "id": getattr(item, "id", None),
                        "product_name": item.product_name,
                        "category": cls.normalize_category(item.category),
                        "quantity": int(item.quantity),
                        "target_price": item.target_price,
                    }
                )
            else:
                normalized_items.append(
                    {
                        "id": item.get("id"),
                        "product_name": item.get("product_name", "").strip(),
                        "category": cls.normalize_category(item.get("category")),
                        "quantity": max(int(item.get("quantity") or 1), 1),
                        "target_price": item.get("target_price"),
                    }
                )

        results = []
        total_optimized_cost = Decimal("0.00")
        total_savings = Decimal("0.00")
        online_count = 0
        local_count = 0
        total_budget_decimal = Decimal(str(total_budget or 0)).quantize(Decimal("0.01")) if total_budget not in (None, "") else None

        for item in normalized_items:
            market_data = cls.get_market_data(item["product_name"], item["category"], user=user)
            recommendation = cls.get_recommendation(
                item["category"],
                market_data["online_price"],
                market_data["local_price"],
                market_data["distance_km"],
                online_source_name=market_data["online_source_name"],
                local_verified=market_data["local_verified"],
            )

            recommended_source = recommendation["source"]
            best_price = recommendation["price"]
            quantity = max(int(item["quantity"]), 1)
            line_total = (best_price * quantity).quantize(Decimal("0.01"))
            alternative_source = "Local" if recommended_source == "Online" else "Online"
            alternative_price = market_data["local_price"] if recommended_source == "Online" else market_data["online_price"]
            alternative_savings = max(Decimal(str(alternative_price)) - best_price, Decimal("0.00"))

            if recommended_source == "Online":
                online_count += 1
                source_name = market_data["online_source_name"]
                distance_km = None
            else:
                local_count += 1
                source_name = market_data["local_source_name"]
                distance_km = market_data["distance_km"]

            target_price = item["target_price"]
            target_price_decimal = (
                Decimal(str(target_price)).quantize(Decimal("0.01"))
                if target_price not in (None, "", 0)
                else None
            )

            results.append(
                {
                    "id": item["id"],
                    "product_name": item["product_name"],
                    "category": item["category"],
                    "quantity": quantity,
                    "target_price": target_price_decimal,
                    "recommended_source": recommended_source,
                    "best_price": best_price,
                    "source_name": source_name,
                    "distance_km": distance_km if recommended_source == "Local" else None,
                    "delivery_time": market_data["local_delivery_time"] if recommended_source == "Local" else market_data["online_delivery_time"],
                    "score": recommendation["score"],
                    "savings": recommendation["savings"],
                    "line_total": line_total,
                    "online_price": Decimal(str(market_data["online_price"])).quantize(Decimal("0.01")),
                    "local_price": Decimal(str(market_data["local_price"])).quantize(Decimal("0.01")),
                    "cheapest_alternative_source": alternative_source,
                    "alternative_price": Decimal(str(alternative_price)).quantize(Decimal("0.01")),
                    "alternative_savings": alternative_savings.quantize(Decimal("0.01")),
                    "matched_product_id": market_data.get("matched_product_id"),
                    "matched_product_name": market_data.get("matched_product_name"),
                    "deal_lock_available": recommended_source == "Local" and bool(market_data.get("matched_product_id")),
                    "within_target_price": (
                        True if target_price_decimal is None else line_total <= target_price_decimal * quantity
                    ),
                    "over_budget": False,
                }
            )

            total_optimized_cost += line_total
            total_savings += recommendation["savings"] * quantity

        budget_status = "within"
        budget_difference = Decimal("0.00")
        if total_budget_decimal is not None and total_optimized_cost > total_budget_decimal:
            budget_status = "over"
            budget_difference = (total_optimized_cost - total_budget_decimal).quantize(Decimal("0.01"))
            covered = Decimal("0.00")
            for item in sorted(results, key=lambda row: row["line_total"], reverse=True):
                item["over_budget"] = True
                covered += item["line_total"]
                if covered >= budget_difference:
                    break
        elif total_budget_decimal is not None:
            budget_difference = (total_budget_decimal - total_optimized_cost).quantize(Decimal("0.01"))

        suggestions = []
        for item in results:
            if (
                item["category"] == "Groceries"
                and item["recommended_source"] == "Local"
                and abs(item["local_price"] - item["online_price"]) <= Decimal("5.00")
            ):
                suggestions.append(
                    f"Buy {item['product_name']} locally for the same price and get it today."
                )
            if (
                item["category"] == "Electronics"
                and item["recommended_source"] == "Online"
                and item["local_price"] > item["online_price"] * Decimal("1.10")
            ):
                savings_amount = (item["local_price"] - item["online_price"]).quantize(Decimal("0.01"))
                suggestions.append(
                    f"Save Rs.{savings_amount} on {item['product_name']} by ordering online with 2-day delivery."
                )
            if item["deal_lock_available"]:
                suggestions.append(f"Lock this local price for 30 minutes? 🔒 {item['product_name']}")

        if budget_status == "over" and results:
            removable = max(results, key=lambda row: row["line_total"])
            suggestions.append(
                f"Remove {removable['product_name']} to save Rs.{removable['line_total']} and stay closer to budget."
            )
            for item in results:
                if item["alternative_savings"] > 0:
                    suggestions.append(
                        f"Switch {item['product_name']} to {item['cheapest_alternative_source']} to save Rs.{item['alternative_savings'] * item['quantity']}."
                    )

        deduped_suggestions = []
        seen = set()
        for suggestion in suggestions:
            if suggestion in seen:
                continue
            seen.add(suggestion)
            deduped_suggestions.append(suggestion)

        return {
            "total_optimized_cost": total_optimized_cost.quantize(Decimal("0.01")),
            "total_savings": total_savings.quantize(Decimal("0.01")),
            "budget_status": budget_status,
            "budget_difference": budget_difference.quantize(Decimal("0.01")),
            "items": results,
            "split_summary": {
                "online_count": online_count,
                "local_count": local_count,
            },
            "suggestions": deduped_suggestions[:8],
        }

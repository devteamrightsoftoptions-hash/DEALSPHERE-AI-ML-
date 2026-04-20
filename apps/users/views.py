"""
User module views for DealSphere
"""

import json
import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from urllib.parse import urlencode

from rest_framework import status, generics, permissions
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.response import Response
from rest_framework_simplejwt.tokens import RefreshToken
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from django.contrib.auth import authenticate
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django.contrib.auth.decorators import login_required

from apps.core.access import IsCustomerUser
from apps.api.ai_services import RealAIService
from apps.core.models import (
    SMART_BASKET_CATEGORY_CHOICES,
    BasketItem,
    BasketOptimizationResult,
    Cart,
    CartItem,
    DealLock,
    Order,
    Product,
    ScannedProduct,
    User,
    UserActivity,
)
from .barcode_lookup import BarcodeLookup
from .ml_optimizer import BasketOptimizer
from .serializers import (
    UserRegistrationSerializer, UserLoginSerializer,
    UserProfileSerializer, ProductSearchSerializer,
    CartSerializer, CartItemSerializer, OrderSerializer,
    LocationUpdateSerializer, AddToCartRequestSerializer,
    CartQuantitySerializer, CheckoutRequestSerializer,
    UserActivityResponseSerializer,
)
from .services import CartOrderService, UserService, SearchService
from utils.validators import validate_barcode, validate_phone_number, validate_location

logger = logging.getLogger(__name__)


SMART_BASKET_CATEGORIES = [choice[0] for choice in SMART_BASKET_CATEGORY_CHOICES]
SMART_BASKET_CATEGORY_SET = set(SMART_BASKET_CATEGORIES)
SMART_BASKET_CATEGORY_STYLE = {
    "Electronics": "electronics",
    "Groceries": "groceries",
    "Stationery": "stationery",
    "Apparel": "apparel",
}
BARCODE_SCAN_HISTORY_SESSION_KEY = "barcode_scan_history"


def _is_customer_dashboard_user(user):
    return bool(user and user.is_authenticated and not user.is_staff and not user.is_merchant)


def _coerce_smart_basket_category(value):
    normalized = BasketOptimizer.normalize_category(value)
    if normalized not in SMART_BASKET_CATEGORY_SET:
        raise ValidationError("Choose a valid basket category.")
    return normalized


def _customer_permission_response(request):
    if not request.user.is_authenticated:
        return redirect(f"{reverse('login')}?next={request.path}")
    if not _is_customer_dashboard_user(request.user):
        messages.error(request, "Customer access is required for that page.")
        return redirect("index")
    return None


def _dashboard_shell_context(request, *, section, title, intro):
    cart = Cart.objects.filter(user=request.user).prefetch_related("items").first()
    cart_items_count = sum(item.quantity for item in cart.items.all()) if cart else 0
    unread_notifications_count = request.user.notifications.filter(is_read=False).count()
    nav_items = [
        ("overview", "user_dashboard", "fa-gauge-high", "Dashboard"),
        ("results", "dashboard_results", "fa-magnifying-glass", "Search Results"),
        ("barcode", "dashboard_barcode", "fa-barcode", "Barcode"),
        ("visual", "dashboard_visual_search", "fa-camera", "Visual Search"),
        ("basket", "dashboard_basket", "fa-basket-shopping", "Smart Basket"),
        ("checkout", "dashboard_checkout", "fa-credit-card", "Checkout"),
        ("orders", "dashboard_orders", "fa-receipt", "Orders"),
        ("deal_lock", "dashboard_deal_lock", "fa-ticket", "Deal-Lock"),
        ("notifications", "dashboard_notifications", "fa-bell", "Notifications"),
        ("profile", "dashboard_profile", "fa-user-gear", "Profile"),
    ]
    return {
        "dashboard_mode": True,
        "dashboard_section": section,
        "dashboard_title": title,
        "dashboard_intro": intro,
        "search_route_name": "dashboard_results",
        "product_detail_route_name": "dashboard_product_detail",
        "notifications_route_name": "dashboard_notifications",
        "profile_route_name": "dashboard_profile",
        "basket_route_name": "dashboard_basket",
        "deal_lock_route_name": "dashboard_deal_lock",
        "cart_items_count": cart_items_count,
        "unread_notifications_count": unread_notifications_count,
        "dashboard_user_location": (
            f"{request.user.location_lat}, {request.user.location_lng}"
            if request.user.location_lat is not None and request.user.location_lng is not None
            else "Location not set"
        ),
        "dashboard_nav": [
            SimpleNamespace(
                key=key,
                url=reverse(route_name),
                icon=icon,
                label=label,
                active=(key == section),
            )
            for key, route_name, icon, label in nav_items
        ],
    }


def _serialize_basket_item(item):
    target_price = item.target_price.quantize(Decimal("0.01")) if item.target_price is not None else None
    return {
        "id": item.id,
        "product_name": item.product_name,
        "category": item.category,
        "quantity": item.quantity,
        "target_price": str(target_price) if target_price is not None else "",
        "category_style": SMART_BASKET_CATEGORY_STYLE.get(item.category, "electronics"),
    }


def _barcode_history_entries(request):
    history = request.session.get(BARCODE_SCAN_HISTORY_SESSION_KEY, [])
    return history if isinstance(history, list) else []


def _save_barcode_history_entries(request, history):
    request.session[BARCODE_SCAN_HISTORY_SESSION_KEY] = history[:5]
    request.session.modified = True


def _record_barcode_history_entry(request, *, scanned_product, best_deal, comparison_url):
    timestamp = timezone.localtime(scanned_product.scanned_at).strftime("%I:%M %p")
    entry = {
        "scan_id": scanned_product.id,
        "barcode": scanned_product.barcode,
        "product_name": scanned_product.product_name,
        "best_price": f"{Decimal(str(best_deal['price'])):.2f}",
        "best_source": best_deal["source"],
        "timestamp": timestamp,
        "comparison_url": comparison_url,
    }
    history = [entry] + [
        existing
        for existing in _barcode_history_entries(request)
        if existing.get("barcode") != scanned_product.barcode
    ]
    _save_barcode_history_entries(request, history)
    return entry


def _tracked_cart_context(user):
    _, cart_items, subtotal, total_items = CartOrderService.cart_items_with_totals(user)
    items = []
    for item in cart_items:
        unit_price = float(item.unit_price_snapshot or 0)
        items.append(
            SimpleNamespace(
                id=item.id,
                quantity=item.quantity,
                total_price=round(unit_price * item.quantity, 2),
                unit_price=unit_price,
                source=item.selected_source,
                source_name=item.selected_source_name,
                delivery_time_hours=item.delivery_time_hours,
                external_url=(
                    item.product.amazon_url
                    if item.selected_source == "amazon"
                    else item.product.flipkart_url
                    if item.selected_source == "flipkart"
                    else item.product.myntra_url
                    if item.selected_source == "myntra"
                    else None
                ),
                merchant=SimpleNamespace(
                    id=item.merchant_id,
                    shop_name=item.merchant.shop_name if item.merchant else item.selected_source_name,
                ),
                product=SimpleNamespace(
                    id=item.product.id,
                    name=item.product.name,
                    image_url=item.product.image_url,
                    category=SimpleNamespace(name=item.product.category.name if item.product.category else "General"),
                    amazon_price=item.product.amazon_price,
                ),
            )
        )

    optimization = RealAIService.optimize_cart_items(cart_items) if cart_items else None
    optimized_total = (
        round(float(optimization["best_option"]["total_cost"]), 2)
        if optimization and optimization.get("best_option")
        else round(float(subtotal), 2)
    )
    current_total = round(float(subtotal), 2)

    return {
        "tracked_cart_records": cart_items,
        "items": items,
        "total_items": total_items,
        "subtotal": current_total,
        "total": current_total,
        "has_external_items": any(item.source in {"amazon", "flipkart", "myntra"} for item in items),
        "has_local_items": any(item.source == "local" for item in items),
        "optimization": optimization,
        "optimized_total": optimized_total,
        "current_cart_savings": round(max(current_total - optimized_total, 0), 2),
        "basket_checkout_blocked": False,
    }


def _prefill_optimizer_from_tracked_cart(user):
    if BasketItem.objects.filter(user=user).exists():
        return 0

    created_count = 0
    tracked_cart = Cart.objects.filter(user=user).prefetch_related("items__product__category").first()
    if not tracked_cart:
        return 0

    for item in tracked_cart.items.select_related("product", "product__category"):
        category_name = item.product.category.name if item.product.category else "Electronics"
        try:
            basket_category = _coerce_smart_basket_category(category_name)
        except ValidationError:
            basket_category = "Electronics"

        BasketItem.objects.create(
            user=user,
            product_name=item.product.name,
            category=basket_category,
            quantity=item.quantity,
            target_price=item.unit_price_snapshot,
        )
        created_count += 1
    return created_count


def _active_product_deal_lock(user, product):
    lock = (
        DealLock.objects.filter(user=user, product=product, is_active=True)
        .select_related("offer__merchant", "product")
        .order_by("-locked_at", "-created_at")
        .first()
    )
    if not lock:
        return None
    if lock.expire_if_needed():
        return None
    return lock if lock.is_valid() else None


def _deal_lock_payload(lock):
    return {
        "locked_price": str(lock.locked_price),
        "expiry_time": lock.expiry_time.isoformat(),
        "time_remaining_seconds": lock.time_remaining_seconds(),
    }


def _barcode_comparison_url(product_name, matched_product_id):
    if matched_product_id:
        return reverse("dashboard_product_detail", args=[matched_product_id])
    return f"{reverse('dashboard_results')}?{urlencode({'q': product_name})}"


@login_required
@require_GET
def barcode_page(request):
    permission_response = _customer_permission_response(request)
    if permission_response:
        return permission_response

    context = _dashboard_shell_context(
        request,
        section="barcode",
        title="Barcode Scanner",
        intro="Scan a barcode in-store, compare online vs local prices instantly, and decide whether to buy here or order for less.",
    )
    context.update(
        {
            "scan_history": _barcode_history_entries(request)[:5],
            "barcode_lookup_url": reverse("lookup_barcode"),
            "barcode_clear_history_url": reverse("clear_scan_history"),
            "smart_basket_add_url": reverse("add_to_basket"),
        }
    )
    return render(request, "users/barcode.html", context)


@login_required
@require_POST
def lookup_barcode(request):
    permission_response = _customer_permission_response(request)
    if permission_response:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JsonResponse({"success": False, "message": "Customer access is required."}, status=403)
        return permission_response

    try:
        payload = _json_payload(request)
        barcode = validate_barcode(str(payload.get("barcode", "")).strip())
        product_data = BarcodeLookup.fetch_product_data(barcode)
        matched_product = product_data.get("matched_product")
        matched_product_id = product_data.get("matched_product_id")

        price_rows = BarcodeLookup.get_price_comparison(
            barcode,
            product_data["product_name"],
            product_data["category"],
            matched_product=matched_product,
            user=request.user,
        )
        best_deal = BarcodeLookup.get_best_deal(price_rows)
        local_row = next((row for row in price_rows if row["type"] == "local"), None)
        online_rows = [row for row in price_rows if row["type"] == "online"]
        online_best = min(online_rows, key=lambda row: float(row["price"])) if online_rows else None
        showrooming_alert = BarcodeLookup.determine_showrooming_alert(
            online_best["price"] if online_best else None,
            local_row["price"] if local_row else None,
        )

        comparison_url = _barcode_comparison_url(product_data["product_name"], matched_product_id)
        deal_lock_available = bool(matched_product_id and product_data.get("local_offer_available"))
        deal_lock_api_url = reverse("lock_deal", args=[matched_product_id]) if deal_lock_available else ""

        scanned_product = ScannedProduct.objects.create(
            user=request.user,
            barcode=barcode,
            product_name=product_data["product_name"],
            brand=product_data.get("brand") or None,
            category=product_data["category"],
            image_url=product_data.get("image_url") or None,
            online_price=BarcodeLookup._money(online_best["price"] if online_best else best_deal["price"]),
            local_price=BarcodeLookup._money(local_row["price"] if local_row else best_deal["price"]),
            best_source=best_deal["source"],
            savings=BarcodeLookup._money(best_deal["savings"]),
        )
        history_item = _record_barcode_history_entry(
            request,
            scanned_product=scanned_product,
            best_deal=best_deal,
            comparison_url=comparison_url,
        )

        messages.success(request, f"Barcode {barcode} matched to {product_data['product_name']}.")
        return JsonResponse(
            {
                "success": True,
                "barcode": barcode,
                "product": {
                    "name": product_data["product_name"],
                    "brand": product_data.get("brand") or "",
                    "category": product_data["category"],
                    "image_url": product_data.get("image_url") or "",
                    "basket_category": BarcodeLookup._basket_category(product_data["category"]),
                    "matched_product_id": matched_product_id,
                    "comparison_url": comparison_url,
                    "deal_lock_available": deal_lock_available,
                    "deal_lock_api_url": deal_lock_api_url,
                },
                "prices": price_rows,
                "best_deal": best_deal,
                "showrooming_alert": showrooming_alert,
                "scan_id": scanned_product.id,
                "history_item": history_item,
            }
        )
    except (ValidationError, ValueError, InvalidOperation) as exc:
        messages.error(request, str(exc))
        return JsonResponse({"success": False, "message": str(exc)}, status=400)


@login_required
@require_POST
def clear_scan_history(request):
    permission_response = _customer_permission_response(request)
    if permission_response:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JsonResponse({"success": False, "message": "Customer access is required."}, status=403)
        return permission_response

    _save_barcode_history_entries(request, [])
    messages.success(request, "Barcode scan history cleared.")
    return JsonResponse({"success": True})


@login_required
@require_POST
def lock_deal(request, product_id):
    """Create or return a 30-minute deal-lock for the best local price on a product."""
    product = get_object_or_404(Product.objects.prefetch_related("offers__merchant"), id=product_id)

    existing_lock = _active_product_deal_lock(request.user, product)
    if existing_lock:
        messages.success(request, "Your existing Deal-Lock is still active.")
        return JsonResponse({"success": True, **_deal_lock_payload(existing_lock)})

    local_offer = product.offers.filter(is_active=True).select_related("merchant").order_by("price").first()
    if not local_offer:
        messages.error(request, "No active local store price is available for this product.")
        return JsonResponse(
            {
                "success": False,
                "message": "No active local store price is available for this product.",
            },
            status=400,
        )

    expiry_time = timezone.now() + timedelta(minutes=30)
    try:
        lock = DealLock.objects.create(
            user=request.user,
            product=product,
            offer=local_offer,
            locked_price=local_offer.price,
            expiry_time=expiry_time,
            locked_until=expiry_time,
            lock_duration_hours=1,
            is_active=True,
            status="active",
        )
    except IntegrityError:
        lock = _active_product_deal_lock(request.user, product)
        if lock:
            messages.success(request, "Your existing Deal-Lock is still active.")
            return JsonResponse({"success": True, **_deal_lock_payload(lock)})
        raise

    messages.success(request, "Deal locked successfully for 30 minutes.")
    return JsonResponse({"success": True, **_deal_lock_payload(lock)})


@login_required
@require_GET
def check_lock_status(request, product_id):
    """Return the active lock state for the current user and product."""
    product = get_object_or_404(Product, id=product_id)
    lock = _active_product_deal_lock(request.user, product)
    if not lock:
        return JsonResponse({"locked": False})
    return JsonResponse({"locked": True, **_deal_lock_payload(lock)})


def _json_payload(request):
    if request.content_type and "application/json" in request.content_type:
        try:
            return json.loads(request.body.decode("utf-8") or "{}")
        except json.JSONDecodeError as exc:
            raise ValidationError("Invalid JSON payload.") from exc
    return request.POST


def _sync_basket_items_from_payload(user, raw_items):
    synced_items = []
    retained_ids = set()

    for raw_item in raw_items:
        product_name = str(raw_item.get("product_name", "")).strip()
        if not product_name:
            continue

        category = _coerce_smart_basket_category(raw_item.get("category"))
        quantity = max(int(raw_item.get("quantity") or 1), 1)
        target_price_raw = raw_item.get("target_price")
        target_price = None
        if target_price_raw not in (None, "", 0, "0"):
            target_price = Decimal(str(target_price_raw)).quantize(Decimal("0.01"))

        item_id = raw_item.get("id")
        if item_id:
            basket_item = BasketItem.objects.filter(id=item_id, user=user).first()
            if basket_item:
                basket_item.product_name = product_name
                basket_item.category = category
                basket_item.quantity = quantity
                basket_item.target_price = target_price
                basket_item.save(update_fields=["product_name", "category", "quantity", "target_price"])
            else:
                basket_item = BasketItem.objects.create(
                    user=user,
                    product_name=product_name,
                    category=category,
                    quantity=quantity,
                    target_price=target_price,
                )
        else:
            basket_item = BasketItem.objects.create(
                user=user,
                product_name=product_name,
                category=category,
                quantity=quantity,
                target_price=target_price,
            )

        synced_items.append(basket_item)
        retained_ids.add(basket_item.id)

    if retained_ids:
        BasketItem.objects.filter(user=user).exclude(id__in=retained_ids).delete()
    return synced_items


@login_required
@require_GET
def basket_page(request):
    permission_response = _customer_permission_response(request)
    if permission_response:
        return permission_response

    imported_count = _prefill_optimizer_from_tracked_cart(request.user)
    if imported_count:
        messages.success(
            request,
            f"Imported {imported_count} tracked cart item(s) into the Smart Basket Optimizer.",
        )

    basket_items = list(BasketItem.objects.filter(user=request.user).order_by("added_at", "id"))
    product_suggestions = list(
        Product.objects.exclude(name__isnull=True)
        .exclude(name__exact="")
        .order_by("name")
        .values_list("name", flat=True)
        .distinct()[:150]
    )
    latest_results = {
        result.basket_item_id: result
        for result in BasketOptimizationResult.objects.filter(user=request.user, basket_item__in=basket_items)
        .select_related("basket_item")
        .order_by("-optimized_at")
    }

    context = _dashboard_shell_context(
        request,
        section="basket",
        title="Smart Basket Optimizer",
        intro="Build a shopping list, score online vs local sources, and find the best split-purchase strategy within budget.",
    )
    context.update(_tracked_cart_context(request.user))
    context.update(
        {
            "basket_items": basket_items,
            "basket_rows": [_serialize_basket_item(item) for item in basket_items],
            "basket_category_choices": SMART_BASKET_CATEGORIES,
            "product_suggestions": product_suggestions,
            "prefilled_from_cart_count": imported_count,
            "last_budget": request.session.get("smart_basket_total_budget", ""),
            "latest_basket_results": {
                item_id: {
                    "recommended_source": result.recommended_source,
                    "best_price": float(result.best_price),
                    "source_name": result.source_name,
                    "score": round(float(result.score), 2),
                    "savings": float(result.savings),
                }
                for item_id, result in latest_results.items()
            },
        }
    )
    return render(request, "users/basket.html", context)


@login_required
@require_POST
def add_to_basket(request):
    permission_response = _customer_permission_response(request)
    if permission_response:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JsonResponse({"success": False, "message": "Customer access is required."}, status=403)
        return permission_response

    try:
        payload = _json_payload(request)
        action = str(payload.get("action", "add")).strip().lower()

        if action == "remove":
            item_id = payload.get("item_id")
            basket_item = BasketItem.objects.filter(id=item_id, user=request.user).first()
            if not basket_item:
                raise ValidationError("Basket item not found.")
            basket_item.delete()
            return JsonResponse({"success": True, "removed": True, "item_id": int(item_id)})

        item_id = payload.get("item_id")
        product_name = str(payload.get("product_name", "")).strip()
        if not product_name:
            raise ValidationError("Product name is required.")

        category = _coerce_smart_basket_category(payload.get("category"))
        quantity = max(int(payload.get("quantity") or 1), 1)
        target_price_raw = payload.get("target_price")
        target_price = None
        if target_price_raw not in (None, "", 0, "0"):
            target_price = Decimal(str(target_price_raw)).quantize(Decimal("0.01"))

        if item_id:
            basket_item = BasketItem.objects.filter(id=item_id, user=request.user).first()
            if not basket_item:
                raise ValidationError("Basket item not found.")
            basket_item.product_name = product_name
            basket_item.category = category
            basket_item.quantity = quantity
            basket_item.target_price = target_price
            basket_item.save(update_fields=["product_name", "category", "quantity", "target_price"])
        else:
            basket_item = BasketItem.objects.create(
                user=request.user,
                product_name=product_name,
                category=category,
                quantity=quantity,
                target_price=target_price,
            )

        return JsonResponse(
            {
                "success": True,
                "item_id": basket_item.id,
                "item_data": _serialize_basket_item(basket_item),
            }
        )
    except (ValidationError, ValueError, InvalidOperation) as exc:
        return JsonResponse({"success": False, "message": str(exc)}, status=400)


@login_required
@require_POST
def optimize_basket(request):
    permission_response = _customer_permission_response(request)
    if permission_response:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JsonResponse({"success": False, "message": "Customer access is required."}, status=403)
        return permission_response

    try:
        payload = _json_payload(request)
        raw_items = payload.get("items") or []
        if not raw_items:
            raise ValidationError("Add at least one basket item before optimizing.")

        total_budget_raw = payload.get("total_budget")
        total_budget = None
        if total_budget_raw not in (None, "", 0, "0"):
            total_budget = Decimal(str(total_budget_raw)).quantize(Decimal("0.01"))

        synced_items = _sync_basket_items_from_payload(request.user, raw_items)
        if not synced_items:
            raise ValidationError("Add at least one valid basket item before optimizing.")

        optimization = BasketOptimizer.optimize_basket(synced_items, total_budget, user=request.user)
        request.session["smart_basket_total_budget"] = str(total_budget or "")

        BasketOptimizationResult.objects.filter(user=request.user).delete()
        item_lookup = {item.id: item for item in synced_items}
        response_items = []
        for result in optimization["items"]:
            basket_item = item_lookup.get(result["id"])
            if not basket_item:
                continue

            BasketOptimizationResult.objects.create(
                user=request.user,
                basket_item=basket_item,
                recommended_source=result["recommended_source"],
                best_price=result["best_price"],
                source_name=result["source_name"],
                distance_km=result["distance_km"],
                delivery_time=result["delivery_time"],
                score=result["score"],
                savings=result["savings"],
            )

            response_items.append(
                {
                    "item_id": basket_item.id,
                    "product_name": result["product_name"],
                    "category": result["category"],
                    "quantity": result["quantity"],
                    "target_price": float(result["target_price"]) if result["target_price"] is not None else None,
                    "recommended_source": result["recommended_source"],
                    "best_price": float(result["best_price"]),
                    "source_name": result["source_name"],
                    "distance_km": result["distance_km"],
                    "delivery_time": result["delivery_time"],
                    "score": round(float(result["score"]), 2),
                    "savings": float(result["savings"]),
                    "line_total": float(result["line_total"]),
                    "over_budget": bool(result["over_budget"]),
                    "within_target_price": bool(result["within_target_price"]),
                    "cheapest_alternative_source": result["cheapest_alternative_source"],
                    "alternative_price": float(result["alternative_price"]),
                    "deal_lock_available": bool(result["deal_lock_available"]),
                    "deal_lock_url": (
                        reverse("dashboard_deal_lock_product", args=[result["matched_product_id"]])
                        if result["deal_lock_available"] and result["matched_product_id"]
                        else ""
                    ),
                    "category_style": SMART_BASKET_CATEGORY_STYLE.get(result["category"], "electronics"),
                }
            )

        return JsonResponse(
            {
                "success": True,
                "total_optimized_cost": float(optimization["total_optimized_cost"]),
                "total_savings": float(optimization["total_savings"]),
                "budget_status": optimization["budget_status"],
                "budget_difference": float(optimization["budget_difference"]),
                "items": response_items,
                "split_summary": optimization["split_summary"],
                "suggestions": optimization["suggestions"],
            }
        )
    except (ValidationError, ValueError, InvalidOperation) as exc:
        return JsonResponse({"success": False, "message": str(exc)}, status=400)

class UserRegistrationView(generics.CreateAPIView):
    """User registration endpoint"""
    permission_classes = [permissions.AllowAny]
    serializer_class = UserRegistrationSerializer

    def post(self, request, *args, **kwargs):
        try:
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            user = serializer.save()

            return Response(
                {
                    'message': 'Registration completed successfully. Please log in.',
                    'user': UserProfileSerializer(user).data,
                },
                status=status.HTTP_201_CREATED,
            )
                
        except (ValidationError, DRFValidationError) as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"User registration error: {e}")
            return Response({'error': 'Registration failed'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class UserLoginView(generics.GenericAPIView):
    """User login endpoint"""
    permission_classes = [permissions.AllowAny]
    serializer_class = UserLoginSerializer

    def post(self, request, *args, **kwargs):
        try:
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            
            email = serializer.validated_data['email']
            password = serializer.validated_data['password']
            
            user = User.objects.filter(email__iexact=email).first()
            if user:
                user = authenticate(username=user.username, password=password)
            
            if not user or not user.is_active:
                return Response({'error': 'Invalid credentials'}, status=status.HTTP_401_UNAUTHORIZED)
            
            # Log activity
            UserActivity.objects.create(
                user=user,
                activity_type='user_login',
                metadata={'login_method': 'api'}
            )
            
            # Generate JWT tokens
            refresh = RefreshToken.for_user(user)
            
            return Response({
                'user': UserProfileSerializer(user).data,
                'tokens': {
                    'refresh': str(refresh),
                    'access': str(refresh.access_token),
                }
            }, status=status.HTTP_200_OK)
            
        except DRFValidationError as e:
            return Response({'error': e.detail}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"User login error: {e}")
            return Response({'error': 'Login failed'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class UserProfileView(generics.RetrieveUpdateAPIView):
    """User profile view"""
    serializer_class = UserProfileSerializer
    permission_classes = [IsCustomerUser]

    def get_object(self):
        return self.request.user

    def update(self, request, *args, **kwargs):
        try:
            # Validate location if provided
            if 'location_lat' in request.data or 'location_lng' in request.data:
                lat = request.data.get('location_lat')
                lng = request.data.get('location_lng')
                validate_location(lat, lng)
            
            # Validate phone if provided
            if 'phone' in request.data and request.data['phone']:
                validate_phone_number(request.data['phone'])
            
            return super().update(request, *args, **kwargs)
            
        except (ValidationError, DRFValidationError) as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"Profile update error: {e}")
            return Response({'error': 'Profile update failed'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class ProductSearchView(generics.ListAPIView):
    """Product search endpoint for users"""
    serializer_class = ProductSearchSerializer
    permission_classes = [IsCustomerUser]

    def get_queryset(self):
        query = self.request.query_params.get('q', '').strip()
        category = self.request.query_params.get('category', '').strip()
        min_price = self.request.query_params.get('min_price')
        max_price = self.request.query_params.get('max_price')
        sort_by = self.request.query_params.get('sort_by', 'relevance')
        
        return SearchService.search_products(
            query=query,
            category=category,
            min_price=min_price,
            max_price=max_price,
            sort_by=sort_by,
            user=self.request.user
        )

class CartView(generics.RetrieveUpdateAPIView):
    """User cart view"""
    serializer_class = CartSerializer
    permission_classes = [IsCustomerUser]

    def get_object(self):
        cart, created = Cart.objects.get_or_create(user=self.request.user)
        return cart

class AddToCartView(generics.CreateAPIView):
    """Add item to cart"""
    serializer_class = CartItemSerializer
    permission_classes = [IsCustomerUser]

    @extend_schema(request=AddToCartRequestSerializer, responses=inline_serializer(
        name='AddToCartResponse',
        fields={
            'message': serializers.CharField(),
            'cart_item': CartItemSerializer(),
            'selected_source': serializers.DictField(),
        },
    ))
    def post(self, request, *args, **kwargs):
        try:
            product_id = request.data.get('product_id')
            quantity = int(request.data.get('quantity', 1))
            source = request.data.get('source')
            merchant_id = request.data.get('merchant_id')

            cart_item, candidate = CartOrderService.add_to_cart(
                request.user,
                product_id=product_id,
                quantity=quantity,
                source=source,
                merchant_id=merchant_id,
            )
            
            return Response({
                'message': 'Item added to cart',
                'cart_item': CartItemSerializer(cart_item).data,
                'selected_source': {
                    'source': candidate['source'],
                    'source_name': candidate['source_name'],
                    'unit_price': float(candidate['price']),
                }
            }, status=status.HTTP_201_CREATED)
            
        except Product.DoesNotExist:
            return Response({'error': 'Product not found'}, status=status.HTTP_404_NOT_FOUND)
        except (ValidationError, DRFValidationError) as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"Add to cart error: {e}")
            return Response({'error': 'Failed to add to cart'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class UpdateCartItemView(generics.UpdateAPIView):
    """Update cart item quantity"""
    serializer_class = CartItemSerializer
    permission_classes = [IsCustomerUser]

    @extend_schema(request=CartQuantitySerializer, responses=inline_serializer(
        name='UpdateCartItemResponse',
        fields={
            'message': serializers.CharField(),
            'cart_item': CartItemSerializer(required=False),
        },
    ))
    def patch(self, request, *args, **kwargs):
        try:
            product_id = kwargs.get('product_id')
            quantity = int(request.data.get('quantity', 1))
            item = CartOrderService.update_cart_item(request.user, product_id, quantity)

            if item is None:
                return Response({'message': 'Item removed from cart'}, status=status.HTTP_200_OK)

            return Response({
                'message': 'Cart item updated',
                'cart_item': CartItemSerializer(item).data
            })
        except Cart.DoesNotExist:
            return Response({'error': 'Cart not found'}, status=status.HTTP_404_NOT_FOUND)
        except CartItem.DoesNotExist:
            return Response({'error': 'Cart item not found'}, status=status.HTTP_404_NOT_FOUND)
        except (ValidationError, DRFValidationError, ValueError) as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"Update cart item error: {e}")
            return Response({'error': 'Failed to update cart item'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class RemoveFromCartView(generics.DestroyAPIView):
    """Remove item from cart"""
    serializer_class = CartItemSerializer
    permission_classes = [IsCustomerUser]

    @extend_schema(responses=inline_serializer(
        name='RemoveFromCartResponse',
        fields={'message': serializers.CharField()},
    ))
    def delete(self, request, *args, **kwargs):
        try:
            product_id = kwargs.get('product_id')
            
            cart = Cart.objects.get(user=request.user)
            cart_item = CartItem.objects.get(cart=cart, product_id=product_id)
            
            # Log activity
            UserActivity.objects.create(
                user=request.user,
                activity_type='remove_from_cart',
                product=cart_item.product
            )
            
            cart_item.delete()
            
            return Response({'message': 'Item removed from cart'}, status=status.HTTP_200_OK)
            
        except Cart.DoesNotExist:
            return Response({'error': 'Cart not found'}, status=status.HTTP_404_NOT_FOUND)
        except CartItem.DoesNotExist:
            return Response({'error': 'Item not in cart'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            logger.error(f"Remove from cart error: {e}")
            return Response({'error': 'Failed to remove from cart'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class CheckoutView(generics.GenericAPIView):
    """Create order from current cart"""
    serializer_class = CheckoutRequestSerializer
    permission_classes = [IsCustomerUser]

    @extend_schema(request=CheckoutRequestSerializer, responses=inline_serializer(
        name='CheckoutResponse',
        fields={
            'message': serializers.CharField(),
            'order': OrderSerializer(),
            'external_checkout_links': serializers.ListField(),
        },
    ))
    def post(self, request, *args, **kwargs):
        try:
            delivery_address = request.data.get('delivery_address', '').strip()
            payment_method = request.data.get('payment_method', '').strip()
            order, external_links = CartOrderService.create_order_from_cart(
                request.user,
                delivery_address=delivery_address,
                payment_method=payment_method,
            )
            return Response(
                {
                    'message': 'Order created successfully',
                    'order': OrderSerializer(order).data,
                    'external_checkout_links': external_links,
                },
                status=status.HTTP_201_CREATED,
            )
        except (ValidationError, DRFValidationError) as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"Checkout error: {e}")
            return Response({'error': 'Failed to create order'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class OrderHistoryView(generics.ListAPIView):
    """List user orders"""
    serializer_class = OrderSerializer
    permission_classes = [IsCustomerUser]

    def get_queryset(self):
        return Order.objects.filter(user=self.request.user).prefetch_related('items', 'items__product', 'items__merchant').order_by('-created_at')

class UserActivityView(generics.ListAPIView):
    """User activity history"""
    serializer_class = UserActivityResponseSerializer
    permission_classes = [IsCustomerUser]

    @extend_schema(responses=UserActivityResponseSerializer)
    def get(self, request, *args, **kwargs):
        try:
            limit = int(request.query_params.get('limit', 20))
            activities = UserActivity.objects.filter(
                user=request.user
            ).select_related('product', 'merchant').order_by('-created_at')[:limit]
            
            activity_data = []
            for activity in activities:
                data = {
                    'activity_type': activity.activity_type,
                    'created_at': activity.created_at,
                    'metadata': activity.metadata
                }
                
                if activity.product:
                    data['product'] = {
                        'id': activity.product.id,
                        'name': activity.product.name,
                        'image_url': activity.product.image_url
                    }
                
                if activity.merchant:
                    data['merchant'] = {
                        'id': activity.merchant.id,
                        'shop_name': activity.merchant.shop_name
                    }
                
                activity_data.append(data)
            
            return Response({'activities': activity_data})
            
        except Exception as e:
            logger.error(f"Get user activity error: {e}")
            return Response({'error': 'Failed to get activity history'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

@extend_schema(request=LocationUpdateSerializer, responses=inline_serializer(
    name='LocationUpdateResponse',
    fields={'message': serializers.CharField()},
))
@api_view(['POST'])
@permission_classes([IsCustomerUser])
def update_user_location(request):
    """Update user location"""
    try:
        lat = request.data.get('lat')
        lng = request.data.get('lng')
        
        validate_location(lat, lng)
        
        user = request.user
        user.location_lat = lat
        user.location_lng = lng
        user.save()
        
        # Log activity
        UserActivity.objects.create(
            user=user,
            activity_type='location_update',
            metadata={'lat': lat, 'lng': lng}
        )
        
        return Response({'message': 'Location updated successfully'})
        
    except (ValidationError, DRFValidationError) as e:
        return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
    except Exception as e:
        logger.error(f"Update location error: {e}")
        return Response({'error': 'Failed to update location'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

@extend_schema(responses=inline_serializer(
    name='RecommendationsResponse',
    fields={'recommendations': ProductSearchSerializer(many=True)},
))
@api_view(['GET'])
@permission_classes([IsCustomerUser])
def get_recommended_products(request):
    """Get recommended products for user"""
    try:
        limit = int(request.query_params.get('limit', 10))
        
        recommendations = UserService.get_recommendations(request.user, limit)
        
        return Response({
            'recommendations': ProductSearchSerializer(recommendations, many=True).data
        })
        
    except Exception as e:
        logger.error(f"Get recommendations error: {e}")
        return Response({'error': 'Failed to get recommendations'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

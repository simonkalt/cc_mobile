"""
Subscription service - Stripe integration for subscription management
"""

import logging
from typing import Optional, Dict, List
from datetime import UTC, datetime, timedelta, timezone
from bson import ObjectId
from fastapi import HTTPException, status

try:
    import stripe  # type: ignore[import-untyped]

    STRIPE_AVAILABLE = True
except ImportError:
    STRIPE_AVAILABLE = False
    stripe = None  # type: ignore[assignment]

from app.core.config import settings
from app.db.mongodb import get_collection, is_connected
from app.utils.user_helpers import USERS_COLLECTION
from app.models.subscription import SubscriptionResponse

logger = logging.getLogger(__name__)




def _stripe_feature_name(feature_obj: object) -> str:
    """Extract a readable marketing feature name from Stripe dict/StripeObject values."""
    if feature_obj is None:
        return ""
    if isinstance(feature_obj, str):
        return feature_obj.strip()
    if isinstance(feature_obj, dict):
        return str(feature_obj.get("name") or "").strip()
    try:
        # StripeObject supports attribute access and key indexing
        name_attr = getattr(feature_obj, "name", None)
        if isinstance(name_attr, str) and name_attr.strip():
            return name_attr.strip()
    except Exception:
        pass
    try:
        name_key = feature_obj["name"]  # type: ignore[index]
        if isinstance(name_key, str) and name_key.strip():
            return name_key.strip()
        if name_key is not None:
            return str(name_key).strip()
    except Exception:
        pass
    # Last resort: avoid dumping full JSON-ish object strings in UI bullets
    return str(feature_obj).strip()

def _metadata_to_plain_dict(metadata_obj: object) -> dict:
    """Stripe metadata can be StripeObject-like; normalize to plain dict."""
    if metadata_obj is None:
        return {}
    if isinstance(metadata_obj, dict):
        return dict(metadata_obj)
    # StripeObject.to_dict() is the most reliable method
    to_dict = getattr(metadata_obj, "to_dict", None)
    if callable(to_dict):
        try:
            raw = to_dict()
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    try:
        to_dict_recursive = getattr(metadata_obj, "to_dict_recursive", None)
        if callable(to_dict_recursive):
            raw = to_dict_recursive()
            if isinstance(raw, dict):
                return dict(raw)
    except Exception:
        pass
    try:
        return dict(metadata_obj)  # type: ignore[arg-type]
    except Exception:
        return {}

# Stripe API version - must be consistent across all endpoints
STRIPE_API_VERSION = "2023-10-16"

# Simple in-memory cache for Stripe products/prices
_stripe_plans_cache: Optional[Dict] = None
_stripe_plans_cache_time: Optional[datetime] = None
_stripe_plans_cache_ttl: timedelta = timedelta(minutes=5)  # Cache for 5 minutes


_SUBSCRIPTION_STATUS_PRECEDENCE = {
    "active": 0,
    "trialing": 1,
    "incomplete": 2,
    "past_due": 3,
    "unpaid": 4,
    "paused": 5,
    "canceled": 6,
    "incomplete_expired": 7,
}


def _get_stripe_module():
    """
    Helper function to get the Stripe module dynamically.
    Avoids scope issues with local imports.

    Returns:
        Stripe module or None if not available
    """
    import importlib
    import sys

    if STRIPE_AVAILABLE:
        # stripe is already available at module level - get it via sys.modules to avoid scope issues
        stripe_module = sys.modules.get("stripe")
        if stripe_module is None:
            # Fallback: import it
            stripe_module = importlib.import_module("stripe")
        # Ensure API key is set - prioritize production key over test key
        stripe_api_key = settings.STRIPE_API_KEY or settings.STRIPE_TEST_API_KEY
        if stripe_api_key:
            stripe_module.api_key = stripe_api_key
            # Set API version for consistency
            stripe_module.api_version = STRIPE_API_VERSION
        return stripe_module
    else:
        # Try runtime import in case Stripe was installed after server startup
        try:
            stripe_module = importlib.import_module("stripe")
            # Set API key if available - prioritize production key over test key
            stripe_api_key = settings.STRIPE_API_KEY or settings.STRIPE_TEST_API_KEY
            if stripe_api_key:
                stripe_module.api_key = stripe_api_key
                # Set API version for consistency
                stripe_module.api_version = STRIPE_API_VERSION
            return stripe_module
        except ImportError:
            return None


# Initialize Stripe
if STRIPE_AVAILABLE:
    # Prioritize production key over test key
    stripe_api_key = settings.STRIPE_API_KEY or settings.STRIPE_TEST_API_KEY
    if stripe_api_key:
        stripe.api_key = stripe_api_key
        # Set global Stripe API version for consistency across all endpoints
        stripe.api_version = STRIPE_API_VERSION
        # Log which key type is being used (without exposing the key)
        key_type = "production" if settings.STRIPE_API_KEY else "test"
        logger.info(f"Stripe API key configured ({key_type} mode), API version: {STRIPE_API_VERSION}")
        # Verify the key format (Stripe keys start with sk_test_ or sk_live_)
        if stripe_api_key.startswith("sk_live_"):
            logger.info("Using Stripe PRODUCTION API key")
        elif stripe_api_key.startswith("sk_test_"):
            logger.warning("Using Stripe TEST API key - ensure this is for development only")
        else:
            logger.warning(
                f"Stripe API key format unexpected (starts with: {stripe_api_key[:7]}...)"
            )
    else:
        logger.warning(
            "Stripe API key not found in environment variables (STRIPE_TEST_API_KEY or STRIPE_API_KEY)"
        )
else:
    logger.warning("Stripe library not available - subscription features will not work")


def get_user_subscription(
    user_id: str,
    client_platform: Optional[str] = None,
) -> SubscriptionResponse:
    """
    Get user's subscription information from database.

    Args:
        user_id: User ID.
        client_platform: ``"ios"`` or ``"android"`` — used to compute
            ``cross_platform_billing`` in the response.

    Returns:
        SubscriptionResponse with subscription details.
    """
    if not is_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable",
        )
    
    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to access users collection",
        )
    
    try:
        user_id_obj = ObjectId(user_id)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid user ID format"
        )
    
    user = collection.find_one({"_id": user_id_obj})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    
    # Start with values from MongoDB
    billing_provider = user.get("billingProvider")
    subscription_id = user.get("subscriptionId")
    subscription_status = user.get("subscriptionStatus", "free")
    subscription_plan = user.get("subscriptionPlan", "free")
    product_id = user.get("subscriptionProductId")
    price_id = user.get("priceId") or user.get("subscriptionPlan")
    current_period_end = user.get("subscriptionCurrentPeriodEnd")
    cancel_at_period_end = bool(user.get("cancelAtPeriodEnd", False))
    canceled_at = user.get("canceledAt")

    def _stripe_subscription_id() -> bool:
        return bool(
            subscription_id
            and isinstance(subscription_id, str)
            and subscription_id.startswith("sub_")
        )

    def _infer_billing_provider() -> Optional[str]:
        if billing_provider:
            return billing_provider
        if _stripe_subscription_id():
            return "stripe"
        if user.get("appleOriginalTransactionId") or user.get("appleProductId"):
            return "apple"
        return None

    def _apple_period_relevant() -> bool:
        """True when period-end normalization should follow Apple rules (see BILLING_API_CONTRACT)."""
        if billing_provider == "apple":
            return True
        if billing_provider == "stripe":
            return False
        if _stripe_subscription_id():
            return False
        return bool(
            user.get("appleOriginalTransactionId") or user.get("appleProductId")
        )

    # Sync with Stripe only for real Stripe subscription IDs — Apple persists original tx id in
    # subscriptionId, which must not be passed to Subscription.retrieve.
    if subscription_id and STRIPE_AVAILABLE and billing_provider != "apple" and _stripe_subscription_id():
        try:
            stripe_to_use = _get_stripe_module()
            if stripe_to_use:
                stripe_sub = stripe_to_use.Subscription.retrieve(
                    subscription_id,
                    expand=["items.data.price.product"],
                )

                # If multiple subscriptions exist for the customer, choose the most relevant one:
                # active > trialing > incomplete > past_due > ...
                stripe_customer_id = user.get("stripeCustomerId")
                if stripe_customer_id:
                    try:
                        subs = stripe_to_use.Subscription.list(
                            customer=stripe_customer_id,
                            status="all",
                            limit=100,
                        )
                        subs_data = subs.data if hasattr(subs, "data") else []
                        # Exclude incomplete/incomplete_expired — these represent
                        # payment attempts that were never finished and should not
                        # be treated as real subscriptions.
                        _USELESS_STATUSES = {"incomplete", "incomplete_expired"}
                        usable_subs = [
                            s for s in subs_data
                            if str(getattr(s, "status", "")) not in _USELESS_STATUSES
                        ]
                        if usable_subs:
                            def _rank(sub_obj: object) -> tuple:
                                status_value = str(getattr(sub_obj, "status", "") or "")
                                precedence = _SUBSCRIPTION_STATUS_PRECEDENCE.get(status_value, 99)
                                cpe = int(getattr(sub_obj, "current_period_end", 0) or 0)
                                created = int(getattr(sub_obj, "created", 0) or 0)
                                return (precedence, -cpe, -created)

                            best_sub = sorted(usable_subs, key=_rank)[0]
                            if getattr(best_sub, "id", None) and best_sub.id != subscription_id:
                                logger.info(
                                    "Switching to most relevant Stripe subscription for user %s: db_sub=%s -> chosen_sub=%s (status=%s)",
                                    user_id,
                                    subscription_id,
                                    best_sub.id,
                                    getattr(best_sub, "status", None),
                                )
                                stripe_sub = stripe_to_use.Subscription.retrieve(
                                    best_sub.id, expand=["items.data.price.product"],
                                )
                                subscription_id = best_sub.id
                        elif subs_data:
                            # All subscriptions are incomplete/incomplete_expired — user
                            # has no usable subscription.  Reset to free.
                            logger.info(
                                "All %d subscription(s) for user %s are incomplete; resetting to free",
                                len(subs_data), user_id,
                            )
                            reset_doc = {
                                "subscriptionId": None,
                                "subscriptionStatus": "free",
                                "subscriptionPlan": "free",
                                "priceId": None,
                                "subscriptionProductId": None,
                                "subscriptionCurrentPeriodEnd": None,
                                "cancelAtPeriodEnd": False,
                                "canceledAt": None,
                                "dateUpdated": datetime.now(UTC),
                            }
                            collection.update_one({"_id": user_id_obj}, {"$set": reset_doc})
                            subscription_status = "free"
                            subscription_plan = "free"
                            subscription_id = None
                            price_id = None
                            product_id = None
                            current_period_end = None
                            cancel_at_period_end = False
                            canceled_at = None
                            # Skip the rest of Stripe sync — we've already reset
                            return SubscriptionResponse(
                                subscriptionId=None,
                                subscriptionStatus="free",
                                subscriptionPlan="free",
                                stripeCustomerId=stripe_customer_id,
                                generation_credits=user.get("generation_credits", 10),
                                max_credits=user.get("max_credits", 10),
                                applePlanKey=None,
                                applePlanRank=None,
                            )
                    except Exception as choose_exc:
                        logger.warning(
                            "Could not choose most relevant subscription for user %s: %s",
                            user_id,
                            choose_exc,
                        )

                stripe_status = getattr(stripe_sub, "status", None)

                # If the single subscription from the DB is incomplete, reset to free.
                if stripe_status in ("incomplete", "incomplete_expired"):
                    logger.info(
                        "Subscription %s for user %s has status '%s'; resetting to free",
                        subscription_id, user_id, stripe_status,
                    )
                    reset_doc = {
                        "subscriptionId": None,
                        "subscriptionStatus": "free",
                        "subscriptionPlan": "free",
                        "priceId": None,
                        "subscriptionProductId": None,
                        "subscriptionCurrentPeriodEnd": None,
                        "cancelAtPeriodEnd": False,
                        "canceledAt": None,
                        "dateUpdated": datetime.now(UTC),
                    }
                    collection.update_one({"_id": user_id_obj}, {"$set": reset_doc})
                    stripe_customer_id = user.get("stripeCustomerId")
                    return SubscriptionResponse(
                        subscriptionId=None,
                        subscriptionStatus="free",
                        subscriptionPlan="free",
                        stripeCustomerId=stripe_customer_id,
                        generation_credits=user.get("generation_credits", 10),
                        max_credits=user.get("max_credits", 10),
                        applePlanKey=None,
                        applePlanRank=None,
                    )

                logger.info(
                    "Stripe subscription snapshot user_id=%s sub_id=%s status=%s "
                    "cancel_at_period_end=%s canceled_at=%s ended_at=%s current_period_end=%s",
                    user_id,
                    subscription_id,
                    stripe_status,
                    getattr(stripe_sub, "cancel_at_period_end", None),
                    getattr(stripe_sub, "canceled_at", None),
                    getattr(stripe_sub, "ended_at", None),
                    getattr(stripe_sub, "current_period_end", None),
                )
                try:
                    latest_invoice = getattr(stripe_sub, "latest_invoice", None)
                    invoice_status = getattr(latest_invoice, "status", None) if latest_invoice else None
                    invoice_pi = getattr(latest_invoice, "payment_intent", None) if latest_invoice else None
                    invoice_pi_status = getattr(invoice_pi, "status", None) if invoice_pi else None
                    logger.info(
                        "Stripe subscription billing snapshot user_id=%s sub_id=%s invoice_status=%s payment_intent_status=%s",
                        user_id,
                        subscription_id,
                        invoice_status,
                        invoice_pi_status,
                    )
                except Exception:
                    pass
                if stripe_status:
                    # Preserve Stripe-native status strings for frontend contract.
                    subscription_status = str(stripe_status)

                if getattr(stripe_sub, "current_period_end", None):
                    # Use UTC timezone so API returns an explicit timezone-aware timestamp.
                    current_period_end = datetime.fromtimestamp(
                        stripe_sub.current_period_end, tz=timezone.utc
                    )
                cancel_at_period_end = bool(getattr(stripe_sub, "cancel_at_period_end", False))
                if getattr(stripe_sub, "canceled_at", None):
                    canceled_at = datetime.fromtimestamp(stripe_sub.canceled_at, tz=timezone.utc)
                else:
                    canceled_at = None

                # Keep product_id in sync if available from expanded Stripe response
                items_data = stripe_sub.items.data if hasattr(stripe_sub.items, "data") else []
                if items_data and len(items_data) > 0:
                    price_obj = items_data[0].price
                    if hasattr(price_obj, "id") and price_obj.id:
                        price_id = price_obj.id
                    if hasattr(price_obj, "product") and price_obj.product:
                        if isinstance(price_obj.product, str):
                            product_id = price_obj.product
                        elif hasattr(price_obj.product, "id"):
                            product_id = price_obj.product.id
                    if price_id:
                        subscription_plan = price_id

                # Persist fresh Stripe values to MongoDB
                update_doc = {}
                if subscription_id != user.get("subscriptionId"):
                    update_doc["subscriptionId"] = subscription_id
                if subscription_status != user.get("subscriptionStatus"):
                    update_doc["subscriptionStatus"] = subscription_status
                if subscription_plan and subscription_plan != user.get("subscriptionPlan"):
                    update_doc["subscriptionPlan"] = subscription_plan
                if price_id and price_id != user.get("priceId"):
                    update_doc["priceId"] = price_id
                if current_period_end != user.get("subscriptionCurrentPeriodEnd"):
                    update_doc["subscriptionCurrentPeriodEnd"] = current_period_end
                if product_id and product_id != user.get("subscriptionProductId"):
                    update_doc["subscriptionProductId"] = product_id
                if cancel_at_period_end != bool(user.get("cancelAtPeriodEnd", False)):
                    update_doc["cancelAtPeriodEnd"] = cancel_at_period_end
                if canceled_at != user.get("canceledAt"):
                    update_doc["canceledAt"] = canceled_at

                if update_doc:
                    collection.update_one({"_id": user_id_obj}, {"$set": update_doc})
        except Exception as e:
            err_str = str(e).lower()
            is_not_found = (
                "no such" in err_str
                or "does not exist" in err_str
                or "resource_missing" in err_str
                or (hasattr(e, "http_status") and getattr(e, "http_status", 0) == 404)
            )
            if is_not_found:
                logger.warning(
                    "Stripe resource not found for user %s (sub=%s, cust=%s). "
                    "Resetting local subscription to free. Error: %s",
                    user_id, subscription_id, user.get("stripeCustomerId"), e,
                )
                reset_doc = {
                    "subscriptionId": None,
                    "subscriptionStatus": "free",
                    "subscriptionPlan": "free",
                    "priceId": None,
                    "subscriptionProductId": None,
                    "subscriptionCurrentPeriodEnd": None,
                    "cancelAtPeriodEnd": False,
                    "canceledAt": None,
                    "dateUpdated": datetime.now(UTC),
                }
                collection.update_one({"_id": user_id_obj}, {"$set": reset_doc})
                subscription_status = "free"
                subscription_plan = "free"
                subscription_id = None
                price_id = None
                product_id = None
                current_period_end = None
                cancel_at_period_end = False
                canceled_at = None
            else:
                logger.warning(
                    "Could not sync subscription state from Stripe for user %s: %s",
                    user_id,
                    e,
                )
    
    # If we still don't have product_id stored but have a subscription, try to get it from Stripe
    if (
        not product_id
        and subscription_id
        and STRIPE_AVAILABLE
        and billing_provider != "apple"
        and _stripe_subscription_id()
    ):
        try:
            stripe_to_use = _get_stripe_module()
            if stripe_to_use:
                logger.info(f"Fetching product ID from Stripe for subscription {subscription_id}")
                
                # Retrieve subscription with expanded price data
                subscription = stripe_to_use.Subscription.retrieve(
                    subscription_id,
                    expand=["items.data.price.product"]
                )
                
                # Access items correctly - items is a ListObject, use .data to get the list
                items_data = subscription.items.data if hasattr(subscription.items, 'data') else []
                if items_data and len(items_data) > 0:
                    price_obj = items_data[0].price
                    if hasattr(price_obj, "id") and price_obj.id:
                        price_id = price_obj.id
                        subscription_plan = price_obj.id
                    
                    # Try to get product ID from expanded price object first
                    if hasattr(price_obj, "product") and price_obj.product:
                        if isinstance(price_obj.product, str):
                            product_id = price_obj.product
                        elif hasattr(price_obj.product, "id"):
                            product_id = price_obj.product.id
                    
                    # If not expanded, retrieve price separately
                    if not product_id:
                        price_id = price_obj.id if hasattr(price_obj, "id") else str(price_obj)
                        logger.debug(f"Retrieving price {price_id} to get product ID")
                        price = stripe_to_use.Price.retrieve(price_id, expand=["product"])
                        
                        if hasattr(price, "product"):
                            if isinstance(price.product, str):
                                product_id = price.product
                            elif hasattr(price.product, "id"):
                                product_id = price.product.id
                    
                    # Update database with product ID for future use
                    if product_id:
                        logger.info(f"Found product ID {product_id} for subscription {subscription_id}")
                        collection.update_one(
                            {"_id": user_id_obj},
                            {"$set": {
                                "subscriptionProductId": product_id,
                                "priceId": price_id,
                                "subscriptionPlan": subscription_plan,
                            }}
                        )
                    else:
                        logger.warning(f"Could not extract product ID from subscription {subscription_id}")
                else:
                    logger.warning(f"Subscription {subscription_id} has no items")
        except Exception as e:
            logger.error(f"Could not fetch product ID from Stripe: {e}", exc_info=True)

    if _apple_period_relevant() and current_period_end:
        try:
            cpe = current_period_end
            if isinstance(cpe, datetime):
                if cpe.tzinfo is None:
                    cpe = cpe.replace(tzinfo=timezone.utc)
                now_utc = datetime.now(timezone.utc)
                if cpe <= now_utc:
                    subscription_status = "expired"
                elif str(subscription_status).lower() not in ("expired", "revoked", "canceled"):
                    subscription_status = "active"
        except Exception:
            pass

    # Ensure free-tier credit fields are always present in response.
    max_credits_raw = user.get("max_credits", 10)
    try:
        max_credits = max(0, int(max_credits_raw))
    except (TypeError, ValueError):
        max_credits = 10

    generation_credits_raw = user.get("generation_credits")
    if generation_credits_raw is None:
        generation_credits = max_credits if str(subscription_status).lower() == "free" else 0
    else:
        try:
            generation_credits = max(0, int(generation_credits_raw))
        except (TypeError, ValueError):
            generation_credits = max_credits if str(subscription_status).lower() == "free" else 0
    
    # Contract: do not return "free" plan if a real subscription exists.
    if subscription_id and (not subscription_plan or subscription_plan == "free"):
        if price_id:
            subscription_plan = price_id
        elif product_id:
            subscription_plan = product_id
    if subscription_id and not subscription_status:
        subscription_status = "incomplete"

    effective_billing = _infer_billing_provider()

    if effective_billing == "apple" and not billing_provider:
        try:
            collection.update_one(
                {"_id": user_id_obj},
                {"$set": {"billingProvider": "apple", "dateUpdated": datetime.now(UTC)}},
            )
        except Exception:
            logger.debug(
                "Optional billingProvider=apple heal skipped for user %s",
                user_id,
                exc_info=True,
            )

    apple_product_id: Optional[str] = None
    response_product_id = product_id
    if effective_billing == "apple":
        apple_product_id = (
            user.get("appleProductId")
            or user.get("subscriptionProductId")
            or product_id
        )
        if apple_product_id:
            response_product_id = apple_product_id

    # Build a minimal projection doc for entitlement computation using current (possibly
    # Stripe-refreshed) values rather than stale DB values.
    _ent_doc = dict(user)
    _ent_doc["billingProvider"] = effective_billing
    _ent_doc["subscriptionStatus"] = subscription_status

    from app.services.entitlement_service import compute_entitlement
    _ent = compute_entitlement(_ent_doc, client_platform=client_platform)

    apple_plan_key = None
    apple_plan_rank = None
    plan_key: Optional[str] = None
    plan_rank: Optional[int] = None

    if effective_billing == "apple":
        from app.services.subscription_product_catalog_service import (
            resolve_ios_apple_product,
        )

        apple_sku = (
            user.get("appleProductId")
            or user.get("subscriptionProductId")
            or product_id
        )
        apple_plan_key, apple_plan_rank = resolve_ios_apple_product(apple_sku)
        plan_key, plan_rank = apple_plan_key, apple_plan_rank

    elif effective_billing == "stripe":
        from app.services.subscription_product_catalog_service import (
            resolve_stripe_product,
        )

        stripe_price = price_id or user.get("priceId")
        plan_key, plan_rank = resolve_stripe_product(stripe_price)

    # Last SKU is not the current tier once the entitlement has lapsed. The iOS
    # client disables every catalog row ranked below applePlanRank / planRank.
    # Leaving the rank set on an expired Annual subscription makes Monthly and
    # Weekly show "Lower tier" instead of Subscribe (App Review 2.1(b)).
    if not _ent["entitlement_active"]:
        apple_plan_rank = None
        plan_rank = None

    return SubscriptionResponse(
        billingProvider=effective_billing,
        appleProductId=apple_product_id,
        subscriptionId=subscription_id,
        subscriptionStatus=subscription_status,
        subscriptionPlan=subscription_plan,
        productId=response_product_id,
        priceId=price_id,
        subscriptionCurrentPeriodEnd=current_period_end,
        cancelAtPeriodEnd=cancel_at_period_end,
        canceledAt=canceled_at,
        lastPaymentDate=user.get("lastPaymentDate"),
        stripeCustomerId=user.get("stripeCustomerId"),
        generation_credits=generation_credits,
        max_credits=max_credits,
        entitlement_active=_ent["entitlement_active"],
        can_initiate_new_paid_subscription=_ent["can_initiate_new_paid_subscription"],
        cross_platform_billing=_ent["cross_platform_billing"],
        entitlement_source=_ent["entitlement_source"],
        planKey=plan_key,
        planRank=plan_rank,
        applePlanKey=apple_plan_key,
        applePlanRank=apple_plan_rank,
    )


def update_user_subscription(
    user_id: str,
    subscription_id: Optional[str] = None,
    subscription_status: str = "free",
    subscription_plan: str = "free",
    subscription_product_id: Optional[str] = None,
    stripe_customer_id: Optional[str] = None,
    current_period_end: Optional[datetime] = None,
    last_payment_date: Optional[datetime] = None,
    price_id: Optional[str] = None,
    cancel_at_period_end: Optional[bool] = None,
    canceled_at: Optional[datetime] = None,
) -> None:
    """
    Update user's subscription information in database
    
    Args:
        user_id: User ID
        subscription_id: Stripe subscription ID
        subscription_status: Subscription status
        subscription_plan: Subscription plan name
        subscription_product_id: Stripe Product ID
        stripe_customer_id: Stripe customer ID
        current_period_end: Current period end date
        last_payment_date: Last payment date
    """
    if not is_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable",
        )
    
    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to access users collection",
        )
    
    try:
        user_id_obj = ObjectId(user_id)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid user ID format"
        )
    
    update_data = {
        "subscriptionId": subscription_id,
        "subscriptionStatus": subscription_status,
        "subscriptionPlan": subscription_plan,
        "priceId": price_id,
        "subscriptionProductId": subscription_product_id,
        "subscriptionCurrentPeriodEnd": current_period_end,
        "cancelAtPeriodEnd": cancel_at_period_end,
        "canceledAt": canceled_at,
        "lastPaymentDate": last_payment_date,
        "stripeCustomerId": stripe_customer_id,
        "dateUpdated": datetime.now(UTC),
    }
    
    # Remove None values
    update_data = {k: v for k, v in update_data.items() if v is not None}
    
    result = collection.update_one({"_id": user_id_obj}, {"$set": update_data})

    if result.matched_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    logger.info(f"Updated subscription for user {user_id}")

    # Persist unified entitlement fields after every subscription write.
    try:
        from app.services.entitlement_service import recompute_and_persist
        recompute_and_persist(user_id)
    except Exception as _ent_exc:
        logger.warning("entitlement_recompute_fail after update_user_subscription user=%s: %s", user_id, _ent_exc)


def create_stripe_customer(user_id: str, email: str, name: Optional[str] = None) -> str:
    """
    Create a Stripe customer for the user
    
    Args:
        user_id: User ID (used as metadata)
        email: User email
        name: User name (optional)
        
    Returns:
        Stripe customer ID
    """
    stripe_to_use = _get_stripe_module()

    if stripe_to_use is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Stripe library not available. Please ensure stripe>=7.0.0 is installed: pip install stripe>=7.0.0"
        )

    if not stripe_to_use.api_key:
        stripe_api_key = settings.STRIPE_API_KEY or settings.STRIPE_TEST_API_KEY
        if not stripe_api_key:
            logger.error("Stripe API key not configured (STRIPE_API_KEY or STRIPE_TEST_API_KEY)")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Stripe API key not configured",
            )
        stripe_to_use.api_key = stripe_api_key

    try:
        customer = stripe_to_use.Customer.create(email=email, name=name, metadata={"user_id": user_id})
        logger.info(f"Created Stripe customer {customer.id} for user {user_id}")
        return customer.id
    except stripe_to_use.error.StripeError as e:
        logger.error(f"Stripe error creating customer: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create Stripe customer: {str(e)}",
        )


def get_payment_intent_status(payment_intent_id: str) -> dict:
    """
    Get the status of a PaymentIntent.
    Used by frontend to check payment status after confirmation.
    
    Args:
        payment_intent_id: Stripe PaymentIntent ID
        
    Returns:
        Dictionary with payment intent status and details
    """
    stripe_to_use = _get_stripe_module()
    
    if stripe_to_use is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Stripe library not available. Please ensure stripe>=7.0.0 is installed: pip install stripe>=7.0.0",
        )
    
    if not stripe_to_use.api_key:
        stripe_api_key = settings.STRIPE_API_KEY or settings.STRIPE_TEST_API_KEY
        if not stripe_api_key:
            logger.error("Stripe API key not configured (STRIPE_API_KEY or STRIPE_TEST_API_KEY)")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Stripe API key not configured. Please set STRIPE_API_KEY or STRIPE_TEST_API_KEY in environment variables.",
            )
        stripe_to_use.api_key = stripe_api_key
    
    try:
        payment_intent = stripe_to_use.PaymentIntent.retrieve(payment_intent_id)
        
        status_messages = {
            "succeeded": "Payment completed successfully",
            "requires_action": "Payment requires additional authentication (3D Secure)",
            "processing": "Payment is being processed",
            "requires_payment_method": "Payment failed. Please try a different payment method",
            "canceled": "Payment was canceled",
        }
        
        result = {
            "payment_intent_id": payment_intent.id,
            "status": payment_intent.status,
            "client_secret": payment_intent.client_secret,
            "message": status_messages.get(payment_intent.status, f"Payment status: {payment_intent.status}"),
        }
        
        # Add next_action if present (for 3DS)
        if hasattr(payment_intent, "next_action") and payment_intent.next_action:
            result["next_action"] = {
                "type": payment_intent.next_action.type,
                "redirect_to_url": getattr(payment_intent.next_action, "redirect_to_url", None),
            }
        
        # Add payment method info if available
        if payment_intent.payment_method:
            result["payment_method_id"] = payment_intent.payment_method if isinstance(payment_intent.payment_method, str) else payment_intent.payment_method.id
        
        return result
        
    except stripe_to_use.error.InvalidRequestError as e:
        logger.error(f"Invalid PaymentIntent ID: {e}")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"PaymentIntent not found: {str(e)}",
        )
    except stripe_to_use.error.StripeError as e:
        logger.error(f"Stripe error retrieving PaymentIntent: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to retrieve PaymentIntent: {str(e)}",
        )


def create_payment_intent(user_id: str, price_id: str) -> dict:
    """
    Create a PaymentIntent for PaymentSheet subscription payment.
    This is PCI compliant - card data never touches our servers.

    Args:
        user_id: User ID
        price_id: Stripe Price ID

    Returns:
        Dictionary with client_secret, customer_id, and ephemeral_key_secret
    """
    # Use _get_stripe_module() to ensure API key is properly configured
    stripe_to_use = _get_stripe_module()
    
    if stripe_to_use is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Stripe module could not be loaded. Please ensure stripe>=7.0.0 is installed: pip install stripe>=7.0.0",
        )

    # Verify API key is set
    if not stripe_to_use.api_key:
        stripe_api_key = settings.STRIPE_API_KEY or settings.STRIPE_TEST_API_KEY
        if not stripe_api_key:
            logger.error("Stripe API key not configured (STRIPE_API_KEY or STRIPE_TEST_API_KEY)")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Stripe API key not configured. Please set STRIPE_API_KEY or STRIPE_TEST_API_KEY in environment variables.",
            )
        stripe_to_use.api_key = stripe_api_key
        logger.debug("Stripe API key set in create_payment_intent")

    # Use stripe_to_use throughout the function to avoid scope issues

    if not is_connected():
        logger.error("Database connection unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable",
        )

    # Get user info - check database first to avoid PyMongo collection bool() issue
    from app.db.mongodb import get_database

    db = get_database()
    if db is None:
        logger.error("MongoDB database not initialized")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable",
        )

    collection = get_collection(USERS_COLLECTION)

    try:
        user_id_obj = ObjectId(user_id)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid user ID format"
        )

    user = collection.find_one({"_id": user_id_obj})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    try:
        # Get or create Stripe customer
        stripe_customer_id = user.get("stripeCustomerId")
        if not stripe_customer_id:
            stripe_customer_id = create_stripe_customer(
                user_id=user_id, email=user.get("email", ""), name=user.get("name")
            )
            update_user_subscription(user_id=user_id, stripe_customer_id=stripe_customer_id)
        else:
            try:
                stripe_to_use.Customer.retrieve(stripe_customer_id)
            except stripe_to_use.error.InvalidRequestError as e:
                if "No such customer" in str(e) or e.code == "resource_missing":
                    stripe_customer_id = create_stripe_customer(
                        user_id=user_id, email=user.get("email", ""), name=user.get("name")
                    )
                    update_user_subscription(user_id=user_id, stripe_customer_id=stripe_customer_id)
                else:
                    raise

        # SUBSCRIPTION-FIRST FLOW:
        # Create the subscription first in default_incomplete and return invoice PI client_secret.
        _sub_kwargs = dict(
            items=[{"price": price_id}],
            payment_behavior="default_incomplete",
            payment_settings={
                "payment_method_types": ["card"],
                "save_default_payment_method": "on_subscription",
            },
            metadata={"user_id": user_id},
            expand=["latest_invoice.payment_intent", "items.data.price.product"],
        )

        try:
            sub = stripe_to_use.Subscription.create(customer=stripe_customer_id, **_sub_kwargs)
        except stripe_to_use.error.InvalidRequestError as sub_err:
            err_str = str(sub_err)
            is_stale = (
                "No such customer" in err_str
                or getattr(sub_err, "code", None) == "resource_missing"
            )
            if is_stale:
                logger.warning(
                    "Stale stripeCustomerId %s during Subscription.create for user %s; recreating customer",
                    stripe_customer_id, user_id,
                )
                stripe_customer_id = create_stripe_customer(
                    user_id=user_id, email=user.get("email", ""), name=user.get("name")
                )
                update_user_subscription(user_id=user_id, stripe_customer_id=stripe_customer_id)
                sub = stripe_to_use.Subscription.create(customer=stripe_customer_id, **_sub_kwargs)
            else:
                raise
        latest_invoice = getattr(sub, "latest_invoice", None)
        invoice_pi = getattr(latest_invoice, "payment_intent", None) if latest_invoice else None

        # If the customer already has a payment method on file, Stripe may
        # auto-charge the invoice so there is no pending payment_intent.
        # Only treat as immediate success when a payment method actually exists;
        # otherwise Stripe may have skipped payment (e.g. amount below $0.50
        # minimum) and we must not grant the subscription for free.
        has_payment_method = False
        if not invoice_pi:
            try:
                pm_list = stripe_to_use.PaymentMethod.list(
                    customer=stripe_customer_id, type="card", limit=1,
                )
                has_payment_method = bool(pm_list.data)
            except Exception as pm_err:
                logger.warning("Could not check payment methods for %s: %s", stripe_customer_id, pm_err)

        if not invoice_pi and getattr(sub, "status", None) == "active" and has_payment_method:
            logger.info(
                "Subscription %s went active immediately (existing payment method on file) for user %s",
                sub.id, user_id,
            )
            product_id = None
            try:
                items_data = sub.items.data if hasattr(sub.items, "data") else []
                if items_data:
                    price_obj = items_data[0].price
                    if hasattr(price_obj, "product") and price_obj.product:
                        product_id = price_obj.product.id if hasattr(price_obj.product, "id") else str(price_obj.product)
            except Exception:
                product_id = None
            current_period_end = (
                datetime.fromtimestamp(sub.current_period_end)
                if getattr(sub, "current_period_end", None)
                else None
            )
            update_user_subscription(
                user_id=user_id,
                subscription_id=sub.id,
                subscription_status="active",
                subscription_plan=price_id,
                price_id=price_id,
                subscription_product_id=product_id,
                stripe_customer_id=stripe_customer_id,
                current_period_end=current_period_end,
                cancel_at_period_end=bool(getattr(sub, "cancel_at_period_end", False)),
                canceled_at=None,
            )
            return {
                "client_secret": None,
                "customer_id": stripe_customer_id,
                "customer_ephemeral_key_secret": None,
                "subscription_id": sub.id,
                "payment_intent_id": None,
                "already_active": True,
            }

        if not invoice_pi:
            # No payment intent and no saved payment method — Stripe likely
            # skipped payment collection (e.g. amount below $0.50 minimum).
            # Cancel the subscription so the user isn't granted free access.
            logger.warning(
                "Subscription %s has no payment_intent and no payment method on file for user %s; cancelling",
                sub.id, user_id,
            )
            try:
                stripe_to_use.Subscription.cancel(sub.id)
            except Exception as cancel_err:
                logger.error("Failed to cancel unpaid subscription %s: %s", sub.id, cancel_err)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Price is below the minimum charge amount ($0.50). Please use a higher price.",
            )

        # Keep DB in sync with pre-confirmation state (typically incomplete)
        product_id = None
        try:
            items_data = sub.items.data if hasattr(sub.items, "data") else []
            if items_data:
                price_obj = items_data[0].price
                if hasattr(price_obj, "product") and price_obj.product:
                    if isinstance(price_obj.product, str):
                        product_id = price_obj.product
                    elif hasattr(price_obj.product, "id"):
                        product_id = price_obj.product.id
        except Exception:
            product_id = None
        current_period_end = (
            datetime.fromtimestamp(sub.current_period_end)
            if getattr(sub, "current_period_end", None)
            else None
        )
        update_user_subscription(
            user_id=user_id,
            subscription_id=sub.id,
            subscription_status=getattr(sub, "status", "incomplete"),
            subscription_plan=price_id,
            price_id=price_id,
            subscription_product_id=product_id,
            stripe_customer_id=stripe_customer_id,
            current_period_end=current_period_end,
            cancel_at_period_end=bool(getattr(sub, "cancel_at_period_end", False)),
            canceled_at=(
                datetime.fromtimestamp(sub.canceled_at, tz=timezone.utc)
                if getattr(sub, "canceled_at", None)
                else None
            ),
        )

        # Create ephemeral key for customer (allows PaymentSheet to access customer)
        ephemeral_key = stripe_to_use.EphemeralKey.create(
            customer=stripe_customer_id,
            stripe_version=STRIPE_API_VERSION,
        )

        pi_id = invoice_pi.id if hasattr(invoice_pi, "id") else str(invoice_pi)
        pi_client_secret = (
            invoice_pi.client_secret if hasattr(invoice_pi, "client_secret") else None
        )
        logger.info(
            "Created subscription-first payment sheet payload user_id=%s sub_id=%s sub_status=%s invoice_pi_id=%s invoice_pi_status=%s",
            user_id,
            sub.id,
            getattr(sub, "status", None),
            pi_id,
            getattr(invoice_pi, "status", None),
        )

        response_data = {
            "client_secret": pi_client_secret,
            "customer_id": stripe_customer_id,
            "customer_ephemeral_key_secret": ephemeral_key.secret,
            "subscription_id": sub.id,
            "payment_intent_id": pi_id,
        }
        
        # Validate all required fields are present
        if not response_data.get("client_secret"):
            logger.error("PaymentIntent missing client_secret!")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="PaymentIntent created but missing client_secret"
            )
        if not response_data.get("customer_id"):
            logger.error("Response missing customer_id!")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Customer ID missing from response"
            )
        if not response_data.get("customer_ephemeral_key_secret"):
            logger.error("Response missing customer_ephemeral_key_secret!")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Ephemeral key missing from response"
            )
        
        logger.info(f"Payment intent response validated - all fields present")
        return response_data

    except stripe_to_use.error.StripeError as e:
        logger.error(f"Stripe error creating payment intent: {e}")
        error_message = (
            str(e.user_message) if hasattr(e, "user_message") else "Payment processing failed"
        )
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "message": error_message,
                "stripe_error": {
                    "type": e.__class__.__name__,
                    "code": getattr(e, "code", None),
                    "message": str(e),
                },
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating payment intent: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error creating payment intent: {str(e)}",
        )


def finalize_subscription_from_stripe(user_id: str, subscription_id: str, price_id: str) -> dict:
    """
    Finalize a subscription created in create_payment_intent() after client confirms
    the invoice PaymentIntent in PaymentSheet.
    """
    stripe_to_use = _get_stripe_module()
    if stripe_to_use is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Stripe library not available",
        )

    sub = stripe_to_use.Subscription.retrieve(
        subscription_id,
        expand=["latest_invoice.payment_intent", "items.data.price.product"],
    )
    latest_invoice = getattr(sub, "latest_invoice", None)
    invoice_pi = getattr(latest_invoice, "payment_intent", None) if latest_invoice else None
    invoice_pi_status = getattr(invoice_pi, "status", None) if invoice_pi else None
    logger.info(
        "finalize_subscription_from_stripe snapshot user_id=%s sub_id=%s sub_status=%s invoice_status=%s invoice_pi_status=%s",
        user_id,
        subscription_id,
        getattr(sub, "status", None),
        getattr(latest_invoice, "status", None) if latest_invoice else None,
        invoice_pi_status,
    )

    # Optional hard check: if invoice PI isn't successful yet, surface as 402.
    if invoice_pi_status and invoice_pi_status not in ("succeeded",):
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "status": invoice_pi_status,
                "message": "Subscription payment is not completed yet.",
                "subscription_id": subscription_id,
                "payment_intent_id": getattr(invoice_pi, "id", None),
                "client_secret": getattr(invoice_pi, "client_secret", None),
            },
        )

    product_id = None
    try:
        items_data = sub.items.data if hasattr(sub.items, "data") else []
        if items_data:
            price_obj = items_data[0].price
            if hasattr(price_obj, "product") and price_obj.product:
                if isinstance(price_obj.product, str):
                    product_id = price_obj.product
                elif hasattr(price_obj.product, "id"):
                    product_id = price_obj.product.id
    except Exception:
        product_id = None

    current_period_end = (
        datetime.fromtimestamp(sub.current_period_end)
        if getattr(sub, "current_period_end", None)
        else None
    )
    update_user_subscription(
        user_id=user_id,
        subscription_id=sub.id,
        subscription_status=getattr(sub, "status", "incomplete"),
        subscription_plan=price_id,
        price_id=price_id,
        subscription_product_id=product_id,
        current_period_end=current_period_end,
        cancel_at_period_end=bool(getattr(sub, "cancel_at_period_end", False)),
        canceled_at=(
            datetime.fromtimestamp(sub.canceled_at, tz=timezone.utc)
            if getattr(sub, "canceled_at", None)
            else None
        ),
    )
    return sub


def create_subscription(
    user_id: str,
    price_id: str,
    customer_id: Optional[str] = None,
    payment_intent_id: Optional[str] = None,
    payment_method_id: Optional[str] = None,
    trial_days: Optional[int] = None,
) -> dict:
    """
    Create a new subscription in Stripe
    
    Args:
        user_id: User ID
        price_id: Stripe Price ID
        customer_id: Stripe customer ID (will create if not provided)
        payment_intent_id: PaymentIntent ID from PaymentSheet (preferred)
        payment_method_id: Payment method ID (legacy support)
        trial_days: Trial period in days (optional)
        
    Returns:
        Stripe subscription object
    """
    # Use _get_stripe_module() to ensure API key is properly configured
    stripe_to_use = _get_stripe_module()
    
    if stripe_to_use is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Stripe library not available. Please ensure stripe>=7.0.0 is installed: pip install stripe>=7.0.0",
        )

    # Verify API key is set
    if not stripe_to_use.api_key:
        stripe_api_key = settings.STRIPE_API_KEY or settings.STRIPE_TEST_API_KEY
        if not stripe_api_key:
            logger.error("Stripe API key not configured (STRIPE_API_KEY or STRIPE_TEST_API_KEY)")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Stripe API key not configured. Please set STRIPE_API_KEY or STRIPE_TEST_API_KEY in environment variables.",
            )
        stripe_to_use.api_key = stripe_api_key
        logger.debug("Stripe API key set in create_subscription")

    # Get user info to create customer if needed - check database first
    from app.db.mongodb import get_database

    db = get_database()
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection unavailable",
        )

    collection = get_collection(USERS_COLLECTION)

    try:
        user_id_obj = ObjectId(user_id)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid user ID format"
        )

    user = collection.find_one({"_id": user_id_obj})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    # Get or create customer - ensure customer exists in Stripe
    if not customer_id:
        customer_id = user.get("stripeCustomerId")
    
    # Verify customer exists in Stripe, create if it doesn't
    if customer_id:
        try:
            stripe_to_use.Customer.retrieve(customer_id)
            logger.debug(f"Verified existing Stripe customer {customer_id} for user {user_id}")
        except stripe_to_use.error.InvalidRequestError as e:
            # Customer doesn't exist in Stripe (maybe deleted or wrong account)
            if "No such customer" in str(e) or e.code == "resource_missing":
                logger.warning(
                    f"Customer {customer_id} not found in Stripe for user {user_id}, creating new customer"
                )
                customer_id = create_stripe_customer(
                    user_id=user_id, email=user.get("email", ""), name=user.get("name")
                )
                # Update user with new customer ID
                update_user_subscription(user_id=user_id, stripe_customer_id=customer_id)
            else:
                # Some other error - re-raise it
                raise
    else:
        # No customer ID in database - create new customer
        logger.info(f"No Stripe customer found for user {user_id}, creating new customer")
        customer_id = create_stripe_customer(
            user_id=user_id, email=user.get("email", ""), name=user.get("name")
        )
        # Update user with customer ID
        update_user_subscription(user_id=user_id, stripe_customer_id=customer_id)
    
    if not customer_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, 
            detail="Failed to create or retrieve Stripe customer"
        )

    # Handle PaymentIntent flow (PaymentSheet) - MUST be done BEFORE creating subscription
    payment_method_id = None
    if payment_intent_id:
        try:
            # Step 1: Retrieve PaymentIntent
            payment_intent = stripe_to_use.PaymentIntent.retrieve(payment_intent_id)
            logger.info(
                "create_subscription payment_intent snapshot: id=%s status=%s customer=%s amount=%s currency=%s payment_method=%s",
                payment_intent_id,
                getattr(payment_intent, "status", None),
                getattr(payment_intent, "customer", None),
                getattr(payment_intent, "amount", None),
                getattr(payment_intent, "currency", None),
                getattr(payment_intent, "payment_method", None),
            )

            # Handle different payment intent statuses
            if payment_intent.status == "succeeded":
                # Payment completed successfully - proceed
                logger.info(f"PaymentIntent {payment_intent_id} succeeded")
            elif payment_intent.status == "requires_action":
                # Payment requires 3DS authentication
                raise HTTPException(
                    status_code=status.HTTP_402_PAYMENT_REQUIRED,
                    detail={
                        "status": "requires_action",
                        "message": "Payment requires additional authentication (3D Secure). Please complete authentication in the frontend.",
                        "payment_intent_id": payment_intent_id,
                        "client_secret": payment_intent.client_secret,
                        "next_action": {
                            "type": payment_intent.next_action.type,
                            "redirect_to_url": getattr(payment_intent.next_action, "redirect_to_url", None),
                        } if hasattr(payment_intent, "next_action") and payment_intent.next_action else None,
                    }
                )
            elif payment_intent.status == "processing":
                # Payment is being processed (async payment methods like ACH)
                raise HTTPException(
                    status_code=status.HTTP_402_PAYMENT_REQUIRED,
                    detail={
                        "status": "processing",
                        "message": "Payment is being processed. Please wait for confirmation.",
                        "payment_intent_id": payment_intent_id,
                    }
                )
            elif payment_intent.status == "requires_payment_method":
                # Payment failed - need new payment method
                raise HTTPException(
                    status_code=status.HTTP_402_PAYMENT_REQUIRED,
                    detail={
                        "status": "requires_payment_method",
                        "message": "Payment failed. Please try a different payment method.",
                        "payment_intent_id": payment_intent_id,
                    }
                )
            elif payment_intent.status == "canceled":
                # Payment was canceled
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "status": "canceled",
                        "message": "Payment was canceled. Please create a new payment intent.",
                        "payment_intent_id": payment_intent_id,
                    }
                )
            else:
                # Unknown status
                raise HTTPException(
                    status_code=status.HTTP_402_PAYMENT_REQUIRED,
                    detail={
                        "status": payment_intent.status,
                        "message": f"Payment not completed. PaymentIntent status: {payment_intent.status}",
                        "payment_intent_id": payment_intent_id,
                    }
                )

            # Step 2: Get payment method from PaymentIntent
            payment_method_id = payment_intent.payment_method

            if not payment_method_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Payment method not found in PaymentIntent",
                )

            logger.debug(f"Payment method ID from PaymentIntent: {payment_method_id}")

            # Step 3: Check if payment method is already attached, then attach if needed
            payment_method_attached = False
            try:
                # First, retrieve the payment method to check if it's already attached
                payment_method = stripe_to_use.PaymentMethod.retrieve(payment_method_id)
                
                if payment_method.customer == customer_id:
                    # Payment method is already attached to this customer
                    logger.info(f"Payment method {payment_method_id} already attached to customer {customer_id}")
                    payment_method_attached = True
                elif payment_method.customer is None:
                    # Payment method is not attached to any customer - try to attach it
                    try:
                        stripe_to_use.PaymentMethod.attach(
                            payment_method_id,
                            customer=customer_id
                        )
                        logger.info(f"Attached payment method {payment_method_id} to customer {customer_id}")
                        payment_method_attached = True
                    except stripe_to_use.error.InvalidRequestError as attach_error:
                        # Check if it's the "previously used" error
                        error_msg = str(attach_error).lower()
                        if "previously used" in error_msg or "may not be used again" in error_msg:
                            logger.warning(
                                f"Payment method {payment_method_id} was previously used and cannot be attached. "
                                f"This may happen if PaymentIntent was confirmed without attaching the payment method. "
                                f"Will proceed with subscription creation - the payment method from the successful "
                                f"PaymentIntent will be used directly."
                            )
                            payment_method_attached = False
                        else:
                            raise
                else:
                    # Payment method is attached to a different customer
                    if payment_method.customer != customer_id:
                        logger.warning(
                            f"Payment method {payment_method_id} is attached to customer {payment_method.customer}, "
                            f"not {customer_id}. This should not happen in normal flow."
                        )
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Payment method belongs to a different customer"
                        )
                    else:
                        payment_method_attached = True
            except stripe_to_use.error.InvalidRequestError as e:
                # If we can't retrieve the payment method, log and continue
                error_msg = str(e).lower()
                if "no such payment_method" in error_msg:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Payment method {payment_method_id} not found"
                    )
                else:
                    logger.warning(f"Could not retrieve payment method {payment_method_id}: {e}")
                    # Continue - we'll use the payment method from PaymentIntent

            # Step 4: Set as default payment method BEFORE creating subscription (only if attached)
            if payment_method_attached:
                try:
                    stripe_to_use.Customer.modify(
                        customer_id,
                        invoice_settings={
                            "default_payment_method": payment_method_id
                        }
                    )
                    logger.info(f"Set payment method {payment_method_id} as default for customer {customer_id}")
                except stripe_to_use.error.StripeError as e:
                    logger.warning(f"Could not set payment method as default: {e}")
                    # Continue - subscription creation will still work
            else:
                logger.info(
                    f"Payment method {payment_method_id} not attached, so not setting as default. "
                    f"Subscription will use payment method from PaymentIntent."
                )

        except stripe_to_use.error.StripeError as e:
            logger.error(f"Stripe error processing payment intent: {e}")
            error_message = (
                str(e.user_message) if hasattr(e, "user_message") else "Payment processing failed"
            )
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    "message": error_message,
                    "stripe_error": {
                        "type": e.__class__.__name__,
                        "code": getattr(e, "code", None),
                        "message": str(e),
                    },
                },
        )
    
    # Step 5: THEN create the subscription (after payment method is attached and set as default)
    try:
        subscription_params = {
            "customer": customer_id,
            "items": [{"price": price_id}],
            "metadata": {"user_id": user_id},
            "expand": ["latest_invoice.payment_intent"],
        }
        
        # Only set default_payment_method if it was successfully attached to the customer
        # Stripe requires the payment method to be attached before it can be used in subscription
        if payment_method_id and payment_method_attached:
            subscription_params["default_payment_method"] = payment_method_id
            logger.info(f"Using attached payment method {payment_method_id} for subscription")
        elif payment_method_id and not payment_method_attached:
            # Payment method couldn't be attached (e.g., "previously used" error)
            # Don't set it as default_payment_method - Stripe will use the payment from PaymentIntent
            logger.warning(
                f"Payment method {payment_method_id} not attached, so not setting as default_payment_method. "
                f"Subscription will use payment from PaymentIntent."
            )
        
        # Payment is already completed via PaymentIntent, so subscription should be active
        # Use "default_incomplete" - we'll pay the invoice immediately after creation
        # This prevents Stripe from trying to charge immediately (which could fail)
        subscription_params["payment_behavior"] = "default_incomplete"
        
        subscription_params["payment_settings"] = {
            "payment_method_types": ["card"],
            "save_default_payment_method": "on_subscription",
        }
        
        if trial_days:
            subscription_params["trial_period_days"] = trial_days
        
        logger.info(f"Creating subscription for customer {customer_id} with price {price_id}")
        
        # Get product ID from price before creating subscription
        product_id = None
        try:
            price = stripe_to_use.Price.retrieve(price_id)
            product_id = price.product if isinstance(price.product, str) else price.product.id
            logger.debug(f"Retrieved product ID {product_id} from price {price_id}")
        except Exception as e:
            logger.warning(f"Could not retrieve product ID from price {price_id}: {e}")
        
        subscription = stripe_to_use.Subscription.create(**subscription_params)
        logger.info(
            "create_subscription stripe create returned: user_id=%s subscription_id=%s status=%s",
            user_id,
            getattr(subscription, "id", None),
            getattr(subscription, "status", None),
        )
        
        # Note: PaymentIntent is already confirmed by PaymentSheet before this point
        # The subscription creates an invoice with its own PaymentIntent (status: "incomplete")
        # We need to pay this invoice using the already-confirmed payment method
        
        # Retrieve the subscription with expanded invoice to get the PaymentIntent
        subscription = stripe_to_use.Subscription.retrieve(
            subscription.id,
            expand=["latest_invoice.payment_intent"]
        )
        logger.info(
            "create_subscription post-create Stripe snapshot user_id=%s sub_id=%s status=%s "
            "cancel_at_period_end=%s canceled_at=%s ended_at=%s current_period_end=%s",
            user_id,
            getattr(subscription, "id", None),
            getattr(subscription, "status", None),
            getattr(subscription, "cancel_at_period_end", None),
            getattr(subscription, "canceled_at", None),
            getattr(subscription, "ended_at", None),
            getattr(subscription, "current_period_end", None),
        )
        
        # Pay the subscription's invoice using the confirmed payment method
        if hasattr(subscription, "latest_invoice") and subscription.latest_invoice:
            invoice = subscription.latest_invoice
            invoice_id = invoice.id if hasattr(invoice, "id") else invoice
            
            # Retrieve invoice with payment intent
            if isinstance(invoice, str):
                invoice = stripe_to_use.Invoice.retrieve(invoice_id, expand=["payment_intent"])
            
            # Check if invoice has a PaymentIntent that needs to be paid
            if hasattr(invoice, "payment_intent") and invoice.payment_intent:
                invoice_payment_intent = invoice.payment_intent
                invoice_pi_id = invoice_payment_intent.id if hasattr(invoice_payment_intent, "id") else invoice_payment_intent
                
                # Retrieve the PaymentIntent
                if isinstance(invoice_payment_intent, str):
                    invoice_payment_intent = stripe_to_use.PaymentIntent.retrieve(invoice_pi_id)
                
                # If the invoice PaymentIntent is incomplete, pay it using the confirmed payment method
                if invoice_payment_intent.status in ["requires_payment_method", "incomplete"] and payment_method_id:
                    try:
                        # Update and confirm the invoice PaymentIntent using the confirmed payment method
                        confirmed_pi = stripe_to_use.PaymentIntent.confirm(
                            invoice_pi_id,
                            payment_method=payment_method_id
                        )
                        logger.info(f"✅ Confirmed subscription invoice PaymentIntent {invoice_pi_id} using payment method from confirmed PaymentIntent")
                        logger.info(f"   Invoice PaymentIntent status: {confirmed_pi.status}")
                    except stripe_to_use.error.StripeError as e:
                        logger.warning(f"⚠️ Could not confirm invoice PaymentIntent {invoice_pi_id}: {e}")
                        logger.warning(f"   This may result in an incomplete PaymentIntent in Stripe. Error: {str(e)}")
                elif invoice_payment_intent.status == "succeeded":
                    logger.info(f"✅ Invoice PaymentIntent {invoice_pi_id} already succeeded")
                else:
                    logger.info(f"ℹ️ Invoice PaymentIntent {invoice_pi_id} status: {invoice_payment_intent.status}")

        # Refresh once more after invoice confirmation attempt; the original object can be stale.
        subscription = stripe_to_use.Subscription.retrieve(
            subscription.id,
            expand=["latest_invoice.payment_intent"],
        )
        logger.info(
            "create_subscription final Stripe snapshot user_id=%s sub_id=%s status=%s "
            "cancel_at_period_end=%s canceled_at=%s ended_at=%s current_period_end=%s",
            user_id,
            getattr(subscription, "id", None),
            getattr(subscription, "status", None),
            getattr(subscription, "cancel_at_period_end", None),
            getattr(subscription, "canceled_at", None),
            getattr(subscription, "ended_at", None),
            getattr(subscription, "current_period_end", None),
        )
        
        # Update user subscription info
        current_period_end = datetime.fromtimestamp(subscription.current_period_end)
        update_user_subscription(
            user_id=user_id,
            subscription_id=subscription.id,
            subscription_status=subscription.status,
            subscription_plan=price_id,  # Store price_id as plan identifier
            price_id=price_id,
            subscription_product_id=product_id,  # Store product ID
            stripe_customer_id=customer_id,
            current_period_end=current_period_end,
            cancel_at_period_end=bool(getattr(subscription, "cancel_at_period_end", False)),
            canceled_at=(
                datetime.fromtimestamp(subscription.canceled_at, tz=timezone.utc)
                if getattr(subscription, "canceled_at", None)
                else None
            ),
        )

        saved_user = collection.find_one({"_id": user_id_obj}) or {}
        logger.info(
            "create_subscription DB after save: user_id=%s subscriptionId=%s subscriptionStatus=%s subscriptionPlan=%s productId=%s periodEnd=%s",
            user_id,
            saved_user.get("subscriptionId"),
            saved_user.get("subscriptionStatus"),
            saved_user.get("subscriptionPlan"),
            saved_user.get("subscriptionProductId"),
            saved_user.get("subscriptionCurrentPeriodEnd"),
        )

        logger.info(f"Created subscription {subscription.id} for user {user_id}")
        return subscription
    except stripe_to_use.error.StripeError as e:
        logger.error(f"Stripe error creating subscription: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create subscription: {str(e)}",
        )


def upgrade_subscription(user_id: str, new_price_id: str) -> dict:
    """
    Upgrade user's subscription to a new plan
    
    Args:
        user_id: User ID
        new_price_id: New Stripe Price ID
        
    Returns:
        Updated Stripe subscription object
    """
    # Use _get_stripe_module() to ensure API key is properly configured
    stripe_to_use = _get_stripe_module()
    
    if stripe_to_use is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Stripe library not available. Please ensure stripe>=7.0.0 is installed: pip install stripe>=7.0.0",
        )
    
    # Verify API key is set
    if not stripe_to_use.api_key:
        stripe_api_key = settings.STRIPE_API_KEY or settings.STRIPE_TEST_API_KEY
        if not stripe_api_key:
            logger.error("Stripe API key not configured (STRIPE_API_KEY or STRIPE_TEST_API_KEY)")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Stripe API key not configured. Please set STRIPE_API_KEY or STRIPE_TEST_API_KEY in environment variables.",
            )
        stripe_to_use.api_key = stripe_api_key
        logger.debug("Stripe API key set in upgrade_subscription")
    
    # Get current subscription
    subscription_info = get_user_subscription(user_id)
    if not subscription_info.subscriptionId:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User does not have an active subscription",
        )
    
    try:
        # Retrieve current subscription
        subscription = stripe_to_use.Subscription.retrieve(subscription_info.subscriptionId)
        
        # Get product ID from new price before updating subscription
        product_id = None
        try:
            price = stripe_to_use.Price.retrieve(new_price_id)
            product_id = price.product if isinstance(price.product, str) else price.product.id
            logger.debug(f"Retrieved product ID {product_id} from price {new_price_id}")
        except Exception as e:
            logger.warning(f"Could not retrieve product ID from price {new_price_id}: {e}")
        
        # Update subscription with new price
        updated_subscription = stripe_to_use.Subscription.modify(
            subscription.id,
            items=[
                {
                "id": subscription["items"]["data"][0].id,
                "price": new_price_id,
                }
            ],
            proration_behavior="always_invoice",  # Prorate and invoice immediately
            metadata={"user_id": user_id},
        )
        
        # Update user subscription info
        current_period_end = datetime.fromtimestamp(updated_subscription.current_period_end)
        update_user_subscription(
            user_id=user_id,
            subscription_id=updated_subscription.id,
            subscription_status=updated_subscription.status,
            subscription_plan=new_price_id,
            price_id=new_price_id,
            subscription_product_id=product_id,  # Store product ID
            current_period_end=current_period_end,
            cancel_at_period_end=bool(getattr(updated_subscription, "cancel_at_period_end", False)),
            canceled_at=(
                datetime.fromtimestamp(updated_subscription.canceled_at, tz=timezone.utc)
                if getattr(updated_subscription, "canceled_at", None)
                else None
            ),
        )
        
        logger.info(f"Upgraded subscription {updated_subscription.id} for user {user_id}")
        return updated_subscription
    except stripe_to_use.error.StripeError as e:
        logger.error(f"Stripe error upgrading subscription: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to upgrade subscription: {str(e)}",
        )


def cancel_subscription(user_id: str, cancel_immediately: bool = False) -> dict:
    """
    Cancel user's subscription
    
    Args:
        user_id: User ID
        cancel_immediately: If True, cancel immediately; if False, cancel at period end
        
    Returns:
        Updated Stripe subscription object
    """
    if not STRIPE_AVAILABLE:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Stripe library not available"
        )
    
    # Get current subscription
    subscription_info = get_user_subscription(user_id)
    if not subscription_info.subscriptionId:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User does not have an active subscription",
        )
    
    try:
        if cancel_immediately:
            # Cancel immediately
            canceled_subscription = stripe.Subscription.delete(subscription_info.subscriptionId)
            subscription_status = "canceled"
        else:
            # Cancel at period end
            canceled_subscription = stripe.Subscription.modify(
                subscription_info.subscriptionId, cancel_at_period_end=True
            )
            subscription_status = canceled_subscription.status
        
        # Update user subscription info
        update_user_subscription(
            user_id=user_id,
            subscription_id=canceled_subscription.id,
            subscription_status=subscription_status,
            subscription_plan=(
                subscription_info.subscriptionPlan
                if subscription_info.subscriptionPlan != "free"
                else "free"
            ),
            current_period_end=(
                datetime.fromtimestamp(canceled_subscription.current_period_end)
                if canceled_subscription.current_period_end
                else None
            ),
            cancel_at_period_end=bool(getattr(canceled_subscription, "cancel_at_period_end", False)),
            canceled_at=(
                datetime.fromtimestamp(canceled_subscription.canceled_at, tz=timezone.utc)
                if getattr(canceled_subscription, "canceled_at", None)
                else None
            ),
        )

        logger.info(
            f"Canceled subscription {canceled_subscription.id} for user {user_id} (immediately={cancel_immediately})"
        )
        return canceled_subscription
    except stripe.error.StripeError as e:
        logger.error(f"Stripe error canceling subscription: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to cancel subscription: {str(e)}",
        )


def _fetch_stripe_products_and_prices(campaign_filter: Optional[str] = None) -> List[Dict]:
    """
    Fetch active products and their prices from Stripe.

    Args:
        campaign_filter: Optional metadata filter for products (e.g., "campaign:premium")
                         If provided, only products with matching metadata will be returned.

    Returns:
        List of plan dictionaries with product and price information
    """
    if not STRIPE_AVAILABLE:
        logger.warning("Stripe library not available - cannot fetch products dynamically")
        return []

    try:
        stripe_module = _get_stripe_module()
        if stripe_module is None:
            logger.error("Failed to get Stripe module")
            return []

        # Log campaign filter status
        if campaign_filter:
            logger.info(
                f"Campaign filter active: '{campaign_filter}' - will filter products by metadata"
            )
        else:
            logger.info("No campaign filter - fetching all active products")

        plans = []

        # Fetch active products
        try:
            # Build product list parameters
            product_params = {"active": True, "limit": 100}

            # If campaign filter is provided, we'll filter after fetching
            # (Stripe metadata filtering requires specific query format)
            logger.info(f"Attempting to fetch products from Stripe with params: {product_params}")
            logger.info(f"Stripe API key configured: {bool(stripe_module.api_key)}")
            logger.info(f"Stripe API version: {getattr(stripe_module, 'api_version', 'not_set')}")
            products = stripe_module.Product.list(**product_params)

            logger.info(f"Found {len(products.data)} active products in Stripe")

            if len(products.data) == 0:
                logger.warning(
                    "No active products found in Stripe. Check that products are marked as 'active' in Stripe Dashboard."
                )
                return []

            products_processed = 0
            products_filtered = 0
            products_without_recurring_prices = 0

            # Process each product
            for product in products.data:
                logger.debug(
                    f"Processing product: {product.id} - {product.name} (metadata: {product.metadata})"
                )

                # Apply campaign filter if provided
                if campaign_filter:
                    product_metadata = _metadata_to_plain_dict(getattr(product, "metadata", None))
                    # Check if campaign filter matches any metadata value
                    if campaign_filter not in product_metadata.values():
                        # Also check if it's a key
                        if campaign_filter not in product_metadata:
                            logger.debug(
                                f"Product {product.id} filtered out by campaign filter '{campaign_filter}' (metadata: {product_metadata})"
                            )
                            products_filtered += 1
                            continue

                products_processed += 1

                # Fetch prices for this product
                try:
                    prices = stripe_module.Price.list(product=product.id, active=True, limit=100)

                    logger.debug(f"Product {product.id} has {len(prices.data)} active prices")

                    recurring_prices_found = 0

                    # Process each price
                    for price in prices.data:
                        logger.debug(
                            f"  Price {price.id}: type={price.type}, active={price.active}"
                        )

                        # Only include recurring prices (subscriptions)
                        if price.type != "recurring":
                            logger.debug(
                                f"  Price {price.id} skipped: not a recurring price (type: {price.type})"
                            )
                            continue

                        if not price.active:
                            logger.debug(f"  Price {price.id} skipped: not active")
                            continue

                        recurring_prices_found += 1

                        # Extract interval information
                        interval = price.recurring.interval if price.recurring else "month"
                        interval_count = price.recurring.interval_count if price.recurring else 1

                        # Format interval for display
                        if interval_count > 1:
                            interval_display = f"{interval_count} {interval}s"
                        else:
                            interval_display = interval

                        # Get amount and currency
                        amount = price.unit_amount / 100 if price.unit_amount else 0
                        currency = price.currency.upper() if price.currency else "USD"

                        # Build plan ID from product, price, and interval (price.id
                        # ensures uniqueness when a product has multiple active prices
                        # with the same interval).
                        plan_id = f"{product.id}_{price.id}_{interval}_{interval_count}".lower().replace(
                            "_", "-"
                        )

                        # Build plan name from product name and interval
                        plan_name = product.name or "Subscription"
                        if interval_count == 1:
                            if interval == "month":
                                plan_name = f"{plan_name} (Monthly)"
                            elif interval == "year":
                                plan_name = f"{plan_name} (Annual)"
                            else:
                                plan_name = f"{plan_name} ({interval_display.capitalize()})"
                        else:
                            plan_name = f"{plan_name} ({interval_display.capitalize()})"

                        # Build description from product description or default
                        description = product.description or f"{plan_name} subscription plan"

                        # Extract features from product
                        # First, try the native Stripe "marketing_features" field (Marketing feature list from Dashboard)
                        # This is an array of objects with a "name" property
                        features = []
                        if hasattr(product, "marketing_features") and product.marketing_features:
                            # Stripe's native marketing_features field (array of objects with "name" property)
                            marketing_features = product.marketing_features
                            if isinstance(marketing_features, (list, tuple)):
                                features = [
                                    _stripe_feature_name(feat)
                                    for feat in marketing_features
                                    if _stripe_feature_name(feat)
                                ]
                            else:
                                one = _stripe_feature_name(marketing_features)
                                features = [one] if one else []
                            logger.debug(
                                f"Using native Stripe marketing_features field for product {product.id}: {len(features)} features"
                            )
                        elif hasattr(product, "features") and product.features:
                            # Fallback to "features" field (if it exists)
                            features_list = product.features
                            if isinstance(features_list, (list, tuple)):
                                features = [str(f) for f in features_list]
                            else:
                                features = [str(features_list)]
                            logger.debug(f"Using Stripe features field for product {product.id}: {len(features)} features")
                        elif product.metadata:
                            # Fallback to metadata if native fields are not available
                            feature_list = _metadata_to_plain_dict(getattr(product, "metadata", None)).get("features")
                            if feature_list:
                                # Features might be comma-separated or JSON
                                try:
                                    import json

                                    features = (
                                        json.loads(feature_list)
                                        if feature_list.startswith("[")
                                        else feature_list.split(",")
                                    )
                                    logger.debug(f"Using metadata features for product {product.id}: {len(features)} features")
                                except:
                                    features = [f.strip() for f in feature_list.split(",")]
                                    logger.debug(
                                        f"Using metadata features (comma-separated) for product {product.id}: {len(features)} features"
                                    )

                        # Default features if none found
                        if not features:
                            features = [
                                "Unlimited cover letter generations",
                                "All AI models available",
                                "Priority support",
                                "Cancel anytime",
                            ]

                        # Determine if this is a popular/recommended plan
                        # Check metadata or default annual to popular
                        popular = False
                        meta = _metadata_to_plain_dict(getattr(product, "metadata", None))
                        if meta:
                            popular_str = str(meta.get("popular", "false")).lower()
                            popular = popular_str in ("true", "1", "yes")
                        elif interval == "year":
                            popular = True  # Default annual to popular

                        try:
                            tier = int(meta.get("tier", 0)) if meta else 0
                        except (TypeError, ValueError):
                            tier = 0

                        plan_dict = {
                            "id": plan_id,
                            "name": plan_name,
                            "interval": interval,
                            "interval_count": interval_count,
                            "description": description,
                            "priceId": price.id,
                            "amount": amount,
                            "currency": currency,
                            "productId": product.id,
                            "features": features,
                            "popular": popular,
                            "tier": tier,
                        }

                        plans.append(plan_dict)
                        logger.info(
                            f"Added plan: {plan_name} (Price: {price.id}, Product: {product.id})"
                        )

                    if recurring_prices_found == 0:
                        total_prices = len(prices.data)
                        one_time_prices = sum(1 for p in prices.data if p.type == "one_time")
                        inactive_prices = sum(1 for p in prices.data if not p.active)
                        logger.warning(
                            f"Product {product.id} ({product.name}) has no active recurring prices. "
                            f"Total prices: {total_prices}, One-time: {one_time_prices}, Inactive: {inactive_prices}. "
                            f"This product will NOT appear in subscription plans."
                        )
                        products_without_recurring_prices += 1

                except Exception as e:
                    logger.error(
                        f"Error fetching prices for product {product.id} ({product.name}): {e}",
                        exc_info=True,
                    )
                    continue

            # Log summary
            total_products = len(products.data)
            logger.info(
                f"Product processing summary: {total_products} total products found, "
                f"{products_processed} processed, "
                f"{products_filtered} filtered by campaign, "
                f"{products_without_recurring_prices} without recurring prices, "
                f"{len(plans)} subscription plans created"
            )
            if total_products > len(plans):
                logger.warning(
                    f"⚠️  Only {len(plans)} plan(s) created from {total_products} product(s). "
                    f"Missing products likely have no active recurring prices (only one-time prices)."
                )

        except Exception as e:
            logger.error(f"Error fetching products from Stripe: {e}", exc_info=True)
            logger.error(f"Error type: {type(e).__name__}, Error details: {str(e)}")
            return []

        # Sort plans: popular first, then by interval (year before month), then by interval_count
        plans.sort(
            key=lambda x: (
                not x.get("popular", False),  # Popular plans first
                x.get("interval") != "year",  # Year before month
                x.get("interval_count", 1),  # Lower interval_count first
            )
        )

        if len(plans) == 0:
            logger.warning(
                "No subscription plans found. Possible reasons:\n"
                "  1. Products are not marked as 'active' in Stripe\n"
                "  2. Products don't have active recurring prices\n"
                "  3. Campaign filter is excluding all products\n"
                "  4. Stripe API key doesn't have access to products"
            )
        else:
            logger.info(f"Successfully fetched {len(plans)} subscription plans from Stripe")

        return plans

    except Exception as e:
        error_type = type(e).__name__
        error_details = str(e)
        logger.error(f"Unexpected error fetching Stripe products: {e}", exc_info=True)
        logger.error(f"Error type: {error_type}, Error details: {error_details}")
        
        # Check for specific Stripe error types
        if hasattr(e, 'code'):
            logger.error(f"Stripe error code: {e.code}")
        if hasattr(e, 'user_message'):
            logger.error(f"Stripe user message: {e.user_message}")
        if hasattr(e, 'param'):
            logger.error(f"Stripe error parameter: {e.param}")
        
        # Log if it's a connection/network error
        if 'connection' in error_details.lower() or 'network' in error_details.lower() or 'timeout' in error_details.lower():
            logger.error("⚠️ This appears to be a network/connection error. Check if Render can reach Stripe API.")
        elif 'authentication' in error_details.lower() or 'unauthorized' in error_details.lower():
            logger.error("⚠️ This appears to be an authentication error. Check your Stripe API key.")
        
        return []


def get_raw_stripe_products(force_refresh: bool = False) -> dict:
    """
    Get raw Stripe products with full structure including marketing_features.
    Returns products exactly as Stripe returns them.

    Args:
        force_refresh: If True, bypass cache and fetch fresh data from Stripe

    Returns:
        Dictionary with Stripe product list structure
    """
    if not STRIPE_AVAILABLE:
        logger.warning("Stripe library not available - cannot fetch products")
        return {"object": "list", "data": [], "has_more": False, "url": "/v1/products"}

    try:
        stripe_module = _get_stripe_module()
        if stripe_module is None:
            logger.error("Failed to get Stripe module")
            return {"object": "list", "data": [], "has_more": False, "url": "/v1/products"}

        # Fetch active products
        products = stripe_module.Product.list(active=True, limit=100)

        # Convert Stripe objects to dictionaries
        products_data = []
        for product in products.data:
            product_dict = {
                "id": product.id,
                "object": "product",
                "active": product.active,
                "attributes": getattr(product, "attributes", []),
                "created": product.created,
                "default_price": product.default_price if hasattr(product, "default_price") else None,
                "description": product.description,
                "images": product.images if hasattr(product, "images") else [],
                "livemode": product.livemode,
                "marketing_features": None,
                "metadata": _metadata_to_plain_dict(getattr(product, "metadata", None)),
                "name": product.name,
                "package_dimensions": getattr(product, "package_dimensions", None),
                "shippable": getattr(product, "shippable", None),
                "statement_descriptor": getattr(product, "statement_descriptor", None),
                "tax_code": getattr(product, "tax_code", None),
                "type": getattr(product, "type", "service"),
                "unit_label": getattr(product, "unit_label", None),
                "updated": getattr(product, "updated", product.created),
                "url": getattr(product, "url", None),
            }

            # Preserve marketing_features as objects with name property
            if hasattr(product, "marketing_features") and product.marketing_features:
                product_dict["marketing_features"] = [
                    {"name": _stripe_feature_name(feat)}
                    for feat in product.marketing_features
                    if _stripe_feature_name(feat)
                ]

            # Embed only active prices so the client knows which are available
            try:
                active_prices = stripe_module.Price.list(product=product.id, active=True, limit=100)
                product_dict["prices"] = [
                    {
                        "id": p.id,
                        "active": p.active,
                        "currency": p.currency,
                        "unit_amount": p.unit_amount,
                        "type": p.type,
                        "recurring": {
                            "interval": p.recurring.interval,
                            "interval_count": p.recurring.interval_count,
                        } if p.recurring else None,
                    }
                    for p in active_prices.data
                ]
            except Exception as price_err:
                logger.warning("Could not fetch prices for product %s: %s", product.id, price_err)
                product_dict["prices"] = []

            products_data.append(product_dict)

        # Sort products by metadata "index" field (ascending order)
        # Products without an "index" field will be sorted to the end
        def get_index(product):
            metadata = product.get("metadata", {})
            index_str = metadata.get("index")
            if index_str is None:
                return float("inf")  # Put items without index at the end
            try:
                return int(index_str)
            except (ValueError, TypeError):
                # If index is not a valid integer, put it at the end
                return float("inf")

        products_data.sort(key=get_index)

        logger.info(f"Fetched {len(products_data)} raw Stripe products (sorted by metadata.index)")

        return {
            "object": "list",
            "data": products_data,
            "has_more": products.has_more if hasattr(products, "has_more") else False,
            "url": "/v1/products",
        }

    except Exception as e:
        logger.error(f"Error fetching raw Stripe products: {e}", exc_info=True)
        return {"object": "list", "data": [], "has_more": False, "url": "/v1/products"}


def get_subscription_plans(force_refresh: bool = False) -> dict:
    """
    Get available subscription plans with Stripe Price IDs.
    Dynamically fetches products and prices from Stripe, with caching.
    Falls back to environment variables if Stripe is unavailable or no products found.

    Args:
        force_refresh: If True, bypass cache and fetch fresh data from Stripe

    Returns:
        Dictionary with 'plans' list containing plan information
    """
    global _stripe_plans_cache, _stripe_plans_cache_time

    # Check cache first (unless force refresh)
    if (
        not force_refresh
        and _stripe_plans_cache is not None
        and _stripe_plans_cache_time is not None
    ):
        cache_age = datetime.now() - _stripe_plans_cache_time
        if cache_age < _stripe_plans_cache_ttl:
            logger.debug(f"Returning cached plans (age: {cache_age.total_seconds():.1f}s)")
            return _stripe_plans_cache

    # Try to fetch dynamically from Stripe
    plans = []
    stripe_fetch_successful = False

    if STRIPE_AVAILABLE:
        # Get campaign filter from environment if set
        campaign_filter = getattr(settings, "STRIPE_PRODUCT_CAMPAIGN", None)

        if campaign_filter:
            logger.warning(
                f"⚠️ Campaign filter is set to: '{campaign_filter}' - products without matching metadata will be excluded"
            )

        try:
            plans = _fetch_stripe_products_and_prices(campaign_filter=campaign_filter)
            stripe_fetch_successful = True
            if len(plans) > 0:
                logger.info(f"✅ Successfully fetched {len(plans)} plans from Stripe")
            else:
                logger.warning(
                    f"⚠️ Stripe fetch succeeded but returned 0 plans. Check logs above for details."
                )
        except Exception as e:
            logger.error(f"❌ Error fetching plans from Stripe: {e}", exc_info=True)
            plans = []
            stripe_fetch_successful = False

    # FALLBACK COMMENTED OUT FOR DEBUGGING - Remove fallback to environment variables
    # This makes it easier to see what Stripe is actually returning
    # if not plans and not stripe_fetch_successful:
    #     logger.warning(
    #         "⚠️ No plans found from Stripe and fetch failed, falling back to environment variables (STRIPE_PRICE_ID_MONTHLY, STRIPE_PRICE_ID_ANNUAL)"
    #     )
    #     monthly_price_id = settings.STRIPE_PRICE_ID_MONTHLY
    #     annual_price_id = settings.STRIPE_PRICE_ID_ANNUAL
    #
    #     if monthly_price_id:
    #         plans.append(
    #             {
    #                 "id": "monthly",
    #                 "name": "Monthly",
    #                 "interval": "month",
    #                 "interval_count": 1,
    #                 "description": "Perfect for ongoing job applications. Unlimited cover letter generations.",
    #                 "priceId": monthly_price_id,
    #                 "features": [
    #                     "Unlimited cover letter generations",
    #                     "All AI models available",
    #                     "Priority support",
    #                     "Cancel anytime",
    #                 ],
    #                 "popular": False,
    #             }
    #         )
    #
    #     if annual_price_id:
    #         plans.append(
    #             {
    #                 "id": "annual",
    #                 "name": "Annual",
    #                 "interval": "year",
    #                 "interval_count": 1,
    #                 "description": "Best value! Save with annual billing. Unlimited cover letter generations.",
    #                 "priceId": annual_price_id,
    #                 "features": [
    #                     "Unlimited cover letter generations",
    #                     "All AI models available",
    #                     "Priority support",
    #                     "Best value - save with annual billing",
    #                     "Cancel anytime",
    #                 ],
    #                 "popular": True,
    #             }
    #         )

    # Update cache
    result = {"plans": plans}
    _stripe_plans_cache = result
    _stripe_plans_cache_time = datetime.now()

    return result


# ---------------------------------------------------------------------------
# Stripe webhook handling
# ---------------------------------------------------------------------------

def _user_id_for_stripe_customer(customer_id: str) -> Optional[str]:
    """Look up our user _id by stripeCustomerId."""
    if not is_connected():
        return None
    collection = get_collection(USERS_COLLECTION)
    if collection is None:
        return None
    doc = collection.find_one({"stripeCustomerId": customer_id}, {"_id": 1})
    return str(doc["_id"]) if doc else None


def handle_stripe_webhook_event(event: dict) -> dict:
    """
    Process a verified Stripe webhook event and update the local DB.

    Returns a dict with a summary of what happened.
    """
    event_type = event.get("type", "")
    data_obj = (event.get("data") or {}).get("object") or {}
    result = {"event": event_type, "action": "ignored"}

    # --- subscription events ---
    if event_type.startswith("customer.subscription."):
        sub_id = data_obj.get("id")
        customer_id = data_obj.get("customer")
        if not customer_id:
            return result

        user_id = _user_id_for_stripe_customer(customer_id)
        if not user_id:
            logger.warning("Webhook %s: no local user for Stripe customer %s", event_type, customer_id)
            result["action"] = "no_user"
            return result

        stripe_status = data_obj.get("status", "free")
        current_period_end_ts = data_obj.get("current_period_end")
        current_period_end = (
            datetime.fromtimestamp(current_period_end_ts, tz=timezone.utc)
            if current_period_end_ts
            else None
        )
        cancel_at_period_end = bool(data_obj.get("cancel_at_period_end", False))
        canceled_at_ts = data_obj.get("canceled_at")
        canceled_at = (
            datetime.fromtimestamp(canceled_at_ts, tz=timezone.utc)
            if canceled_at_ts
            else None
        )

        price_id = None
        product_id = None
        items = (data_obj.get("items") or {}).get("data") or []
        if items:
            price_obj = items[0].get("price") or {}
            price_id = price_obj.get("id")
            prod = price_obj.get("product")
            if isinstance(prod, str):
                product_id = prod
            elif isinstance(prod, dict):
                product_id = prod.get("id")

        update_user_subscription(
            user_id=user_id,
            subscription_id=sub_id,
            subscription_status=stripe_status,
            subscription_plan=price_id or "free",
            subscription_product_id=product_id,
            price_id=price_id,
            current_period_end=current_period_end,
            cancel_at_period_end=cancel_at_period_end,
            canceled_at=canceled_at,
        )

        logger.info(
            "stripe_webhook_%s user=%s status=%s sub=%s",
            event_type.replace("customer.subscription.", ""),
            user_id,
            stripe_status,
            sub_id,
        )
        result["action"] = "updated"
        result["user_id"] = user_id
        result["status"] = stripe_status
        return result

    # --- customer.deleted ---
    if event_type == "customer.deleted":
        customer_id = data_obj.get("id")
        if not customer_id:
            return result

        user_id = _user_id_for_stripe_customer(customer_id)
        if not user_id:
            result["action"] = "no_user"
            return result

        collection = get_collection(USERS_COLLECTION)
        if collection:
            collection.update_one(
                {"stripeCustomerId": customer_id},
                {"$set": {
                    "subscriptionId": None,
                    "subscriptionStatus": "free",
                    "subscriptionPlan": "free",
                    "priceId": None,
                    "subscriptionProductId": None,
                    "subscriptionCurrentPeriodEnd": None,
                    "cancelAtPeriodEnd": False,
                    "canceledAt": None,
                    "stripeCustomerId": None,
                    "dateUpdated": datetime.now(UTC),
                }},
            )
        logger.info(
            "stripe_webhook_customer_deleted user=%s customer=%s", user_id, customer_id
        )
        try:
            from app.services.entitlement_service import recompute_and_persist
            recompute_and_persist(user_id)
        except Exception as _ent_exc:
            logger.warning("entitlement_recompute_fail after customer.deleted user=%s: %s", user_id, _ent_exc)
        result["action"] = "reset_to_free"
        result["user_id"] = user_id
        return result

    return result

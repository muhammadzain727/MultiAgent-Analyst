from typing import Any


BUSINESS_CATALOG: dict[str, Any] = {
    "metrics": {
        "revenue": {
            "definition": (
                "Sum order_items.line_revenue as stored. Do not add shipping_cost "
                "or subtract returns.refund_amount unless the user asks for that "
                "treatment."
            ),
            "source": "order_items.line_revenue",
        },
        "units_sold": {
            "definition": (
                "Sum order_items.quantity. This is units ordered, not net units "
                "after returns."
            ),
            "source": "order_items.quantity",
        },
        "order_count": {
            "definition": (
                "Count distinct orders.order_id. Do not exclude order or payment "
                "statuses unless the user requests a status filter."
            ),
            "source": "orders.order_id",
        },
        "active_customer": {
            "definition": None,
            "clarification_required": (
                "Ask what activity qualifies and over what time window; the schema "
                "does not define an active-customer rule."
            ),
        },
    },
    "date_fields": {
        "orders": "orders.order_date is when the order was placed.",
        "customers": "customers.registration_date is when the customer registered.",
        "returns": "returns.return_date is when the return was recorded.",
        "expenses": (
            "expenses.expense_date is the transaction date; expense_month is the "
            "reporting month."
        ),
        "monthly_targets": (
            "monthly_targets.target_month is the target month."
        ),
        "inventory_movements": (
            "inventory_movements.movement_date is when stock changed."
        ),
        "products": "products.launch_date is the product launch date.",
        "reviews": "reviews.review_date is when the review was submitted.",
    },
    "approved_join_paths": [
        "orders.customer_id = customers.customer_id",
        "order_items.order_id = orders.order_id",
        "order_items.product_id = products.product_id",
        "order_items.sku_id = product_variants.sku_id",
        "product_variants.product_id = products.product_id",
        "returns.order_item_id = order_items.order_item_id",
        "monthly_targets.product_id = products.product_id",
        "inventory_movements.sku_id = product_variants.sku_id",
        "reviews.customer_id = customers.customer_id",
        "reviews.product_id = products.product_id",
        "reviews.sku_id = product_variants.sku_id",
        "reviews.order_item_id = order_items.order_item_id",
    ],
}

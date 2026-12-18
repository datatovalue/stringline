"""Emit the payload for an order accepted for fulfilment."""
import json


if __name__ == "__main__":
    print(json.dumps({
        "order_id": "ORD-1", "customer_id": "C-1", "currency": "USD",
        "net_minor": 1299, "tax_minor": 0, "shipping_minor": 0, "placed_at": "2026-01-01T10:00:00Z",
        "items": [{"sku": "SKU-1", "name": "Notebook", "quantity": 1, "unit_net_minor": 1299}],
    }))

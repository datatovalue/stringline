---
x-acme-owner: group:default/analytics
type: Business Concept
title: Order
description: A customer's confirmed commitment to buy one or more items at an agreed price.
tags: [commerce, core-entity]
status: draft
---
# Definition
An order exists from the moment checkout confirms payment authorisation. It is
recorded once, at `placed_at`, and never deleted: cancellation is a status.

# Rules for agents
- Revenue questions use `metric:commerce/net_revenue`: net of VAT, excluding shipping, non-cancelled orders.
- Count an order on the Europe/Amsterdam calendar day of `placed_at`.
- Amounts are integer minor units of `currency`; the shop sells in EUR only. Never sum across currencies.

# Not to be confused with
- Cart: pre-checkout, mutable, not a commitment.
- Invoice: billing document, may lag or split an order.

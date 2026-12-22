MODEL (
  name commerce.orders,
  kind FULL,
  grain order_id,
  description 'One row per placed order.'
);

SELECT
  order_id,
  customer_id,
  customer_email,
  net_minor,
  status,
  DATE(placed_at) AS order_date
FROM `acme-prod`.raw.checkout_orders

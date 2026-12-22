MODEL (
  name agent_serving.customer_orders,
  kind FULL,
  grain customer_key,
  description 'Orders per pseudonymous customer.',
  columns (
    customer_key STRING,
    orders INT64
  ),
  column_descriptions (
    customer_key = 'SHA-256 of the customer email, hex encoded.',
    orders = 'Orders the customer placed.'
  )
);

SELECT
  TO_HEX(SHA256(customer_email)) AS customer_key,
  COUNT(order_id) AS orders
FROM commerce.orders
GROUP BY customer_key

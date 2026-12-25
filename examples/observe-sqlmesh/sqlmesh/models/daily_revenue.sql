MODEL (
  name agent_serving.daily_revenue,
  kind INCREMENTAL_BY_TIME_RANGE (time_column order_date),
  grain order_date,
  audits (not_null(columns := (order_date, net_revenue))),
  description 'Net revenue per order day.',
  columns (
    order_date DATE,
    orders INT64,
    net_revenue NUMERIC
  ),
  column_descriptions (
    order_date = 'Day the orders were placed.',
    orders = 'Orders placed that day.',
    net_revenue = 'Net revenue in EUR, excluding cancelled orders.'
  )
);

SELECT
  order_date,
  COUNT(*) AS orders,
  CAST(SUM(IF(status <> 'cancelled', net_minor, 0)) / 100 AS NUMERIC) AS net_revenue
FROM commerce.orders
WHERE order_date BETWEEN @start_ds AND @end_ds
GROUP BY order_date

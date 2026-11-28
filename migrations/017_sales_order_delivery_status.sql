-- Add explicit delivery_status tracking on sales_orders.
--
-- Two allowed states:
--   'in_process' — order is not yet delivered (default for new orders)
--   'delivered'  — order has been delivered to the customer
--
-- Independent of payment_status and dispatch_status (which tracks stock
-- deduction from finished_goods).

ALTER TABLE sales_orders
    ADD COLUMN IF NOT EXISTS delivery_status TEXT NOT NULL DEFAULT 'in_process';

-- Any existing order that already has an actual_delivery_date recorded is
-- considered delivered.
UPDATE sales_orders
   SET delivery_status = 'delivered'
 WHERE actual_delivery_date IS NOT NULL
   AND delivery_status <> 'delivered';

ALTER TABLE sales_orders
    DROP CONSTRAINT IF EXISTS sales_orders_delivery_status_chk;
ALTER TABLE sales_orders
    ADD CONSTRAINT sales_orders_delivery_status_chk
    CHECK (delivery_status IN ('in_process', 'delivered'));

CREATE INDEX IF NOT EXISTS idx_sales_orders_delivery_status ON sales_orders (delivery_status);

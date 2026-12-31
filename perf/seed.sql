-- Synthetic data shaped like real scaffolding records. No production values.
-- Reloaded before each check so the checks cannot interfere with one another.
TRUNCATE product_specifications, product_bill_of_quantity_relations, bill_of_quantities,
         work_order_product_issues, work_order_products, work_orders,
         sales_order_items, sales_orders, purchase_order_lines, purchase_orders,
         finished_goods, materials, employees, specifications, products
    RESTART IDENTITY CASCADE;

INSERT INTO products (name, product_code, category, default_unit_price, created_at)
SELECT 'Product ' || g, 'PC-' || g, 'scaffolding', 100 + g, now()
FROM generate_series(1, 500) g;

INSERT INTO bill_of_quantities (name, section_size, units, quantity, total_quantity_consumed, created_at)
SELECT 'Material ' || (g % 120), (g % 7)::float, 'kg', (1 + g % 9)::float,
       (1 + g % 9)::float * GREATEST((g % 7), 1), now()
FROM generate_series(1, 6000) g;

-- 12 BOQ lines per product
INSERT INTO product_bill_of_quantity_relations (product_id, bill_of_quantity_id)
SELECT p.id, b.id
FROM products p
JOIN LATERAL (
  SELECT id FROM bill_of_quantities ORDER BY ((id * 7 + p.id * 13) % 6000) LIMIT 12
) b ON TRUE;

-- Inventory rows whose names match the BOQ material names, with ample stock so
-- completion checks exercise the arithmetic rather than the shortfall branch.
INSERT INTO materials (name, length_weight_nos, unit, per_unit_cost)
SELECT 'Material ' || g, 1000000, 'kg', 10 FROM generate_series(0, 119) g;

INSERT INTO employees (name, employee_group, sort_order, active)
SELECT 'Emp ' || g, 'staff', g, true FROM generate_series(1, 20) g;

INSERT INTO specifications (name)
SELECT 'Spec ' || g FROM generate_series(1, 20) g;

-- One-time cleanup: fold category values that differ only by case/spelling into
-- a single canonical spelling.
--
--   products.category
--     'Discharge ROD'                -> 'Discharge Rod'
--     'Injaction Moulding Products'  -> 'Injection Moulding Products'   (typo fix)
--     'injection Moulding Products'  -> 'Injection Moulding Products'
--     'FINISHED GOODS'               -> 'Finished Goods'
--
--   finished_goods.product_category  (work_orders copies products.category here)
--     'Finished good' / 'Finished Good' / 'FINISHED GOODS' -> 'Finished Goods'
--
-- Both columns are free text, so this is a pure value rewrite: no rows are
-- merged or deleted and nothing references the category by value.

BEGIN;

UPDATE products
SET category = 'Discharge Rod', updated_at = now()
WHERE category <> 'Discharge Rod' AND LOWER(TRIM(category)) = 'discharge rod';

UPDATE products
SET category = 'Injection Moulding Products', updated_at = now()
WHERE category <> 'Injection Moulding Products'
  AND LOWER(TRIM(category)) IN ('injaction moulding products', 'injection moulding products');

UPDATE products
SET category = 'Finished Goods', updated_at = now()
WHERE category <> 'Finished Goods' AND LOWER(TRIM(category)) = 'finished goods';

UPDATE finished_goods
SET product_category = 'Finished Goods', updated_at = now()
WHERE product_category <> 'Finished Goods'
  AND LOWER(TRIM(product_category)) IN ('finished goods', 'finished good');

-- Generic guard: any remaining value that differs from another only by
-- surrounding whitespace collapses onto the trimmed form.
UPDATE products SET category = TRIM(category), updated_at = now()
WHERE category <> TRIM(category);
UPDATE finished_goods SET product_category = TRIM(product_category), updated_at = now()
WHERE product_category <> TRIM(product_category);

COMMIT;

-- Verify: no two values should now share a case-insensitive key.
SELECT 'products' AS tbl, LOWER(category) AS key, COUNT(DISTINCT category) AS variants
FROM products WHERE category IS NOT NULL GROUP BY 1, 2 HAVING COUNT(DISTINCT category) > 1
UNION ALL
SELECT 'finished_goods', LOWER(product_category), COUNT(DISTINCT product_category)
FROM finished_goods WHERE product_category IS NOT NULL GROUP BY 1, 2 HAVING COUNT(DISTINCT product_category) > 1;

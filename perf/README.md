# Local performance harness

Runs the write-heavy endpoints against a throwaway Postgres so query counts and
behaviour can be measured without touching production.

## Why it exists

The production database is a Supabase pooler in `ap-southeast-2`, and a single
round trip from here measures **~290 ms**. That makes the number of queries an
endpoint issues — not its CPU time — the thing that decides how slow it feels.
Several endpoints issued one query per line item, so their cost grew with the
size of the order.

## Running it

Needs Docker (OrbStack is fine) and the backend `.venv`.

```bash
./perf/run.sh          # start container, load schema + seed, run every check
./perf/run.sh check    # just re-run the checks
./perf/run.sh stop     # stop the container
./perf/run.sh clean    # delete it
```

The container listens on `127.0.0.1:55432` (`perf`/`perf`, database `erp`).

## Safety

Every check starts with:

```python
assert "127.0.0.1:55432" in os.environ.get("DATABASE_URL", "")
```

so it cannot run against production even if `DATABASE_URL` is set from `.env`.
The checks insert, update and delete freely, which is only safe because of that
guard — do not remove it.

## What the checks do

Each one pins a copy of the pre-batching implementation, runs it and the current
code against identical starting state, and compares the resulting rows, the
errors raised, and the number of queries issued. A check fails if the two differ.

| Check | Endpoint / function |
| --- | --- |
| `verify_materials` | `work_orders._compute_materials` |
| `verify_wo_products` | `work_orders._replace_wo_products` |
| `verify_completion` | work-order completion (material consumption + finished goods) |
| `verify_issue` | `POST /work-orders/{id}/issue-products` |
| `verify_so` | `POST /sales-orders` stock allocation (FIFO) |
| `verify_so_lines` | `PATCH /sales-orders/{id}` line handling |
| `verify_dispatch` | `POST /sales-orders/{id}/dispatch` |
| `verify_po` | `PATCH /purchase-orders/{id}/status` goods receipt |
| `verify_po_lines` | `POST`/`PATCH /purchase-orders` line handling |
| `verify_po_receive` | `POST /purchase-orders/{id}/receive` |
| `verify_products` | product create BOQ + specifications ordering |
| `verify_bulk_import` | `POST /products/bulk-upload` |
| `verify_attendance` | `attendance._apply_marks` |

## Schema

`run.sh` loads the **newest `ERP/backups/*/schema.sql`** — the real production
dump — and only falls back to `schema-local.sql` (a hand-reconstruction) if no
backup is present. Always prefer the backup: the reconstruction is missing 10
tables, all 75 indexes, the `trg_work_orders_updated_at` trigger, and several
`NOT NULL` / `UNIQUE` constraints. Checks passed against the reconstruction and
then **failed** against the real schema, because:

- `work_order_product_issues.product_name` is `NOT NULL`
- `specifications.name` is `UNIQUE`

Both were fixture bugs, but the real schema is what exposed them.

Don't rebuild this from `supabase/migrations` + `backend/migrations` — they do
**not** reproduce production. `002`, `003`, `006`, `008` and `014` fail on a
clean database, and `work_order_product_issues` appears in no migration at all.

`seed.sql` creates synthetic data (500 products, 6000 BOQ lines, 12 per product)
with no production values in it.

## Checks against real data

`realdata_*.py` run against a **restored backup** rather than synthetic data.
They are not part of `run.sh check`; restore first, then run them by hand.

```bash
# 1. Restore the full backup into its own container
docker run -d --name erp-proddata -e POSTGRES_PASSWORD=perf -e POSTGRES_USER=perf \
  -e POSTGRES_DB=erp -p 55434:5432 postgres:17
grep -vE '^\\(restrict|unrestrict)' ../backups/<stamp>/full.sql \
  | docker exec -i erp-proddata psql -U perf -d erp -q

# 2. Read-only: every work order's materials, old vs new
DATABASE_URL=postgresql+psycopg://perf:perf@127.0.0.1:55434/erp \
  .venv/bin/python perf/checks/realdata_materials.py

# 3. Write paths need two identical copies
docker exec -i erp-proddata psql -U perf -d postgres -c \
  'DROP DATABASE IF EXISTS erp_a; DROP DATABASE IF EXISTS erp_b;
   CREATE DATABASE erp_a TEMPLATE erp; CREATE DATABASE erp_b TEMPLATE erp;'
DATABASE_URL=postgresql+psycopg://perf:perf@127.0.0.1:55434/erp \
  .venv/bin/python perf/checks/realdata_completion.py   # re-clone before each
DATABASE_URL=postgresql+psycopg://perf:perf@127.0.0.1:55434/erp \
  .venv/bin/python perf/checks/realdata_dispatch.py
```

`realdata_completion` and `realdata_dispatch` run the old code on `erp_a` and the
new code on `erp_b`, then compare stock, rows and raised errors. **Re-clone both
databases before each one** — they mutate their copies.

> The restored container holds a full copy of production data. Remove it when
> you are done: `docker rm -f erp-proddata`

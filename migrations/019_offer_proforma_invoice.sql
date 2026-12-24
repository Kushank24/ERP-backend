-- Add Proforma Invoice metadata columns to offers so generated PIs are
-- remembered per offer and sequence numbers can auto-increment by financial year.
ALTER TABLE offers
    ADD COLUMN IF NOT EXISTS pi_number        TEXT,
    ADD COLUMN IF NOT EXISTS pi_date          DATE,
    ADD COLUMN IF NOT EXISTS pi_po_number     TEXT,
    ADD COLUMN IF NOT EXISTS pi_po_date       DATE,
    ADD COLUMN IF NOT EXISTS pi_dispatch_date DATE,
    ADD COLUMN IF NOT EXISTS pi_payment_terms TEXT,
    ADD COLUMN IF NOT EXISTS pi_generated_at  TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_offers_pi_number ON offers (pi_number) WHERE pi_number IS NOT NULL;

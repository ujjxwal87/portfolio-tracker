-- Actual charges (₹) a broker billed for this trade row: STT, stamp duty, exchange + SEBI fees,
-- GST, brokerage and — on a SELL — the DP charge for delivering the shares out. Filled from
-- broker statements (tools/dhan_charges.py for Dhan). NULL means "not known from a statement";
-- the app then estimates it from the broker's published rates. 0 is a real value (IPO allotment).
ALTER TABLE portfolio_tracker.trades ADD COLUMN IF NOT EXISTS charges NUMERIC(12,2);

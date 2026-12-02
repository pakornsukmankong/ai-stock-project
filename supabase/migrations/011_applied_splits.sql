-- Ledger of stock splits already applied to stored prices.
--
-- Prices saved on alerts (entry, take-profit target, 1/3/7-day prices) and on
-- armed BUY setups are in the share price of the day they were recorded. After a
-- split the live quotes are on a new scale (SNDK 8:1 on 2026-11-20: a $1,802
-- target became unreachable against ~$90 quotes), so the backend rescales every
-- row recorded before the split. This table makes that one-shot: a split is
-- claimed here BEFORE any row is touched, so it can never be applied twice
-- (twice would put targets 8x too low and fire false take-profits).
CREATE TABLE IF NOT EXISTS public.applied_splits (
    symbol      TEXT        NOT NULL,
    split_at    TIMESTAMPTZ NOT NULL,
    ratio       TEXT        NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (symbol, split_at)
);

-- Backend-only table (service role bypasses RLS); no client policies on purpose.
ALTER TABLE public.applied_splits ENABLE ROW LEVEL SECURITY;

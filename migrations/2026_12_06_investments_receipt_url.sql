-- Receipt / invoice attachment for investments (storage path in the
-- private `receipts` bucket; signed URLs are minted at read time).
alter table public.investments add column if not exists receipt_url text;

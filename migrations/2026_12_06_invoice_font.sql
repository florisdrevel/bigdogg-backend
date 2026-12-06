-- Per-user invoice/quote PDF font family (reportlab built-ins:
-- Helvetica, Times-Roman, Courier). Null falls back to Helvetica.

alter table public.user_profiles
  add column if not exists invoice_font text;

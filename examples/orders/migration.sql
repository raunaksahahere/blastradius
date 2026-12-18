-- Instant on its own: no rewrite, no scan. See what the lock queue makes of it.
ALTER TABLE orders ADD COLUMN note text;

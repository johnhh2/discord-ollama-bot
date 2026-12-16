-- 0096: the third property upgrade, the gamble (src/properties.py GAMBLE_*).
-- The rolled revenue change in percentage points of base revenue; NULL means
-- not bought. Unlike `upgraded` and `secured` it is cleared on every sale.
ALTER TABLE property_owners ADD COLUMN IF NOT EXISTS gamble_pct TINYINT NULL DEFAULT NULL;

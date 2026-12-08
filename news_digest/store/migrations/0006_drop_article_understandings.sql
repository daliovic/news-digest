-- The two-stage digest was removed (it saved no tokens, research 2026-12-08), so its note cache goes too.
DROP INDEX IF EXISTS article_understandings_created;
DROP TABLE IF EXISTS article_understandings;

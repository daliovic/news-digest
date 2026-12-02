-- The Preferences "Model" is gone (Settings redesign, the owner 2026-12-01): the default model of a run is
-- `[text] model` in config, and the Run page offers `[text] models` for one run. The saved value is removed.
DELETE FROM prefs WHERE key = 'model';

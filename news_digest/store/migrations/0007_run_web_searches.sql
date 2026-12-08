-- Web search for the digest (spec section 11): the searches of a run, like its tokens and cost.
ALTER TABLE runs ADD COLUMN web_searches INTEGER;

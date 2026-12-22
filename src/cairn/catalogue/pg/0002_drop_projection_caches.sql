-- Drop the two projection caches. Graphiti, their only user, was removed in
-- v3.0.0; the tables stayed in the baseline, unused, for this first step.
-- Their rows were cached provider output, not custody, and neither table
-- owns a sequence.

DROP TABLE cairn.projection_extraction_cache;
DROP TABLE cairn.projection_embedding_cache;

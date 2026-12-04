# Boundary notes

An empty question is invalid and must be rejected by the query API validation layer.

The top_k query parameter must stay between 1 and 5 inclusive for public clients.

Long questions that repeat filler words without matching tokens should not invent citations.

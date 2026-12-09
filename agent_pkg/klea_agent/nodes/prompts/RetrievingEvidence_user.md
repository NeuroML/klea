Decide the evidence lookup for the planned step below.

## Step

{step_block}

The step block gives the routed step's number, its summary and its success
criteria. Treat the summary as the intent and the success criteria as the
observable check the retrieval must support. When a previous lookup for this
step was already made, the step block notes the attempts spent so far: use
that note to reformulate the query instead of repeating a failed one
unchanged.

## Catalogue domains

{domains_block}

Each entry is one configured domain and its description. Choose exactly one of
these names for `domain`, copied byte for byte, or set `evidence_required` to
`false` when no catalogue domain is listed.

Return the decision as structured output.

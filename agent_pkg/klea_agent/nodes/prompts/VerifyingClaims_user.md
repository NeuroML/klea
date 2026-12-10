Verify the claims of the planned steps below and record one verdict per claim.

## Steps

{step_block}

The step block lists every step this call covers: each step's number, its
summary, its success criteria and its kind. A record's `step_number` is the
number of the step whose output makes the claim, and every listed step must
receive at least one record. Treat each step's success criteria as the check
that step's claims must meet.

{evidence_block}

{step_output_block}

Both blocks above are grouped per step: the evidence retrieved for each step,
and each step's own recorded output. A listed step with no evidence or no
output is not an error; it simply has nothing of that kind, so judge its claims
from what the step actually states.

## Retrieval domain

{domain_line}

This gives one catalogue domain per listed step: the domain that step's lookup
was confined to. A store claim's `source.domain` must repeat its own step's
domain byte for byte, and its `source.file_name` must be one of the documents
listed for that step. When a step reads `(none)` no domain was approved for
that step, so none of its claims can rest on a store document: record that
step's `store` claims as `unverified` and say why, or use the origin that
actually applies.

Return the claim records as structured output.

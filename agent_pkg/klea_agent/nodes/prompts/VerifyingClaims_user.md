Verify the claims of the planned step below and record one verdict per claim.

## Step

{step_block}

The step block gives the routed step's number, its summary, its success
criteria and its kind. Use the number it gives for `step_number` on every
record you return, and treat the success criteria as the check the claims must
meet.

{evidence_block}

{step_output_block}

## Retrieval domain

{domain_line}

This is the single catalogue domain the step's lookup was confined to. A store
claim's `source.domain` must repeat it byte for byte, and every store claim's
`source.file_name` must be one of the documents listed above. When it reads
`(none)` no domain was approved, so no claim of this step can rest on a store
document: record `store` claims as `unverified` and say why, or use the origin
that actually applies.

Return the claim records as structured output.

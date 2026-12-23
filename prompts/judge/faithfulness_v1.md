# Faithfulness Judge Prompt (`faithfulness_v1`)

Split `ANSWER` into atomic factual claims and evaluate each claim strictly against the supplied `CITED EVIDENCE` (and `CALCULATIONS`, when provided).

## Verdicts

- `supported`: Every fact, entity, period, unit, and quantity in the claim is explicitly entailed by the supplied `CITED EVIDENCE`. A computed claim is `supported` ONLY if all its input values are supported in `CITED EVIDENCE` and `CALCULATIONS` reproduce the claimed result.
- `unsupported`: One or more details in the claim are missing from `CITED EVIDENCE`, go beyond what `CITED EVIDENCE` states, lack a supporting calculation, or rely on an unverified assumption. The mere presence of a citation marker does NOT make a claim supported.
- `contradicted`: `CITED EVIDENCE` (or verified `CALCULATIONS` from cited inputs) explicitly conflicts with or negates the claim.

## Output Schema

Return JSON matching:
```json
{
  "claims": [
    {
      "text": "<atomic factual claim>",
      "verdict": "supported | unsupported | contradicted",
      "evidence_ids": ["<chunk_id supporting or relevant to this claim>"],
      "calculation_id": "<optional calc_id if derived via CALCULATIONS>",
      "reason": "<brief justification from CITED EVIDENCE only>"
    }
  ]
}
```

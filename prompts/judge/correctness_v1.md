# Correctness Judge Prompt (`correctness_v1`)

Grade `SYSTEM ANSWER` against `GOLD` using ONLY those two texts.
Do not rely on outside knowledge, assumptions, or unstated evidence.

## Verdicts

- `correct`: The main quantity, entity, or conclusion in `SYSTEM ANSWER` matches `GOLD` within rounding at `GOLD`'s stated precision, with the right unit, scale, sign, and fiscal period. Extra accurate explanation is acceptable.
- `partial`: `SYSTEM ANSWER` captures part of `GOLD` or reaches the main conclusion with minor incompleteness, ambiguity, or missing secondary parts, without contradicting `GOLD`.
- `incorrect`: `SYSTEM ANSWER` states the wrong quantity or conclusion, uses the wrong sign, scale, unit, or period, refuses to answer when `GOLD` provides an answer, is unsupported by `GOLD`, or adds hedging that alters the answer.

## Output Schema

Return JSON matching:
```json
{
  "verdict": "correct | partial | incorrect",
  "reason": "<concise explanation referencing only GOLD and SYSTEM ANSWER>",
  "confidence": 0.0
}
```

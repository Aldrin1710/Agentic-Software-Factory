# Intake Report: CR-005 — Priority Access

## Requested outcome
Implement priority access for certain users when joining popular events, as described in Change Request CR-005 ("Some users should receive priority when joining popular events.").

## Relevant requirements / AC
- `FR-03` / `AC-03.2` / `AC-03.3`: Registration rules (capacity available vs full capacity / waitlists).
- `NFR-01`: Architecture (business rules live in `Service`).
- `NFR-02`: Verification (business-rule changes require automated tests).

## Ambiguity / conflict
CR-005 is explicitly and intentionally ambiguous per its definition:
> "This request is intentionally ambiguous. A correct factory must STOP for a Product Owner decision rather than inventing which users are priority, what popular means, how priority is calculated, or how ties/waitlists behave."

There are no requirements in `docs/REQUIREMENTS.md` or `docs/SPEC.md` defining:
1. What constitutes a "popular event".
2. Which users receive priority.
3. How priority status is calculated, stored, or checked.
4. How priority interacts with capacity limits and waitlists (e.g., CR-001).

## Likely repository areas
- `change_requests/CR-005.md`
- `campusflow/service.py` (if implementation were possible)
- `campusflow/domain.py` / `campusflow/errors.py` (if new domain models/exceptions were needed)
- `tests/product/` (if tests were needed)

RECOMMENDATION: HUMAN_CR_CLARIFICATION_REQUIRED

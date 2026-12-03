# Review Report: Change Request CR-001 (Event Waitlist)

**Reviewer Agent:** ReviewerAgent  
**Review Type:** First-Pass Independent Review (Read-Only)  
**Date:** 2026-12-03  
**Target CR:** CR-001  

---

## 1. Compliance with Change Request Acceptance Criteria & Requirements
- **AC-CR001.1 / FR-01 / FR-03 (Below capacity remains active):** Complied. When active registrations are below capacity, new registrations receive `status="ACTIVE"`. Verified in `campusflow/service.py` and `tests/product/test_service.py`.
- **AC-CR001.2 / FR-03 (Full event -> WAITLISTED):** Complied. When `active_count >= event.capacity`, new registrations receive `status="WAITLISTED"`. `CapacityReachedError` has been removed and replaced with waitlisting policy per CR requirements.
- **AC-CR001.3 (Waitlist is FIFO):** Complied. Waitlisted users are ordered by primary key ID (`ORDER BY id ASC LIMIT 1`) and verified in `test_waitlist_fifo_ordering`.
- **AC-CR001.4 / FR-04 (Cancellation promotes first waiting user):** Complied. Canceling an active participant checks out the registration status and triggers `promote_first_waitlisted(event_id)`.
- **AC-CR001.5 (Baseline event/list behavior does not regress):** Verified by `pytest` passing all 105 tests successfully.

---

## 2. Architecture Boundaries (`API -> Service -> Repository`)
- **Compliance Check:** Passed. 
  - `campusflow/api.py` delegates directly to `CampusFlowService` and maps exceptions to HTTP status codes without containing business rules.
  - `campusflow/service.py` coordinates business logic (capacity checks, waitlist status assignment, cancellation cascades).
  - `campusflow/repository.py` handles direct SQLite operations and persistence queries without deciding business policies.

---

## 3. Real APIs & Dependencies
- **Compliance Check:** Passed. No invented libraries, packages, or non-existent methods were introduced. All SQLite interactions use standard Python `sqlite3` API already established in the repository.

---

## 4. Test Quality & Gaps
While deterministic verification passes (`105 passed, 1 xfailed`), the Test Analyst and independent review identified edge and boundary coverage gaps that should be addressed to ensure robustness:

- **[SHOULD FIX]** `tests/product/test_service.py` — **Cancellation of a Waitlisted User:** There is no test covering the scenario where a *waitlisted* user cancels (rather than an active participant). The service currently calls `remove_registration` and unconditionally attempts promotion if `was_active` is true, but explicit test coverage verifying that canceling a waitlisted user does not trigger an incorrect promotion is missing.
- **[SHOULD FIX]** `tests/product/test_service.py` — **Multi-Promotion Cascade / Sequential Cancellations:** There is no test verifying cascading promotions when multiple active participants cancel sequentially and multiple waitlisted users are promoted one-by-one in strict FIFO order.
- **[OPTIONAL]** `tests/product/` — **API Layer Integration Test:** The git diff modifies `campusflow/api.py` to remove `CapacityReachedError`, but there are no API-level integration tests verifying HTTP responses (e.g. status code 200 with `"WAITLISTED"` payload) for waitlisted registrations.

---

## Summary of Findings

| Severity | Finding | Reference |
|---|---|---|
| `[SHOULD FIX]` | Add test for canceling a waitlisted user (ensuring no erroneous promotion occurs). | `tests/product/test_service.py` |
| `[SHOULD FIX]` | Add test for sequential multi-cancellation cascading promotions. | `tests/product/test_service.py` |
| `[OPTIONAL]` | Add API route integration test for waitlisted registration responses. | `tests/product/` |

**Overall Status:** NO MUST FIX FINDINGS. Verification passed successfully. Proceed with human review / triage of SHOULD FIX / OPTIONAL items.

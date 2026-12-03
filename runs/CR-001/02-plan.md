# Scoped Implementation Plan — CR-001: Event Waitlist

## 1. Scope and Affected Requirements / AC
- **FR-03 (Registration)** & **CR-001 override**: When an event reaches capacity, new registrations must enter a waitlist (FIFO ordering) instead of being rejected with `CapacityReachedError`.
- **AC-CR001.1**: Events below capacity remain active (standard registrations).
- **AC-CR001.2**: Full events place new registrations into a `WAITLISTED` status (or equivalent waitlist state/object/representation).
- **AC-CR001.3**: The waitlist follows strict FIFO (First-In, First-Out) ordering.
- **AC-CR001.4**: Cancellation of an active registration promotes the first waiting user from the waitlist to active.
- **AC-CR001.5**: Baseline event and list behavior does not regress.
- **NFR-01**: Business rules reside in the Service layer (`campusflow/service.py`).
- **NFR-02**: Automated tests added in `tests/product/`.

---

## 2. Likely Files & Architecture Constraints (`API -> Service -> Repository`)
- **`campusflow/domain.py`** / **`campusflow/errors.py`** (if needed):
  - Enhance `Registration` or introduce status/waitlist representation (e.g. `status: str` or `is_waitlisted: bool` or separate table / state attributes) while preserving backward compatibility for baseline methods (`Registration(event_id, user_id)`).
  - Note: `CapacityReachedError` is replaced by waitlisting upon capacity exhaustion, but ensure exception/error definitions remain intact if referenced elsewhere.
- **`campusflow/repository.py`**:
  - Update schema or add persistence logic to support waitlist storage and FIFO ordering (e.g., storing a `status` field or separate table/ordering for active vs waitlisted registrations, or timestamp/auto-increment ID ordering in `registrations`).
  - Add query methods for counting active registrations vs waitlisted registrations, getting the oldest waitlisted user (FIFO), and updating registration status from `WAITLISTED` to `ACTIVE` (or removing and re-adding / updating).
- **`campusflow/service.py`**:
  - In `register(...)`: Check if active registrations count `< event.capacity`. If yes, register as active; if full, add to waitlist (FIFO).
  - In `cancel(...)`: When an active registration is cancelled, if there are users on the waitlist for that event, promote the first waiting user (FIFO order) to active registration.
- **`campusflow/api.py`**:
  - Map response/DTO representations if registration responses or event details return status/waitlist info.
- **`tests/product/test_service.py`**:
  - Add comprehensive deterministic tests covering:
    1. Below capacity registration (active).
    2. Full event placing registration into `WAITLISTED` status.
    3. Strict FIFO ordering of the waitlist.
    4. Cancellation of active registration automatically promoting the first waiting user.
    5. Non-regression of baseline event creation, discovery, and basic cancellation.

---

## 3. Security Considerations, Test Plan, and Verification Commands

### Security Considerations
- Ensure no SQL injection vectors when querying/updating waitlist tables/states (use parameterized SQL queries via sqlite3).
- Maintain least privilege: repository handles persistence, service handles business logic, API handles transport/routing. No external database or network dependency.

### Test Plan
- Add new test functions in `tests/product/test_service.py` (or new test file under `tests/product/`):
  - `test_register_waitlists_when_full`
  - `test_waitlist_fifo_ordering`
  - `test_cancel_promotes_first_waiting_user`
  - `test_baseline_regression_suite`

### Verification Commands
```bash
uv run pytest
uv run ruff check campusflow tests
uv run python scripts/verify_repo.py
```

---

## 4. Assumptions / Open Questions
- **Assumption 1**: Registration model representation can include status (`ACTIVE` vs `WAITLISTED`) or `is_waitlisted` attribute while keeping existing positional/keyword initialization working for existing tests.
- **Assumption 2**: Promotion moves the earliest waitlisted registration (lowest ID or timestamp) into active status upon cancellation of any active registration.

# Implementation Plan: CR-005 — Priority Access

## Scope and Affected Requirements / AC
- **Change Request**: CR-005 ("Some users should receive priority when joining popular events.")
- **Product Owner Clarified Policy**:
  1. **Eligibility**: Server-side `priority_user_ids` set in `CampusFlowService` (default empty / configurable collection/set of user IDs).
  2. **Trigger**: "Popular" means any event at full capacity with waitlisted users.
  3. **Workflow**: Priority applies only to waitlist promotion on cancellation and never bumps already ACTIVE users.
  4. **Algorithm**: Promote priority waitlisted users before non-priority waitlisted users.
  5. **Determinism**: Ties within priority and within non-priority are broken strictly by FIFO arrival order (`id ASC`).
  6. **Security**: Priority is assigned strictly server-side (never trust client-supplied priority headers or body flags).
- **Affected Requirements / AC**:
  - `FR-03` / `AC-03.2` / `AC-03.3` (Registration rules, waitlists, and promotion on cancellation).
  - `NFR-01` (Architecture: business rules live in `Service`).
  - `NFR-02` (Verification: business-rule changes require automated tests).
  - `NFR-03` (Security: no client-supplied priority trust).

## Likely Files and Architecture Constraints (`API -> Service -> Repository`)
1. **`campusflow/domain.py` / `campusflow/errors.py`** (if data model or domain exception adjustments are needed for registrations/waitlists).
2. **`campusflow/repository.py`** (`SQLiteCampusFlowRepository`): Ensure repository methods support querying waitlisted registrations ordered by arrival (`id ASC`) or filtering accordingly.
3. **`campusflow/service.py`** (`CampusFlowService`):
   - Add/manage `priority_user_ids` (default empty set/list).
   - Implement priority promotion logic during cancellation (`cancel_registration` or equivalent cancellation handling) where a vacancy on a popular/full event promotes the highest-priority waitlisted user (falling back to FIFO `id ASC` for ties among priority users, and promoting priority before non-priority waitlisted users).
   - Enforce that client input never dictates priority status (`NFR-03`).
4. **`campusflow/api.py`** (FastAPI adapter):
   - Ensure routes do not accept client-supplied priority flags or headers. Map any cancellation/promotion results appropriately.
5. **`tests/product/`**:
   - Add comprehensive tests in `tests/product/test_service.py` covering:
     - Priority user promotion over non-priority waitlisted users on cancellation of an event at full capacity.
     - FIFO tie-breaking (`id ASC`) within priority users and within non-priority users.
     - Active users are never bumped by priority waitlisted users.
     - Rejection of client-supplied priority headers/body flags.

## Security Considerations
- **Server-Side Authority (`NFR-03`)**: Priority status must be maintained strictly within `CampusFlowService` / server-side configuration. Client-supplied headers, query parameters, or request body fields attempting to assert priority must be completely ignored.
- **Data Integrity**: Ensure database transactions and repository operations maintain correct deterministic order (`id ASC`).

## Test Plan and Verification Commands
- **Unit & Integration Tests**: Add new test functions in `tests/product/` covering all aspects of the Product Owner clarification policy for priority access and waitlist promotion.
- **Verification Commands**:
  - Run linting and test suite:
    ```bash
    uv run python scripts/verify_repo.py
    ```
    or directly:
    ```bash
    uv run pytest
    uv run ruff check .
    ```

## Assumptions / Open Questions
- Assumptions: The waitlist mechanism established in CR-001 (or existing registration/waitlist structures in `service.py` and `repository.py`) handles registrations and waitlists. Priority promotion applies specifically when a cancellation occurs on an event that reached full capacity with waitlisted users, promoting priority waitlisted users ahead of non-priority ones in FIFO order.

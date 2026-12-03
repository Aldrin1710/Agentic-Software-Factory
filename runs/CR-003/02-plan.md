# Implementation Plan: CR-003 — Duplicate Registration Bug

## Scope and Affected Requirements / AC
- **Scope
**: Prevent a user from registering more than once for the same event, fulfilling `FR-03` / `SPEC.md` / `CR-003`.
- **Affected Requirements & Acceptance Criteria**:
  - `FR-03`: User registration logic.
  - `AC-CR003.1`: First registration succeeds.
  - `AC-CR003.2`: Duplicate registration is rejected clearly (raises a duplicate registration exception or existing appropriate exception mapped to API/service).
  - `AC-CR003.3`: Different users can still register.
  - `AC-CR003.4`: Regression test demonstrates the defect is fixed.
  - `NFR-01`: Business rules live in `CampusFlowService`.
  - `NFR-02`: Business-rule changes require automated tests.

## Likely Files and Architecture Constraints (`API -> Service -> Repository`)
1. **Domain / Errors (`campusflow/errors.py` or `campusflow/domain.py`)**:
   - Check if a specific domain exception for duplicate registrations (e.g., `DuplicateRegistrationError`) exists or needs to be introduced.
2. **Repository (`campusflow/repository.py`)**:
   - Provide a method or query helper to check whether a given user (`user_id`) is already registered for a given event (`event_id`).
3. **Service (`campusflow/service.py`)**:
   - Implement the duplicate registration check within `CampusFlowService.register_for_event(...)` before creating a registration, raising the appropriate domain error if a registration already exists for that user and event (`NFR-01`).
4. **API (`campusflow/api.py`)**:
   - Map any new domain exception to an appropriate HTTP status code (e.g., `400 Bad Request` or `409 Conflict`) if required by the error mapping pattern.
5. **Tests (`tests/product/`)**:
   - Add/update unit and regression tests in `tests/product/` (e.g., `test_service.py` and/or `test_known_gaps.py`) verifying AC-CR003.1 through AC-CR003.4.

## Security Considerations, Test Plan, and Verification Commands
- **Security Considerations**:
  - Ensure user input (`user_id`, `event_id`) is handled safely via parameterized repository queries (inherent in SQLAlchemy / sqlite repository implementation).
  - No secrets or credentials involved.
- **Test Plan**:
  - Test 1: User registers for an event once -> succeeds (`AC-CR003.1`).
  - Test 2: Same user attempts to register for the same event a second time -> rejected with duplicate exception (`AC-CR003.2`, `AC-CR003.4`).
  - Test 3: Different users register for the same event -> both succeed (`AC-CR003.3`).
- **Verification Commands**:
  - `uv run pytest`
  - `uv run python scripts/verify_repo.py`

## Assumptions / Open Questions
- **Assumptions**: 
  - A duplicate registration should raise a dedicated domain exception (e.g., `DuplicateRegistrationError` or similar) consistent with how `EventNotFoundError` and `CapacityReachedError` are implemented.
  - The API layer maps this exception to an HTTP response code (e.g. 400 or 409).

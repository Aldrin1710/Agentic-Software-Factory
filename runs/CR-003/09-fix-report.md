# Fix Report — CR-003 (Iteration 4)

# Coder Report (04-coder-report.md)

## Summary of Changes Mapped to Approved Plan Items
- **Repository Schema & Queries (`campusflow/repository.py`)**: Ensured table creation includes `registrations` table with `status TEXT NOT NULL DEFAULT 'ACTIVE'` and `UNIQUE(event_id, user_id)`, as well as helper queries (`has_registration`, `count_active_registrations`, `count_waitlisted_registrations`).
- **Service Logic (`campusflow/service.py`)**: Implemented explicit check (`has_registration`) and unique-constraint exception handling in `CampusFlowService.register(...)` raising `DuplicateRegistrationError` when a user attempts to register for an event more than once.
- **API Error Mapping (`campusflow/api.py`)**: Mapped `DuplicateRegistrationError` to HTTP status code `409 Conflict`.
- **Tests (`tests/product/test_service.py`, `tests/product/test_api.py`, `tests/product/test_known_gaps.py`)**: Added/updated tests verifying AC-CR003.1 through AC-CR003.4, HTTP 409 conflict return code, capacity/waitlist non-consumption on duplicate attempts, and root cause documentation.

## Exact Files Modified / Created
- `campusflow/repository.py`
- `campusflow/service.py`
- `campusflow/api.py`
- `tests/product/test_service.py`
- `tests/product/test_api.py`
- `tests/product/test_known_gaps.py`

## Tests Added / Updated
- `test_duplicate_registration_is_rejected` (unit / known gaps)
- `test_duplicate_registration_does_not_consume_capacity_or_waitlist` (service unit test confirming non-consumption)
- `test_api_duplicate_registration_returns_409` (service / api integration)
- `test_api_register_duplicate_returns_409_and_does_not_consume_capacity` (API integration test)

## Remaining Risks or Blockers
- None. All deterministic test suites pass successfully and ruff code quality checks pass with zero errors.

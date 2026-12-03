# Scope and affected requirements/AC
- **Scope**: Implement event modification authorization rules for CR-002.
- **Affected requirements/AC**:
  - `AC-CR002.1`: Owner can modify own event.
  - `AC-CR002.2`: Administrator can modify any event.
  - `AC-CR002.3`: Another normal user receives clear authorization failure.
  - `AC-CR002.4`: Authorization is enforced in Service, not only API.
  - `NFR-01`: Business rules live in Service (`API -> Service -> Repository`).
  - `NFR-02`: Business-rule changes require automated tests.

# Likely files and architecture constraints (API -> Service -> Repository)
- `campusflow/errors.py`: Add a domain authorization exception (e.g., `UnauthorizedError` or `AuthorizationError`) if not already present.
- `campusflow/service.py`: Implement the event modification method / logic with authorization checks ensuring only the event owner (`owner_id`) or an administrator can modify an event.
- `campusflow/api.py`: Expose the event modification endpoint, passing caller context/roles and mapping domain authorization errors to appropriate HTTP responses (e.g., 403 Forbidden).
- `tests/product/test_service.py` (and/or API tests): Add comprehensive unit and integration tests covering owner modification, administrator modification, normal user authorization failure, and service-layer enforcement.

# Security considerations, test plan, and verification commands
- **Security considerations**: Ensure strict role and ownership verification at the Service layer (NFR-01) to prevent privilege escalation or unauthorized event tampering by normal users (AC-CR002.3). Keep secrets out of code (NFR-03).
- **Test plan**:
  1. Test that an event owner can successfully modify their own event.
  2. Test that an administrator user can modify any event (even if not the owner).
  3. Test that a normal (non-owner, non-admin) user attempting to modify an event raises a clear authorization failure at the service layer and returns a 403 status via the API.
  4. Run existing tests to ensure no regressions.
- **Verification commands**:
  - `uv run pytest`
  - `uv run python scripts/verify_repo.py`

# Assumptions / open questions
- **Assumptions**: 
  - User identity and role information (such as user ID and whether the user is an administrator or owner) are passed into the service layer method (e.g., via arguments or request context/parameters).
  - "Clear authorization failure" maps to a domain exception in the Service layer and an HTTP 403 response in the API layer.

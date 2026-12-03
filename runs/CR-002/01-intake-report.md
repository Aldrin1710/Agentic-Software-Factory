# Intake Report: CR-002 — Event Modification Authorization

### Requested outcome
Enforce authorization rules for modifying events such that only the event owner or an administrator can modify an event, with clear authorization failures returned when unauthorized, and enforcement occurring in the Service layer (not just the API layer).

### Relevant requirements / AC
- **CR-002 AC-CR002.1**: Owner can modify own event.
- **CR-002 AC-CR002.2**: Administrator can modify any event.
- **CR-002 AC-CR002.3**: Another normal user receives clear authorization failure.
- **CR-002 AC-CR002.4**: Authorization is enforced in Service, not only API.
- **NFR-01 (Architecture)**: Business rules live in Service. Dependency direction: `API -> Service -> Repository`.
- **NFR-02 (Verification)**: Business-rule changes require automated tests.

### Ambiguity / conflict
- None. The change request is specific and clear about roles (owner, administrator, normal user), enforcement location (Service layer), and error response (clear authorization failure).

### Likely repository areas
- `campusflow/service.py` (Service business logic and authorization check)
- `campusflow/errors.py` (Domain exceptions for authorization failure, if needed)
- `campusflow/api.py` (API routing / exception mapping)
- `tests/product/` (Automated unit/integration tests for event modification authorization)

RECOMMENDATION: PROCEED

# Intake Report: CR-003

- **Requested outcome**: Prevent a user from registering more than once for the same event (fixing the duplicate registration bug noted in SPEC.md and tested via CR-003).
- **Relevant requirements / AC**:
  - `FR-03` (Registration): User registration logic.
  - `SPEC.md` ("Known starter gap: duplicate registration is not prevented. CR-003 addresses it.")
  - `AC-CR003.1`: First registration succeeds.
  - `AC-CR003.2`: Duplicate registration is rejected clearly (raises a duplicate/appropriate exception mapped to API/service).
  - `AC-CR003.3`: Different users can still register.
  - `AC-CR003.4`: Regression test demonstrates the defect is fixed.
  - `NFR-01`: Business rules live in `CampusFlowService`.
  - `NFR-02`: Business-rule changes require automated tests.
- **Ambiguity / conflict**: None. The requirement and specification explicitly identify duplicate registration as a known gap to be fixed by CR-003.
- **Likely repository areas**:
  - `campusflow/service.py` (business logic for checking existing registrations)
  - `campusflow/errors.py` (domain error if a new exception is required, or check existing error mappings)
  - `campusflow/repository.py` / `campusflow/domain.py` (if duplicate checks require repository queries or domain methods)
  - `campusflow/api.py` (error mapping if a new exception is introduced)
  - `tests/product/` (regression and unit tests for duplicate registration)
- **Final standalone line**: `RECOMMENDATION: PROCEED`

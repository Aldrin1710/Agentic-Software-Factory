# Intake Report — CR-004

## Requested outcome
Enable an organizer to export active event registrations as a CSV format, including handling unknown events, formatting headers and active registration rows, correctly escaping CSV fields, and providing automated tests.

## Relevant requirements / AC
- **CR-004 Acceptance Criteria:**
  - `AC-CR004.1`: unknown event is rejected.
  - `AC-CR004.2`: header + one row per active registration.
  - `AC-CR004.3`: fields are correctly CSV-escaped.
  - `AC-CR004.4`: automated tests exist.
- **General Architecture Requirements (NFR-01, NFR-02):**
  - Business rules live in Service (`API -> Service -> Repository`).
  - Business-rule changes require automated tests.

## Ambiguity / conflict
- None. The criteria are precise and well-defined regarding CSV export functionality, error handling for unknown events, escaping, and testing.

## Likely repository areas
- `campusflow/service.py` (Business logic for exporting registrations / retrieving active registrations)
- `campusflow/repository.py` / `campusflow/domain.py` / `campusflow/errors.py` (Data access or domain exception mappings if required)
- `campusflow/api.py` (HTTP endpoint exposing the CSV export functionality)
- `tests/product/` (Automated tests verifying CSV export, escaping, and error handling)

RECOMMENDATION: PROCEED

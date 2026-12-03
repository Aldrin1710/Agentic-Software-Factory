# Implementation Plan — CR-004: Registration CSV Export

## Scope and Affected Requirements / AC
- **CR-004 Acceptance Criteria:**
  - `AC-CR004.1`: Unknown event is rejected (raises `EventNotFoundError`).
  - `AC-CR004.2`: Header + one row per active registration.
  - `AC-CR004.3`: Fields are correctly CSV-escaped (handling quotes, commas, newlines per RFC 4180 / Python `csv` module).
  - `AC-CR004.4`: Automated tests exist in `tests/product/`.
- **Architecture & General Rules (NFR-01, NFR-02):**
  - Business rules and coordination live in `CampusFlowService` (`API -> Service -> Repository`).
  - Business-rule changes require automated tests.

## Likely Files and Architecture Constraints (`API -> Service -> Repository`)
1. **`campusflow/errors.py` / `campusflow/domain.py`**:
   - Ensure `EventNotFoundError` exists and is raised/mapped correctly (already used in registration/cancellation specs).
2. **`campusflow/repository.py` / `campusflow/service.py`**:
   - Add service method (e.g., `export_event_registrations(event_id)` or equivalent) to validate event existence, retrieve active registrations for the event, and format/generate the CSV string or stream.
   - Repository should support retrieving event details and active registrations for an event ID.
3. **`campusflow/api.py`**:
   - Add a FastAPI endpoint (e.g., `GET /events/{event_id}/registrations/csv` or similar depending on existing API patterns) that calls `CampusFlowService`, catches `EventNotFoundError` to return a `404 Not Found` HTTP response, and returns the CSV output with appropriate media type (`text/csv`).
4. **`tests/product/`**:
   - Add test cases in `tests/product/test_service.py` (and/or API tests) covering unknown event rejection, correct CSV headers and registration rows, and proper escaping of special characters in CSV fields.

## Security Considerations
- Ensure input parameters (`event_id`) are properly typed and validated.
- Ensure no sensitive PII or secrets are logged or exposed beyond what event registration export requires.
- Output uses standard library `csv` writer (or equivalent built-in facilities) to guarantee correct RFC 4180 escaping and prevent injection / formatting vulnerabilities.

## Test Plan and Verification Commands
- **Test Plan:**
  1. Test exporting registrations for a valid event with active registrations verifies correct CSV header and row structure (`AC-CR004.2`).
  2. Test exporting registrations for a non-existent event ID verifies rejection with `EventNotFoundError` / `404` (`AC-CR004.1`).
  3. Test registration fields containing commas, quotes, and newlines are correctly escaped in the CSV output (`AC-CR004.3`).
  4. Run full test suite to ensure no regressions.
- **Verification Commands:**
  ```bash
  uv run python scripts/verify_repo.py
  ```
  *(which runs `pytest` and `ruff` checks)*

## Assumptions / Open Questions
- **Assumptions:** 
  - Active registrations refer to non-cancelled registrations present in the registrations table for the specified event.
  - CSV output format should include standard headers (e.g., registration ID, event ID, user ID or equivalent fields present in `Registration` entities) and one row per active registration.
  - Standard Python `csv` module (`csv.writer` / `io.StringIO`) will be used to handle CSV generation and escaping.

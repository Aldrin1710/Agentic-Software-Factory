# Fix Report — CR-004 (Iteration 4)

# 04-coder-report.md

## Summary of Changes Mapped to Approved Plan Items
- **[SEC-002]**: Made `caller_id` required (no longer optional with `None` default) in `CampusFlowService.export_event_registrations_csv` and `x_user_id` required via `Header(..., alias="X-User-ID")` in `GET /events/{event_id}/registrations/csv` (matching `PATCH /events/{event_id}`).
- **Tests Added/Updated**:
  - Updated existing service and API tests to pass `caller_id` / `X-User-ID`.
  - Added regression test `test_export_event_registrations_csv_missing_caller_id_raises_type_error` in `tests/product/test_service.py`.
  - Added regression test `test_api_export_registrations_csv_missing_x_user_id_returns_422` in `tests/product/test_api.py`.

## Exact Files Modified/Created
- `campusflow/service.py`
- `campusflow/api.py`
- `tests/product/test_service.py`
- `tests/product/test_api.py`

## Tests Added/Updated
- `test_export_event_registrations_csv_missing_caller_id_raises_type_error`
- `test_api_export_registrations_csv_missing_x_user_id_returns_422`

## Remaining Risks or Blockers
- None. All verification checks and test suites pass successfully.

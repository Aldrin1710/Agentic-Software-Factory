I have successfully implemented the approved plan for CR-004 (Registration CSV Export) and addressed all linter and test requirements under `campusflow/` and `tests/product/`.

### Summary of Changes Mapped to Approved Plan Items
- **`AC-CR004.1` (Unknown event rejected)**: Implemented in `CampusFlowService.export_event_registrations_csv` and `export_registrations_csv` API endpoint, raising `EventNotFoundError` and returning `404 Not Found`.
- **`AC-CR004.2` (Header + one row per active registration)**: Implemented via repository query `list_active_registrations` filtering by `status = 'ACTIVE'`, formatting with standard headers (`event_id,user_id,status`).
- **`AC-CR004.3` (CSV escaping)**: Handled robustly using Python's built-in `csv` module and `io.StringIO`.
- **`AC-CR004.4` (Automated tests exist)**: Added comprehensive test coverage in `tests/product/test_service.py`.
- **Linter Compliance**: Wrapped long SQL statements in `campusflow/repository.py` to satisfy Ruff line length rules (`E501`).

### Exact Files Modified / Created
- `campusflow/repository.py` (Modified)
- `campusflow/service.py` (Modified)
- `campusflow/api.py` (Modified)
- `tests/product/test_service.py` (Modified)
- `tests/product/test_coder_report.md` (Created product-test report artifact)

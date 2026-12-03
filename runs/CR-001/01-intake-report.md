# Intake Report — CR-001

## Requested outcome
Implement an event waitlist feature for CampusFlow such that when an event reaches capacity, new registrations enter a waitlist (with FIFO ordering) instead of being rejected. When an active participant cancels their registration, the first waiting user on the waitlist is automatically promoted to active. Ensure baseline event and list behavior does not regress, business rules reside in the Service layer, and deterministic tests are added.

## Relevant requirements / AC
- **FR-03 (Registration)** & **CR-001 override**: Full capacity transitions from rejecting registrations to waitlisting them.
- **AC-CR001.1**: Events below capacity remain active.
- **AC-CR001.2**: Full events place new registrations into a `WAITLISTED` status (or equivalent waitlist state).
- **AC-CR001.3**: The waitlist follows strict FIFO (First-In, First-Out) ordering.
- **AC-CR001.4**: Cancellation of an active registration promotes the first waiting user.
- **AC-CR001.5**: Baseline event and list behavior does not regress.
- **NFR-01**: Business rules live in `Service` (`campusflow/service.py`).
- **NFR-02**: Business-rule changes require automated tests (`tests/product/`).

## Ambiguity / conflict
None. The change request explicitly notes that it modifies FR-03 / AC-03.3 by introducing a waitlist, and specifies all acceptance criteria clearly without conflicting requirements or missing details.

## Likely repository areas
- `campusflow/domain.py` — Domain models (e.g. registration status / waitlist states / entities).
- `campusflow/errors.py` — Domain exceptions if required.
- `campusflow/service.py` — `CampusFlowService` business logic for registration capacity checks, waitlist queuing (FIFO), and cancellation/promotion.
- `campusflow/repository.py` — Persistence support for waitlist state if required.
- `campusflow/api.py` — HTTP routing / error mapping if new endpoints or response structures are required.
- `tests/product/test_service.py` — Deterministic tests for waitlist insertion, FIFO ordering, promotion on cancellation, and non-regression.

## RECOMMENDATION: PROCEED

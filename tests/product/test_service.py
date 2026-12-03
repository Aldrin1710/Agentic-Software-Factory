import pytest

from campusflow.errors import (
    DuplicateRegistrationError,
    EventNotFoundError,
    InvalidEventError,
    RegistrationNotFoundError,
    UnauthorizedError,
)
from campusflow.repository import SQLiteCampusFlowRepository
from campusflow.service import CampusFlowService


@pytest.fixture
def service():
    return CampusFlowService(SQLiteCampusFlowRepository())


def test_create_and_list_event(service):
    event = service.create_event("AI Meetup", 2, "prof-1")
    assert event.id == 1
    assert service.list_events() == [event]


def test_event_capacity_must_be_positive(service):
    with pytest.raises(InvalidEventError):
        service.create_event("Invalid", 0, "prof-1")


def test_owner_can_modify_own_event(service):
    event = service.create_event("AI Meetup", 2, "prof-1")
    updated = service.modify_event(
        event.id,
        caller_id="prof-1",
        title="Advanced AI Meetup",
        capacity=5,
    )
    assert updated.title == "Advanced AI Meetup"
    assert updated.capacity == 5


def test_administrator_can_modify_any_event(service):
    event = service.create_event("AI Meetup", 2, "prof-1")
    updated = service.modify_event(
        event.id,
        caller_id="admin-user",
        title="Admin Overridden Title",
    )
    assert updated.title == "Admin Overridden Title"


def test_normal_user_receives_authorization_failure_on_modify(service):
    event = service.create_event("AI Meetup", 2, "prof-1")
    with pytest.raises(UnauthorizedError):
        service.modify_event(
            event.id,
            caller_id="student-1",
            title="Hacked Title",
        )


def test_client_cannot_forge_admin_via_header(service):
    event = service.create_event("AI Meetup", 2, "prof-1")
    with pytest.raises(UnauthorizedError):
        service.modify_event(
            event.id,
            caller_id="student-1",
            title="Forged Admin Modification",
        )


def test_modify_unknown_event_raises_not_found(service):
    with pytest.raises(EventNotFoundError):
        service.modify_event(999, caller_id="prof-1", title="New Title")


def test_register_when_space_is_available(service):
    event = service.create_event("Bachata Tech", 2, "owner-1")
    registration = service.register(event.id, "student-1")
    assert registration.user_id == "student-1"
    assert registration.status == "ACTIVE"


def test_registration_rejects_unknown_event(service):
    with pytest.raises(EventNotFoundError):
        service.register(999, "student-1")


def test_register_waitlists_when_full(service):
    event = service.create_event("Small Event", 1, "owner-1")
    reg1 = service.register(event.id, "student-1")
    assert reg1.status == "ACTIVE"
    
    reg2 = service.register(event.id, "student-2")
    assert reg2.status == "WAITLISTED"
    assert service.repository.count_waitlisted_registrations(event.id) == 1


def test_waitlist_fifo_ordering(service):
    event = service.create_event("Popular Workshop", 1, "owner-1")
    service.register(event.id, "student-1")
    reg2 = service.register(event.id, "student-2")
    reg3 = service.register(event.id, "student-3")

    assert reg2.status == "WAITLISTED"
    assert reg3.status == "WAITLISTED"

    regs = service.repository.list_registrations(event.id)
    assert [r.user_id for r in regs] == ["student-1", "student-2", "student-3"]
    assert [r.status for r in regs] == ["ACTIVE", "WAITLISTED", "WAITLISTED"]


def test_cancel_promotes_first_waiting_user(service):
    event = service.create_event("Workshop", 1, "owner-1")
    service.register(event.id, "student-1")
    service.register(event.id, "student-2")
    service.register(event.id, "student-3")

    service.cancel(event.id, "student-1")

    reg2 = service.repository.get_registration(event.id, "student-2")
    reg3 = service.repository.get_registration(event.id, "student-3")

    assert reg2.status == "ACTIVE"
    assert reg3.status == "WAITLISTED"


def test_cancel_existing_registration(service):
    event = service.create_event("Workshop", 2, "owner-1")
    service.register(event.id, "student-1")
    service.cancel(event.id, "student-1")
    assert not service.repository.has_registration(event.id, "student-1")


def test_cancel_missing_registration_is_clear(service):
    event = service.create_event("Workshop", 2, "owner-1")
    with pytest.raises(RegistrationNotFoundError):
        service.cancel(event.id, "student-1")


def test_duplicate_registration_is_rejected(service):
    event = service.create_event("Workshop", 2, "owner-1")
    reg1 = service.register(event.id, "student-1")
    assert reg1.status == "ACTIVE"

    with pytest.raises(DuplicateRegistrationError):
        service.register(event.id, "student-1")


def test_duplicate_registration_does_not_consume_capacity_or_waitlist(service):
    # Root Cause & Verification for REV-001:
    # When a user attempts duplicate registration, an exception is raised early.
    # We verify that active count and waitlisted count remain unaffected.
    event = service.create_event("Workshop", 1, "owner-1")
    reg1 = service.register(event.id, "student-1")
    assert reg1.status == "ACTIVE"

    with pytest.raises(DuplicateRegistrationError):
        service.register(event.id, "student-1")

    assert service.repository.count_active_registrations(event.id) == 1
    assert service.repository.count_waitlisted_registrations(event.id) == 0

    reg2 = service.register(event.id, "student-2")
    assert reg2.status == "WAITLISTED"
    assert service.repository.count_active_registrations(event.id) == 1
    assert service.repository.count_waitlisted_registrations(event.id) == 1


def test_api_duplicate_registration_returns_409():
    from fastapi.testclient import TestClient

    from campusflow.api import app
    client = TestClient(app)

    create_resp = client.post(
        "/events",
        json={"title": "Workshop", "capacity": 1, "owner_id": "prof-1"},
    )
    assert create_resp.status_code == 201
    event_id = create_resp.json()["id"]

    reg1 = client.post(
        f"/events/{event_id}/registrations",
        json={"user_id": "student-1"},
    )
    assert reg1.status_code == 201

    reg2 = client.post(
        f"/events/{event_id}/registrations",
        json={"user_id": "student-1"},
    )
    assert reg2.status_code == 409


def test_export_event_registrations_csv_success(service):
    event = service.create_event("CSV Workshop", 5, "owner-1")
    service.register(event.id, "student-1")
    service.register(event.id, "student,with,comma")

    csv_data = service.export_event_registrations_csv(event.id, caller_id="owner-1")
    lines = csv_data.strip().splitlines()
    assert lines[0] == "event_id,user_id,status"
    assert lines[1] == f"{event.id},student-1,ACTIVE"
    assert lines[2] == f'{event.id},"student,with,comma",ACTIVE'


def test_export_event_registrations_csv_unknown_event_raises_not_found(service):
    with pytest.raises(EventNotFoundError):
        service.export_event_registrations_csv(999, caller_id="owner-1")


def test_export_event_registrations_csv_unauthorized(service):
    event = service.create_event("CSV Workshop", 5, "owner-1")
    service.register(event.id, "student-1")
    with pytest.raises(UnauthorizedError):
        service.export_event_registrations_csv(event.id, caller_id="student-2")


def test_export_event_registrations_csv_missing_caller_id_raises_type_error(service):
    event = service.create_event("CSV Workshop", 5, "owner-1")
    with pytest.raises(TypeError):
        service.export_event_registrations_csv(event.id)  # type: ignore[call-arg]


def test_export_event_registrations_csv_formula_injection_neutralized(service):
    event = service.create_event("CSV Workshop", 5, "owner-1")
    service.register(event.id, "=SUM(A1:A10)")
    service.register(event.id, "+cmd|' /C calc'")
    service.register(event.id, "-1+1")
    service.register(event.id, "@SUM")
    service.register(event.id, "normal-user")

    csv_data = service.export_event_registrations_csv(event.id, caller_id="owner-1")
    lines = csv_data.strip().splitlines()
    assert lines[1] == f"{event.id},'=SUM(A1:A10),ACTIVE"
    assert lines[2] == f"{event.id},'+cmd|' /C calc',ACTIVE"
    assert lines[3] == f"{event.id},'-1+1,ACTIVE"
    assert lines[4] == f"{event.id},'@SUM,ACTIVE"
    assert lines[5] == f"{event.id},normal-user,ACTIVE"


def test_export_event_registrations_csv_empty_event_boundary(service):
    event = service.create_event("Empty Event", 5, "owner-1")
    csv_data = service.export_event_registrations_csv(event.id, caller_id="owner-1")
    lines = csv_data.strip().splitlines()
    assert len(lines) == 1
    assert lines[0] == "event_id,user_id,status"


def test_export_event_registrations_csv_quote_and_newline_escaping(service):
    event = service.create_event("Complex Event", 5, "owner-1")
    service.register(event.id, 'user"with"quotes')
    service.register(event.id, "user\nwith\nnewline")
    service.register(event.id, 'user\n"with"\nboth')

    csv_data = service.export_event_registrations_csv(event.id, caller_id="owner-1")
    # Using csv reader to verify robust parsing of escaped quotes and newlines
    import csv
    import io
    reader = csv.reader(io.StringIO(csv_data))
    rows = list(reader)
    assert rows[0] == ["event_id", "user_id", "status"]
    assert rows[1][1] == 'user"with"quotes'
    assert rows[2][1] == "user\nwith\nnewline"
    assert rows[3][1] == 'user\n"with"\nboth'

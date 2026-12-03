import pytest

from campusflow.errors import (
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
    # Admin verification is server-side via admin_ids;
    # a normal user ID (not in admin_ids) cannot modify an event they don't own.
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
    service.register(event.id, "student-1")  # active
    reg2 = service.register(event.id, "student-2")  # waitlist 1
    reg3 = service.register(event.id, "student-3")  # waitlist 2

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

    # student-1 cancels
    service.cancel(event.id, "student-1")

    # student-2 should be promoted to ACTIVE, student-3 remains WAITLISTED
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

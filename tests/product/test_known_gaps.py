import pytest

from campusflow.errors import DuplicateRegistrationError
from campusflow.repository import SQLiteCampusFlowRepository
from campusflow.service import CampusFlowService


def test_duplicate_registration_is_rejected():
    service = CampusFlowService(SQLiteCampusFlowRepository())
    event = service.create_event("Popular Event", 3, "owner-1")
    
    # AC-CR003.1: First registration succeeds
    reg1 = service.register(event.id, "student-1")
    assert reg1.status == "ACTIVE"

    # AC-CR003.2: Duplicate registration is rejected clearly
    with pytest.raises(DuplicateRegistrationError):
        service.register(event.id, "student-1")

    # AC-CR003.3: Different users can still register
    reg2 = service.register(event.id, "student-2")
    assert reg2.status == "ACTIVE"

    # AC-CR003.4: Regression test / verification
    assert len(service.repository.list_registrations(event.id)) == 2


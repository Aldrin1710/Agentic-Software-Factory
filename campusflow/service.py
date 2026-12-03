import csv
import io

from .errors import (
    DuplicateRegistrationError,
    EventNotFoundError,
    InvalidEventError,
    RegistrationNotFoundError,
    UnauthorizedError,
)
from .repository import SQLiteCampusFlowRepository


class CampusFlowService:
    def __init__(
        self,
        repository: SQLiteCampusFlowRepository,
        admin_ids: set[str] | list[str] | None = None,
        priority_user_ids: set[str] | list[str] | None = None,
    ) -> None:
        self.repository = repository
        self.admin_ids = (
            set(admin_ids)
            if admin_ids is not None
            else {"admin", "admin-user", "admin-guy"}
        )
        self.priority_user_ids = (
            set(priority_user_ids)
            if priority_user_ids is not None
            else set()
        )

    def is_admin(self, user_id: str) -> bool:
        return user_id in self.admin_ids

    def create_event(self, title: str, capacity: int, owner_id: str):
        if not title.strip():
            raise InvalidEventError("title is required")
        if capacity <= 0:
            raise InvalidEventError("capacity must be greater than zero")
        if not owner_id.strip():
            raise InvalidEventError("owner_id is required")
        return self.repository.create_event(title.strip(), capacity, owner_id.strip())

    def list_events(self):
        return self.repository.list_events()

    def modify_event(
        self,
        event_id: int,
        caller_id: str,
        title: str | None = None,
        capacity: int | None = None,
    ):
        event = self.repository.get_event(event_id)
        if event is None:
            raise EventNotFoundError(f"event {event_id} not found")

        is_admin_user = self.is_admin(caller_id)
        if not is_admin_user and event.owner_id != caller_id:
            raise UnauthorizedError(
                f"user {caller_id!r} is not authorized to modify event {event_id}"
            )

        new_title = event.title if title is None else title
        if not new_title.strip():
            raise InvalidEventError("title is required")

        new_capacity = event.capacity if capacity is None else capacity
        if new_capacity <= 0:
            raise InvalidEventError("capacity must be greater than zero")

        return self.repository.update_event(
            event_id,
            new_title.strip(),
            new_capacity,
        )

    def register(self, event_id: int, user_id: str):
        event = self.repository.get_event(event_id)
        if event is None:
            raise EventNotFoundError(f"event {event_id} not found")

        if self.repository.has_registration(event_id, user_id):
            raise DuplicateRegistrationError(
                f"user {user_id!r} is already registered for event {event_id}"
            )

        active_count = self.repository.count_active_registrations(event_id)
        if active_count < event.capacity:
            status = "ACTIVE"
        else:
            status = "WAITLISTED"

        try:
            return self.repository.add_registration(event_id, user_id, status)
        except Exception as exc:
            if (
                "UNIQUE constraint failed" in str(exc)
                or "registrations.event_id" in str(exc)
            ):
                raise DuplicateRegistrationError(
                    f"user {user_id!r} is already registered for event {event_id}"
                ) from exc
            raise

    def cancel(self, event_id: int, user_id: str) -> None:
        if self.repository.get_event(event_id) is None:
            raise EventNotFoundError(f"event {event_id} not found")
        
        reg = self.repository.get_registration(event_id, user_id)
        if reg is None:
            raise RegistrationNotFoundError(
                f"user {user_id!r} is not registered for event {event_id}"
            )
        
        was_active = (reg.status == "ACTIVE")
        self.repository.remove_registration(event_id, user_id)

        if was_active:
            self.repository.promote_priority_waitlisted(event_id, self.priority_user_ids)

    def export_event_registrations_csv(
        self, event_id: int, caller_id: str
    ) -> str:
        event = self.repository.get_event(event_id)
        if event is None:
            raise EventNotFoundError(f"event {event_id} not found")

        is_admin_user = self.is_admin(caller_id)
        if not is_admin_user and event.owner_id != caller_id:
            raise UnauthorizedError(
                f"user {caller_id!r} is not authorized to export "
                f"registrations for event {event_id}"
            )

        active_regs = self.repository.list_active_registrations(event_id)

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["event_id", "user_id", "status"])
        for reg in active_regs:
            user_id = reg.user_id
            if user_id and user_id[0] in ("=", "+", "-", "@"):
                user_id = "'" + user_id
            writer.writerow([reg.event_id, user_id, reg.status])
        return output.getvalue()

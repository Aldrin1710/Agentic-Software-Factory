from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field

from .errors import (
    CampusFlowError,
    DuplicateRegistrationError,
    EventNotFoundError,
    RegistrationNotFoundError,
    UnauthorizedError,
)
from .repository import SQLiteCampusFlowRepository
from .service import CampusFlowService

app = FastAPI(title="CampusFlow", version="0.1.0")
repo = SQLiteCampusFlowRepository("campusflow.db")
service = CampusFlowService(repo)


class EventCreate(BaseModel):
    title: str
    capacity: int = Field(gt=0)
    owner_id: str


class EventUpdate(BaseModel):
    title: str | None = None
    capacity: int | None = Field(default=None, gt=0)


class RegistrationCreate(BaseModel):
    user_id: str


@app.get("/events")
def list_events():
    return service.list_events()


@app.post("/events", status_code=201)
def create_event(payload: EventCreate):
    return service.create_event(payload.title, payload.capacity, payload.owner_id)


@app.patch("/events/{event_id}")
def modify_event(
    event_id: int,
    payload: EventUpdate,
    x_user_id: str = Header(..., alias="X-User-ID"),
):
    try:
        return service.modify_event(
            event_id=event_id,
            caller_id=x_user_id,
            title=payload.title,
            capacity=payload.capacity,
        )
    except EventNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except UnauthorizedError as exc:
        raise HTTPException(403, str(exc)) from exc
    except CampusFlowError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/events/{event_id}/registrations", status_code=201)
def register(event_id: int, payload: RegistrationCreate):
    try:
        return service.register(event_id, payload.user_id)
    except EventNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except DuplicateRegistrationError as exc:
        raise HTTPException(409, str(exc)) from exc
    except CampusFlowError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete("/events/{event_id}/registrations/{user_id}", status_code=204)
def cancel(event_id: int, user_id: str):
    try:
        service.cancel(event_id, user_id)
    except (EventNotFoundError, RegistrationNotFoundError) as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/events/{event_id}/registrations/csv")
def export_registrations_csv(
    event_id: int,
    x_user_id: str = Header(..., alias="X-User-ID"),
):
    try:
        csv_content = service.export_event_registrations_csv(event_id, caller_id=x_user_id)
        return Response(content=csv_content, media_type="text/csv")
    except EventNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except UnauthorizedError as exc:
        raise HTTPException(403, str(exc)) from exc

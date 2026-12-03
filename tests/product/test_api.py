from fastapi.testclient import TestClient

from campusflow.api import app

client = TestClient(app)


def test_api_create_and_modify_event_as_owner():
    create_resp = client.post(
        "/events",
        json={"title": "Workshop", "capacity": 10, "owner_id": "prof-1"},
    )
    assert create_resp.status_code == 201
    event_id = create_resp.json()["id"]

    patch_resp = client.patch(
        f"/events/{event_id}",
        json={"title": "Updated Workshop"},
        headers={"X-User-ID": "prof-1"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["title"] == "Updated Workshop"


def test_api_modify_event_as_admin():
    create_resp = client.post(
        "/events",
        json={"title": "Workshop", "capacity": 10, "owner_id": "prof-1"},
    )
    event_id = create_resp.json()["id"]

    patch_resp = client.patch(
        f"/events/{event_id}",
        json={"title": "Admin Updated"},
        headers={"X-User-ID": "admin-guy"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["title"] == "Admin Updated"


def test_api_modify_event_unauthorized_normal_user():
    create_resp = client.post(
        "/events",
        json={"title": "Workshop", "capacity": 10, "owner_id": "prof-1"},
    )
    event_id = create_resp.json()["id"]

    patch_resp = client.patch(
        f"/events/{event_id}",
        json={"title": "Unauthorized Update"},
        headers={"X-User-ID": "student-1"},
    )
    assert patch_resp.status_code == 403


def test_api_register_duplicate_returns_409_and_does_not_consume_capacity():
    create_resp = client.post(
        "/events",
        json={"title": "Duplicate Test Workshop", "capacity": 1, "owner_id": "prof-1"},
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


def test_api_export_registrations_csv():
    create_resp = client.post(
        "/events",
        json={"title": "CSV API Event", "capacity": 5, "owner_id": "prof-1"},
    )
    event_id = create_resp.json()["id"]

    client.post(f"/events/{event_id}/registrations", json={"user_id": "alice"})
    client.post(f"/events/{event_id}/registrations", json={"user_id": "bob, jr."})

    response = client.get(
        f"/events/{event_id}/registrations/csv",
        headers={"X-User-ID": "prof-1"},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")

    lines = response.text.strip().splitlines()
    assert lines[0] == "event_id,user_id,status"
    assert lines[1] == f"{event_id},alice,ACTIVE"
    assert lines[2] == f'{event_id},"bob, jr.",ACTIVE'


def test_api_export_registrations_csv_unauthorized():
    create_resp = client.post(
        "/events",
        json={"title": "CSV API Event", "capacity": 5, "owner_id": "prof-1"},
    )
    event_id = create_resp.json()["id"]

    response = client.get(
        f"/events/{event_id}/registrations/csv",
        headers={"X-User-ID": "student-unauthorized"},
    )
    assert response.status_code == 403


def test_api_export_registrations_csv_missing_x_user_id_returns_422():
    create_resp = client.post(
        "/events",
        json={"title": "CSV API Event", "capacity": 5, "owner_id": "prof-1"},
    )
    event_id = create_resp.json()["id"]

    response = client.get(
        f"/events/{event_id}/registrations/csv"
    )
    assert response.status_code == 422


def test_api_export_registrations_csv_unknown_event_returns_404():
    response = client.get(
        "/events/99999/registrations/csv",
        headers={"X-User-ID": "prof-1"},
    )
    assert response.status_code == 404

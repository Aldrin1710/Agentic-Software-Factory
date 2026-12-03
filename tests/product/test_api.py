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

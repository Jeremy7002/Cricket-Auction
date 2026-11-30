from unittest.mock import patch

import server


def create_room(host, team_id="CSK"):
    return host.emit("create_room", {
        "mode_id": "ipl_current",
        "name": "Host",
        "team_id": team_id,
        "timer_seconds": 5,
        "max_bid": 25,
        "host_participates": True,
    }, callback=True)


def auth_payload(created, participant=None, **extra):
    participant = participant or created
    return {
        "code": created["code"],
        "participant_id": participant["participant_id"],
        "credential": participant["credential"],
        **extra,
    }


def join_room(client, code, name, team_id):
    return client.emit("join_room", {
        "code": code,
        "name": name,
        "team_id": team_id,
    }, callback=True)


def test_leaving_releases_team_refunds_purse_and_allows_code_free_resume(socket_clients):
    host = socket_clients()
    guest = socket_clients()
    created = create_room(host)
    joined = join_room(guest, created["code"], "Guest", "MI")
    assert joined["ok"]

    player = server.MODES["ipl_current"]["players"][0]
    with server._rooms_lock:
        room = server._rooms[created["code"]]
        participant = room["participants"][joined["participant_id"]]
        participant["squad"] = [{
            **player,
            "price": 7.5,
            "overseas": False,
        }]
        participant["purse"] = 112.5
        participant["spent"] = 7.5
        room["sold_ids"].add(player["id"])

    left = guest.emit("leave_room", auth_payload(created, joined), callback=True)
    assert left["ok"]

    with server._rooms_lock:
        room = server._rooms[created["code"]]
        participant = room["participants"][joined["participant_id"]]
        assert participant["active"] is False
        assert participant["team_id"] is None
        assert participant["squad"] == []
        assert participant["purse"] == 120
        assert participant["spent"] == 0
        assert player["id"] not in room["sold_ids"]
        assert player["id"] in room["unsold_ids"]
        state = server._room_state(room, created["participant_id"])
        assert joined["participant_id"] not in {
            entry["id"] for entry in state["participants"]
        }

    lookup = server.app.test_client().get(f"/api/rooms/{created['code']}").json
    assert next(team for team in lookup["teams"] if team["id"] == "MI")["taken"] is False
    persisted = server.load_rooms()[created["code"]]
    saved_participant = persisted["participants"][joined["participant_id"]]
    assert saved_participant["active"] is False
    assert saved_participant["team_id"] is None
    assert saved_participant["purse"] == 120
    assert player["id"] in persisted["unsold_ids"]

    resumed = guest.emit("reconnect_room", auth_payload(created, joined), callback=True)
    assert resumed["ok"]
    assert resumed["needs_team"] is True
    resumed = guest.emit(
        "reconnect_room",
        auth_payload(created, joined, team_id="MI"),
        callback=True,
    )
    assert resumed["ok"]
    assert resumed["state"]["participants"][-1]["team_id"] == "MI"


def test_leaving_while_leading_resets_the_open_bid(socket_clients):
    host = socket_clients()
    guest = socket_clients()
    created = create_room(host)
    joined = join_room(guest, created["code"], "Guest", "MI")
    with patch.object(server.socketio, "start_background_task"):
        started = host.emit("room_action", auth_payload(created, action="start"), callback=True)
        assert started["ok"]
        bid = guest.emit("place_bid", auth_payload(created, joined), callback=True)
        assert bid["ok"]

        left = guest.emit("leave_room", auth_payload(created, joined), callback=True)
        assert left["ok"]

    with server._rooms_lock:
        room = server._rooms[created["code"]]
        assert room["leader_id"] is None
        assert room["current_bid"] is None
        assert room["current_player"] is not None
        assert room["deadline"] > server.time.time()

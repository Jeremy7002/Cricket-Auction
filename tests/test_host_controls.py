from unittest.mock import patch

import server


def create_room(host):
    return host.emit("create_room", {
        "mode_id": "ipl_current",
        "name": "Host",
        "team_id": "CSK",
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


def join_spectator(client, code, name):
    return client.emit("join_room", {
        "code": code,
        "name": name,
        "team_id": "",
        "is_spectator": True,
    }, callback=True)


def test_spectator_can_view_but_cannot_bid(socket_clients):
    host = socket_clients()
    spectator_client = socket_clients()
    created = create_room(host)
    spectator = join_spectator(spectator_client, created["code"], "Viewer")

    assert spectator["ok"]
    with server._rooms_lock:
        room = server._rooms[created["code"]]
        participant = room["participants"][spectator["participant_id"]]
        assert participant["is_spectator"] is True
        assert participant["can_bid"] is False
        assert participant["team_id"] is None
        assert participant["squad"] == []

        state = server._room_state(room, spectator["participant_id"])
        public = next(
            item for item in state["participants"]
            if item["id"] == spectator["participant_id"]
        )
        assert public["is_spectator"] is True
        assert public["can_bid"] is False
        assert state["spectator_count"] == 1

    with patch.object(server.socketio, "start_background_task"):
        assert host.emit(
            "room_action", auth_payload(created, action="start"), callback=True
        )["ok"]

    denied = spectator_client.emit(
        "place_bid",
        auth_payload(created, spectator),
        callback=True,
    )
    assert not denied["ok"]
    assert "observing" in denied["error"].lower()


def test_spectator_remains_spectator_after_leaving_and_resuming(socket_clients):
    host = socket_clients()
    spectator_client = socket_clients()
    created = create_room(host)
    spectator = join_spectator(spectator_client, created["code"], "Viewer")

    left = spectator_client.emit(
        "leave_room",
        auth_payload(created, spectator),
        callback=True,
    )
    assert left["ok"]

    denied = spectator_client.emit(
        "reconnect_room",
        auth_payload(created, spectator, team_id="MI"),
        callback=True,
    )
    assert not denied["ok"]
    assert "Spectators cannot join a team." in denied["error"]

    resumed = spectator_client.emit(
        "reconnect_room", auth_payload(created, spectator), callback=True
    )
    assert resumed["ok"]
    participant = next(
        item for item in resumed["state"]["participants"]
        if item["id"] == spectator["participant_id"]
    )
    assert participant["team_id"] is None
    assert participant["is_spectator"] is True
    assert participant["can_bid"] is False
    assert resumed["state"]["spectator_count"] == 1


def test_spectators_do_not_take_team_capacity(socket_clients):
    host = socket_clients()
    created = create_room(host)
    spectators = [socket_clients() for _ in range(10)]
    for index, client in enumerate(spectators):
        joined = join_spectator(client, created["code"], f"Viewer {index}")
        assert joined["ok"]

    guest = socket_clients()
    joined = join_room(guest, created["code"], "Guest", "MI")
    assert joined["ok"]


def test_members_and_spectators_can_send_room_chat(socket_clients):
    host = socket_clients()
    spectator_client = socket_clients()
    created = create_room(host)
    spectator = join_spectator(spectator_client, created["code"], "Viewer")

    sent = spectator_client.emit(
        "send_chat_message",
        auth_payload(created, spectator, message="Ready to watch"),
        callback=True,
    )
    assert sent["ok"]
    with server._rooms_lock:
        room = server._rooms[created["code"]]
        message = room["chat_messages"][-1]
        state = server._room_state(room, spectator["participant_id"])
    assert message["message"] == "Ready to watch"
    assert state["chat_messages"][-1]["message"] == "Ready to watch"


def test_host_can_change_live_bid_timer_and_non_host_cannot(socket_clients):
    host = socket_clients()
    guest = socket_clients()
    created = create_room(host)
    joined = join_room(guest, created["code"], "Guest", "MI")

    with patch.object(server.socketio, "start_background_task"):
        assert host.emit(
            "room_action", auth_payload(created, action="start"), callback=True
        )["ok"]

        denied = guest.emit(
            "room_action",
            auth_payload(created, joined, action="set_timer", timer_seconds=8),
            callback=True,
        )
        assert not denied["ok"]
        assert "Only the auction host" in denied["error"]

        updated = host.emit(
            "room_action",
            auth_payload(created, action="set_timer", timer_seconds=8),
            callback=True,
        )
        assert updated["ok"]
        with server._rooms_lock:
            room = server._rooms[created["code"]]
            assert room["timer_seconds"] == 8
            assert room["deadline"] > server.time.time()

        invalid = host.emit(
            "room_action",
            auth_payload(created, action="set_timer", timer_seconds=3),
            callback=True,
        )
        assert not invalid["ok"]
        assert "2, 5, 8 or 10" in invalid["error"]


def test_host_can_remove_a_team_and_release_its_players(socket_clients):
    host = socket_clients()
    guest = socket_clients()
    created = create_room(host)
    joined = join_room(guest, created["code"], "Guest", "MI")

    with patch.object(server.socketio, "start_background_task"):
        assert host.emit(
            "room_action", auth_payload(created, action="start"), callback=True
        )["ok"]
        bid = guest.emit("place_bid", auth_payload(created, joined), callback=True)
        assert bid["ok"]

        with server._rooms_lock:
            room = server._rooms[created["code"]]
            current_player = room["current_player"]
            released_player = next(
                player
                for player in server.MODES["ipl_current"]["players"]
                if player["id"] != current_player["id"]
            )
            target = room["participants"][joined["participant_id"]]
            target["squad"] = [{**released_player, "price": 7.5, "overseas": False}]
            target["purse"] = 112.5
            target["spent"] = 7.5
            room["sold_ids"].add(released_player["id"])

        denied = guest.emit(
            "room_action",
            auth_payload(
                created, joined, action="remove_team",
                target_id=created["participant_id"],
            ),
            callback=True,
        )
        assert not denied["ok"]
        assert "Only the auction host" in denied["error"]

        self_removal = host.emit(
            "room_action",
            auth_payload(
                created, action="remove_team",
                target_id=created["participant_id"],
            ),
            callback=True,
        )
        assert not self_removal["ok"]
        assert "cannot remove themselves" in self_removal["error"]

        removed = host.emit(
            "room_action",
            auth_payload(created, action="remove_team", target_id=joined["participant_id"]),
            callback=True,
        )
        assert removed["ok"]

    with server._rooms_lock:
        room = server._rooms[created["code"]]
        removed_participant = room["participants"][joined["participant_id"]]
        assert removed_participant["active"] is False
        assert removed_participant["removed_by_host"] is True
        assert removed_participant["team_id"] is None
        assert removed_participant["squad"] == []
        assert removed_participant["purse"] == 120
        assert removed_participant["spent"] == 0
        assert released_player["id"] not in room["sold_ids"]
        assert released_player["id"] in room["unsold_ids"]
        assert room["current_player"]["id"] == current_player["id"]
        assert room["leader_id"] is None
        assert room["current_bid"] is None
        assert room["deadline"] > server.time.time()
        assert joined["participant_id"] not in {
            entry["id"]
            for entry in server._room_state(room, created["participant_id"])["participants"]
        }

    lookup = server.app.test_client().get(f"/api/rooms/{created['code']}").json
    assert next(team for team in lookup["teams"] if team["id"] == "MI")["taken"] is False
    assert joined["participant_id"] in lookup["removed_participant_ids"]
    assert any(event["name"] == "removed_from_room" for event in guest.get_received())

    resumed = guest.emit(
        "reconnect_room", auth_payload(created, joined), callback=True
    )
    assert not resumed["ok"]
    assert "removed you from this auction" in resumed["error"]


def test_offline_removed_team_is_marked_for_continue_list_cleanup(socket_clients):
    host = socket_clients()
    guest = socket_clients()
    created = create_room(host)
    joined = join_room(guest, created["code"], "Guest", "MI")
    assert joined["ok"]

    guest.disconnect()
    removed = host.emit(
        "room_action",
        auth_payload(created, action="remove_team", target_id=joined["participant_id"]),
        callback=True,
    )

    assert removed["ok"]
    lookup = server.app.test_client().get(f"/api/rooms/{created['code']}").json
    assert joined["participant_id"] in lookup["removed_participant_ids"]

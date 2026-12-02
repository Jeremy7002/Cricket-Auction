from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading
import time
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


def test_accepted_bid_resets_the_full_timer(socket_clients):
    host = socket_clients()
    guest = socket_clients()
    created = create_room(host)
    joined = join_room(guest, created["code"], "Guest", "MI")

    with patch.object(server.socketio, "start_background_task"):
        assert host.emit(
            "room_action", auth_payload(created, action="start"), callback=True
        )["ok"]
        with server._rooms_lock:
            server._rooms[created["code"]]["deadline"] = server.time.time() + 0.25
        started_at = server.time.time()
        bid = guest.emit(
            "place_bid", auth_payload(created, joined), callback=True
        )

    assert bid["ok"]
    with server._rooms_lock:
        deadline = server._rooms[created["code"]]["deadline"]
    assert started_at + 4.9 <= deadline <= started_at + 5.1


def test_regular_bid_broadcasts_compact_update_to_room(socket_clients):
    host = socket_clients()
    guest = socket_clients()
    created = create_room(host)
    joined = join_room(guest, created["code"], "Guest", "MI")

    with patch.object(server.socketio, "start_background_task"):
        assert host.emit(
            "room_action", auth_payload(created, action="start"), callback=True
        )["ok"]
        host.get_received()
        guest.get_received()

        previous_testing = server.app.config["TESTING"]
        server.app.config["TESTING"] = False
        try:
            with patch.object(server, "_queue_room_persistence"):
                bid = guest.emit(
                    "place_bid", auth_payload(created, joined), callback=True
                )
        finally:
            server.app.config["TESTING"] = previous_testing

    assert bid["ok"]
    for client in (host, guest):
        events = client.get_received()
        updates = [event["args"][0] for event in events if event["name"] == "bid_update"]
        assert len(updates) == 1
        assert updates[0]["current_bid"] == bid["bid"]
        assert updates[0]["leader_id"] == joined["participant_id"]
        assert updates[0]["time_left"] > 0
        assert "participants" not in updates[0]
        assert "player_sets" not in updates[0]
        assert not any(event["name"] == "room_state" for event in events)


def test_bids_in_different_rooms_are_not_globally_serialized(socket_clients):
    host_a = socket_clients()
    host_b = socket_clients()
    guest_a = socket_clients()
    guest_b = socket_clients()
    room_a = create_room(host_a)
    room_b = create_room(host_b)
    joined_a = join_room(guest_a, room_a["code"], "Guest A", "MI")
    joined_b = join_room(guest_b, room_b["code"], "Guest B", "MI")

    with patch.object(server.socketio, "start_background_task"):
        assert host_a.emit(
            "room_action", auth_payload(room_a, action="start"), callback=True
        )["ok"]
        assert host_b.emit(
            "room_action", auth_payload(room_b, action="start"), callback=True
        )["ok"]

    barrier = threading.Barrier(2)
    record_activity = server._record_activity

    def wait_for_parallel_bids(room, actor, action, details=None):
        if action == "bid_placed":
            barrier.wait(timeout=2)
        return record_activity(room, actor, action, details)

    with patch.object(server, "_record_activity", side_effect=wait_for_parallel_bids):
        with ThreadPoolExecutor(max_workers=2) as executor:
            bid_a = executor.submit(
                guest_a.emit,
                "place_bid",
                auth_payload(room_a, joined_a),
                callback=True,
            )
            bid_b = executor.submit(
                guest_b.emit,
                "place_bid",
                auth_payload(room_b, joined_b),
                callback=True,
            )
            assert bid_a.result(timeout=3)["ok"]
            assert bid_b.result(timeout=3)["ok"]


def test_simultaneous_bids_in_one_room_are_ordered_by_the_server(socket_clients):
    host = socket_clients()
    guest_a = socket_clients()
    guest_b = socket_clients()
    created = create_room(host)
    joined_a = join_room(guest_a, created["code"], "Guest A", "MI")
    joined_b = join_room(guest_b, created["code"], "Guest B", "DC")

    with patch.object(server.socketio, "start_background_task"):
        assert host.emit(
            "room_action", auth_payload(created, action="start"), callback=True
        )["ok"]
        with ThreadPoolExecutor(max_workers=2) as executor:
            bid_a = executor.submit(
                guest_a.emit,
                "place_bid",
                auth_payload(created, joined_a),
                callback=True,
            )
            bid_b = executor.submit(
                guest_b.emit,
                "place_bid",
                auth_payload(created, joined_b),
                callback=True,
            )
            assert bid_a.result(timeout=3)["ok"]
            assert bid_b.result(timeout=3)["ok"]

    with server._rooms_lock:
        room = server._rooms[created["code"]]
        base_price = room["current_player"]["base_price"]
        assert room["current_bid"] == round(
            base_price + server._next_increment(base_price), 2
        )
        assert room["leader_id"] in {
            joined_a["participant_id"],
            joined_b["participant_id"],
        }


def test_live_room_is_archived_separately_and_transient_data_is_removed(socket_clients):
    host = socket_clients()
    spectator = socket_clients()
    created = create_room(host)
    watching = spectator.emit("join_room", {
        "code": created["code"],
        "name": "Watcher",
        "team_id": "",
        "is_spectator": True,
    }, callback=True)
    assert watching["ok"]
    with server._rooms_lock:
        room = server._rooms[created["code"]]
        room["chat_messages"].append({"message": "transient"})
        room["activity_log"].append({"action": "live-only"})
        room["status"] = "finished"
        server._move_to_post_auction(room)
        assert created["code"] not in server._rooms
        assert server._post_auctions[created["code"]]["chat_messages"] == []

    assert server._persist_rooms([created["code"]])[0]
    assert created["code"] not in server.load_rooms()
    archived = server.load_post_auctions()[created["code"]]
    assert archived["status"] == "finished"
    assert watching["participant_id"] in archived["participants"]
    assert archived["players"] == []
    assert archived["chat_messages"] == []
    assert archived["activity_log"] == []


def test_archived_post_auction_restores_squads_lineups_and_trade_history(socket_clients):
    host = socket_clients()
    created = create_room(host)
    with server._rooms_lock:
        room = server._rooms[created["code"]]
        participant = room["participants"][created["participant_id"]]
        participant["squad"] = [{
            "id": "retained-player",
            "name": "Retained Player",
            "country": "India",
            "flag": "",
            "role": "Batter",
            "price": 5,
            "overseas": False,
        }]
        participant["lineup"] = {
            "xi_ids": ["retained-player"],
            "impact_player_id": None,
            "submitted": False,
            "submitted_at": None,
        }
        room["trade_history"] = [{"status": "accepted", "player_id": "retained-player"}]
        room["status"] = "finished"
        server._move_to_post_auction(room)

    assert server._persist_rooms([created["code"]])[0]
    with server._rooms_lock:
        server._post_auctions.clear()
        server._durable_rooms.clear()
    with patch.object(server.socketio, "start_background_task"):
        server._restore_persisted_rooms()

    restored = server._post_auctions[created["code"]]
    participant = restored["participants"][created["participant_id"]]
    assert participant["squad"][0]["id"] == "retained-player"
    assert participant["lineup"]["xi_ids"] == ["retained-player"]
    assert restored["trade_history"] == [
        {"status": "accepted", "player_id": "retained-player"}
    ]


def test_automatic_completion_removes_live_room_and_persists_post_auction(socket_clients):
    host = socket_clients()
    guest = socket_clients()
    created = create_room(host)
    joined = join_room(guest, created["code"], "Guest", "MI")
    assert guest.emit(
        "leave_room", auth_payload(created, joined), callback=True
    )["ok"]
    with server._rooms_lock:
        room = server._rooms[created["code"]]
        room["player_index"] = len(room["players"]) - 1
        room["status"] = "closed"
        room["advance_deadline"] = server.time.time() - 1
        room["turn_id"] += 1
        turn_id = room["turn_id"]

    with patch.object(server.socketio, "sleep", return_value=None):
        server._auto_advance_worker(created["code"], turn_id)

    assert created["code"] not in server._rooms
    assert server._post_auctions[created["code"]]["status"] == "finished"
    assert joined["participant_id"] not in server._post_auctions[created["code"]]["participants"]
    lookup = server.app.test_client().get(
        f"/api/rooms/{created['code']}"
    ).json
    assert joined["participant_id"] in lookup["removed_participant_ids"]
    assert created["code"] not in server.load_rooms()
    assert created["code"] in server.load_post_auctions()


def test_post_auction_archive_expires_after_one_day(socket_clients):
    host = socket_clients()
    created = create_room(host)
    with server._rooms_lock:
        room = server._rooms[created["code"]]
        room["status"] = "finished"
        server._move_to_post_auction(room)
        archived_at = datetime.fromisoformat(room["archived_at"])

    assert server._persist_rooms([created["code"]])[0]
    server._cleanup_expired_post_auctions(
        archived_at + timedelta(days=1, seconds=1)
    )

    assert created["code"] not in server._post_auctions
    assert created["code"] not in server.load_post_auctions()
    response = server.app.test_client().get(f"/api/rooms/{created['code']}")
    assert response.status_code == 404


def test_five_rooms_and_fifty_teams_can_bid_concurrently(socket_clients):
    previous_testing = server.app.config["TESTING"]
    server.app.config["TESTING"] = False
    try:
        rooms = []
        bidders = []
        team_ids = [
            team["id"] for team in server.MODES["ipl_current"]["teams"]
        ]
        with patch.object(server.socketio, "start_background_task"):
            for room_index in range(5):
                host = socket_clients()
                created = create_room(host, team_ids[0])
                rooms.append(created)
                for team_index, team_id in enumerate(team_ids[1:], start=1):
                    bidder = socket_clients()
                    joined = join_room(
                        bidder,
                        created["code"],
                        f"Team {room_index}-{team_index}",
                        team_id,
                    )
                    assert joined["ok"]
                    bidders.append((bidder, auth_payload(created, joined)))
                assert host.emit(
                    "room_action",
                    auth_payload(created, action="start"),
                    callback=True,
                )["ok"]

        with patch.object(server.socketio, "start_background_task"):
            started_at = time.perf_counter()
            with ThreadPoolExecutor(max_workers=len(bidders)) as executor:
                bids = [
                    executor.submit(
                        client.emit, "place_bid", payload, callback=True
                    )
                    for client, payload in bidders
                ]
                responses = [bid.result(timeout=5) for bid in bids]
        elapsed = time.perf_counter() - started_at

        assert elapsed < 5
        assert all(response["ok"] for response in responses)
        with server._rooms_lock:
            for created in rooms:
                room = server._rooms[created["code"]]
                assert room["current_bid"] > room["current_player"]["base_price"]
                assert room["leader_id"] in room["participants"]
    finally:
        server.app.config["TESTING"] = previous_testing

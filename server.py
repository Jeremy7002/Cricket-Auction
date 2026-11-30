import copy
import hashlib
import math
import os
import random
import secrets
import string
import threading
import time
import uuid
from datetime import datetime, timezone
from functools import wraps

from flask import Flask, jsonify, render_template, request
from flask_socketio import SocketIO, emit, join_room as socket_join_room, leave_room
from sqlalchemy.exc import SQLAlchemyError

from catalog import MODES
from database import clear_rooms, load_rooms, save_rooms


app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("AUCTION_SECRET_KEY", secrets.token_hex(32))
socketio = SocketIO(app, async_mode="threading")

_rooms = {}
_rooms_lock = threading.RLock()
_durable_rooms = {}
_persistence_context = threading.local()
_persistence_queue_lock = threading.Lock()
_pending_persistence = set()
_persistence_worker_running = False
_persistence_error_rooms = set()
_ALLOWED_TIMERS = {2, 5, 8, 10}
_ALLOWED_MAX_BIDS = {25.0, 30.0}
_ALLOWED_TRADE_DURATIONS = {5, 10, 15, 20, 25}
_MAX_UNSOLD_ROUNDS = 2


def _new_code():
    alphabet = string.ascii_uppercase + string.digits
    with _rooms_lock:
        while True:
            code = "".join(secrets.choice(alphabet) for _ in range(6))
            if code not in _rooms:
                return code


def _mode(mode_id):
    return MODES.get(mode_id)


def _team(mode_id, team_id):
    mode = _mode(mode_id)
    if not mode:
        return None
    return next((team for team in mode["teams"] if team["id"] == team_id), None)


def _participant(room, participant_id, credential):
    participant = room["participants"].get(participant_id)
    if not participant:
        return None
    supplied_credential = str(credential or "")
    if participant.get("_credential_hashed"):
        supplied_credential = hashlib.sha256(
            supplied_credential.encode("utf-8")
        ).hexdigest()
    if not secrets.compare_digest(participant["credential"], supplied_credential):
        return None
    return participant


def _is_host(room, participant):
    return participant["id"] == room["host_id"]


def _is_overseas(mode, player, participant):
    if mode["domestic_rule"] == "India":
        domestic_country = "India"
    else:
        domestic_country = participant["team_country"]
    return player["country"] != domestic_country


def _next_increment(price):
    if price < 1:
        return 0.10
    return 0.25


def _record_activity(room, actor, action, details=None):
    room["activity_log"].append({
        "id": uuid.uuid4().hex,
        "actor": actor,
        "action": action,
        "details": details or {},
        "created_at": datetime.now(timezone.utc).isoformat(),
    })


def _set_sound(room, sound):
    room["sound_event_id"] += 1
    room["sound_event"] = {"id": room["sound_event_id"], "type": sound}


def _public_player(player, status=None):
    return {
        "id": player["id"],
        "name": player["name"],
        "country": player["country"],
        "flag": player["flag"],
        "role": player["role"],
        "base_price": player["base_price"],
        "auction_set": player["auction_set"],
        "status": status,
    }


def _available_teams(room):
    taken = {
        participant["team_id"]
        for participant in room["participants"].values()
        if participant.get("active", True)
    }
    return [
        dict(team, taken=team["id"] in taken)
        for team in MODES[room["mode_id"]]["teams"]
    ]


def _public_participant(participant, mode, viewer_id=None):
    squad = []
    for item in participant["squad"]:
        squad.append({
            "id": item["id"],
            "name": item["name"],
            "country": item["country"],
            "flag": item["flag"],
            "role": item["role"],
            "price": item["price"],
            "overseas": item["overseas"],
            "stats": item.get("stats", ""),
            "batting_position": item.get("batting_position", ""),
            "batting_style": item.get("batting_style", ""),
            "bowling_style": item.get("bowling_style", ""),
            "auction_set": item.get("auction_set", ""),
        })
    return {
        "id": participant["id"],
        "name": participant["name"],
        "team_id": participant["team_id"],
        "team_name": participant["team_name"],
        "team_country": participant["team_country"],
        "online": participant["online"],
        "can_bid": participant["can_bid"],
        "is_spectator": participant.get("is_spectator", False),
        "purse": round(participant["purse"], 2),
        "spent": round(participant["spent"], 2),
        "squad_count": len(squad),
        "squad": squad,
        "overseas_count": sum(1 for player in squad if player["overseas"]),
        "is_viewer": participant["id"] == viewer_id,
        "is_host": participant["id"] == mode.get("_host_id"),
    }


def _room_state(room, viewer_id):
    mode = MODES[room["mode_id"]]
    current = room["current_player"]
    viewer_is_host = viewer_id == room["host_id"]
    participants = []
    mode_for_participant = dict(mode)
    mode_for_participant["_host_id"] = room["host_id"]
    for participant in room["participants"].values():
        if participant.get("active", True):
            participants.append(_public_participant(participant, mode_for_participant, viewer_id))
    leader = room["participants"].get(room["leader_id"]) if room["leader_id"] else None
    time_left = None
    if room["status"] == "live" and room["deadline"]:
        time_left = max(0, round(room["deadline"] - time.time(), 1))
    elif room["status"] == "paused" and room["paused_from"] == "live":
        time_left = round(room["remaining_seconds"], 1)
    advance_time_left = None
    if room["status"] == "closed" and room["advance_deadline"]:
        advance_time_left = max(0, round(room["advance_deadline"] - time.time(), 1))
    elif room["status"] == "paused" and room["paused_from"] == "closed":
        advance_time_left = round(room["remaining_seconds"], 1)
    player_sets = []
    for auction_set in room["set_order"]:
        set_players = []
        for player in room["auction_players"]:
            if player["auction_set"] != auction_set:
                continue
            if player["id"] in room["sold_ids"] or player["id"] in room["unsold_ids"]:
                continue
            if current and player["id"] == current["id"]:
                player_status = "current"
            elif player["id"] in room["removed_ids"]:
                player_status = "removed"
            elif room["status"] == "unsold_selection":
                player_status = "not_auctioned"
            elif room["status"] == "finished":
                player_status = "not_auctioned"
            else:
                player_status = "upcoming"
            set_players.append(_public_player(player, player_status))
        player_sets.append({"name": auction_set, "players": set_players})
    nominations_by_player = {}
    for participant_id, player_ids in room["nominations"].items():
        participant = room["participants"].get(participant_id)
        if not participant:
            continue
        for player_id in player_ids:
            nominations_by_player.setdefault(player_id, []).append(participant["team_id"])
    player_catalog = {player["id"]: player for player in room["auction_players"]}
    unsold_players = [
        {
            **_public_player(player_catalog[player_id], "unsold"),
            "nominated_by": nominations_by_player.get(player_id, []),
        }
        for player_id in room["unsold_ids"]
        if player_id in player_catalog
    ]
    visible_proposals = [
        proposal for proposal in room["trade_proposals"]
        if viewer_is_host
        or proposal["requester_id"] == viewer_id
        or (
            proposal["target_id"] == viewer_id
            and proposal["status"] != "host_review"
        )
    ]
    trade_remaining = None
    if room["trade_status"] == "open" and room["trade_deadline"]:
        trade_remaining = max(0, round(room["trade_deadline"] - time.time(), 1))
    return {
        "code": room["code"],
        "mode": {
            "id": mode["id"],
            "name": mode["name"],
            "short_name": mode["short_name"],
            "purse": mode["purse"],
            "min_squad": mode["min_squad"],
            "max_squad": mode["max_squad"],
            "max_overseas": mode["max_overseas"],
            "domestic_rule": mode["domestic_rule"],
        },
        "status": room["status"],
        "timer_seconds": room["timer_seconds"],
        "max_bid": room["max_bid"],
        "min_squad": mode.get("min_squad", 18),
        "participants": participants,
        "current_player": current,
        "current_bid": round(room["current_bid"], 2) if room["current_bid"] is not None else None,
        "leader_id": room["leader_id"],
        "leader_name": leader["team_name"] if leader else None,
        "current_set": current["auction_set"] if current else room.get("last_set"),
        "result": room.get("result"),
        "set_order": room["set_order"],
        "time_left": time_left,
        "advance_time_left": advance_time_left,
        "player_sets": player_sets,
        "unsold_players": unsold_players,
        "my_nominations": room["nominations"].get(viewer_id, []),
        "unsold_round_number": room["unsold_round_number"],
        "sold_count": len(room["sold_ids"]),
        "unsold_count": len(room["unsold_ids"]),
        "player_count": len(room["players"]),
        "player_index": room["player_index"],
        "host_id": room["host_id"],
        "viewer_id": viewer_id,
        "spectator_count": sum(
            1 for participant in room["participants"].values()
            if participant.get("active", True) and participant.get("is_spectator", False)
        ),
        "host_participates": room["host_participates"],
        "round": room["round"],
        "sound_event": room["sound_event"],
        "trade_status": room["trade_status"],
        "trade_duration": room["trade_duration"],
        "trade_time_left": trade_remaining,
        "trade_proposals": visible_proposals,
        "trade_history": room["trade_history"],
        "activity_log": room["activity_log"] if viewer_is_host else [],
    }


def _emit_room_state(room):
    for participant in room["participants"].values():
        if participant["online"] and participant["sid"]:
            socketio.emit(
                "room_state",
                _room_state(room, participant["id"]),
                to=participant["sid"],
            )


def _serialized_room(room):
    state = dict(room)
    state.pop("auction_players", None)
    state["players"] = [player["id"] for player in room["players"]]
    state["current_player"] = (
        room["current_player"]["id"] if room["current_player"] else None
    )
    state["sold_ids"] = sorted(room["sold_ids"])
    state["removed_ids"] = sorted(room["removed_ids"])
    participants = {}
    for participant_id, participant in room["participants"].items():
        stored_participant = dict(participant)
        credential = stored_participant.pop("credential")
        if stored_participant.pop("_credential_hashed", False):
            stored_participant["credential_hash"] = credential
        else:
            stored_participant["credential_hash"] = hashlib.sha256(
                credential.encode("utf-8")
            ).hexdigest()
        stored_participant["sid"] = None
        stored_participant["online"] = False
        participants[participant_id] = stored_participant
    state["participants"] = participants
    return state


def _persist_rooms(codes):
    room_states = [
        (code, _rooms[code])
        for code in sorted(set(codes))
        if code in _rooms
    ]
    for _, room in room_states:
        _emit_room_state(room)
    try:
        save_rooms([
            (code, _serialized_room(room))
            for code, room in room_states
        ])
    except (SQLAlchemyError, TypeError, ValueError):
        app.logger.exception("Could not save auction room state")
        notified_sids = set()
        for code, _ in room_states:
            committed = _durable_rooms.get(code)
            if committed is None:
                _rooms.pop(code, None)
                continue
            _rooms[code] = copy.deepcopy(committed)
            restored = _rooms[code]
            for participant in restored["participants"].values():
                sid = participant["sid"]
                if participant["online"] and sid:
                    notified_sids.add(sid)
                    socketio.emit(
                        "persistence_error",
                        {"message": "A room update could not be saved and was rolled back."},
                        to=sid,
                    )
            _emit_room_state(restored)
        return False, notified_sids

    for code, room in room_states:
        _durable_rooms[code] = copy.deepcopy(room)
    return True, set()


def _queue_room_persistence(code):
    global _persistence_worker_running
    with _persistence_queue_lock:
        _pending_persistence.add(code)
        if _persistence_worker_running:
            return
        _persistence_worker_running = True
    socketio.start_background_task(_persistence_worker)


def _persistence_worker():
    global _persistence_worker_running
    while True:
        with _persistence_queue_lock:
            if not _pending_persistence:
                _persistence_worker_running = False
                return
            code = _pending_persistence.pop()

        with _rooms_lock:
            room = _rooms.get(code)
            if not room:
                continue
            snapshot = copy.deepcopy(_serialized_room(room))

        try:
            save_rooms([(code, snapshot)])
        except (SQLAlchemyError, TypeError, ValueError):
            app.logger.exception("Could not save auction room state")
            with _persistence_queue_lock:
                should_notify = code not in _persistence_error_rooms
                _persistence_error_rooms.add(code)
                _pending_persistence.add(code)
            if should_notify:
                with _rooms_lock:
                    room = _rooms.get(code)
                    if room:
                        for participant in room["participants"].values():
                            if participant["online"] and participant["sid"]:
                                socketio.emit(
                                    "persistence_error",
                                    {
                                        "message": (
                                            "Room changes are not saving yet. "
                                            "They will be retried automatically."
                                        )
                                    },
                                    to=participant["sid"],
                                )
            socketio.sleep(1)
            continue

        with _persistence_queue_lock:
            _persistence_error_rooms.discard(code)


def _broadcast(room):
    pending = getattr(_persistence_context, "pending_rooms", None)
    if pending is not None:
        pending.add(room["code"])
        return True
    if app.config.get("TESTING"):
        return _persist_rooms([room["code"]])[0]
    _emit_room_state(room)
    _queue_room_persistence(room["code"])
    return True


def _persist_socket_event(handler):
    @wraps(handler)
    def wrapped(data=None):
        with _rooms_lock:
            _persistence_context.pending_rooms = set()
            try:
                result = handler(data)
                pending = _persistence_context.pending_rooms
                if isinstance(result, dict) and result.get("ok"):
                    code = result.get("code")
                    if code in _rooms:
                        pending.add(code)
                if pending:
                    if app.config.get("TESTING"):
                        saved, notified_sids = _persist_rooms(pending)
                        if not saved:
                            sid = request.sid
                            if sid not in notified_sids:
                                socketio.emit(
                                    "persistence_error",
                                    {"message": "A room update could not be saved and was rolled back."},
                                    to=sid,
                                )
                            return _ack_error(
                                "The room update could not be saved. It was rolled back; please try again."
                            )
                    else:
                        for code in pending:
                            room = _rooms.get(code)
                            if room:
                                _emit_room_state(room)
                                _queue_room_persistence(code)
                return result
            finally:
                _persistence_context.pending_rooms = None
    return wrapped


def _ack_error(message):
    return {"ok": False, "error": message}


def _ack_room(room, participant, credential):
    return {
        "ok": True,
        "code": room["code"],
        "participant_id": participant["id"],
        "credential": credential,
        "is_host": _is_host(room, participant),
        "state": _room_state(room, participant["id"]),
    }


def _ordered_players(mode_id, player_ids=None, set_order=None):
    mode = MODES[mode_id]
    included = set(player_ids) if player_ids is not None else None
    ordered = []
    for auction_set in set_order or mode["set_order"]:
        set_players = [
            player for player in mode["players"]
            if player["auction_set"] == auction_set
            and (included is None or player["id"] in included)
        ]
        random.SystemRandom().shuffle(set_players)
        ordered.extend(set_players)
    return ordered


def _make_room(mode_id, timer_seconds, host_participates, max_bid=25.0):
    code = _new_code()
    set_order = list(MODES[mode_id]["set_order"])
    if set_order and set_order[0] == "Marquee":
        remaining_sets = set_order[1:]
        random.SystemRandom().shuffle(remaining_sets)
        set_order = [set_order[0], *remaining_sets]
    else:
        random.SystemRandom().shuffle(set_order)
    players = _ordered_players(mode_id, set_order=set_order)
    return {
        "code": code,
        "mode_id": mode_id,
        "status": "waiting",
        "timer_seconds": timer_seconds,
        "max_bid": max_bid,
        "host_participates": host_participates,
        "set_order": set_order,
        "host_id": None,
        "participants": {},
        "players": players,
        "auction_players": players,
        "player_index": -1,
        "current_player": None,
        "current_bid": None,
        "leader_id": None,
        "sold_ids": set(),
        "removed_ids": set(),
        "unsold_ids": [],
        "nominations": {},
        "unsold_round_number": 0,
        "round": "main",
        "result": None,
        "deadline": None,
        "advance_deadline": None,
        "remaining_seconds": None,
        "paused_from": None,
        "turn_id": 0,
        "sound_event_id": 0,
        "sound_event": None,
        "trade_status": "waiting",
        "trade_duration": None,
        "trade_deadline": None,
        "trade_turn_id": 0,
        "trade_proposals": [],
        "trade_history": [],
        "trade_id_counter": 0,
        "activity_log": [],
    }


def _add_participant(room, name, team, sid, is_host=False, is_spectator=False):
    mode = MODES[room["mode_id"]]
    is_spectator = is_spectator or team is None
    participant_id = uuid.uuid4().hex
    credential = secrets.token_urlsafe(32)
    participant = {
        "id": participant_id,
        "credential": credential,
        "name": name.strip()[:28],
        "active": True,
        "team_id": None if is_spectator else team["id"],
        "team_name": "Spectator" if is_spectator else team["name"],
        "team_country": "" if is_spectator else team["country"],
        "sid": sid,
        "online": True,
        "can_bid": False if is_spectator else (not is_host or room["host_participates"]),
        "is_spectator": is_spectator,
        "purse": mode["purse"],
        "spent": 0.0,
        "squad": [],
    }
    room["participants"][participant_id] = participant
    room["nominations"][participant_id] = []
    if is_host:
        room["host_id"] = participant_id
    return participant, credential


def _get_room_action(data, allow_inactive=False):
    code = str(data.get("code", "")).strip().upper()
    room = _rooms.get(code)
    if not room:
        return None, None, _ack_error("Room not found. Check the code and try again.")
    participant = _participant(room, data.get("participant_id"), data.get("credential"))
    if not participant:
        return room, None, _ack_error("Your room session is no longer valid. Rejoin using the room code.")
    if not participant.get("active", True) and not allow_inactive:
        return room, None, _ack_error("You left this auction. Continue from your dashboard to rejoin.")
    return room, participant, None


def _finish_player(room, forced=False):
    current = room["current_player"]
    if not current:
        return
    room["last_set"] = current["auction_set"]
    if room["leader_id"]:
        buyer = room["participants"][room["leader_id"]]
        overseas = _is_overseas(MODES[room["mode_id"]], current, buyer)
        buyer["purse"] = round(buyer["purse"] - room["current_bid"], 2)
        buyer["spent"] = round(buyer["spent"] + room["current_bid"], 2)
        buyer["squad"].append({
            "id": current["id"],
            "name": current["name"],
            "country": current["country"],
            "flag": current["flag"],
            "role": current["role"],
            "price": room["current_bid"],
            "overseas": overseas,
            "stats": current.get("stats", ""),
            "batting_position": current.get("batting_position", ""),
            "batting_style": current.get("batting_style", ""),
            "bowling_style": current.get("bowling_style", ""),
            "auction_set": current.get("auction_set", ""),
        })
        room["sold_ids"].add(current["id"])
        room["unsold_ids"] = [
            player_id for player_id in room["unsold_ids"]
            if player_id != current["id"]
        ]
        room["result"] = {
            "type": "sold",
            "player": current["name"],
            "team": buyer["team_name"],
            "price": room["current_bid"],
            "forced": forced,
        }
    else:
        if current["id"] not in room["unsold_ids"]:
            room["unsold_ids"].append(current["id"])
        room["result"] = {"type": "unsold", "player": current["name"], "forced": forced}
    room["status"] = "closed"
    room["deadline"] = None
    room["remaining_seconds"] = None
    room["current_player"] = None
    room["current_bid"] = None
    room["leader_id"] = None
    _set_sound(room, room["result"]["type"])
    _schedule_auto_advance(room)


def _start_timer(room):
    room["status"] = "live"
    room["deadline"] = time.time() + room["timer_seconds"]
    room["advance_deadline"] = None
    room["remaining_seconds"] = None
    room["paused_from"] = None
    room["turn_id"] += 1
    turn_id = room["turn_id"]
    code = room["code"]
    socketio.start_background_task(_timer_worker, code, turn_id)


def _schedule_auto_advance(room, delay_seconds=2):
    room["advance_deadline"] = time.time() + delay_seconds
    room["deadline"] = None
    room["remaining_seconds"] = None
    room["paused_from"] = None
    room["turn_id"] += 1
    socketio.start_background_task(
        _auto_advance_worker, room["code"], room["turn_id"]
    )


def _timer_worker(code, turn_id):
    while True:
        socketio.sleep(0.1)
        with _rooms_lock:
            room = _rooms.get(code)
            if not room or room["turn_id"] != turn_id or room["status"] != "live":
                return
            if room["deadline"] and room["deadline"] <= time.time():
                _finish_player(room)
                if not _broadcast(room):
                    return
                return


def _auto_advance_worker(code, turn_id):
    while True:
        socketio.sleep(0.1)
        with _rooms_lock:
            room = _rooms.get(code)
            if not room or room["turn_id"] != turn_id or room["status"] != "closed":
                return
            if room["advance_deadline"] and room["advance_deadline"] <= time.time():
                room["advance_deadline"] = None
                _advance(room)
                if not _broadcast(room):
                    return
                return


def _advance(room):
    if room["player_index"] + 1 < len(room["players"]):
        room["player_index"] += 1
        room["current_player"] = room["players"][room["player_index"]]
    elif room["unsold_ids"] and room["unsold_round_number"] < _MAX_UNSOLD_ROUNDS:
        room["status"] = "unsold_selection"
        room["current_player"] = None
        room["current_bid"] = None
        room["leader_id"] = None
        room["deadline"] = None
        room["advance_deadline"] = None
        room["remaining_seconds"] = None
        room["paused_from"] = None
        room["nominations"] = {
            participant_id: []
            for participant_id in room["participants"]
        }
        _record_activity(
            room,
            "system",
            "unsold_selection_opened",
            {"round": room["unsold_round_number"] + 1},
        )
        return False
    else:
        room["status"] = "finished"
        room["current_player"] = None
        room["deadline"] = None
        room["advance_deadline"] = None
        room["remaining_seconds"] = None
        room["paused_from"] = None
        _set_sound(room, "complete")
        _record_activity(room, "system", "auction_completed")
        return False
    room["current_bid"] = None
    room["leader_id"] = None
    room["result"] = None
    _start_timer(room)
    return True


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/config")
def public_config():
    modes = []
    for mode in MODES.values():
        modes.append({
            "id": mode["id"],
            "name": mode["name"],
            "short_name": mode["short_name"],
            "description": mode["description"],
            "teams": mode["teams"],
            "purse": mode["purse"],
            "min_squad": mode["min_squad"],
            "max_squad": mode["max_squad"],
            "max_overseas": mode["max_overseas"],
            "player_count": len(mode["players"]),
        })
    return jsonify({"modes": modes})


@app.route("/health")
def health():
    return jsonify({"ok": True})


@app.route("/api/rooms/<code>")
def room_lookup(code):
    with _rooms_lock:
        room = _rooms.get(code.strip().upper())
        if not room:
            return jsonify({"error": "Room not found."}), 404
        mode = MODES[room["mode_id"]]
        selected = {
            participant["team_id"]
            for participant in room["participants"].values()
            if participant.get("active", True) and not participant.get("is_spectator", False)
        }
        return jsonify({
            "code": room["code"],
            "mode_id": room["mode_id"],
            "mode_name": mode["name"],
            "teams": [
                dict(team, taken=team["id"] in selected)
                for team in mode["teams"]
            ],
            "status": room["status"],
            "max_bid": room["max_bid"],
            "participants": sum(
                1 for participant in room["participants"].values()
                if participant.get("active", True) and not participant.get("is_spectator", False)
            ),
            "spectator_count": sum(
                1 for participant in room["participants"].values()
                if participant.get("active", True) and participant.get("is_spectator", False)
            ),
        })


@socketio.on("create_room")
@_persist_socket_event
def create_room(data):
    data = data or {}
    mode_id = str(data.get("mode_id", ""))
    name = str(data.get("name", "")).strip()
    timer_seconds = data.get("timer_seconds", 5)
    try:
        max_bid = float(data.get("max_bid", 25))
    except (TypeError, ValueError):
        return _ack_error("Choose a maximum bid of ₹25 crore or ₹30 crore.")
    if "join_as_spectator" in data:
        join_as_spectator = bool(data.get("join_as_spectator", False))
    else:
        host_participates = bool(data.get("host_participates", True))
        join_as_spectator = not host_participates
    host_participates = not join_as_spectator
    team = None if join_as_spectator else _team(mode_id, data.get("team_id"))
    if not _mode(mode_id):
        return _ack_error("Choose a valid auction format.")
    if not name or len(name) > 28:
        return _ack_error("Enter a name between 1 and 28 characters.")
    if not join_as_spectator and not team:
        return _ack_error("Choose a valid team.")
    if isinstance(timer_seconds, bool) or timer_seconds not in _ALLOWED_TIMERS:
        return _ack_error("Choose a timer of 2, 5, 8 or 10 seconds.")
    if max_bid not in _ALLOWED_MAX_BIDS:
        return _ack_error("Choose a maximum bid of ₹25 crore or ₹30 crore.")
    if any(player["base_price"] > max_bid for player in MODES[mode_id]["players"]):
        return _ack_error("The selected maximum bid is below a player’s base price.")
    with _rooms_lock:
        room = _make_room(mode_id, timer_seconds, host_participates, float(max_bid))
        participant, credential = _add_participant(
            room, name, team, request.sid, True, is_spectator=join_as_spectator
        )
        _rooms[room["code"]] = room
        socket_join_room(room["code"])
        return _ack_room(room, participant, credential)


@socketio.on("join_room")
@_persist_socket_event
def join_existing_room(data):
    data = data or {}
    code = str(data.get("code", "")).strip().upper()
    name = str(data.get("name", "")).strip()
    team_id = str(data.get("team_id", ""))
    participant_id = str(data.get("participant_id", ""))
    credential = str(data.get("credential", ""))
    is_spectator = bool(data.get("is_spectator", False))
    with _rooms_lock:
        room = _rooms.get(code)
        if not room:
            return _ack_error("Room not found. Check the code and try again.")
        existing = _participant(room, participant_id, credential) if participant_id else None
        if existing:
            if not existing.get("active", True):
                return _ack_error("Use Continue from your dashboard and choose an available team.")
            if existing["sid"]:
                leave_room(code, sid=existing["sid"])
            existing["sid"] = request.sid
            existing["online"] = True
            socket_join_room(code)
            _broadcast(room)
            return _ack_room(room, existing, credential)
        team = _team(room["mode_id"], team_id)
        if not name or len(name) > 28:
            return _ack_error("Enter a name between 1 and 28 characters.")
        if not is_spectator and not team:
            return _ack_error("Choose a valid team.")
        if room["status"] in {"finished"}:
            return _ack_error("This auction has already ended.")
        active_participants = [
            participant for participant in room["participants"].values()
            if participant.get("active", True)
        ]
        if len(active_participants) >= 10 and not is_spectator:
            return _ack_error("This room is full (10 participants maximum).")
        if is_spectator:
            participant, credential = _add_participant(
                room, name, None, request.sid, False, is_spectator=True
            )
            socket_join_room(room["code"])
            _broadcast(room)
            return _ack_room(room, participant, credential)
        if any(p["team_id"] == team_id for p in active_participants):
            return _ack_error("That team has already been selected in this room.")
        participant, credential = _add_participant(room, name, team, request.sid)
        socket_join_room(code)
        _broadcast(room)
        return _ack_room(room, participant, credential)


@socketio.on("reconnect_room")
@_persist_socket_event
def reconnect_room(data):
    data = data or {}
    with _rooms_lock:
        room, participant, error = _get_room_action(data, allow_inactive=True)
        if error:
            return error
        if not participant.get("active", True):
            if room["status"] == "finished":
                return _ack_error("This auction has already ended.")
            team_id = str(data.get("team_id", ""))
            if not team_id:
                return {
                    "ok": True,
                    "code": room["code"],
                    "needs_team": True,
                    "teams": _available_teams(room),
                    "state": _room_state(room, participant["id"]),
                }
            team = _team(room["mode_id"], team_id)
            if not team:
                return _ack_error("Choose a valid team.")
            if any(
                other.get("active", True) and other["team_id"] == team_id
                for other in room["participants"].values()
                if other["id"] != participant["id"]
            ):
                return _ack_error("That team has already been selected in this room.")
            participant.update({
                "team_id": team["id"],
                "team_name": team["name"],
                "team_country": team["country"],
                "active": True,
            })
        if participant["sid"]:
            leave_room(room["code"], sid=participant["sid"])
        participant["sid"] = request.sid
        participant["online"] = True
        socket_join_room(room["code"])
        _broadcast(room)
        return _ack_room(room, participant, str(data.get("credential", "")))


def _release_participant(room, participant):
    mode = MODES[room["mode_id"]]
    released_player_ids = [player["id"] for player in participant["squad"]]
    for player_id in released_player_ids:
        room["sold_ids"].discard(player_id)
        if player_id not in room["unsold_ids"]:
            room["unsold_ids"].append(player_id)

    participant["squad"] = []
    participant["purse"] = mode["purse"]
    participant["spent"] = 0.0
    participant["active"] = False
    participant["online"] = False
    participant["sid"] = None
    participant["team_id"] = None
    participant["team_name"] = ""
    participant["team_country"] = ""
    room["nominations"][participant["id"]] = []

    if room["leader_id"] == participant["id"] and room["status"] == "live":
        room["leader_id"] = None
        room["current_bid"] = None
        room["deadline"] = time.time() + room["timer_seconds"]
        room["turn_id"] += 1
        socketio.start_background_task(
            _timer_worker, room["code"], room["turn_id"]
        )
    elif (
        room["leader_id"] == participant["id"]
        and room["status"] == "paused"
        and room["paused_from"] == "live"
    ):
        room["leader_id"] = None
        room["current_bid"] = None
        room["remaining_seconds"] = room["timer_seconds"]
        room["turn_id"] += 1

    return released_player_ids


@socketio.on("leave_room")
@_persist_socket_event
def leave_room_event(data):
    data = data or {}
    with _rooms_lock:
        room, participant, error = _get_room_action(data)
        if error:
            return error
        if not participant.get("active", True):
            return _ack_error("You have already left this auction.")

        released_player_ids = _release_participant(room, participant)
        _record_activity(
            room,
            participant["name"],
            "participant_left",
            {"released_players": len(released_player_ids)},
        )
        leave_room(room["code"], sid=request.sid)
        _broadcast(room)
        return {"ok": True, "code": room["code"]}


def _trade_player_snapshot(player):
    return {
        "id": player["id"],
        "name": player["name"],
        "country": player["country"],
        "flag": player["flag"],
        "role": player["role"],
        "price": round(float(player["price"]), 2),
        "overseas": bool(player["overseas"]),
        "stats": player.get("stats", ""),
        "batting_position": player.get("batting_position", ""),
        "batting_style": player.get("batting_style", ""),
        "bowling_style": player.get("bowling_style", ""),
        "auction_set": player.get("auction_set", ""),
    }


def _evaluate_trade(room, requester, target, offered_ids, requested_ids):
    if not requester or not target:
        return None, "One of the teams is no longer available."
    if requester["id"] == target["id"]:
        return None, "Choose another team's squad."
    if not isinstance(offered_ids, list) or not isinstance(requested_ids, list):
        return None, "Select players to offer and request."
    if not offered_ids or not requested_ids:
        return None, "A trade must include at least one player from each team."
    if not all(isinstance(player_id, str) for player_id in offered_ids + requested_ids):
        return None, "Select valid players for the trade."
    if len(set(offered_ids)) != len(offered_ids) or len(set(requested_ids)) != len(requested_ids):
        return None, "A player can only appear once in a trade."

    requester_squad = requester["squad"]
    target_squad = target["squad"]
    offered = {player["id"]: player for player in requester_squad}
    requested = {player["id"]: player for player in target_squad}
    if any(player_id not in offered for player_id in offered_ids):
        return None, "Every offered player must belong to your team."
    if any(player_id not in requested for player_id in requested_ids):
        return None, "Every requested player must belong to the selected team."

    new_requester = [
        dict(player) for player in requester_squad
        if player["id"] not in offered_ids
    ]
    new_target = [
        dict(player) for player in target_squad
        if player["id"] not in requested_ids
    ]
    mode = MODES[room["mode_id"]]
    for player_id in requested_ids:
        incoming = dict(requested[player_id])
        incoming["overseas"] = _is_overseas(mode, incoming, requester)
        new_requester.append(incoming)
    for player_id in offered_ids:
        incoming = dict(offered[player_id])
        incoming["overseas"] = _is_overseas(mode, incoming, target)
        new_target.append(incoming)

    for team, squad in ((requester, new_requester), (target, new_target)):
        if len(squad) < mode.get("min_squad", 18):
            return None, f"{team['team_name']} would have fewer than 18 players."
        if len(squad) > mode["max_squad"]:
            return None, f"{team['team_name']} would exceed the 25-player squad limit."
        overseas_count = sum(1 for player in squad if player["overseas"])
        if overseas_count > mode["max_overseas"]:
            return None, f"{team['team_name']} would exceed the overseas-player limit."

    purse_cap = float(mode["purse"])
    requester_raw = round(purse_cap - sum(float(p["price"]) for p in new_requester), 2)
    target_raw = round(purse_cap - sum(float(p["price"]) for p in new_target), 2)
    financial_flags = []
    for team, raw_purse in ((requester, requester_raw), (target, target_raw)):
        if raw_purse < 0:
            financial_flags.append({
                "team_id": team["id"],
                "team_name": team["team_name"],
                "calculated_purse": raw_purse,
                "reason": "purse_below_zero",
            })
        elif raw_purse > purse_cap:
            financial_flags.append({
                "team_id": team["id"],
                "team_name": team["team_name"],
                "calculated_purse": raw_purse,
                "reason": "purse_over_limit",
            })
    return {
        "requester_squad": new_requester,
        "target_squad": new_target,
        "requester_purse": min(purse_cap, max(0.0, requester_raw)),
        "target_purse": min(purse_cap, max(0.0, target_raw)),
        "requester_raw_purse": requester_raw,
        "target_raw_purse": target_raw,
        "financial_flags": financial_flags,
    }, None


def _close_trade_window(room, actor):
    room["trade_status"] = "closed"
    room["trade_deadline"] = None
    room["trade_turn_id"] += 1
    for proposal in room["trade_proposals"]:
        if proposal["status"] in {"host_review", "pending_response"}:
            proposal["status"] = "expired"
            proposal["reason"] = "The trade window closed before this proposal was resolved."
            proposal["updated_at"] = datetime.now(timezone.utc).isoformat()
            _record_trade_history(room, proposal, "expired", proposal["reason"])
    _record_activity(room, actor, "trade_window_closed")


def _trade_timer_worker(code, turn_id):
    while True:
        socketio.sleep(0.5)
        with _rooms_lock:
            room = _rooms.get(code)
            if (
                not room or room["trade_turn_id"] != turn_id
                or room["trade_status"] != "open"
            ):
                return
            if room["trade_deadline"] and room["trade_deadline"] <= time.time():
                _close_trade_window(room, "system")
                if not _broadcast(room):
                    return
                return


@socketio.on("room_action")
@_persist_socket_event
def room_action(data):
    data = data or {}
    action = str(data.get("action", ""))
    with _rooms_lock:
        room, participant, error = _get_room_action(data)
        if error:
            return error
        host_only = {
            "start", "pause", "end", "start_unsold_round",
            "start_trade", "close_trade", "set_timer", "remove_team",
        }
        if action in host_only and not _is_host(room, participant):
            return _ack_error("Only the auction host can do that.")
        if action == "start":
            if room["status"] != "waiting":
                return _ack_error("The auction has already started.")
            _advance(room)
            _record_activity(room, participant["name"], "auction_started")
        elif action == "pause":
            if room["status"] == "paused":
                remaining = room["remaining_seconds"]
                paused_from = room["paused_from"]
                room["remaining_seconds"] = None
                room["paused_from"] = None
                room["turn_id"] += 1
                if paused_from == "live":
                    room["status"] = "live"
                    room["deadline"] = time.time() + remaining
                    socketio.start_background_task(
                        _timer_worker, room["code"], room["turn_id"]
                    )
                elif paused_from == "closed":
                    room["status"] = "closed"
                    room["advance_deadline"] = time.time() + remaining
                    socketio.start_background_task(
                        _auto_advance_worker, room["code"], room["turn_id"]
                    )
                else:
                    return _ack_error("This auction cannot be resumed from its current state.")
                _record_activity(room, participant["name"], "auction_resumed")
            elif room["status"] == "live":
                room["remaining_seconds"] = max(0, room["deadline"] - time.time())
                room["deadline"] = None
                room["status"] = "paused"
                room["paused_from"] = "live"
                room["turn_id"] += 1
                _record_activity(room, participant["name"], "auction_paused")
            elif room["status"] == "closed" and room["advance_deadline"]:
                room["remaining_seconds"] = max(
                    0, room["advance_deadline"] - time.time()
                )
                room["advance_deadline"] = None
                room["status"] = "paused"
                room["paused_from"] = "closed"
                room["turn_id"] += 1
                _record_activity(room, participant["name"], "auction_paused")
            else:
                return _ack_error("There is no active auction timer to pause.")
        elif action == "end":
            if room["status"] == "finished":
                return _ack_error("The auction has already ended.")
            if room["current_player"]:
                if room["leader_id"]:
                    _finish_player(room, forced=True)
                elif room["current_player"]["id"] not in room["unsold_ids"]:
                    room["unsold_ids"].append(room["current_player"]["id"])
                    room["result"] = {
                        "type": "unsold",
                        "player": room["current_player"]["name"],
                        "forced": True,
                    }
            room["status"] = "finished"
            room["current_player"] = None
            room["deadline"] = None
            room["advance_deadline"] = None
            room["remaining_seconds"] = None
            room["paused_from"] = None
            room["current_bid"] = None
            room["leader_id"] = None
            room["turn_id"] += 1
            _set_sound(room, "complete")
            _record_activity(room, participant["name"], "auction_ended")
        elif action == "set_timer":
            try:
                timer_seconds = int(data.get("timer_seconds"))
            except (TypeError, ValueError):
                timer_seconds = None
            if timer_seconds not in _ALLOWED_TIMERS or isinstance(
                data.get("timer_seconds"), bool
            ):
                return _ack_error("Choose a timer of 2, 5, 8 or 10 seconds.")
            if room["status"] not in {"live", "paused"} or not room["current_player"]:
                return _ack_error("The bid timer can only be changed during an active player.")
            if room["status"] == "paused" and room["paused_from"] != "live":
                return _ack_error("The bid timer cannot be changed during an intermission.")
            room["timer_seconds"] = timer_seconds
            room["turn_id"] += 1
            if room["status"] == "live":
                room["deadline"] = time.time() + timer_seconds
                socketio.start_background_task(
                    _timer_worker, room["code"], room["turn_id"]
                )
            else:
                room["remaining_seconds"] = timer_seconds
            _record_activity(
                room, participant["name"], "bid_timer_changed",
                {"timer_seconds": timer_seconds},
            )
        elif action == "remove_team":
            target_id = str(data.get("target_id", ""))
            target = room["participants"].get(target_id)
            if room["status"] == "finished":
                return _ack_error("A team cannot be removed after the auction has ended.")
            if not target or not target.get("active", True) or not target.get("can_bid"):
                return _ack_error("Choose a team that is currently playing.")
            if target["id"] == participant["id"] or target["id"] == room["host_id"]:
                return _ack_error("The host cannot remove themselves.")

            target_sid = target.get("sid")
            target_team_id = target.get("team_id")
            target_team_name = target.get("team_name")
            released_player_ids = _release_participant(room, target)
            if target_sid:
                socketio.emit(
                    "removed_from_room",
                    {"code": room["code"], "participant_id": target["id"]},
                    to=target_sid,
                )
                leave_room(room["code"], sid=target_sid)
            _record_activity(
                room,
                participant["name"],
                "participant_removed",
                {
                    "participant_id": target["id"],
                    "team_id": target_team_id,
                    "team_name": target_team_name,
                    "released_players": len(released_player_ids),
                },
            )
        elif action == "start_unsold_round":
            if room["status"] != "unsold_selection":
                return _ack_error("The unsold-player selection phase is not open.")
            if room["unsold_round_number"] >= _MAX_UNSOLD_ROUNDS:
                return _ack_error("No more unsold rounds are available.")
            selected_ids = {
                player_id
                for player_ids in room["nominations"].values()
                for player_id in player_ids
            }
            selected_ids.intersection_update(room["unsold_ids"])
            if not selected_ids:
                return _ack_error("Teams have not selected any unsold players.")
            room["players"] = _ordered_players(
                room["mode_id"], selected_ids, room["set_order"]
            )
            room["unsold_ids"] = [
                player_id for player_id in room["unsold_ids"]
                if player_id not in selected_ids
            ]
            room["player_index"] = -1
            room["unsold_round_number"] += 1
            room["round"] = f"unsold_{room['unsold_round_number']}"
            room["result"] = None
            _record_activity(
                room,
                participant["name"],
                "unsold_round_started",
                {"round": room["unsold_round_number"], "player_count": len(selected_ids)},
            )
            _advance(room)
        elif action == "start_trade":
            try:
                duration = int(data.get("duration_minutes"))
            except (TypeError, ValueError):
                duration = None
            if room["status"] != "finished":
                return _ack_error("Trading starts after the auction is complete.")
            if room["trade_status"] != "waiting":
                return _ack_error("The trade window has already been opened or closed.")
            if isinstance(duration, bool) or duration not in _ALLOWED_TRADE_DURATIONS:
                return _ack_error("Choose a trade duration from 5 to 25 minutes.")
            room["trade_status"] = "open"
            room["trade_duration"] = duration
            room["trade_deadline"] = time.time() + duration * 60
            room["trade_turn_id"] += 1
            socketio.start_background_task(
                _trade_timer_worker, room["code"], room["trade_turn_id"]
            )
            _record_activity(
                room, participant["name"], "trade_window_opened",
                {"duration_minutes": duration},
            )
        elif action == "close_trade":
            if room["trade_status"] != "open":
                return _ack_error("The trade window is not open.")
            _close_trade_window(room, participant["name"])
        else:
            return _ack_error("Unknown auction control.")
        _broadcast(room)
        return {"ok": True}


@socketio.on("place_bid")
@_persist_socket_event
def place_bid(data):
    data = data or {}
    with _rooms_lock:
        room, participant, error = _get_room_action(data)
        if error:
            return error
        if room["status"] != "live" or not room["current_player"]:
            return _ack_error("Bidding is not open.")
        if room["deadline"] and room["deadline"] <= time.time():
            _finish_player(room)
            _broadcast(room)
            return _ack_error("Bidding time expired.")
        if not participant["can_bid"]:
            return _ack_error("The host is observing and cannot bid in this room.")
        if room["leader_id"] == participant["id"]:
            return _ack_error("Your team already leads this bid.")
        mode = MODES[room["mode_id"]]
        player = room["current_player"]
        if len(participant["squad"]) >= mode["max_squad"]:
            return _ack_error("Your squad is full.")
        overseas_count = sum(1 for item in participant["squad"] if item["overseas"])
        overseas = _is_overseas(mode, player, participant)
        if overseas and overseas_count >= mode["max_overseas"]:
            return _ack_error("Your team has reached its overseas-player limit.")
        requested_bid = data.get("bid_amount")
        if requested_bid is None:
            bid = (
                player["base_price"]
                if room["current_bid"] is None
                else round(room["current_bid"] + _next_increment(room["current_bid"]), 2)
            )
            if room["current_bid"] is not None and bid > room["max_bid"]:
                bid = room["max_bid"]
        else:
            try:
                if isinstance(requested_bid, bool):
                    raise ValueError
                bid = float(requested_bid)
            except (TypeError, ValueError):
                return _ack_error("Choose a valid direct bid amount.")
            if not math.isfinite(bid):
                return _ack_error(
                    "Choose a direct bid in ₹5 crore increments, below the room maximum."
                )
            if bid >= room["max_bid"]:
                return _ack_error(
                    "Choose a direct bid in ₹5 crore increments, below the room maximum."
                )
            bid_cents = round(bid * 100)
            if (
                abs(bid * 100 - bid_cents) > 0.000001
                or bid_cents % 500 != 0
            ):
                return _ack_error(
                    "Choose a direct bid in ₹5 crore increments, below the room maximum."
                )
            minimum_bid = (
                player["base_price"]
                if room["current_bid"] is None
                else room["current_bid"]
            )
            if bid <= minimum_bid:
                return _ack_error("A direct bid must exceed the base price or current bid.")
        if bid > room["max_bid"]:
            return _ack_error("This player’s base price exceeds the room’s maximum bid.")
        if bid > participant["purse"] + 0.00001:
            return _ack_error("Your remaining purse is too low for this bid.")
        room["current_bid"] = bid
        room["leader_id"] = participant["id"]
        _set_sound(room, "bid")
        _record_activity(
            room, participant["name"], "bid_placed",
            {"player_id": player["id"], "bid": bid},
        )
        if bid >= room["max_bid"]:
            _broadcast(room)
            _finish_player(room)
            _broadcast(room)
            return {"ok": True, "bid": bid}
        room["deadline"] = time.time() + room["timer_seconds"]
        room["turn_id"] += 1
        socketio.start_background_task(_timer_worker, room["code"], room["turn_id"])
        _broadcast(room)
        return {"ok": True, "bid": bid}


@socketio.on("nominate_unsold")
@_persist_socket_event
def nominate_unsold(data):
    data = data or {}
    with _rooms_lock:
        room, participant, error = _get_room_action(data)
        if error:
            return error
        player_id = str(data.get("player_id", ""))
        selected = data.get("selected")
        if room["status"] != "unsold_selection":
            return _ack_error("Unsold players can only be selected during the selection phase.")
        if not participant["can_bid"]:
            return _ack_error("Only a team owner can nominate unsold players.")
        if player_id not in room["unsold_ids"] or player_id in room["removed_ids"]:
            return _ack_error("That player is not available in the unsold list.")
        nominations = room["nominations"].setdefault(participant["id"], [])
        if selected is True and player_id not in nominations:
            nominations.append(player_id)
        elif selected is False and player_id in nominations:
            nominations.remove(player_id)
        else:
            return {"ok": True}
        _record_activity(
            room, participant["name"], "unsold_player_nominated",
            {"player_id": player_id, "selected": selected},
        )
        _broadcast(room)
        return {"ok": True}


@socketio.on("propose_trade")
@_persist_socket_event
def propose_trade(data):
    data = data or {}
    with _rooms_lock:
        room, requester, error = _get_room_action(data)
        if error:
            return error
        if room["trade_status"] != "open" or room["trade_deadline"] <= time.time():
            if room["trade_status"] == "open":
                _close_trade_window(room, "system")
                _broadcast(room)
            return _ack_error("The trade window is not open.")
        if not requester["can_bid"]:
            return _ack_error("Only a team owner can propose trades.")
        target = room["participants"].get(str(data.get("target_id", "")))
        if not target:
            return _ack_error("Choose a valid team to trade with.")
        offered_ids = data.get("offered_ids")
        requested_ids = data.get("requested_ids")
        outcome, validation_error = _evaluate_trade(
            room, requester, target, offered_ids, requested_ids
        )
        if validation_error:
            _record_activity(
                room, requester["name"], "trade_proposal_invalid",
                {"target_team": target["team_id"], "reason": validation_error},
            )
            _broadcast(room)
            return _ack_error(f"TRADE INVALID: {validation_error}")

        requester_players = {
            player["id"]: player for player in requester["squad"]
        }
        target_players = {player["id"]: player for player in target["squad"]}
        room["trade_id_counter"] += 1
        proposal = {
            "id": str(room["trade_id_counter"]),
            "requester_id": requester["id"],
            "requester_team_id": requester["team_id"],
            "requester_team_name": requester["team_name"],
            "target_id": target["id"],
            "target_team_id": target["team_id"],
            "target_team_name": target["team_name"],
            "offered": [
                _trade_player_snapshot(requester_players[player_id])
                for player_id in offered_ids
            ],
            "requested": [
                _trade_player_snapshot(target_players[player_id])
                for player_id in requested_ids
            ],
            "status": "host_review" if outcome["financial_flags"] else "pending_response",
            "host_approved": False,
            "financial_flags": outcome["financial_flags"],
            "reason": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        room["trade_proposals"].append(proposal)
        _record_activity(
            room, requester["name"], "trade_proposed",
            {"proposal_id": proposal["id"], "target_team": target["team_id"]},
        )
        _broadcast(room)
        return {"ok": True, "proposal_id": proposal["id"], "status": proposal["status"]}


@socketio.on("host_trade_decision")
@_persist_socket_event
def host_trade_decision(data):
    data = data or {}
    with _rooms_lock:
        room, host, error = _get_room_action(data)
        if error:
            return error
        if not _is_host(room, host):
            return _ack_error("Only the host can approve exceptional financial trades.")
        proposal = next(
            (item for item in room["trade_proposals"] if item["id"] == str(data.get("proposal_id"))),
            None,
        )
        if not proposal or proposal["status"] != "host_review":
            return _ack_error("That proposal is not waiting for host review.")
        if room["trade_status"] != "open" or room["trade_deadline"] <= time.time():
            return _ack_error("The trade window is no longer open.")
        decision = data.get("decision")
        if decision == "reject":
            proposal["status"] = "rejected"
            proposal["reason"] = str(data.get("reason", "")).strip()[:240] or "Rejected by the host."
            _record_trade_history(room, proposal, "rejected", proposal["reason"])
            _record_activity(
                room, host["name"], "financial_trade_rejected",
                {"proposal_id": proposal["id"], "reason": proposal["reason"]},
            )
        elif decision == "approve":
            requester = room["participants"].get(proposal["requester_id"])
            target = room["participants"].get(proposal["target_id"])
            outcome, validation_error = _evaluate_trade(
                room,
                requester,
                target,
                [player["id"] for player in proposal["offered"]],
                [player["id"] for player in proposal["requested"]],
            )
            if validation_error:
                proposal["status"] = "invalid"
                proposal["reason"] = validation_error
                _record_activity(
                    room, "system", "trade_invalidated",
                    {"proposal_id": proposal["id"], "reason": validation_error},
                )
                _broadcast(room)
                return _ack_error(f"TRADE INVALID: {validation_error}")
            proposal["host_approved"] = True
            proposal["financial_flags"] = outcome["financial_flags"]
            proposal["approved_financial_flags"] = outcome["financial_flags"]
            proposal["status"] = "pending_response"
            proposal["updated_at"] = datetime.now(timezone.utc).isoformat()
            _record_activity(
                room, host["name"], "financial_trade_approved",
                {"proposal_id": proposal["id"]},
            )
        else:
            return _ack_error("Choose approve or reject.")
        proposal["updated_at"] = datetime.now(timezone.utc).isoformat()
        _broadcast(room)
        return {"ok": True}


def _record_trade_history(room, proposal, result, reason=None):
    room["trade_history"].append({
        "proposal_id": proposal["id"],
        "requester_team_id": proposal["requester_team_id"],
        "requester_team_name": proposal["requester_team_name"],
        "target_team_id": proposal["target_team_id"],
        "target_team_name": proposal["target_team_name"],
        "offered": proposal["offered"],
        "requested": proposal["requested"],
        "result": result,
        "reason": reason,
        "created_at": proposal["created_at"],
        "completed_at": datetime.now(timezone.utc).isoformat(),
    })


@socketio.on("respond_trade")
@_persist_socket_event
def respond_trade(data):
    data = data or {}
    with _rooms_lock:
        room, participant, error = _get_room_action(data)
        if error:
            return error
        if room["trade_status"] != "open" or room["trade_deadline"] <= time.time():
            if room["trade_status"] == "open":
                _close_trade_window(room, "system")
                _broadcast(room)
            return _ack_error("The trade window is closed.")
        proposal = next(
            (item for item in room["trade_proposals"] if item["id"] == str(data.get("proposal_id"))),
            None,
        )
        if not proposal or proposal["target_id"] != participant["id"]:
            return _ack_error("That proposal was not sent to your team.")
        if proposal["status"] != "pending_response":
            return _ack_error("That proposal is no longer awaiting your response.")
        if not participant["can_bid"]:
            return _ack_error("Only a team owner can respond to trades.")
        decision = data.get("decision")
        if decision == "reject":
            reason = str(data.get("reason", "")).strip()[:240]
            proposal["status"] = "rejected"
            proposal["reason"] = reason or "Rejected by the receiving team."
            proposal["updated_at"] = datetime.now(timezone.utc).isoformat()
            _record_trade_history(room, proposal, "rejected", proposal["reason"])
            _record_activity(
                room, participant["name"], "trade_rejected",
                {"proposal_id": proposal["id"], "reason": proposal["reason"]},
            )
            _broadcast(room)
            return {"ok": True}
        if decision != "accept":
            return _ack_error("Choose accept or reject.")
        requester = room["participants"].get(proposal["requester_id"])
        target = room["participants"].get(proposal["target_id"])
        outcome, validation_error = _evaluate_trade(
            room,
            requester,
            target,
            [player["id"] for player in proposal["offered"]],
            [player["id"] for player in proposal["requested"]],
        )
        if validation_error:
            proposal["status"] = "invalid"
            proposal["reason"] = validation_error
            proposal["updated_at"] = datetime.now(timezone.utc).isoformat()
            _record_activity(
                room, "system", "trade_invalidated",
                {"proposal_id": proposal["id"], "reason": validation_error},
            )
            _broadcast(room)
            return _ack_error(f"TRADE INVALID: {validation_error}")
        if outcome["financial_flags"] and not proposal["host_approved"]:
            proposal["status"] = "host_review"
            proposal["financial_flags"] = outcome["financial_flags"]
            proposal["updated_at"] = datetime.now(timezone.utc).isoformat()
            _broadcast(room)
            return _ack_error("This trade needs host approval because of its financial impact.")
        if proposal["host_approved"] and (
            outcome["financial_flags"] != proposal.get("approved_financial_flags", [])
        ):
            proposal["status"] = "host_review"
            proposal["host_approved"] = False
            proposal["financial_flags"] = outcome["financial_flags"]
            proposal["updated_at"] = datetime.now(timezone.utc).isoformat()
            _broadcast(room)
            return _ack_error("The team finances changed; this trade needs fresh host approval.")

        requester["squad"] = outcome["requester_squad"]
        target["squad"] = outcome["target_squad"]
        requester["purse"] = outcome["requester_purse"]
        target["purse"] = outcome["target_purse"]
        requester["spent"] = round(
            sum(float(player["price"]) for player in requester["squad"]), 2
        )
        target["spent"] = round(
            sum(float(player["price"]) for player in target["squad"]), 2
        )
        proposal["status"] = "accepted"
        proposal["updated_at"] = datetime.now(timezone.utc).isoformat()
        _record_trade_history(room, proposal, "accepted")
        _record_activity(
            room, participant["name"], "trade_accepted",
            {"proposal_id": proposal["id"]},
        )
        _broadcast(room)
        return {"ok": True}


@socketio.on("disconnect")
@_persist_socket_event
def disconnect(data=None):
    with _rooms_lock:
        for room in _rooms.values():
            for participant in room["participants"].values():
                if participant["sid"] == request.sid:
                    participant["online"] = False
                    participant["sid"] = None
                    _broadcast(room)


def _restore_persisted_rooms():
    restored_rooms = load_rooms()
    with _rooms_lock:
        for code, room in restored_rooms.items():
            room["sold_ids"] = set(room["sold_ids"])
            room["removed_ids"] = set(room.get("removed_ids", []))
            mode_players = {
                player["id"]: player
                for player in MODES[room["mode_id"]]["players"]
            }
            player_ids = [
                player["id"] if isinstance(player, dict) else player
                for player in room["players"]
            ]
            room["players"] = [mode_players[player_id] for player_id in player_ids]
            room["auction_players"] = MODES[room["mode_id"]]["players"]
            current_player_id = room["current_player"]
            if isinstance(current_player_id, dict):
                current_player_id = current_player_id["id"]
            room["current_player"] = (
                mode_players[current_player_id] if current_player_id else None
            )
            for participant in room["participants"].values():
                participant.setdefault("active", True)
                participant["credential"] = participant.pop("credential_hash")
                participant["_credential_hashed"] = True
                participant["sid"] = None
                participant["online"] = False
            _rooms[code] = room
            _durable_rooms[code] = copy.deepcopy(room)

        for room in _rooms.values():
            if room["status"] == "live" and room["deadline"]:
                socketio.start_background_task(
                    _timer_worker, room["code"], room["turn_id"]
                )
            elif room["status"] == "closed" and room["advance_deadline"]:
                socketio.start_background_task(
                    _auto_advance_worker, room["code"], room["turn_id"]
                )
            if room["trade_status"] == "open" and room["trade_deadline"]:
                socketio.start_background_task(
                    _trade_timer_worker, room["code"], room["trade_turn_id"]
                )


_restore_persisted_rooms()


if __name__ == "__main__":
    socketio.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "3000")),
        allow_unsafe_werkzeug=True,
    )

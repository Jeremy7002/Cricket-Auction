"""Load the verified player database and auction configuration."""

import json
from pathlib import Path


IPL_TEAMS = [
    {"id": "CSK", "name": "Chennai Super Kings", "country": "India"},
    {"id": "MI", "name": "Mumbai Indians", "country": "India"},
    {"id": "RCB", "name": "Royal Challengers Bengaluru", "country": "India"},
    {"id": "KKR", "name": "Kolkata Knight Riders", "country": "India"},
    {"id": "SRH", "name": "Sunrisers Hyderabad", "country": "India"},
    {"id": "RR", "name": "Rajasthan Royals", "country": "India"},
    {"id": "PBKS", "name": "Punjab Kings", "country": "India"},
    {"id": "DC", "name": "Delhi Capitals", "country": "India"},
    {"id": "GT", "name": "Gujarat Titans", "country": "India"},
    {"id": "LSG", "name": "Lucknow Super Giants", "country": "India"},
]

INTERNATIONAL_TEAMS = [
    {"id": "IND", "name": "India", "country": "India"},
    {"id": "AUS", "name": "Australia", "country": "Australia"},
    {"id": "SA", "name": "South Africa", "country": "South Africa"},
    {"id": "NZ", "name": "New Zealand", "country": "New Zealand"},
    {"id": "ENG", "name": "England", "country": "England"},
    {"id": "PAK", "name": "Pakistan", "country": "Pakistan"},
    {"id": "SL", "name": "Sri Lanka", "country": "Sri Lanka"},
    {"id": "WI", "name": "West Indies", "country": "West Indies"},
    {"id": "BAN", "name": "Bangladesh", "country": "Bangladesh"},
    {"id": "AFG", "name": "Afghanistan", "country": "Afghanistan"},
]

_FLAGS = {
    "Afghanistan": "🇦🇫",
    "Australia": "🇦🇺",
    "Bangladesh": "🇧🇩",
    "England": "🏴",
    "India": "🇮🇳",
    "New Zealand": "🇳🇿",
    "Pakistan": "🇵🇰",
    "South Africa": "🇿🇦",
    "Sri Lanka": "🇱🇰",
    "West Indies": "🏝️",
}

_DATA_PATH = Path(__file__).resolve().parent / "data" / "player_database.json"
with _DATA_PATH.open(encoding="utf-8") as data_file:
    _PLAYER_DATA = json.load(data_file)

_MODE_DATA_KEYS = {
    "ipl_current": "IPL_Current_Mega",
    "ipl_legends": "IPL_Legends",
    "odi": "ODI_Legends_Current",
    "test": "Test_Legends_Current",
}


def _load_players(data_key):
    rows = _PLAYER_DATA.get(data_key)
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"Player data for {data_key} must be a non-empty list")

    players = []
    seen_ids = set()
    seen_names = set()
    for row in rows:
        required_fields = (
            "Player_ID", "Player_Name", "Country", "Primary_Role",
            "Auction_Set", "Base_Price_Cr",
        )
        missing = [field for field in required_fields if not row.get(field)]
        if missing:
            raise ValueError(
                f"Player record in {data_key} is missing: {', '.join(missing)}"
            )

        player_id = str(row["Player_ID"]).strip()
        name = str(row["Player_Name"]).strip()
        if player_id in seen_ids:
            raise ValueError(f"Duplicate player ID {player_id} in {data_key}")
        if name.casefold() in seen_names:
            raise ValueError(f"Duplicate player name {name} in {data_key}")
        seen_ids.add(player_id)
        seen_names.add(name.casefold())

        try:
            base_price = float(row["Base_Price_Cr"])
        except (TypeError, ValueError) as error:
            raise ValueError(
                f"Invalid base price for {name} in {data_key}"
            ) from error
        if base_price < 0:
            raise ValueError(f"Base price cannot be negative for {name}")

        country = str(row["Country"]).strip()
        players.append({
            "id": player_id,
            "name": name,
            "country": country,
            "flag": _FLAGS.get(country, "🏏"),
            "role": str(row["Primary_Role"]).strip(),
            "batting_position": str(row.get("Batting_Position") or "—").strip(),
            "batting_style": str(row.get("Batting_Style") or "—").strip(),
            "bowling_style": str(row.get("Bowling_Style") or "—").strip(),
            "base_price": base_price,
            "base_price_display": str(row.get("Base_Price_Display") or "").strip(),
            "price_type": str(row.get("Price_Type") or "").strip(),
            "stats": str(row.get("Career_Statistics") or "").strip(),
            "source_url": str(row.get("Source_URL") or "").strip(),
            "category": str(row.get("Player_Status") or "Current").strip(),
            "verification_status": str(row.get("Verification_Status") or "").strip(),
            "auction_set": str(row["Auction_Set"]).strip(),
        })
    return players


MODES = {
    "ipl_current": {
        "id": "ipl_current",
        "name": "IPL Mega Auction",
        "short_name": "IPL",
        "description": "Build a franchise squad in the current-players auction.",
        "teams": IPL_TEAMS,
        "purse": 120.0,
        "min_squad": 18,
        "max_squad": 25,
        "max_overseas": 8,
        "domestic_rule": "India",
    },
    "ipl_legends": {
        "id": "ipl_legends",
        "name": "IPL Legends",
        "short_name": "IPL LEGENDS",
        "description": "An independent auction of stars from IPL history.",
        "teams": IPL_TEAMS,
        "purse": 120.0,
        "min_squad": 18,
        "max_squad": 25,
        "max_overseas": 8,
        "domestic_rule": "India",
    },
    "odi": {
        "id": "odi",
        "name": "ODI Auction",
        "short_name": "ODI",
        "description": "Mix international greats and current ODI players.",
        "teams": INTERNATIONAL_TEAMS,
        "purse": 120.0,
        "min_squad": 18,
        "max_squad": 25,
        "max_overseas": 8,
        "domestic_rule": "selected_country",
    },
    "test": {
        "id": "test",
        "name": "Test Cricket Auction",
        "short_name": "TEST",
        "description": "Select a Test nation and draft a squad across eras.",
        "teams": INTERNATIONAL_TEAMS,
        "purse": 120.0,
        "min_squad": 18,
        "max_squad": 25,
        "max_overseas": 8,
        "domestic_rule": "selected_country",
    },
}

for mode_id, data_key in _MODE_DATA_KEYS.items():
    mode = MODES[mode_id]
    players = _load_players(data_key)
    mode["players"] = players
    mode["set_order"] = list(dict.fromkeys(player["auction_set"] for player in players))

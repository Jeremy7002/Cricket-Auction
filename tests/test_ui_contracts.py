import re

import server


def test_dashboard_and_arena_expose_continue_and_requested_host_controls():
    response = server.app.test_client().get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    for element_id in (
        "continue-section",
        "continue-list",
        "continue-toggle",
        "resume-modal",
        "host-timer",
        "bid-amount",
        "timer-text",
        "host-remove-team",
        "host-remove-team-button",
        "room-divider",
        "auction-main",
        "side-panel",
        "copy-room-code",
        "my-squad-panel",
        "squads-panel",
        "unsold-panel",
        "unsold-search",
        "unsold-role-filter",
        "playing-search",
        "join-spectator",
        "host-spectator",
    ):
        assert f'id="{element_id}"' in html
    assert "Restart bid" not in html
    assert 'id="host-remove-player"' not in html


def test_trade_tabs_are_post_auction_only_and_arena_keeps_minimum_width():
    response = server.app.test_client().get("/")
    html = response.get_data(as_text=True)
    trade_tab = re.search(r'<button class="panel-tab" id="trade-tab"[^>]*>', html).group()
    history_tab = re.search(r'<button class="panel-tab" id="history-tab"[^>]*>', html).group()
    assert "data-post-auction" in trade_tab and "hidden" in trade_tab
    assert "data-post-auction" in history_tab and "hidden" in history_tab
    assert 'const postAuction = roomState.status === "finished";' in html
    assert "tab.hidden = !postAuction;" in html
    assert "--auction-main-min: 465px;" in html
    assert "--side-panel-min: 390px;" in html
    assert "list.classList.toggle(\"participant-grid\", sideWidth >= 640 && otherTeams >= 5);" in html
    assert 'role="separator" aria-orientation="vertical"' in html
    assert 'aria-label="Resize auction and information panels"' in html
    assert 'roomDivider.addEventListener("pointerdown"' in html
    assert 'roomDivider.addEventListener("keydown"' in html
    assert "Base price <b>${formatPrice(player.base_price)}</b>" in html
    assert "Maximum bid <b>${formatPrice(roomState.max_bid)}</b>" in html
    assert '<small>CURRENT BID</small>' in html
    assert "control-pause" in html and "control-resume" in html
    assert "Math.max(1, Math.ceil(seconds))" in html
    assert "seconds.toFixed(1)" not in html
    assert 'amount < Number(roomState.max_bid); amount += 5' in html
    assert 'bid_amount: Number(directBid)' in html
    assert "Quick bid (optional)" not in html
    assert 'new Option("Quick bid", "")' in html
    assert 'aria-label="Filter unsold players by role"' in html
    assert 'placeholder="Search teams or players"' in html
    assert "function applyPlayingSearch()" in html
    assert "player.role === unsoldRoleFilter" in html
    assert 'Join as a spectator' in html
    assert 'return "Spectator"' in html
    assert 'return "Squad full"' in html
    assert 'return "Overseas full"' in html
    assert 'return "Purse too low"' in html
    stage_start = html.index('<div class="player-stage" id="player-stage">')
    bidding_start = html.index('<div class="bidding-bar">', stage_start)
    player_stage = html[stage_start:bidding_start]
    assert 'id="timer-label"' in player_stage
    assert 'id="timer-text"' in player_stage
    assert '<small>CURRENT BID</small><strong>—</strong>' in player_stage
    bidding_end = html.index('<div class="result-banner"', bidding_start)
    bidding_bar = html[bidding_start:bidding_end]
    assert 'id="timer-text"' not in bidding_bar
    assert 'class="stage-metric stage-timer"' in html
    assert 'font: 800 clamp(25px, 2.4vw, 38px)' in html

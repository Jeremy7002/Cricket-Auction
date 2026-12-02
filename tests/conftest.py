import os

import pytest

os.environ["DATABASE_URL"] = "sqlite://"
os.environ.pop("AUCTION_ENV", None)

import server


@pytest.fixture
def socket_clients():
    server.app.config["TESTING"] = True
    server.clear_rooms()
    with server._rooms_lock:
        server._rooms.clear()
        server._post_auctions.clear()
        server._durable_rooms.clear()
    with server._persistence_queue_lock:
        server._pending_persistence.clear()
        server._persistence_error_rooms.clear()
        server._persistence_worker_running = False

    clients = []

    def connect():
        client = server.socketio.test_client(server.app)
        clients.append(client)
        return client

    yield connect

    for client in clients:
        if client.is_connected():
            client.disconnect()
    server.clear_rooms()
    with server._rooms_lock:
        server._rooms.clear()
        server._post_auctions.clear()
        server._durable_rooms.clear()
    with server._persistence_queue_lock:
        server._pending_persistence.clear()
        server._persistence_error_rooms.clear()
        server._persistence_worker_running = False

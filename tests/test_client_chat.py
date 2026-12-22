"""Chief through the private client service and the SSH relay on a disposable mini."""

import pytest

from shape_manipulator import cli, client_store
from test_client_service import command


def test_chat_grant_is_independent_and_does_not_revive_old_connections(capsys):
    store = client_store.ClientStore()
    device = store.exchange(store.pair("Laptop"))
    key = client_store.bearer_hash("Bearer " + device["token"])
    ident = device["device_id"]
    with store._connect() as db:
        db.executescript("DROP TABLE chatters; DROP TABLE chat_results;")
    store = client_store.ClientStore()
    command(capsys, "client", "grant-write", ident)
    with pytest.raises(client_store.WriteRefused):
        store.chat(key)
    command(capsys, "client", "grant-chat", ident)
    assert "can write and chat" in command(capsys, "client", "devices")
    command(capsys, "client", "remove-write", ident)
    with pytest.raises(client_store.WriteRefused):
        store.writer(key)
    assert "can chat" in command(capsys, "client", "devices")
    _, grant = store.chat(key)
    command(capsys, "client", "grant-chat", ident)
    assert store.chat(key) == (ident, grant)
    command(capsys, "client", "remove-chat", ident)
    assert store.authorize(key) and "read-only" in command(capsys, "client", "devices")
    command(capsys, "client", "grant-chat", ident)
    with pytest.raises(client_store.WriteRefused):
        store.chat(key, grant)
    command(capsys, "client", "revoke", ident)
    assert not store.devices()[0]["can_chat"]
    assert cli.main(["client", "grant-chat", ident]) == 2

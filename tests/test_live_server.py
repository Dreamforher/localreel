import socket
from urllib.parse import urlsplit

import httpx

from live import live_server


def test_live_server_releases_its_listener_and_database(tmp_path):
    data = tmp_path / "data"
    with live_server(data) as url:
        assert httpx.get(f"{url}/api/roots").status_code == 200
        address = urlsplit(url)

    with socket.socket() as probe:
        probe.settimeout(2)
        assert probe.connect_ex((address.hostname, address.port)) != 0

    database = data / "app.db"
    database.rename(data / "closed.db")

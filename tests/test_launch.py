import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest
from playwright.sync_api import sync_playwright

from backend.db import BASE
from live import start_server, stop_server


def test_occupied_port_exits_before_starting_library(tmp_path):
    data = tmp_path / "library"
    with socket.socket() as occupied:
        occupied.bind(("0.0.0.0", 0))
        occupied.listen()
        port = str(occupied.getsockname()[1])
        env = {**os.environ, "APP_PORT": port, "APP_DATA_DIR": str(data), "PYTHONUTF8": "1"}
        result = subprocess.run(
            [sys.executable, "run.py"], cwd=BASE, env=env, capture_output=True,
            encoding="utf-8", timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    assert result.returncode != 0
    assert not data.exists()
    assert port in result.stderr and "APP_PORT" in result.stderr
    assert "本机地址" not in result.stdout


@pytest.mark.parametrize("batch", [False,True])
def test_start_in_browser(tmp_path,batch):
    port = 8000
    if batch:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port = sock.getsockname()[1]
    env = {**os.environ,"APP_DATA_DIR":str(tmp_path/"data")}
    env.pop("APP_PASSWORD",None)
    env.pop("APP_PORT",None)
    if batch:
        env["APP_PORT"] = str(port)
    cmd = ["cmd","/d","/c","start.bat"] if batch else [sys.executable,"run.py"]
    url = f"http://127.0.0.1:{port}/"
    with (tmp_path/"server.log").open("w") as output:
        process = start_server(cmd, cwd=BASE, env=env, stdout=output, stderr=subprocess.STDOUT)
        try:
            for _ in range(120):
                assert process.poll() is None
                try:
                    with urllib.request.urlopen(url, timeout=.4) as response:
                        assert response.status==200
                    break
                except OSError:
                    time.sleep(.1)
            else:
                pytest.fail("Service did not start")
            with sync_playwright() as p:
                browser = p.chromium.launch(channel="chrome")
                page = browser.new_page()
                page.goto(url)
                assert "映库" in page.title()
                assert page.locator("main").is_visible()
                browser.close()
            assert (tmp_path/"data/app.db").is_file()
            assert process.poll() is None
            assert b"GET / HTTP" in (tmp_path/"server.log").read_bytes()
        finally:
            stop_server(process, port)

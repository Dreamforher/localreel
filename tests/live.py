import ctypes
from ctypes import wintypes
import os
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager

import httpx

from backend.db import BASE


kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
kernel.CreateJobObjectW.restype = wintypes.HANDLE
kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel.CloseHandle.argtypes = [wintypes.HANDLE]


def start_server(command, **options):
    # Keep the launcher, Python server and short-lived FFmpeg children in one job.
    # Enumerating the process tree after a test races with FFmpeg exiting.
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        process = subprocess.Popen(command, creationflags=subprocess.CREATE_NO_WINDOW, **options)
        if not kernel.AssignProcessToJobObject(job, int(process._handle)):
            error = ctypes.WinError(ctypes.get_last_error())
            process.terminate()
            process.wait(timeout=10)
            raise error
        process.server_job = job
        return process
    except BaseException:
        kernel.CloseHandle(job)
        raise


def stop_server(process, port):
    try:
        if not kernel.TerminateJobObject(process.server_job, 1):
            raise ctypes.WinError(ctypes.get_last_error())
        process.wait(timeout=10)
    finally:
        kernel.CloseHandle(process.server_job)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with socket.socket() as probe:
            probe.settimeout(.1)
            if probe.connect_ex(("127.0.0.1", port)) != 0:
                return
        time.sleep(.05)
    raise AssertionError(f"测试服务退出后端口 {port} 仍在监听")


@contextmanager
def live_server(data):
    # Windows can allocate consecutive browser-blocked ports. Hold rejected sockets until
    # we have a loopback port Chromium can actually navigate to.
    blocked = {1719, 1720, 1723, 2049, 3659, 4045, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6697, 10080}
    with ExitStack() as sockets:
        while True:
            sock = sockets.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            if port not in blocked:
                break
    env={**os.environ,"APP_DATA_DIR":str(data),"APP_PORT":str(port)}
    env.pop("APP_PASSWORD",None)
    proc = start_server([sys.executable, "run.py"], cwd=BASE, env=env)
    try:
        url=f"http://127.0.0.1:{port}"
        for _ in range(150):
            try:
                if httpx.get(url,timeout=.4).status_code==200:
                    break
            except httpx.TransportError:
                pass
            assert proc.poll() is None
            time.sleep(.05)
        else:
            raise AssertionError("startup timeout")
        yield url
    finally:
        stop_server(proc, port)


def sample(path,duration=23):
    subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i","color=blue:s=160x120:r=10",
                    "-f","lavfi","-i","anullsrc","-t",str(duration),"-c:v","libx264","-pix_fmt","yuv420p",
                    "-c:a","aac","-movflags","+faststart",str(path)],check=True)

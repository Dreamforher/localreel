import os
import shutil
import socket
import sys
from threading import Thread

import uvicorn


def main():
    if sys.version_info < (3, 13):
        raise SystemExit("需要 Python 3.13+")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise SystemExit(f"PATH 缺少 {tool}")
    try:
        port = int(os.environ.get("APP_PORT", 8000))
    except ValueError:
        raise SystemExit("APP_PORT 应为 1 到 65535 之间的整数") from None
    if not 0 < port < 65536:
        raise SystemExit("APP_PORT 无效")
    from backend.network import info

    # Reserve the actual listener before lifespan can start recovery or scans.
    with socket.socket() as listener:
        try:
            listener.bind(("0.0.0.0", port))
        except OSError as exc:
            raise SystemExit(f"无法使用端口 {port}，请检查占用情况或更改 APP_PORT。{exc}") from None
        print(f"本机地址 http://127.0.0.1:{port}", flush=True)
        for url in info()["urls"]:
            print("局域网地址", url, flush=True)
        print(f"手机访问时请允许 Windows 防火墙在专用网络放行 TCP {port}。", flush=True)
        config = uvicorn.Config("backend.main:app", host="0.0.0.0", port=port, workers=1)
        server = uvicorn.Server(config)
        # The web launcher already runs without opening a browser. Only the
        # desktop host owns a private pipe whose EOF requests graceful exit.
        if os.getenv("RASBORA_NO_BROWSER") == "1" and os.getenv("RASBORA_DESKTOP_PIPE") == "1":
            def watch_parent():
                try:
                    os.read(sys.stdin.fileno(), 1)
                except OSError:
                    pass
                finally:
                    server.should_exit = True

            Thread(target=watch_parent, daemon=True, name="desktop-exit").start()
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()

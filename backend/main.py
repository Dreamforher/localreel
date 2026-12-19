from contextlib import ExitStack, asynccontextmanager
import logging
from threading import Thread

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StrictBool

from .db import BASE, database, host_lock, initialize
from . import faces, watcher, batch_rename, catalog, library, playback, media, files, scheduler, tasks
from .moves import Recovery, router as moves_router
from . import markers, backup, uploads, auth, network, playlists, smart_playlists, sprites, duplicates


@asynccontextmanager
async def lifespan(app):
    workers = []
    with ExitStack() as host, tasks.capture_logs() as logs:
        host.enter_context(host_lock())
        app.state.logs = logs
        initialize()
        files.recover()
        duplicates.recover()
        app.state.access = auth.Access()
        budget = app.state.scheduler = scheduler.Scheduler()

        def register(worker):
            workers.append(worker)
            return worker

        try:
            scans = app.state.scans = register(catalog.Scans(budget))
            app.state.watcher = register(watcher.Watcher(scans))
            app.state.recovery = register(Recovery(scans))
            worker = app.state.media = register(media.Worker(budget))
            app.state.sprites = register(sprites.SpriteWorker(worker))
            app.state.duplicates = register(duplicates.Scanner(app.state.sprites))
            app.state.faces = register(faces.Scanner(budget))
            app.state.face_setup = register(faces.FaceSetup())
            if preferences()["auto_scan_on_start"]:
                for r in catalog.roots():
                    scans.add(r["id"], automatic=True)
            logging.getLogger(__name__).info("主机后台服务已启动")
            yield
        finally:
            pending = scheduler.shutdown(workers)
            if pending:
                # A stalled removable drive must not permit a second writer.
                lease = host.pop_all()

                def release_after_exit():
                    with lease:
                        for thread in pending:
                            thread.join()

                Thread(target=release_after_exit, daemon=True, name="host-lock").start()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class Preferences(BaseModel):
    auto_scan_on_start: StrictBool


@app.get("/api/settings/preferences")
def preferences():
    with database() as db:
        return {"auto_scan_on_start": auth.get(db, "auto_scan_on_start") == "true"}


@app.put("/api/settings/preferences")
def save_preferences(body: Preferences):
    with database() as db:
        auth.put(db, "auto_scan_on_start", "true" if body.auto_scan_on_start else "false")
    return body


app.middleware("http")(auth.guard)
app.include_router(auth.router)
app.include_router(backup.router)
app.include_router(markers.router)
app.include_router(uploads.router)
app.include_router(network.router)
app.include_router(catalog.router)
app.include_router(tasks.router)
app.include_router(library.router)
app.include_router(playlists.router)
app.include_router(smart_playlists.router)
app.include_router(sprites.router)
app.include_router(faces.router)
app.include_router(duplicates.router)
app.include_router(playback.router)
app.include_router(media.router)
app.include_router(files.router)
app.include_router(watcher.router)
app.include_router(batch_rename.router)
app.include_router(moves_router)


@app.exception_handler(OSError)
async def disk_error(request, error):
    if getattr(error, "winerror", None) == 32:
        message = "文件正在被占用，请关闭使用该文件的程序后重试"
    elif isinstance(error, PermissionError):
        message = "访问被拒绝，请检查文件的只读属性及源目录和目标目录的读写权限"
    elif isinstance(error, (NotADirectoryError, IsADirectoryError)):
        message = "路径类型冲突，请检查目标目录和文件名"
    elif isinstance(error, FileExistsError):
        message = "目标已存在同名文件"
    else:
        message = f"磁盘操作失败：{error.strerror or error}"
    return JSONResponse({"detail": message}, status_code=409)


@app.get("/")
def home():
    return FileResponse(BASE / "frontend/index.html")


app.mount("/assets", StaticFiles(directory=BASE / "frontend"), name="assets")

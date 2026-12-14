from contextlib import ExitStack, asynccontextmanager
from threading import Thread

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .db import BASE, host_lock, initialize
from . import catalog, library, playback, media, files, scheduler
from .moves import Recovery, router as moves_router
from . import auth, network, playlists, smart_playlists, sprites, duplicates


@asynccontextmanager
async def lifespan(app):
    workers = []
    with ExitStack() as host:
        host.enter_context(host_lock())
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
            app.state.recovery = register(Recovery(scans))
            for r in catalog.roots():
                scans.add(r["id"], automatic=True)
            worker = app.state.media = register(media.Worker(budget))
            app.state.sprites = register(sprites.SpriteWorker(worker))
            app.state.duplicates = register(duplicates.Scanner(app.state.sprites))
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
app.middleware("http")(auth.guard)
app.include_router(auth.router)
app.include_router(network.router)
app.include_router(catalog.router)
app.include_router(library.router)
app.include_router(playlists.router)
app.include_router(smart_playlists.router)
app.include_router(sprites.router)
app.include_router(duplicates.router)
app.include_router(playback.router)
app.include_router(media.router)
app.include_router(files.router)
app.include_router(moves_router)


@app.exception_handler(OSError)
async def disk_error(request, error):
    if isinstance(error, PermissionError):
        message = "文件正在被占用，请关闭播放器后重试，或检查目录权限"
    elif isinstance(error, FileExistsError):
        message = "目标已存在同名文件"
    else:
        message = f"磁盘操作失败：{error.strerror or error}"
    return JSONResponse({"detail": message}, status_code=409)


@app.get("/")
def home():
    return FileResponse(BASE / "frontend/index.html")


app.mount("/assets", StaticFiles(directory=BASE / "frontend"), name="assets")

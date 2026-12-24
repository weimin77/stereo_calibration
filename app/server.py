"""FastAPI Web 服务：REST API + MJPEG 实时预览 + 静态 Web UI。"""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .calibration import CalibrationError
from .session import CalibrationSession, SessionError


def _resolve_static_dir() -> Path:
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "app" / "static")
    candidates.append(Path(__file__).resolve().parent / "static")
    for cand in candidates:
        if (cand / "index.html").is_file():
            return cand
    return candidates[-1]


STATIC_DIR = _resolve_static_dir()


def create_app(session: CalibrationSession | None = None,
               data_dir: Path | str | None = None,
               demo: bool = False) -> FastAPI:
    sess = session or CalibrationSession(root=data_dir, auto_connect_virtual=demo)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        sess.start()
        try:
            yield
        finally:
            sess.shutdown()

    app = FastAPI(title="双目相机标定工作台", version="1.0.0", lifespan=lifespan)
    app.state.session = sess

    @app.exception_handler(SessionError)
    async def _session_error(_request: Request, exc: SessionError):
        return JSONResponse({"detail": exc.message}, status_code=exc.code)

    @app.exception_handler(ValueError)
    async def _value_error(_request: Request, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(CalibrationError)
    async def _calib_error(_request: Request, exc: CalibrationError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    # ---- 设备与配置 ----
    @app.get("/api/devices")
    def devices(refresh: bool = Query(default=False)):
        # 同步路由：FastAPI 在线程池中执行，避免 PowerShell 枚举/阻塞调用卡住事件循环；
        # 设备列表与诊断信息来自同一次枚举
        return sess.get_devices(refresh=refresh)

    @app.get("/api/config")
    async def get_config():
        return {"config": sess.get_config()}

    @app.put("/api/config")
    async def put_config(payload: dict = Body(...)):
        return {"config": sess.update_config(payload)}

    # ---- 相机 ----
    @app.post("/api/cameras/connect")
    async def connect(payload: dict = Body(...)):
        return sess.connect(payload)

    @app.post("/api/cameras/disconnect")
    async def disconnect():
        sess.disconnect_cameras()
        return sess.status()

    @app.get("/api/status")
    async def status():
        return sess.status()

    # ---- WSL USB 转发 ----
    @app.get("/api/usb_forward")
    def usb_forward(refresh: bool = Query(default=False)):
        return sess.usb_forward_status(refresh=refresh)

    @app.post("/api/usb_forward/attach")
    def usb_forward_attach(payload: dict = Body(...)):
        busid = payload.get("busid")
        if not isinstance(busid, str) or not busid.strip():
            raise SessionError("缺少 busid 参数", 400)
        return sess.usb_forward_attach(busid.strip())

    @app.post("/api/usb_forward/detach")
    def usb_forward_detach(payload: dict = Body(...)):
        busid = payload.get("busid")
        if not isinstance(busid, str) or not busid.strip():
            raise SessionError("缺少 busid 参数", 400)
        return sess.usb_forward_detach(busid.strip())

    @app.get("/api/stream/{side}")
    async def stream(side: str, request: Request):
        if side not in ("left", "right"):
            return JSONResponse({"detail": "side 必须是 left 或 right"}, status_code=400)

        async def gen():
            while True:
                if await request.is_disconnected():
                    break
                if not sess._camera_active(side):
                    break
                jpeg = sess.get_stream_jpeg(side)
                if jpeg:
                    yield (
                        b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                        + str(len(jpeg)).encode()
                        + b"\r\n\r\n" + jpeg + b"\r\n"
                    )
                await asyncio.sleep(0.04)

        return StreamingResponse(
            gen(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    # ---- 采集 ----
    @app.post("/api/capture")
    async def capture():
        return sess.capture()

    @app.post("/api/auto_capture")
    async def auto_capture(payload: dict = Body(...)):
        if "enabled" not in payload:
            raise SessionError("缺少 enabled 参数", 400)
        return {"auto_capture": sess.set_auto_capture(payload["enabled"], payload.get("interval_ms"))}

    # ---- 样本 ----
    @app.get("/api/samples")
    async def samples():
        return sess.list_samples()

    @app.delete("/api/samples")
    async def clear_samples():
        return sess.clear_samples()

    @app.delete("/api/samples/{sample_id}")
    async def delete_sample(sample_id: str):
        return sess.delete_sample(sample_id)

    @app.get("/api/samples/{sample_id}/image/{side}")
    async def sample_image(sample_id: str, side: str, full: int = Query(0)):
        data = sess.sample_image(sample_id, side, full=bool(full))
        return Response(content=data, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=3600"})

    # ---- 标定 ----
    @app.post("/api/calibrate")
    async def calibrate(payload: dict | None = Body(default=None)):
        return sess.start_calibration(payload or {})

    @app.get("/api/calibration")
    async def calibration():
        return sess.get_calibration()

    @app.get("/api/calibration/rectified-info")
    async def rectified_info(sample_id: str | None = Query(default=None),
                             alpha: float | None = Query(default=None)):
        data = sess.get_rectify_preview(sample_id, alpha)
        return {"info": data["info"]}

    @app.get("/api/calibration/rectified/{side}")
    async def rectified_image(side: str, sample_id: str | None = Query(default=None),
                              alpha: float | None = Query(default=None)):
        if side not in ("left", "right"):
            raise SessionError("side 必须是 left 或 right", 400)
        data = sess.get_rectify_preview(sample_id, alpha)
        return Response(content=data[f"{side}_jpeg"], media_type="image/jpeg",
                        headers={"Cache-Control": "no-store"})

    @app.get("/api/calibration/export")
    async def export(format: str = Query(default="json")):  # noqa: A002
        data, filename, media_type = sess.export_calibration(format.lower())
        return Response(
            content=data,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    return app

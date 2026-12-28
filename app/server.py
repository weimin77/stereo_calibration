"""FastAPI Web 服务：REST API + MJPEG 实时预览 + 静态 Web UI。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Body, FastAPI, File, Header, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .calibration import CalibrationError
from .imaging import Imaging
from .matcher_params import MODEL, SCHEMAS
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


def _version_asset(match: re.Match[str]) -> str:
    # 页面会重新加载，但浏览器可能仍缓存着更新前的脚本和样式。
    content = (STATIC_DIR / match[1]).read_bytes()
    version = hashlib.sha256(content).hexdigest()[:12]
    return f"{match[0]}?v={version}"


def create_app(session: CalibrationSession | None = None,
               data_dir: Path | str | None = None,
               demo: bool = False, auto_pair: bool = False) -> FastAPI:
    sess = session or CalibrationSession(root=data_dir, auto_connect_virtual=demo)

    imaging = Imaging()
    rgb_near_available = imaging.has_rgb_near()
    sgbm_detail_available = imaging.has_sgbm_detail()
    stereo_precision_available = imaging.has_precision()
    census5_available = imaging.has_census5()
    optional_status = {}
    parameters = SCHEMAS.copy()
    if MODEL is not None:
        available = imaging.has_ffs()
        optional_status[MODEL.name + "_available"] = available
        parameters[MODEL.name] = {**SCHEMAS[MODEL.name], "available": available}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        sess.start()
        try:
            if auto_pair:
                await asyncio.to_thread(sess.connect_portable_pair)
            yield
        finally:
            imaging.close()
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

    @app.get("/")
    @app.get("/static/index.html", include_in_schema=False)
    def index():
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        html = re.sub(r'/static/([\w.-]+\.(?:css|js))(?=")', _version_asset, html)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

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
    @app.get("/api/cameras/modes")
    def camera_modes(left: str, right: str):
        return {"modes": sess.camera_modes(left, right)}

    @app.get("/api/cameras/controls")
    def camera_controls():
        return JSONResponse(sess.camera_controls(), headers={"Cache-Control": "no-store"})

    @app.put("/api/cameras/controls")
    def update_camera_controls(payload: dict):
        return sess.camera_controls(payload)

    @app.post("/api/cameras/connect")
    def connect(payload: dict = Body(...)):
        return sess.connect(payload)

    @app.post("/api/cameras/browser-pair")
    def browser_pair(left: bytes = File(), right: bytes = File(),
                     delta_ms: float = Query(), x_camera_token: str = Header()):
        sess.push_browser_pair(x_camera_token, left, right, delta_ms)
        return Response(status_code=204)

    @app.post("/api/cameras/disconnect")
    def disconnect():
        sess.disconnect_cameras()
        return sess.status()

    @app.get("/api/status")
    async def status():
        return {**sess.status(), "rgb_near_available": rgb_near_available,
                "sgbm_detail_available": sgbm_detail_available,
                "stereo_precision_available": stereo_precision_available,
                "census5_available": census5_available, **optional_status}

    @app.get("/api/imaging/parameters")
    async def imaging_parameters():
        return parameters

    @app.get("/api/imaging/frame")
    def imaging_frame(sample_id: str | None = None,
                      matcher: Literal[tuple(SCHEMAS)] = "stereo",
                      width: int = Query(320, ge=160, le=640), previous: str | None = None,
                      match_isp: bool | None = None, params: str | None = Query(None, max_length=4096)):
        overrides = None
        if params is not None:
            try:
                overrides = json.loads(params)
            except (ValueError, RecursionError) as exc:
                raise SessionError("匹配参数 JSON 格式无效") from exc
            if not isinstance(overrides, dict):
                raise SessionError("匹配参数必须是 JSON 对象")
        frame = imaging.frame(sess, sample_id, matcher, width, previous, match_isp=match_isp, params=overrides)
        if frame is None:
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        data, headers = frame
        return Response(data, media_type="application/octet-stream", headers=headers)

    @app.get("/api/stream/{side}")
    async def stream(side: str, request: Request):
        if side not in ("left", "right"):
            return JSONResponse({"detail": "side 必须是 left 或 right"}, status_code=400)

        async def gen():
            previous = None
            while True:
                if await request.is_disconnected():
                    break
                if not sess._camera_active(side):
                    break
                # CPU 编码在工作线程执行。缓存按相机帧序号更新，避免重复推送旧帧。
                jpeg = await asyncio.to_thread(sess.get_stream_jpeg, side)
                if jpeg is None or jpeg is previous:
                    await asyncio.sleep(0.004)
                    continue
                previous = jpeg
                yield (
                    b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(jpeg)).encode()
                    + b"\r\n\r\n" + jpeg + b"\r\n"
                )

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
    def capture():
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
    def sample_image(sample_id: str, side: str, full: int = Query(0), isp: bool = False,
                     settings: str | None = None):
        data = sess.sample_image(sample_id, side, full=bool(full), isp=isp)
        return Response(content=data, media_type="image/jpeg",
                        headers={"Cache-Control": "no-store" if isp and not settings else "private, max-age=3600"})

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

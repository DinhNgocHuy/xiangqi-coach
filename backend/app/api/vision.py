"""Board recognition endpoints.

Contract: POST with the raw PNG bytes as the body, `Content-Type: image/png` (no multipart), max 10 MB.
The body is read into memory with a hard cap (never spooled to disk) and the image is never stored unless the
user enables debug capture (GET/PUT /vision/debug): then frames that fail (no board, calibration error, a read
with problems) are saved with diagnostics in the user data dir, see app/services/vision/debug.py.
"""

import logging
import struct
import time
from datetime import UTC, datetime
from typing import Any

import cv2
import numpy as np
from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app import __version__
from app.schemas.board import BoardResult, CalibrateResult, GridOut, VisionDebugStatus, VisionDebugUpdate
from app.services.vision.calibrate import CalibrationError, add_theme, calibrate, load_themes, save_themes
from app.services.vision.classify import Theme
from app.services.vision.debug import DebugRecorder
from app.services.vision.grid import CELL, Grid
from app.services.vision.locate import BoardNotFoundError
from app.services.vision.pipeline import recognize

log = logging.getLogger(__name__)
router = APIRouter(prefix="/vision", tags=["vision"])

MAX_BYTES = 10 * 1024 * 1024
MAX_SIDE = 8192  # px; a small PNG can decode to gigabytes, so dimensions are checked before decoding
MAX_PIXELS = 3840 * 2160 * 2  # two 4K screens side by side
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
THEME_FILE = "vision_theme.npz"  # next to the database, in the user data dir; one theme per piece style

NOT_FOUND = "Không tìm thấy bàn cờ trong ảnh. Hãy chụp cả bàn cờ, không bị che hay cắt mất."


TOO_BIG = "Ảnh quá lớn (tối đa 10 MB)."


async def _read_png(request: Request) -> bytes:
    """Request body with a hard cap, checked before and while reading."""
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "image/png":
        raise HTTPException(415, "Hãy gửi ảnh PNG với Content-Type: image/png.")
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        raise HTTPException(400, "Content-Length không hợp lệ.") from None
    if declared > MAX_BYTES:
        raise HTTPException(413, TOO_BIG)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BYTES:
            raise HTTPException(413, TOO_BIG)
    return bytes(body)


def _decode(data: bytes) -> np.ndarray:
    if len(data) < 24 or not data.startswith(PNG_SIGNATURE) or data[12:16] != b"IHDR":
        raise HTTPException(422, "Ảnh phải là file PNG hợp lệ.")
    width, height = struct.unpack(">II", data[16:24])
    if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE):
        raise HTTPException(422, f"Kích thước ảnh không hợp lệ (tối đa {MAX_SIDE}×{MAX_SIDE} px).")
    if width * height > MAX_PIXELS:
        raise HTTPException(422, "Ảnh có quá nhiều điểm ảnh (tối đa khoảng 2 màn hình 4K).")
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise HTTPException(422, "Không đọc được ảnh PNG (file hỏng?).")
    return image


def _grid_out(grid: Grid) -> GridOut:
    x, y, w, h = grid.bbox()
    return GridOut(x=x, y=y, width=w, height=h, cell=round(grid.cell, 2))


def _theme_path(request: Request):
    return request.app.state.settings.db_path.parent / THEME_FILE


def _stored_themes(request: Request) -> list[Theme]:
    """Raises ValueError when the theme file is unreadable."""
    themes = getattr(request.app.state, "vision_themes", None)
    if themes is None:
        themes = load_themes(_theme_path(request))
        request.app.state.vision_themes = themes
    return themes


def _themes(request: Request) -> list[Theme]:
    try:
        themes = _stored_themes(request)
    except ValueError as e:  # load_themes wraps every read/format problem in ValueError
        log.warning("vision theme unreadable", extra={"error": str(e)})
        raise HTTPException(409, "File hiệu chỉnh quân cờ bị hỏng. Hãy hiệu chỉnh lại.") from e
    if not themes:
        raise HTTPException(409, "Chưa hiệu chỉnh quân cờ. Hãy chụp bàn cờ ở thế ban đầu và bấm \"Hiệu chỉnh\" trước.")
    return themes


def _recorder(request: Request) -> DebugRecorder:
    return request.app.state.vision_debug


def _debug_info(
    endpoint: str,
    kind: str,
    img: np.ndarray,
    t0: float,
    diag: dict | None,
    themes: int | None,
    error: str | None = None,
    result: BoardResult | None = None,
) -> dict[str, Any]:
    return {
        "endpoint": endpoint,
        "kind": kind,
        "error": error,
        "problems": result.problems if result else None,
        "low_confidence": result.low_confidence if result else None,
        "board": result.board if result else None,
        "confidence": result.confidence if result else None,
        "orientation": result.orientation if result else None,
        "grid": result.grid.model_dump() if result else None,
        "timing_ms": result.timing_ms if result else round((time.perf_counter() - t0) * 1000, 1),
        "locate": diag,
        "themes": themes,
        "image": {"width": int(img.shape[1]), "height": int(img.shape[0])},
        "app_version": __version__,
        "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
    }


def _calibrate(data: bytes, request: Request, probe: bool = False) -> CalibrateResult:
    t0 = time.perf_counter()
    img = _decode(data)
    recorder = _recorder(request)
    diag: dict | None = {} if recorder.enabled else None  # diagnostics only cost time when capture is on
    try:
        theme, grid, orientation = calibrate(img, diag)
    except BoardNotFoundError as e:
        if diag is not None:
            info = _debug_info("calibrate", "not_found", img, t0, diag, None, str(e))
            recorder.save("calibrate", data, {**info, "probe": probe})
        raise HTTPException(422, NOT_FOUND) from e
    except CalibrationError as e:
        # A probe (auto-tracking trying whether a frame is a start position) is expected to fail on most frames.
        if diag is not None and not probe:
            info = _debug_info("calibrate", "calibration_error", img, t0, diag, None, str(e))
            recorder.save("calibrate", data, info)
        raise HTTPException(
            422, f"Không hiệu chỉnh được: ảnh phải là thế cờ ban đầu, đủ 32 quân, không có hiệu ứng che quân ({e})."
        ) from e
    try:
        known = _stored_themes(request)
    except ValueError as e:  # a corrupt file is replaced by the new calibration
        log.warning("vision theme unreadable, replacing it", extra={"error": str(e)})
        known = []
    themes = add_theme(known, theme)
    try:
        save_themes(themes, _theme_path(request))
    except OSError as e:
        log.error("vision theme not saved", extra={"error": str(e)})
        raise HTTPException(500, "Không lưu được file hiệu chỉnh vào thư mục dữ liệu (hết dung lượng hoặc không có quyền ghi?).") from e
    request.app.state.vision_themes = themes
    return CalibrateResult(
        orientation=orientation,
        disc_radius_px=round(theme.radius * grid.cell / CELL, 2),
        grid=_grid_out(grid),
    )


@router.post("/calibrate")
async def calibrate_theme(request: Request, probe: bool = False) -> CalibrateResult:
    """Learn piece templates from a screenshot of the standard start position (raw PNG body).

    probe=true: an automatic attempt on an arbitrary frame (auto-tracking); its expected "not a start position"
    failures are not saved by debug capture.
    """
    data = await _read_png(request)
    return await run_in_threadpool(_calibrate, data, request, probe)


def _read_board(data: bytes, themes: list[Theme], t0: float, recorder: DebugRecorder) -> BoardResult:
    img = _decode(data)
    diag: dict | None = {} if recorder.enabled else None  # diagnostics only cost time when capture is on
    try:
        r = recognize(img, themes, t0, diag)
    except BoardNotFoundError as e:
        if diag is not None:
            recorder.save("board", data, _debug_info("board", "not_found", img, t0, diag, len(themes), str(e)))
        raise HTTPException(422, NOT_FOUND) from e
    result = BoardResult(
        board=r.board,
        confidence=r.confidence,
        orientation=r.orientation,
        fen_placement=r.fen_placement,
        low_confidence=r.low_confidence,
        problems=r.problems,
        grid=_grid_out(r.grid),
        timing_ms=r.timing_ms,
    )
    if diag is not None and result.problems:
        recorder.save("board", data, _debug_info("board", "problems", img, t0, diag, len(themes), result=result))
    return result


@router.post("/board")
async def read_board(request: Request) -> BoardResult:
    """Recognise the position in a screenshot (raw PNG body). Uncertain squares are reported, never guessed.

    timing_ms covers decoding + recognition (not the upload itself).
    """
    themes = _themes(request)
    data = await _read_png(request)
    return await run_in_threadpool(_read_board, data, themes, time.perf_counter(), _recorder(request))


@router.get("/debug")
def debug_status(request: Request) -> VisionDebugStatus:
    """Debug capture of failing frames: on/off, folder, number of saved frames and their size."""
    return VisionDebugStatus(**_recorder(request).status())


@router.put("/debug")
def set_debug(body: VisionDebugUpdate, request: Request) -> VisionDebugStatus:
    recorder = _recorder(request)
    recorder.set_enabled(body.enabled)
    return VisionDebugStatus(**recorder.status())


@router.delete("/debug/files")
def clear_debug(request: Request) -> VisionDebugStatus:
    recorder = _recorder(request)
    recorder.clear()
    return VisionDebugStatus(**recorder.status())

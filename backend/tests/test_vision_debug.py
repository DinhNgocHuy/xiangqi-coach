"""Opt-in debug capture of failing frames (app/services/vision/debug.py) + /vision/debug endpoints. SYNTHETIC images."""

import json
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from vision_synth import _clutter, render, start_board

from app.core.config import Settings
from app.main import create_app
from app.services.vision.debug import DebugRecorder
from app.services.vision.locate import BoardNotFoundError, locate_board

HEADERS = {"Content-Type": "image/png", "X-XQC-Client": "1"}


def _png(image: np.ndarray) -> bytes:
    return cv2.imencode(".png", image)[1].tobytes()


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _files(d: Path, suffix: str) -> list[Path]:
    return sorted(d.glob(f"*{suffix}")) if d.is_dir() else []


# --- recorder ---------------------------------------------------------------------------------------------------


def test_off_by_default_and_flag_survives_restart(tmp_path: Path) -> None:
    rec = DebugRecorder(tmp_path)
    assert rec.enabled is False
    assert rec.save("board", b"png", {"kind": "not_found"}) is None
    assert not (tmp_path / "vision_debug").exists()
    rec.set_enabled(True)
    assert json.loads((tmp_path / "vision_debug.json").read_text()) == {"enabled": True}
    assert DebugRecorder(tmp_path).enabled is True
    rec.set_enabled(False)
    assert DebugRecorder(tmp_path).enabled is False


def test_corrupt_flag_file_means_off(tmp_path: Path) -> None:
    (tmp_path / "vision_debug.json").write_text("{not json")
    assert DebugRecorder(tmp_path).enabled is False


def test_save_writes_png_and_json_with_same_stem(tmp_path: Path) -> None:
    rec = DebugRecorder(tmp_path)
    rec.set_enabled(True)
    path = rec.save("board", b"\x89PNG data", {"kind": "not_found", "error": "board not found"})
    assert path is not None and path.read_bytes() == b"\x89PNG data"
    assert path.name.endswith("_board_not_found.png")
    sidecar = path.with_suffix(".json")
    assert json.loads(sidecar.read_text(encoding="utf-8"))["error"] == "board not found"
    assert rec.status() == {
        "enabled": True,
        "dir": str(tmp_path / "vision_debug"),
        "count": 1,
        "bytes": path.stat().st_size + sidecar.stat().st_size,
    }


def test_rate_limit_per_kind(tmp_path: Path) -> None:
    clock = Clock()
    rec = DebugRecorder(tmp_path, min_interval_s=2.0, clock=clock)
    rec.set_enabled(True)
    assert rec.save("board", b"a", {"kind": "not_found"})
    clock.t = 1.0
    assert rec.save("board", b"b", {"kind": "not_found"}) is None  # same kind within 2 s
    assert rec.save("board", b"c", {"kind": "problems"})  # another kind is not limited
    clock.t = 2.5
    assert rec.save("board", b"d", {"kind": "not_found"})
    assert rec.status()["count"] == 3


def test_ring_buffer_keeps_newest(tmp_path: Path) -> None:
    rec = DebugRecorder(tmp_path, max_pairs=3, min_interval_s=0)
    rec.set_enabled(True)
    saved = [rec.save("board", bytes([i]), {"kind": "not_found", "i": i}) for i in range(5)]
    pngs = _files(tmp_path / "vision_debug", ".png")
    assert len(pngs) == 3 and len(_files(tmp_path / "vision_debug", ".json")) == 3
    assert [p.read_bytes() for p in pngs] == [b"\x02", b"\x03", b"\x04"]
    assert saved[0] is not None and not saved[0].exists()


def test_write_failure_is_swallowed_and_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    rec = DebugRecorder(tmp_path)
    rec.set_enabled(True)
    (tmp_path / "vision_debug").write_text("a file where the directory should be")
    assert rec.save("board", b"x", {"kind": "not_found"}) is None
    assert any(r.message == "vision debug capture failed" for r in caplog.records)
    assert rec.status()["count"] == 0


def test_flag_write_failure_keeps_setting_in_memory(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    rec = DebugRecorder(blocker / "sub")  # parent is a file: mkdir fails
    rec.set_enabled(True)
    assert rec.enabled is True


def test_clear_deletes_saved_files(tmp_path: Path) -> None:
    rec = DebugRecorder(tmp_path, min_interval_s=0)
    rec.clear()  # no directory yet: no error
    rec.set_enabled(True)
    rec.save("board", b"a", {"kind": "not_found"})
    rec.save("calibrate", b"b", {"kind": "calibration_error"})
    assert rec.status()["count"] == 2
    rec.clear()
    assert rec.status()["count"] == 0 and rec.status()["bytes"] == 0
    assert rec.enabled is True


# --- locate diagnostics -----------------------------------------------------------------------------------------


def test_locate_diag_on_found_board() -> None:
    s = render(start_board(), np.random.default_rng(21), board_width=600)
    diag: dict = {}
    grid = locate_board(s.image, diag)
    assert grid == locate_board(s.image)  # same result with and without diagnostics
    h, w = s.image.shape[:2]
    assert diag["image"] == [w, h] and diag["components"] > 0
    assert diag["candidates"] and all({"box", "search"} <= set(c) for c in diag["candidates"])
    chosen = diag["chosen"]
    assert "rejected" not in chosen and chosen["score"] > 0 and chosen["lines_seen"] >= 0.6
    assert chosen["grid"] == [round(grid.x0, 1), round(grid.y0, 1), round(grid.dx, 2), round(grid.dy, 2)]


def test_locate_diag_on_missing_board() -> None:
    rng = np.random.default_rng(9)
    canvas = np.full((900, 1400, 3), 236, np.uint8)
    _clutter(canvas, rng, (0, 0, 0, 0))
    diag: dict = {}
    with pytest.raises(BoardNotFoundError):
        locate_board(canvas, diag)
    assert diag["image"] == [1400, 900] and "chosen" not in diag
    assert diag["too_small"] + len(diag["candidates"]) > 0
    assert all("rejected" in c for c in diag["candidates"])


# --- API ----------------------------------------------------------------------------------------------------------


def _client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(Settings(db_path=tmp_path / "coach.db")))


def test_debug_endpoints(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        status = client.get("/vision/debug").json()
        assert status == {"enabled": False, "dir": str(tmp_path / "vision_debug"), "count": 0, "bytes": 0}
        assert client.put("/vision/debug", json={"enabled": True}).json()["enabled"] is True
        assert client.put("/vision/debug", json={"enabled": "maybe"}).status_code == 422
        assert client.put("/vision/debug", json={"enabled": True}, headers={"X-XQC-Client": ""}).status_code == 403
        client.app.state.vision_debug.save("board", b"x", {"kind": "not_found"})
        assert client.get("/vision/debug").json()["count"] == 1
        cleared = client.delete("/vision/debug/files")
        assert cleared.status_code == 200 and cleared.json()["count"] == 0
    with _client(tmp_path) as client:  # flag survives a restart
        assert client.get("/vision/debug").json()["enabled"] is True


def test_not_found_frame_saved_only_when_enabled(tmp_path: Path) -> None:
    rng = np.random.default_rng(3)
    no_board = _png(np.full((400, 600, 3), 200, np.uint8))
    with _client(tmp_path) as client:
        assert client.post("/vision/calibrate", content=_png(render(start_board(), rng).image), headers=HEADERS).status_code == 200
        assert client.post("/vision/board", content=no_board, headers=HEADERS).status_code == 422
        assert client.get("/vision/debug").json()["count"] == 0
        client.put("/vision/debug", json={"enabled": True})
        r = client.post("/vision/board", content=no_board, headers=HEADERS)
        assert r.status_code == 422 and r.json()["detail"].startswith("Không tìm thấy bàn cờ")
        assert client.get("/vision/debug").json()["count"] == 1
    pngs = _files(tmp_path / "vision_debug", ".png")
    assert len(pngs) == 1 and pngs[0].name.endswith("_board_not_found.png")
    assert pngs[0].read_bytes() == no_board
    info = json.loads(pngs[0].with_suffix(".json").read_text(encoding="utf-8"))
    assert info["endpoint"] == "board" and info["kind"] == "not_found" and info["error"] == "board not found"
    assert info["image"] == {"width": 600, "height": 400} and info["themes"] == 1
    assert info["locate"]["image"] == [600, 400] and info["board"] is None
    assert info["app_version"] and info["timestamp"] and info["timing_ms"] >= 0


def test_read_with_problems_and_calibration_error_are_saved(tmp_path: Path) -> None:
    rng = np.random.default_rng(5)
    board = [list(row) for row in start_board()]
    board[4][4] = "R"  # third red rook
    bad = _png(render(tuple(map(tuple, board)), rng).image)
    with _client(tmp_path) as client:
        client.put("/vision/debug", json={"enabled": True})
        assert client.post("/vision/calibrate", content=_png(render(start_board(), rng).image), headers=HEADERS).status_code == 200
        r = client.post("/vision/board", content=bad, headers=HEADERS)
        assert r.status_code == 200 and "Red has 3 R (max 2)" in r.json()["problems"]
        assert client.post("/vision/calibrate", content=bad, headers=HEADERS).status_code == 422
    d = tmp_path / "vision_debug"
    [problems] = [p for p in _files(d, ".json") if p.name.endswith("_board_problems.json")]
    info = json.loads(problems.read_text(encoding="utf-8"))
    assert info["problems"] == r.json()["problems"] and info["board"] == r.json()["board"]
    assert info["grid"] == r.json()["grid"] and info["orientation"] == "red_bottom" and info["locate"]["chosen"]
    [cal] = [p for p in _files(d, ".json") if p.name.endswith("_calibrate_calibration_error.json")]
    assert json.loads(cal.read_text(encoding="utf-8"))["kind"] == "calibration_error"


def test_per_kind_interval_for_calibration_errors(tmp_path: Path) -> None:
    clock = Clock()
    rec = DebugRecorder(tmp_path, clock=clock)
    rec.set_enabled(True)
    assert rec.save("calibrate", b"a", {"kind": "calibration_error"})
    clock.t = 30.0
    assert rec.save("calibrate", b"b", {"kind": "calibration_error"}) is None  # 60 s for this kind
    assert rec.save("calibrate", b"c", {"kind": "not_found"})  # other kinds: 2 s
    clock.t = 61.0
    assert rec.save("calibrate", b"d", {"kind": "calibration_error"})


def test_same_problems_are_saved_once_per_window(tmp_path: Path) -> None:
    clock = Clock()
    rec = DebugRecorder(tmp_path, clock=clock)
    rec.set_enabled(True)
    assert rec.save("board", b"a", {"kind": "problems", "problems": ["Black has 3 R (max 2)"]})
    clock.t = 3.0
    assert rec.save("board", b"b", {"kind": "problems", "problems": ["Black has 3 R (max 2)"]}) is None
    assert rec.save("board", b"c", {"kind": "problems", "problems": ["1 uncertain square(s): e0"]})
    clock.t = 14.0
    assert rec.save("board", b"d", {"kind": "problems", "problems": ["1 uncertain square(s): e0"]})


def test_byte_cap_drops_oldest_but_keeps_newest(tmp_path: Path) -> None:
    rec = DebugRecorder(tmp_path, min_interval_s=0, max_bytes=2500)
    rec.set_enabled(True)
    for i in range(4):
        rec.save("board", bytes([i]) * 1000, {"kind": "not_found"})
    pngs = _files(tmp_path / "vision_debug", ".png")
    assert [p.read_bytes()[0] for p in pngs] == [2, 3]
    assert rec.status()["bytes"] <= 2500
    rec.save("board", b"\x09" * 5000, {"kind": "not_found"})  # larger than the cap alone: still kept
    assert [p.read_bytes()[0] for p in _files(tmp_path / "vision_debug", ".png")] == [9]


def test_other_files_in_the_folder_are_never_touched(tmp_path: Path) -> None:
    d = tmp_path / "vision_debug"
    d.mkdir()
    (d / "notes.json").write_text("{}")
    (d / "regression_case.png").write_bytes(b"x")
    rec = DebugRecorder(tmp_path, max_pairs=1, min_interval_s=0)
    rec.set_enabled(True)
    rec.save("board", b"a", {"kind": "not_found"})
    rec.save("board", b"b", {"kind": "not_found"})
    assert rec.status()["count"] == 1
    rec.clear()
    assert rec.status()["count"] == 0
    assert (d / "notes.json").exists() and (d / "regression_case.png").exists()


def test_clear_without_client_header_is_403(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        client.put("/vision/debug", json={"enabled": True})
        client.app.state.vision_debug.save("board", b"x", {"kind": "not_found"})
        assert client.delete("/vision/debug/files", headers={"X-XQC-Client": ""}).status_code == 403
        assert client.get("/vision/debug").json()["count"] == 1


def test_probe_calibration_errors_are_not_saved(tmp_path: Path) -> None:
    rng = np.random.default_rng(7)
    board = [list(row) for row in start_board()]
    board[4][4] = "R"
    not_start = _png(render(tuple(map(tuple, board)), rng).image)
    no_board = _png(np.full((400, 600, 3), 200, np.uint8))
    with _client(tmp_path) as client:
        client.put("/vision/debug", json={"enabled": True})
        probe = client.post("/vision/calibrate?probe=true", content=not_start, headers=HEADERS)
        assert probe.status_code == 422 and probe.json()["detail"].startswith("Không hiệu chỉnh được")
        assert client.get("/vision/debug").json()["count"] == 0
        assert client.post("/vision/calibrate?probe=true", content=no_board, headers=HEADERS).status_code == 422
        assert client.post("/vision/calibrate", content=not_start, headers=HEADERS).status_code == 422
    names = [p.name for p in _files(tmp_path / "vision_debug", ".png")]
    assert len(names) == 2
    assert any(n.endswith("_calibrate_not_found.png") for n in names)  # a probe that finds no board is kept
    assert any(n.endswith("_calibrate_calibration_error.png") for n in names)  # manual calibration: full capture
    [nf] = [p for p in _files(tmp_path / "vision_debug", ".json") if p.name.endswith("_not_found.json")]
    assert json.loads(nf.read_text(encoding="utf-8"))["probe"] is True

"""
Local web GUI: upload an STL, click a flat face, pick a tag, export
body + insert. Standard-library HTTP server; the page (gui_static/) does the
3D view with three.js, this file does all the geometry via surface_tag.

    python3 -m link_gen.cli gui            # then open http://localhost:8765
"""
from __future__ import annotations

import base64
import datetime as _dt
import io
import json
import pathlib
import re
import threading
import uuid
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

from . import surface_tag as st
from .metadata import black_border_ring
from .tag_source import FAMILIES, TagFetchError, fetch_tag_bitmap, trim_quiet_zone

STATIC = pathlib.Path(__file__).parent / "gui_static"

# Number of valid ids per family (ids are 0..count-1).
FAMILY_SIZES = {
    "tag16h5": 30, "tag25h9": 35, "tag36h11": 587, "tagCircle21h7": 38,
    "tagCircle49h12": 65535, "tagCustom48h12": 42211,
    "tagStandard41h12": 2115, "tagStandard52h13": 48714,
}

_models: dict[str, tuple[str, st.Model]] = {}
_lock = threading.Lock()
_out_root = pathlib.Path("outputs/surface")


def _b64(a: np.ndarray) -> str:
    return base64.b64encode(np.ascontiguousarray(a).tobytes()).decode()


def _region_json(r: st.Region) -> dict:
    return {"id": r.id, "area": r.area, "normal": r.normal.tolist(), "origin": r.origin.tolist(),
            "u": r.u.tolist(), "v": r.v.tolist(), "anchor": r.anchor.tolist()}


def _tag(family: str, tag_id: int, trim: bool):
    if family not in FAMILIES:
        raise ValueError(f"unknown family {family}")
    n = FAMILY_SIZES.get(family)
    if tag_id < 0 or (n and tag_id >= n):
        raise ValueError(f"{family} ids run 0..{n - 1}")
    tag = fetch_tag_bitmap(family, tag_id)
    return trim_quiet_zone(tag) if trim else tag


def _get(req: dict):
    with _lock:
        if req["mesh_id"] not in _models:
            raise ValueError("model not loaded (server restarted?) -- upload it again")
        name, model = _models[req["mesh_id"]]
    return name, model, model.regions[int(req["region"])]


def api_upload(body: bytes, filename: str) -> dict:
    model = st.load_model(body)
    mid = uuid.uuid4().hex[:12]
    with _lock:
        _models[mid] = (pathlib.Path(filename).stem or "model", model)
    tri = model.mesh.triangles.astype(np.float32)
    return {
        "mesh_id": mid, "name": filename, "n_faces": len(model.mesh.faces),
        "bounds": model.mesh.bounds.tolist(),
        "positions": _b64(tri.reshape(-1)),
        "face_region": _b64(model.face_region.astype(np.int32)),
        "regions": [_region_json(r) for r in model.regions.values()],
    }


def api_tag(req: dict) -> dict:
    tag = _tag(req["family"], int(req["tag_id"]), bool(req.get("trim", True)))
    return {"n": tag.n, "grid": tag.grid.astype(int).tolist()}


def api_fit(req: dict) -> dict:
    _, model, reg = _get(req)
    c = st.project_to_plane(reg, req.get("center") or reg.anchor)
    rot, margin = float(req.get("rotation", 0)), float(req.get("margin", 0))
    out = {"center": c.tolist(), "max_size": st.max_fit_size(model, reg, c, rot, margin)}
    if req.get("size"):
        out["fits"] = st.fits(model, reg, c, rot, float(req["size"]), margin)
    return out


def api_generate(req: dict) -> dict:
    name, model, reg = _get(req)
    family, tag_id, trim = req["family"], int(req["tag_id"]), bool(req.get("trim", True))
    size, rot = float(req["size"]), float(req.get("rotation", 0))
    depth, margin = float(req.get("pocket_depth", 0.4)), float(req.get("margin", 0))
    tag = _tag(family, tag_id, trim)
    c = st.project_to_plane(reg, req.get("center") or reg.anchor)
    warnings = []
    if not st.fits(model, reg, c, rot, size, 0):
        warnings.append("tag runs off the flat face; the insert was clipped to the part, so it may not decode")
    elif margin and not st.fits(model, reg, c, rot, size, margin):
        warnings.append(f"less than {margin:g} mm of light border on some side")
    body, insert, info = st.build(model, reg, tag, c, rot, size, depth)
    if info["body_parts"] != 1:
        warnings.append(f"body split into {info['body_parts']} pieces -- pocket depth may cut through a thin wall")

    from pupil_apriltags import Detector
    decoded = [d.tag_id for d in Detector(families=family).detect(st.render_insert(insert, info, size))]
    if decoded != [tag_id]:
        warnings.append(f"verification decoded {decoded or 'nothing'}, expected [{tag_id}]")

    pose_size = info["module"] * (tag.n - 2 * black_border_ring(tag.grid))

    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)
    stem = f"{safe}_{family}_{tag_id:03d}"
    out = _out_root / stem
    out.mkdir(parents=True, exist_ok=True)
    body.export(out / f"{stem}_body.stl")
    insert.export(out / f"{stem}_insert.stl")
    meta = {
        "schema": "apriltag-bracelet-gen/surface-tag/1",
        "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "source_stl": name,
        "detection": {"family": family, "tag_id": tag_id, "decoded_ids": decoded,
                      "tag_size_mm": size, "size_is": "trimmed bitmap" if trim else "full bitmap incl. white ring",
                      "pose_size_mm": pose_size,
                      "pose_size_note": "outer edge of the black border; pass as tag_size / markerLength (in metres) for pose"},
        "geometry": {"pocket_depth_mm": depth, "rotation_deg": rot, "module_mm": info["module"],
                     "modules_per_side": info["modules_per_side"]},
        "tag_pose_in_stl_frame": {
            "note": "tag centre on the face; x_axis = tag right, y_axis = tag up (as read from outside), normal = out of the face",
            "center": info["center"], "x_axis": info["x_axis"], "y_axis": info["y_axis"], "normal": info["normal"],
        },
        "warnings": warnings,
    }
    (out / "metadata.json").write_text(json.dumps(meta, indent=2))
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in (f"{stem}_body.stl", f"{stem}_insert.stl", "metadata.json"):
            z.write(out / f, f)
    (out / f"{stem}.zip").write_bytes(zbuf.getvalue())
    files = {k: f"/files/{stem}/{v}" for k, v in
             {"body": f"{stem}_body.stl", "insert": f"{stem}_insert.stl",
              "metadata": "metadata.json", "zip": f"{stem}.zip"}.items()}
    return {"files": files, "out_dir": str(out.resolve()), "decoded": decoded,
            "ok": decoded == [tag_id], "warnings": warnings, "module": info["module"],
            "pose_size_mm": meta["detection"]["pose_size_mm"]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, data: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/families":
            return self._json({"families": [{"name": f, "count": FAMILY_SIZES.get(f)} for f in FAMILIES]})
        if path.startswith("/files/"):
            root = _out_root.resolve()
            f = (root / path[len("/files/"):]).resolve()
            if root in f.parents and f.is_file():
                ctype = {".json": "application/json", ".zip": "application/zip"}.get(f.suffix, "model/stl")
                return self._send(200, f.read_bytes(), ctype,
                                  {"Content-Disposition": f'attachment; filename="{f.name}"'})
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        try:
            if self.path == "/api/upload":
                return self._json(api_upload(body, self.headers.get("X-Filename", "model.stl")))
            req = json.loads(body or b"{}")
            route = {"/api/tag": api_tag, "/api/fit": api_fit, "/api/generate": api_generate}.get(self.path)
            if not route:
                return self._json({"error": "no such endpoint"}, 404)
            return self._json(route(req))
        except TagFetchError as e:
            self._json({"error": f"couldn't fetch that tag: {e}"}, 400)
        except Exception as e:  # surface every geometry/input error in the UI
            self._json({"error": f"{type(e).__name__}: {e}"}, 400)


def serve(port: int = 8765, out_dir: str = "outputs/surface", open_browser: bool = True) -> int:
    global _out_root
    _out_root = pathlib.Path(out_dir)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://localhost:{port}"
    print(f"AprilTag surface GUI on {url}  (Ctrl-C to stop; files go to {_out_root}/)")
    if open_browser:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0

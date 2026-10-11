"""
Live AprilTag bracelet viewer on a ZED camera (plain UVC, no ZED SDK).

Opens the ZED through ../zed_glasses/zed_camera.py, takes the left eye, runs
the tag detector on every frame and draws each bracelet tag live: outline,
id, decision margin, and (when intrinsics are known) its pose axes and range.

    .venv/bin/python detection/live_zed.py --metadata outputs/v3-bigtag20/*/metadata.json
    .venv/bin/python detection/live_zed.py --family tag25h9 --tag-size 0.016 --ids 0-7,20-27

Pose uses the ZED's factory calibration (auto-detected serial, downloaded
once and cached by zed_camera): the left eye is rectified and the rectified
intrinsics go to the detector. If the calibration can't be fetched it falls
back to outlines only, unless --fx is given for a rough pose.

Left-wrist tags (ids < 20) are drawn green, right-wrist tags orange, ids not
on the bracelets red. With pose available, a second window plots each wrist
in 3D (camera frame): tag poses are fused into one wrist pose per bracelet,
self-calibrating the bracelet live from frames where 2+ of its tags are
visible (see wrist_pose.LiveWrist). Turn the wrist around in view for a few
seconds so every tag gets calibrated.

Keys: q / ESC quit, p toggle pose axes, c reset the bracelet calibration,
l / r flip the left / right wrist's forearm direction (if its EE dot points at
the elbow instead of the hand).
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

import cv2
import numpy as np
from pupil_apriltags import Detector

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from link_gen.cli import parse_ids  # noqa: E402
from wrist_pose import LiveWrist  # noqa: E402

LEFT, RIGHT, OTHER = (0, 255, 0), (0, 165, 255), (0, 0, 255)


def load_metadata(paths):
    """family, ids, tag size (m) from one or more generated metadata.json files."""
    dets = [json.loads(pathlib.Path(p).read_text())["detection"] for p in paths]
    families = {d["family"] for d in dets}
    sizes = {d["pose_tag_size_mm"] for d in dets}
    if len(families) > 1 or len(sizes) > 1:
        sys.exit(f"metadata files disagree: families {families}, tag sizes {sizes} mm")
    ids = sorted({i for d in dets for i in d["tag_ids"]})
    return families.pop(), ids, sizes.pop() / 1000.0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--metadata", nargs="+", type=pathlib.Path,
                    help="metadata.json of the printed set(s); overrides --family/--ids/--tag-size")
    ap.add_argument("--family", default="tag25h9")
    ap.add_argument("--ids", default="0-7,20-27")
    ap.add_argument("--tag-size", type=float, default=0.016, help="pose_tag_size_mm from metadata.json, in metres")
    ap.add_argument("--max-hamming", type=int, default=1)
    ap.add_argument("--decimate", type=float, default=1.0, help="quad_decimate; >1 is faster but misses small tags")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--zed-dir", type=pathlib.Path, default=REPO.parent / "zed_glasses",
                    help="checkout of zed_glasses (for zed_camera.py)")
    ap.add_argument("--device", type=int, default=None, help="camera index (omit to auto-detect the ZED)")
    ap.add_argument("--resolution", default="HD", help="ZED side-by-side mode: 2K, FHD, HD, VGA")
    ap.add_argument("--fps", type=int, default=0)
    ap.add_argument("--serial", default=None, help="ZED serial for calibration lookup (omit to auto-detect)")
    ap.add_argument("--no-pose", action="store_true", help="skip calibration; outlines and ids only")
    ap.add_argument("--fx", type=float, default=None,
                    help="rough focal length (px) for pose on the raw eye when calibration is unavailable")
    ap.add_argument("--no-3d", action="store_true", help="skip the 3D wrist window")
    ap.add_argument("--wrist-radius", type=float, default=0.03,
                    help="tag face to wrist center (m) for tags not yet calibrated")
    ap.add_argument("--flip", nargs="*", default=["right"], choices=["left", "right"],
                    help="wrists whose forearm X is reversed (default: right); pass --flip alone for none")
    ap.add_argument("--ee-offset", type=float, default=0.08, help="EE point distance from wrist center along X, metres")
    args = ap.parse_args()

    sys.path.insert(0, str(args.zed_dir.resolve()))
    try:
        from zed_camera import build_rectification, get_calibration, open_zed
    except ImportError as e:
        sys.exit(f"can't import zed_camera from {args.zed_dir}: {e}")

    if args.metadata:
        family, ids, tag_size = load_metadata(args.metadata)
    else:
        family, ids, tag_size = args.family, parse_ids(args.ids), args.tag_size
    expected = set(ids)
    print(f"family {family}, ids {ids}, pose tag size {1000 * tag_size:.1f} mm")

    try:
        cap, w, h, fps = open_zed(args.resolution, args.fps, args.device)
    except RuntimeError as e:
        sys.exit(f"Error: {e}")
    eye_w, eye_h = w // 2, h
    print(f"Opened ZED at {w}x{h}@{fps}")

    rect, K = None, None
    if not args.no_pose:
        try:
            serial, _, calib = get_calibration(args.serial)
            rect = build_rectification(calib, args.resolution, eye_w, eye_h)
            K = rect["P1"][:, :3]  # rectified left-eye intrinsics
            print(f"Rectifying left eye with SN{serial} calibration; fx {K[0, 0]:.1f}")
        except RuntimeError as e:
            print(f"No calibration ({e})")
            if args.fx:
                K = np.array([[args.fx, 0, eye_w / 2], [0, args.fx, eye_h / 2], [0, 0, 1]])
                print(f"Using rough intrinsics fx {args.fx} on the raw eye")
            else:
                print("Showing outlines only (pass --fx for a rough pose)")

    det = Detector(families=family, quad_decimate=args.decimate, refine_edges=True, nthreads=args.threads)
    window = "AprilTag bracelets (ZED left) - q to quit"
    cv2.namedWindow(window, cv2.WINDOW_NORMAL)
    trackers, view = {}, None
    if K is not None and not args.no_3d:
        from wrist_view3d import WristView3D
        trackers = {"left": LiveWrist([i for i in ids if i < 20], radius=args.wrist_radius, flip="left" in args.flip),
                    "right": LiveWrist([i for i in ids if i >= 20], radius=args.wrist_radius, flip="right" in args.flip)}
        view = WristView3D({"left": LEFT, "right": RIGHT}, ee_offset=args.ee_offset)
    t_view = 0.0
    show_axes = True
    shown_fps, t_prev = 0.0, time.monotonic()
    axis = 0.75 * tag_size
    axis_pts = np.float64([[0, 0, 0], [axis, 0, 0], [0, axis, 0], [0, 0, axis]])
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                print("Frame grab failed")
                break
            eye = frame[:, :eye_w]
            if rect is not None:
                eye = cv2.remap(eye, rect["map1x"], rect["map1y"], cv2.INTER_LINEAR)
            else:
                eye = eye.copy()
            gray = cv2.cvtColor(eye, cv2.COLOR_BGR2GRAY)

            t0 = time.monotonic()
            if K is not None:
                ds = det.detect(gray, estimate_tag_pose=True,
                                camera_params=(K[0, 0], K[1, 1], K[0, 2], K[1, 2]), tag_size=tag_size)
            else:
                ds = det.detect(gray)
            det_ms = 1000 * (time.monotonic() - t0)

            counts = {"L": 0, "R": 0}
            good = []
            for d in ds:
                if d.hamming > args.max_hamming:
                    continue
                if d.tag_id in expected:
                    good.append(d)
                if d.tag_id not in expected:
                    color = OTHER
                elif d.tag_id < 20:
                    color, counts["L"] = LEFT, counts["L"] + 1
                else:
                    color, counts["R"] = RIGHT, counts["R"] + 1
                pts = d.corners.astype(int)
                cv2.polylines(eye, [pts], True, color, 2)
                label = f"{d.tag_id} m{d.decision_margin:.0f}"
                if K is not None:
                    label += f" {100 * float(d.pose_t[2, 0]):.0f}cm"
                    if show_axes:
                        draw_axes(eye, d, axis_pts, K)
                org = (int(pts[:, 0].min()), int(pts[:, 1].min()) - 8)
                cv2.putText(eye, label, org, cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 0), 4, cv2.LINE_AA)
                cv2.putText(eye, label, org, cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2, cv2.LINE_AA)

            poses = {}
            for name, tr in trackers.items():
                T, n, held = tr.update(good)
                status = f"calib {len(tr.T_tag_wrist)} tags" if tr.T_tag_wrist else "uncalibrated"
                poses[name] = (T, n, held, status)
                if T is not None:
                    draw_wrist(eye, T, K, LEFT if name == "left" else RIGHT, args.ee_offset)

            now = time.monotonic()
            if view is not None and view.is_open() and now - t_view > 1 / 15:
                view.update(poses)
                t_view = now
            dt, t_prev = now - t_prev, now
            if dt > 0:
                shown_fps = 0.9 * shown_fps + 0.1 / dt
            hud = (f"{shown_fps:4.1f} fps  detect {det_ms:4.0f} ms  "
                   f"left {counts['L']}  right {counts['R']}  "
                   + ("rectified" if rect is not None else "raw") + ("" if K is not None else "  no pose"))
            cv2.rectangle(eye, (0, 0), (eye_w, 34), (0, 0, 0), -1)
            cv2.putText(eye, hud, (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.65,
                        (0, 255, 0) if counts["L"] or counts["R"] else (0, 0, 255), 2, cv2.LINE_AA)

            cv2.imshow(window, eye)
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27):
                break
            if key == ord("p"):
                show_axes = not show_axes
            if key == ord("c"):
                for tr in trackers.values():
                    tr.reset()
                print("bracelet calibration reset")
            for k, name in ((ord("l"), "left"), (ord("r"), "right")):
                if key == k and name in trackers:
                    trackers[name].flip = not trackers[name].flip
                    print(f"{name} wrist flip {'on' if trackers[name].flip else 'off'}")
    finally:
        cap.release()
        cv2.destroyAllWindows()
    return 0


def draw_wrist(img, T, K, color, ee_offset):
    """Wrist center (filled dot) and EE point, projected into the image."""
    pts = np.array([T[:3, 3], T[:3, 3] + ee_offset * T[:3, 0]])
    if (pts[:, 2] <= 0.01).any():
        return
    p, _ = cv2.projectPoints(pts, np.zeros(3), np.zeros(3), K, None)
    c, ee = (tuple(q) for q in p.reshape(-1, 2).astype(int))
    cv2.line(img, c, ee, color, 2, cv2.LINE_AA)
    cv2.circle(img, c, 8, color, -1, cv2.LINE_AA)
    cv2.circle(img, ee, 6, (255, 255, 255), -1, cv2.LINE_AA)


def draw_axes(img, d, axis_pts, K):
    """Tag frame: X red, Y green, Z blue (Z points into the tag, i.e. into the wrist)."""
    rvec, _ = cv2.Rodrigues(d.pose_R)
    p, _ = cv2.projectPoints(axis_pts, rvec, d.pose_t, K, None)
    p = p.reshape(-1, 2).astype(int)
    for k, col in enumerate([(0, 0, 255), (0, 255, 0), (255, 0, 0)]):
        cv2.line(img, tuple(p[0]), tuple(p[k + 1]), col, 2, cv2.LINE_AA)


if __name__ == "__main__":
    raise SystemExit(main())

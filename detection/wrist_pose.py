"""
Wrist / end-effector pose from the tag bracelet in a video.

Every visible tag gives a 6-DoF pose. The bracelet is rigid enough that the
tags sit at fixed transforms from each other, so the script:

  1. detects + pose-estimates all tags in every frame,
  2. self-calibrates the bracelet from frames where 2+ tags are visible:
     the transform from every tag to a reference tag (chained through the
     co-visibility graph), and the wrist center as the point the tag normals
     converge on,
  3. per frame, maps each visible tag to a wrist-pose estimate, fuses them
     (rotation mean + margin-weighted center, outliers rejected) and smooths
     over time.

Wrist frame: origin at the bracelet center, X (red) along the forearm toward
the hand, Z (blue) out of the back of the wrist (the reference tag's side),
Y (green) = Z x X. The EE point is the wrist origin pushed --ee-offset along X
(roughly the palm).

    .venv/bin/python detection/wrist_pose.py video-demo/v2_1.MOV

Writes detection/out/<name>_wrist.mp4, <name>_wrist.csv (camera-frame pose per
frame) and <name>_bracelet_calib.json.

Camera intrinsics default to a rough iPhone main-camera 1080p guess. Absolute
positions scale with fx, so calibrate the phone (checkerboard) and pass
--fx/--fy/--cx/--cy for metric results.
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import pathlib
import subprocess
import sys

import cv2
import numpy as np
from pupil_apriltags import Detector

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from link_gen.cli import parse_ids  # noqa: E402

OUT_DIR = pathlib.Path(__file__).resolve().parent / "out"


def mean_rotation(Rs, weights=None) -> np.ndarray:
    weights = [1.0] * len(Rs) if weights is None else weights
    M = sum(w * R for R, w in zip(Rs, weights))
    U, _, Vt = np.linalg.svd(M)
    return U @ np.diag([1, 1, np.linalg.det(U @ Vt)]) @ Vt


def rot_angle(R) -> float:
    return float(np.degrees(np.arccos(np.clip((np.trace(R) - 1) / 2, -1, 1))))


def robust_mean_rotation(Rs, weights=None, thresh_deg=20.0):
    R = mean_rotation(Rs, weights)
    keep = [i for i, Ri in enumerate(Rs) if rot_angle(R.T @ Ri) < thresh_deg]
    if not keep:
        return R, list(range(len(Rs)))
    if len(keep) < len(Rs):
        R = mean_rotation([Rs[i] for i in keep], None if weights is None else [weights[i] for i in keep])
    return R, keep


def to_T(R, t) -> np.ndarray:
    T = np.eye(4)
    T[:3, :3], T[:3, 3] = R, t
    return T


def detect_all(path, det, cam, tag_size, ids, max_hamming):
    cap = cv2.VideoCapture(str(path))
    frames = []
    while True:
        ok, f = cap.read()
        if not ok:
            break
        gray = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
        ds = det.detect(gray, estimate_tag_pose=True, camera_params=cam, tag_size=tag_size)
        frames.append([d for d in ds if d.hamming <= max_hamming and d.tag_id in ids])
    return frames, cap.get(cv2.CAP_PROP_FPS) or 30


def calibrate(frames, ref_id=None):
    """Tag->ref transforms from co-visible pairs, then wrist center in the ref frame."""
    pair_T = collections.defaultdict(list)
    seen = collections.Counter()
    for dets in frames:
        seen.update(d.tag_id for d in dets)
        for a in dets:
            for b in dets:
                if a.tag_id != b.tag_id:
                    # pose of b expressed in a's frame
                    pair_T[(a.tag_id, b.tag_id)].append(np.linalg.inv(to_T(a.pose_R, a.pose_t.ravel())) @ to_T(b.pose_R, b.pose_t.ravel()))
    ref = ref_id if ref_id is not None else seen.most_common(1)[0][0]

    def fuse(Ts):
        R, keep = robust_mean_rotation([T[:3, :3] for T in Ts])
        t = np.median([Ts[i][:3, 3] for i in keep], axis=0)
        return to_T(R, t), len(keep)

    # BFS from the reference over pairs with enough co-observations
    T_ref = {ref: np.eye(4)}
    queue = [ref]
    while queue:
        a = queue.pop(0)
        for (i, j), Ts in sorted(pair_T.items(), key=lambda kv: -len(kv[1])):
            if i == a and j not in T_ref and len(Ts) >= 5:
                T_ij, _ = fuse(Ts)
                T_ref[j] = T_ref[a] @ T_ij
                queue.append(j)

    # wrist center: least-squares point closest to every tag's normal line
    # (tag +Z points into the tag, i.e. into the arm)
    A = np.zeros((3, 3)); b = np.zeros(3)
    for T in T_ref.values():
        p, n = T[:3, 3], T[:3, 2]
        P = np.eye(3) - np.outer(n, n)
        A += P; b += P @ p
    if len(T_ref) >= 2:
        # the lines are all ~perpendicular to the forearm axis, so that direction
        # is unconstrained: pin it to the mean tag position along the axis
        axis = T_ref[ref][:3, 1]
        A += np.outer(axis, axis); b += np.outer(axis, axis) @ np.mean([T[:3, 3] for T in T_ref.values()], axis=0)
        center = np.linalg.solve(A, b)
    else:
        center = np.array([0, 0, 0.04])

    # wrist frame in ref-tag coords: X along forearm toward the hand (-tag Y as
    # worn in the v2 recordings), Z out of the back of the wrist (-tag Z)
    x = np.array([0.0, -1.0, 0.0])
    z = np.array([0.0, 0.0, -1.0])
    y = np.cross(z, x)
    T_ref_wrist = to_T(np.column_stack([x, y, z]), center)
    return ref, T_ref, T_ref_wrist, seen


class LiveWrist:
    """Streaming version of the offline pipeline, for one bracelet.

    Frames with 2+ of this bracelet's tags are kept, and `calibrate` is re-run
    on them every `refit_every` such frames (the reference tag is pinned after
    the first fit so the wrist frame doesn't jump). Until a tag is calibrated,
    it gives a rough wrist pose from its own pose alone: center `radius` behind
    the tag face, same axes convention as `calibrate`. `flip` turns X/Y
    around (180 deg about Z) for a band worn the other way round, i.e. when X
    points up the arm instead of toward the hand.
    """

    def __init__(self, ids, radius=0.03, refit_every=30, max_frames=600, smooth=0.5, hold=6, flip=False):
        self.ids = set(ids)
        self.flip = flip
        self.refit_every, self.smooth, self.hold = refit_every, smooth, hold
        self.frames = collections.deque(maxlen=max_frames)
        x, z = np.array([0.0, -1.0, 0.0]), np.array([0.0, 0.0, -1.0])
        self.T_fallback = to_T(np.column_stack([x, np.cross(z, x), z]), [0, 0, radius])
        self.reset()

    def reset(self):
        self.frames.clear()
        self.ref, self.T_tag_wrist = None, {}
        self.since_fit, self.T_s, self.lost = 0, None, self.hold + 1

    def update(self, dets):
        """dets: this frame's detections (any ids). Returns (T_cam_wrist or None, n_tags_used, held)."""
        T, n, held = self._update(dets)
        if T is not None and self.flip:
            T = T @ np.diag([-1.0, -1.0, 1.0, 1.0])
        return T, n, held

    def _update(self, dets):
        dets = [d for d in dets if d.tag_id in self.ids]
        if len(dets) >= 2:
            self.frames.append(dets)
            self.since_fit += 1
            if self.since_fit >= self.refit_every:
                self.since_fit = 0
                ref, T_ref, T_ref_wrist, _ = calibrate(list(self.frames), self.ref)
                if len(T_ref) >= 2:
                    self.ref = ref
                    self.T_tag_wrist = {i: np.linalg.inv(T) @ T_ref_wrist for i, T in T_ref.items()}

        # calibrated tags only once any is visible; fallback tags disagree on roll
        use = [d for d in dets if d.tag_id in self.T_tag_wrist] or dets
        Rs, cs, ws = [], [], []
        for d in use:
            T = to_T(d.pose_R, d.pose_t.ravel()) @ self.T_tag_wrist.get(d.tag_id, self.T_fallback)
            Rs.append(T[:3, :3]); cs.append(T[:3, 3]); ws.append(max(d.decision_margin, 1.0))
        if not Rs:
            self.lost += 1
            held = self.T_s is not None and self.lost <= self.hold
            return (self.T_s.copy(), 0, True) if held else (None, 0, True)
        if self.T_s is not None and self.lost == 0:
            ok = [i for i, R in enumerate(Rs) if rot_angle(self.T_s[:3, :3].T @ R) < 35]
            if ok:
                Rs, cs, ws = [Rs[i] for i in ok], [cs[i] for i in ok], [ws[i] for i in ok]
        R, keep = robust_mean_rotation(Rs, ws)
        c = np.average([cs[i] for i in keep], axis=0, weights=[ws[i] for i in keep])
        if self.T_s is None or self.lost > self.hold:
            self.T_s = to_T(R, c)
        else:
            a = self.smooth
            self.T_s = to_T(mean_rotation([self.T_s[:3, :3], R], [1 - a, a]), (1 - a) * self.T_s[:3, 3] + a * c)
        self.lost = 0
        return self.T_s.copy(), len(keep), False


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video", type=pathlib.Path)
    ap.add_argument("--family", default="tag25h9")
    ap.add_argument("--ids", default="0-7,20-27")
    ap.add_argument("--tag-size", type=float, default=0.016, help="pose_tag_size_mm from metadata.json, in metres")
    ap.add_argument("--fx", type=float, default=1400.0)
    ap.add_argument("--fy", type=float, default=None)
    ap.add_argument("--cx", type=float, default=None)
    ap.add_argument("--cy", type=float, default=None)
    ap.add_argument("--ref-id", type=int, default=None, help="tag that defines the wrist's 'back' side (default: most seen)")
    ap.add_argument("--flip-forearm", action="store_true", help="if X points up the arm instead of toward the hand (band worn the other way round)")
    ap.add_argument("--ee-offset", type=float, default=0.08, help="EE point distance from wrist center along X, metres")
    ap.add_argument("--smooth", type=float, default=0.5, help="EMA weight on the new measurement (1 = no smoothing)")
    ap.add_argument("--hold", type=int, default=6, help="frames to keep showing the last pose after tags drop out")
    ap.add_argument("--max-hamming", type=int, default=1)
    args = ap.parse_args()

    cap = cv2.VideoCapture(str(args.video))
    w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    cap.release()
    fx = args.fx
    fy = args.fy or fx
    cx = args.cx if args.cx is not None else w / 2
    cy = args.cy if args.cy is not None else h / 2
    K = np.array([[fx, 0, cx], [0, fy, cy], [0, 0, 1]])

    det = Detector(families=args.family, quad_decimate=1.0, refine_edges=True)
    frames, fps = detect_all(args.video, det, (fx, fy, cx, cy), args.tag_size, set(parse_ids(args.ids)), args.max_hamming)
    ref, T_ref, T_ref_wrist, seen = calibrate(frames, args.ref_id)
    if args.flip_forearm:
        T_ref_wrist[:3, :3] = T_ref_wrist[:3, :3] @ np.diag([-1, -1, 1])
    radius = float(np.linalg.norm(T_ref_wrist[[0, 2], 3]))
    print(f"reference tag {ref}; calibrated tags {sorted(T_ref)} (seen: {dict(seen)}); "
          f"wrist center {1000 * T_ref_wrist[:3, 3].round(4)} mm from tag {ref} (radius ~{1000 * radius:.0f} mm)")
    uncal = set(seen) - set(T_ref)
    if uncal:
        print(f"  not calibrated (never seen with a calibrated tag): {sorted(uncal)}")

    OUT_DIR.mkdir(exist_ok=True)
    stem = args.video.stem
    (OUT_DIR / f"{stem}_bracelet_calib.json").write_text(json.dumps({
        "reference_tag": ref,
        "T_ref_tag": {str(k): v.round(6).tolist() for k, v in T_ref.items()},
        "T_ref_wrist": T_ref_wrist.round(6).tolist(),
        "intrinsics": [fx, fy, cx, cy],
        "tag_size_m": args.tag_size,
    }, indent=2))

    # --- per-frame fusion + smoothing ---
    poses = []  # (T_cam_wrist or None, n_tags_used, held)
    T_s = None
    lost = 0
    for dets in frames:
        Rs, cs, ws = [], [], []
        for d in dets:
            if d.tag_id not in T_ref:
                continue
            T_cam_wrist = to_T(d.pose_R, d.pose_t.ravel()) @ np.linalg.inv(T_ref[d.tag_id]) @ T_ref_wrist
            Rs.append(T_cam_wrist[:3, :3]); cs.append(T_cam_wrist[:3, 3]); ws.append(max(d.decision_margin, 1.0))
        if Rs:
            # reject single-tag pose flips against the previous smoothed pose
            if T_s is not None and lost == 0:
                ok = [i for i, R in enumerate(Rs) if rot_angle(T_s[:3, :3].T @ R) < 35]
                if ok:
                    Rs, cs, ws = [Rs[i] for i in ok], [cs[i] for i in ok], [ws[i] for i in ok]
            R, keep = robust_mean_rotation(Rs, ws)
            c = np.average([cs[i] for i in keep], axis=0, weights=[ws[i] for i in keep])
            if T_s is None or lost > args.hold:
                T_s = to_T(R, c)
            else:
                a = args.smooth
                T_s = to_T(mean_rotation([T_s[:3, :3], R], [1 - a, a]), (1 - a) * T_s[:3, 3] + a * c)
            lost = 0
            poses.append((T_s.copy(), len(keep), False))
        else:
            lost += 1
            poses.append((T_s.copy(), 0, True) if T_s is not None and lost <= args.hold else (None, 0, True))

    # --- CSV ---
    with open(OUT_DIR / f"{stem}_wrist.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["frame", "t_s", "n_tags", "held", "wrist_x", "wrist_y", "wrist_z",
                     "ee_x", "ee_y", "ee_z", "qw", "qx", "qy", "qz"])
        for i, (T, n, held) in enumerate(poses):
            if T is None:
                wr.writerow([i, round(i / fps, 4), 0, 1] + [""] * 10)
                continue
            ee = T[:3, 3] + args.ee_offset * T[:3, 0]
            q = rotmat_to_quat(T[:3, :3])
            wr.writerow([i, round(i / fps, 4), n, int(held)] + [round(v, 5) for v in (*T[:3, 3], *ee, *q)])

    # --- annotated video ---
    out_path = OUT_DIR / f"{stem}_wrist.mp4"
    ff = subprocess.Popen(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
         "-s", f"{w}x{h}", "-r", f"{fps}", "-i", "-",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "23", str(out_path)],
        stdin=subprocess.PIPE)
    cap = cv2.VideoCapture(str(args.video))
    trail = collections.deque(maxlen=int(fps * 1.5))
    axis_len = 0.04
    for i, (T, n, held) in enumerate(poses):
        ok, frame = cap.read()
        if not ok:
            break
        for d in frames[i]:
            cv2.polylines(frame, [d.corners.astype(int)], True, (255, 255, 0), 2)
        if T is not None:
            ee = T[:3, 3] + args.ee_offset * T[:3, 0]
            pts3 = np.array([T[:3, 3], *(T[:3, 3] + axis_len * T[:3, k] for k in range(3)), ee])
            pts2, _ = cv2.projectPoints(pts3, np.zeros(3), np.zeros(3), K, None)
            p = pts2.reshape(-1, 2).astype(int)
            thick = 3 if held else 6
            for k, col in enumerate([(0, 0, 255), (0, 255, 0), (255, 0, 0)]):  # X red, Y green, Z blue
                cv2.arrowedLine(frame, tuple(p[0]), tuple(p[k + 1]), col, thick, tipLength=0.2)
            cv2.circle(frame, tuple(p[0]), 9, (255, 255, 255), -1)
            cv2.line(frame, tuple(p[0]), tuple(p[4]), (0, 200, 255), 2)
            cv2.circle(frame, tuple(p[4]), 12, (0, 200, 255), -1)
            cv2.putText(frame, "EE", (p[4][0] + 16, p[4][1]), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 200, 255), 3)
            if not held:
                trail.append(tuple(p[4]))
        else:
            trail.clear()
        for a, b in zip(list(trail)[:-1], list(trail)[1:]):
            cv2.line(frame, a, b, (0, 200, 255), 2)
        cv2.rectangle(frame, (0, 0), (w, 64), (0, 0, 0), -1)
        if T is None:
            hud, col = f"frame {i}  no wrist pose", (0, 0, 255)
        else:
            x, y, z = 1000 * T[:3, 3]
            hud = f"frame {i}  wrist (cam, mm) x {x:+5.0f} y {y:+5.0f} z {z:5.0f}  tags {n}" + ("  [held]" if held else "")
            col = (0, 200, 255) if held else (0, 255, 0)
        cv2.putText(frame, hud, (20, 46), cv2.FONT_HERSHEY_SIMPLEX, 1.3, col, 3)
        ff.stdin.write(frame.tobytes())
    ff.stdin.close()
    ff.wait()

    have = sum(1 for T, _, _ in poses if T is not None)
    print(f"{args.video.name}: wrist pose in {have}/{len(poses)} frames -> {out_path}")


def rotmat_to_quat(R) -> tuple[float, float, float, float]:
    w = np.sqrt(max(0.0, 1 + R[0, 0] + R[1, 1] + R[2, 2])) / 2
    x = np.copysign(np.sqrt(max(0.0, 1 + R[0, 0] - R[1, 1] - R[2, 2])) / 2, R[2, 1] - R[1, 2])
    y = np.copysign(np.sqrt(max(0.0, 1 - R[0, 0] + R[1, 1] - R[2, 2])) / 2, R[0, 2] - R[2, 0])
    z = np.copysign(np.sqrt(max(0.0, 1 - R[0, 0] - R[1, 1] + R[2, 2])) / 2, R[1, 0] - R[0, 1])
    return float(w), float(x), float(y), float(z)


if __name__ == "__main__":
    main()

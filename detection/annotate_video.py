"""
Run an AprilTag detector over a recorded video and write an annotated copy
(tag outline, id, decision margin, running hit rate) plus a per-id summary.

    .venv/bin/python detection/annotate_video.py video-demo/v2_1.MOV
    .venv/bin/python detection/annotate_video.py video-demo/v2_*.MOV --family tag25h9 --ids 0-7,20-27

Output goes to detection/out/<name>_detected.mp4 (H.264 via ffmpeg, so it
plays in QuickTime) and detection/out/<name>_summary.json.

Needs `pupil-apriltags`, `opencv-python-headless`, and `ffmpeg` on PATH.
"""
from __future__ import annotations

import argparse
import collections
import json
import pathlib
import subprocess
import sys

import cv2
from pupil_apriltags import Detector

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from link_gen.cli import parse_ids  # noqa: E402

OUT_DIR = pathlib.Path(__file__).resolve().parent / "out"


def annotate(path: pathlib.Path, det: Detector, expected: set[int], max_hamming: int) -> dict:
    cap = cv2.VideoCapture(str(path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    OUT_DIR.mkdir(exist_ok=True)
    out_path = OUT_DIR / f"{path.stem}_detected.mp4"
    ff = subprocess.Popen(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
         "-s", f"{w}x{h}", "-r", f"{fps}", "-i", "-",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "23", str(out_path)],
        stdin=subprocess.PIPE)

    n = hits = 0
    per_id = collections.Counter()
    margins = collections.defaultdict(list)
    unexpected = collections.Counter()
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        good = []
        for d in det.detect(gray):
            if d.hamming > max_hamming:
                continue
            if d.tag_id not in expected:
                unexpected[d.tag_id] += 1
                color = (0, 0, 255)
            else:
                good.append(d)
                per_id[d.tag_id] += 1
                margins[d.tag_id].append(d.decision_margin)
                color = (0, 255, 0)
            pts = d.corners.astype(int)
            cv2.polylines(frame, [pts], True, color, 4)
            cv2.circle(frame, tuple(pts[0]), 8, (255, 0, 255), -1)  # corner 0
            label = f"id {d.tag_id}  m{d.decision_margin:.0f}"
            org = (int(pts[:, 0].min()), int(pts[:, 1].min()) - 14)
            cv2.putText(frame, label, org, cv2.FONT_HERSHEY_SIMPLEX, 1.3, (0, 0, 0), 7)
            cv2.putText(frame, label, org, cv2.FONT_HERSHEY_SIMPLEX, 1.3, color, 3)
        hits += bool(good)
        n += 1
        hud = f"{path.name}  frame {n}  tags {len(good)}  hit rate {100 * hits / n:.0f}%"
        scale = min(1.4, 1.4 * w / 1920 * 1.35)  # portrait frames are narrower
        cv2.rectangle(frame, (0, 0), (w, int(64 * scale / 1.4)), (0, 0, 0), -1)
        cv2.putText(frame, hud, (20, int(46 * scale / 1.4)), cv2.FONT_HERSHEY_SIMPLEX, scale,
                    (0, 255, 0) if good else (0, 0, 255), 3)
        ff.stdin.write(frame.tobytes())
    ff.stdin.close()
    ff.wait()

    summary = {
        "video": path.name,
        "frames": n,
        "frames_with_tag": hits,
        "hit_rate": round(hits / max(n, 1), 3),
        "ids": {i: {"frames": per_id[i],
                    "margin_median": round(sorted(margins[i])[len(margins[i]) // 2], 1),
                    "margin_max": round(max(margins[i]), 1)} for i in sorted(per_id)},
        "unexpected_ids": dict(unexpected),
        "annotated_video": out_path.name,
    }
    (OUT_DIR / f"{path.stem}_summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("videos", nargs="+", type=pathlib.Path)
    ap.add_argument("--family", default="tag25h9")
    ap.add_argument("--ids", default="0-7,20-27", help="ids printed on the bracelets; others are drawn red")
    ap.add_argument("--max-hamming", type=int, default=1)
    ap.add_argument("--decimate", type=float, default=1.0, help="quad_decimate; >1 is faster but misses small tags")
    args = ap.parse_args()

    det = Detector(families=args.family, quad_decimate=args.decimate, refine_edges=True)
    expected = set(parse_ids(args.ids))
    for v in args.videos:
        s = annotate(v, det, expected, args.max_hamming)
        print(f"{s['video']}: {s['frames_with_tag']}/{s['frames']} frames ({100 * s['hit_rate']:.1f}%) "
              f"-> {OUT_DIR / s['annotated_video']}")
        for i, st in s["ids"].items():
            print(f"  id {i:2d}: {st['frames']:4d} frames, margin median {st['margin_median']:.0f}")
        if s["unexpected_ids"]:
            print(f"  unexpected ids: {s['unexpected_ids']}")


if __name__ == "__main__":
    main()

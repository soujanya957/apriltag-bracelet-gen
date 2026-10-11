"""
Live matplotlib 3D window for wrist poses in the camera frame.

Plotted in a viewer-friendly remap of the OpenCV camera frame: plot X = cam x
(right), plot Y = cam z (forward, away from the glasses), plot Z = -cam y (up).
The camera sits at the origin, drawn as a small frustum. Each wrist shows its
center, its axes (X red toward the hand, Y green, Z blue out of the back of
the wrist), the EE point and a short trail. Drag to rotate, scroll to zoom.
"""
from __future__ import annotations

import collections

import matplotlib.pyplot as plt
import numpy as np


def to_plot(p):
    p = np.asarray(p, dtype=float).reshape(-1, 3)
    return p[:, 0], p[:, 2], -p[:, 1]


class WristView3D:
    def __init__(self, wrists, ee_offset=0.08, axis_len=0.05, trail_len=45,
                 lim=((-0.4, 0.4), (0.0, 0.8), (-0.4, 0.4))):
        """wrists: {name: bgr color} as used in the 2D view."""
        self.ee_offset, self.axis_len = ee_offset, axis_len
        plt.ion()
        self.fig = plt.figure("Wrist 3D (camera frame)", figsize=(7, 7))
        ax = self.ax = self.fig.add_subplot(projection="3d")
        ax.set_xlim(*lim[0]); ax.set_ylim(*lim[1]); ax.set_zlim(*lim[2])
        ax.set_box_aspect([hi - lo for lo, hi in lim])
        ax.set_xlabel("x right (m)"); ax.set_ylabel("z forward (m)"); ax.set_zlabel("up (m)")
        ax.view_init(elev=20, azim=-60)

        # camera frustum at the origin
        s = 0.05
        corners = np.array([[-1, -0.56, 1], [1, -0.56, 1], [1, 0.56, 1], [-1, 0.56, 1]]) * s
        for c in corners:
            ax.plot(*to_plot([[0, 0, 0], c]), color="gray", lw=1)
        ax.plot(*to_plot(np.vstack([corners, corners[:1]])), color="gray", lw=1)
        ax.text(*[v[0] for v in to_plot([0, 0, -0.02])], "ZED", color="gray")

        self.art, self.trails, self.labels = {}, {}, {}
        for k, (name, bgr) in enumerate(wrists.items()):
            col = tuple(v / 255 for v in bgr[::-1])
            self.art[name] = {
                "center": ax.plot([], [], [], "o", color=col, ms=8)[0],
                "axes": [ax.plot([], [], [], color=c, lw=2.5)[0] for c in ("r", "g", "b")],
                "ee": ax.plot([], [], [], "-o", color=col, lw=1.5, ms=5, markevery=[1])[0],
                "trail": ax.plot([], [], [], color=col, lw=1, alpha=0.6)[0],
            }
            self.trails[name] = collections.deque(maxlen=trail_len)
            self.labels[name] = self.fig.text(0.02, 0.97 - 0.035 * k, name, color=col,
                                              family="monospace", fontsize=10, va="top")
        self.fig.canvas.draw()
        plt.show(block=False)

    def is_open(self):
        return plt.fignum_exists(self.fig.number)

    def update(self, poses):
        """poses: {name: (T_cam_wrist or None, n_tags, held, status_str)}."""
        for name, (T, n, held, status) in poses.items():
            a, trail = self.art[name], self.trails[name]
            if T is None:
                for ln in [a["center"], a["ee"], a["trail"], *a["axes"]]:
                    ln.set_data_3d([], [], [])
                trail.clear()
                self.labels[name].set_text(f"{name:5s} --  {status}")
                continue
            c = T[:3, 3]
            ee = c + self.ee_offset * T[:3, 0]
            a["center"].set_data_3d(*to_plot(c))
            for k, ln in enumerate(a["axes"]):
                ln.set_data_3d(*to_plot([c, c + self.axis_len * T[:3, k]]))
            a["ee"].set_data_3d(*to_plot([c, ee]))
            if not held:
                trail.append(ee)
            a["trail"].set_data_3d(*to_plot(list(trail)) if trail else ([], [], []))
            a["center"].set_alpha(0.4 if held else 1.0)
            x, y, z = 1000 * c
            self.labels[name].set_text(f"{name:5s} cam mm x {x:+5.0f} y {y:+5.0f} z {z:4.0f}  "
                                       f"tags {n}{' held' if held else ''}  {status}")
        self.fig.canvas.draw_idle()
        self.fig.canvas.flush_events()

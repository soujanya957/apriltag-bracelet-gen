"""
Turns a "carrier" bracelet link (any snap/hinge link design, given as a
STEP file) into a multicolor-printable AprilTag link, by:

  1. Cutting the carrier at two X planes that bound a flat, constant
     cross-section "spine" region between its two joint ends.
  2. Replacing that spine with a longer flat box (so there's room for a
     tag), while leaving both original joint ends completely untouched
     -- this is what keeps the result snap-compatible with your other,
     unmodified links.
  3. Cutting shallow pockets into the new spine's top face everywhere
     the tag bitmap is black, and building a matching "insert" solid
     that plugs those pockets flush.

You print `body` in one filament color and `insert` in another (Bambu
Studio: load both STLs, Add Part the insert onto the body, assign
filament colors per-part -- they already share the same coordinate
origin, so no repositioning is needed).

IMPORTANT ASSUMPTIONS (see profile_finder.py to check these for a new
carrier):
  - The two joint ends sit on either side of the spine along the
    carrier's local X axis.
  - The spine's cross-section (Y and Z extent) is constant across the
    whole [x_cut_left, x_cut_right] range -- i.e. it's a plain prism,
    not tapered or filleted. profile_finder.py's `scan` command will
    show you this directly for your file.
"""
from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass

import cadquery as cq
from cadquery import Solid, Vector
import numpy as np

from .tag_source import TagBitmap


@dataclass
class CarrierProfile:
    """Geometric calibration for one carrier link design.  Create one of
    these per bracelet/link model you want to use -- see
    profile_finder.py to help measure x_cut_left / x_cut_right for a
    new STEP file, and just read the Y/Z bounding box of the flat
    region for the rest.
    """
    x_cut_left: float     # end of the left joint end / start of flat spine
    x_cut_right: float    # start of the right joint end / end of flat spine
    spine_y_min: float
    spine_y_max: float
    spine_z_min: float
    spine_z_max: float    # top of the spine -- tag pockets are cut down from here
    solid_index: int = 0  # which Solids()[i] in the STEP file is the link
    tag_face: str = "z_max"  # which spine face is outward once assembled: z_max | z_min

    @classmethod
    def from_json(cls, path: str | pathlib.Path) -> "CarrierProfile":
        data = json.loads(pathlib.Path(path).read_text())
        return cls(**data)

    def to_json(self, path: str | pathlib.Path) -> None:
        pathlib.Path(path).write_text(json.dumps(self.__dict__, indent=2))

    @property
    def spine_len(self) -> float:
        return self.x_cut_right - self.x_cut_left

    @property
    def spine_width(self) -> float:  # Y extent
        return self.spine_y_max - self.spine_y_min

    @property
    def spine_thickness(self) -> float:  # Z extent
        return self.spine_z_max - self.spine_z_min


def load_carrier_solid(step_path: str | pathlib.Path, profile: CarrierProfile) -> cq.Solid:
    r = cq.importers.importStep(str(step_path))
    solids = r.val().Solids()
    return solids[profile.solid_index]


def _half_space(xmin: float, xmax: float, pad: float = 200.0) -> Solid:
    return Solid.makeBox(xmax - xmin, pad, pad, Vector(xmin, -pad / 2, -pad / 2))


def _fuse_all(solids: list[Solid]) -> Solid:
    out = solids[0]
    for s in solids[1:]:
        out = out.fuse(s)
    return out


def _spine_z(profile: CarrierProfile, tag_face: str, pocket_depth_mm: float,
             spine_thickness_mm: float | None) -> tuple[float, float]:
    """(z_min, z_max) of the new spine, after optional thinning from the face
    opposite the tag so the tag face stays flush with the joint ends."""
    z_min, z_max = profile.spine_z_min, profile.spine_z_max
    if spine_thickness_mm is not None:
        if not pocket_depth_mm + 1.0 <= spine_thickness_mm <= profile.spine_thickness:
            raise ValueError(
                f"spine_thickness_mm={spine_thickness_mm} must be between "
                f"{pocket_depth_mm + 1.0} (pocket + 1mm floor) and the carrier's "
                f"{profile.spine_thickness} mm."
            )
        if tag_face == "z_max":
            z_min = z_max - spine_thickness_mm
        else:
            z_max = z_min + spine_thickness_mm
    return z_min, z_max


def build_plain_link(
    carrier: Solid,
    profile: CarrierProfile,
    extra_length_mm: float,
    tag_face: str = "z_max",
    spine_thickness_mm: float | None = None,
    pocket_depth_mm: float = 0.4,
) -> Solid:
    """The carrier with its spine replaced by the same stretched / thinned
    box a tag link gets, but with no tag cut into it: a spacer that matches
    the tag links in length and thickness. Joint ends are untouched.
    """
    if tag_face not in ("z_max", "z_min"):
        raise ValueError(f"tag_face must be 'z_max' or 'z_min', got {tag_face!r}")
    spine_z_min, spine_z_max = _spine_z(profile, tag_face, pocket_depth_mm, spine_thickness_mm)
    new_spine_len = profile.spine_len + extra_length_mm

    left_piece = carrier.intersect(_half_space(-200, profile.x_cut_left))
    right_piece = carrier.intersect(_half_space(profile.x_cut_right, 200))
    right_piece = right_piece.translate((extra_length_mm, 0, 0))

    spine_box = Solid.makeBox(
        new_spine_len,
        profile.spine_width,
        spine_z_max - spine_z_min,
        Vector(profile.x_cut_left, profile.spine_y_min, spine_z_min),
    )
    return left_piece.fuse(spine_box).fuse(right_piece).clean()


def build_tag_link(
    carrier: Solid,
    profile: CarrierProfile,
    tag: TagBitmap,
    tag_size_mm: float,
    extra_length_mm: float,
    pocket_depth_mm: float = 0.4,
    tag_face: str = "z_max",
    spine_thickness_mm: float | None = None,
) -> tuple[Solid, Solid]:
    """
    Returns (body_solid, insert_solid).

    tag_size_mm is the full footprint of the tag bitmap (including its
    built-in white quiet zone) -- it must fit within
    profile.spine_len + extra_length_mm, and within profile.spine_width,
    or this raises ValueError.

    tag_face: "z_max" (default) cuts the tag into the spine's top face
    (profile.spine_z_max); "z_min" cuts it into the bottom face instead
    (profile.spine_z_min). Which one is physically "outward" once links
    are snapped into a curved bracelet depends on your carrier's local
    axes and hinge direction -- if a printed link comes out with the tag
    facing inward/downward, this is the one setting to flip. It doesn't
    change x_cut_left/x_cut_right or anything about the joint ends.

    spine_thickness_mm, if given, thins the new spine to that many mm by
    pulling in the face opposite the tag, so the tag face stays flush with
    the joint ends. Useful when a longer spine would otherwise add bulk.
    """
    new_spine_len = profile.spine_len + extra_length_mm
    if tag_size_mm > new_spine_len or tag_size_mm > profile.spine_width:
        raise ValueError(
            f"tag_size_mm={tag_size_mm} doesn't fit the spine "
            f"({new_spine_len:.1f} x {profile.spine_width:.1f} mm available). "
            f"Increase extra_length_mm or shrink the tag."
        )
    body = build_plain_link(carrier, profile, extra_length_mm, tag_face, spine_thickness_mm, pocket_depth_mm)

    grid = tag.grid
    n = grid.shape[0]
    module = tag_size_mm / n

    spine_center_x = profile.x_cut_left + new_spine_len / 2.0
    x0 = spine_center_x - tag_size_mm / 2.0
    y0 = -tag_size_mm / 2.0
    if tag_face == "z_max":
        pocket_z = profile.spine_z_max - pocket_depth_mm - 0.01
        insert_z = profile.spine_z_max - pocket_depth_mm
    else:
        pocket_z = profile.spine_z_min - 0.01
        insert_z = profile.spine_z_min

    # Modules that touch only at a corner (checkerboard neighbours) would
    # share a single vertical edge between two solids, which exports as a
    # non-manifold edge that slicers reject. Growing each box by a hair
    # turns those corner contacts into a tiny overlap that fuses cleanly.
    eps = 0.01
    pocket_boxes, insert_boxes = [], []
    for row in range(n):
        for col in range(n):
            if not grid[row, col]:
                continue
            px = x0 + col * module - eps
            # PNG row 0 is the top of the image. Looking at the z_max face
            # from +Z, +Y is up, so rows must be flipped or the tag comes out
            # mirrored; looking at the z_min face from -Z, +Y is down, so
            # rows map straight through.
            py = y0 + ((n - 1 - row) if tag_face == "z_max" else row) * module - eps
            pocket_boxes.append(
                Solid.makeBox(module + 2 * eps, module + 2 * eps, pocket_depth_mm + 0.02,
                               Vector(px, py, pocket_z))
            )
            insert_boxes.append(
                Solid.makeBox(module + 2 * eps, module + 2 * eps, pocket_depth_mm,
                               Vector(px, py, insert_z))
            )

    if not pocket_boxes:
        raise ValueError("Tag bitmap has no black modules -- check the fetched bitmap.")

    body_with_pockets = body.cut(_fuse_all(pocket_boxes)).clean()
    insert = _fuse_all(insert_boxes).clean()
    return body_with_pockets, insert


def export_stl(solid: Solid, path: str | pathlib.Path) -> None:
    pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
    cq.exporters.export(cq.Workplane(obj=solid), str(path))

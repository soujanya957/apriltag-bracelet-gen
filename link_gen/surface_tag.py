"""
Put an AprilTag on any flat face of any watertight STL.

  1. load_model()      reads the STL and groups its triangles into flat
                       regions (connected, coplanar triangles).
  2. tag_frame()       gives a region an in-plane frame (u right, v up, n out
                       of the face) so the tag reads correctly from outside.
  3. fits() / max_fit_size()  check the tag square stays on the flat region.
  4. build()           cuts shallow pockets for the black modules into the
                       face and returns (body, insert) meshes, insert flush.

Booleans run on the triangle mesh with manifold3d, so arbitrary STLs (not
just STEP solids) work. Units are whatever the STL uses -- mm in practice.
"""
from __future__ import annotations

import dataclasses
import math

import cv2
import manifold3d as mf
import numpy as np
import trimesh
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

from .tag_source import TagBitmap

# Regions smaller than this (mm^2) aren't offered for picking: a tag that
# small wouldn't be detectable anyway, and curved surfaces would otherwise
# turn into thousands of one-triangle "regions".
MIN_REGION_AREA = 9.0
ANGLE_TOL_DEG = 0.5
PLANE_TOL = 1e-3


@dataclasses.dataclass
class Region:
    id: int
    faces: np.ndarray       # face indices
    normal: np.ndarray      # outward unit normal
    origin: np.ndarray      # area-weighted centroid (on the plane)
    area: float
    u: np.ndarray           # base in-plane frame, rotation 0
    v: np.ndarray
    anchor: np.ndarray      # a point guaranteed on the region (default tag centre)


@dataclasses.dataclass
class Model:
    mesh: trimesh.Trimesh
    solid: mf.Manifold
    face_region: np.ndarray  # per face: region id, or -1 if not pickable
    regions: dict[int, Region]


def _base_frame(n: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """In-plane (u, v) with u x v = n. On near-horizontal faces u follows
    world +X (top) / -X (bottom, so it isn't mirrored seen from below);
    on other faces v points as close to world +Z as possible."""
    if abs(n[2]) > 0.9:
        v = np.array([0.0, 1.0, 0.0])
    else:
        v = np.array([0.0, 0.0, 1.0])
    v = v - n * np.dot(v, n)
    v /= np.linalg.norm(v)
    u = np.cross(v, n)
    return u, v


def tag_frame(region: Region, rotation_deg: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    t = math.radians(rotation_deg)
    u = math.cos(t) * region.u + math.sin(t) * region.v
    v = np.cross(region.normal, u)
    return u, v, region.normal


def _to_manifold(mesh: trimesh.Trimesh) -> mf.Manifold:
    m = mf.Manifold(mf.Mesh(
        vert_properties=np.ascontiguousarray(mesh.vertices, dtype=np.float32),
        tri_verts=np.ascontiguousarray(mesh.faces, dtype=np.uint32),
    ))
    if m.status() != mf.Error.NoError:
        raise ValueError(f"mesh isn't a closed solid ({m.status().name}); repair it first (e.g. in your slicer or Meshmixer)")
    return m


def _from_manifold(m: mf.Manifold) -> trimesh.Trimesh:
    out = m.to_mesh()
    return trimesh.Trimesh(np.asarray(out.vert_properties)[:, :3], np.asarray(out.tri_verts), process=True)


def load_model(data: bytes | str) -> Model:
    mesh = trimesh.load(trimesh.util.wrap_as_stream(data) if isinstance(data, bytes) else data,
                        file_type="stl", force="mesh")
    mesh.merge_vertices()
    mesh.update_faces(mesh.nondegenerate_faces())
    if not mesh.is_watertight:
        trimesh.repair.fill_holes(mesh)
    trimesh.repair.fix_normals(mesh)
    if mesh.volume < 0:
        mesh.invert()
    solid = _to_manifold(mesh)

    normals, centers, areas = mesh.face_normals, mesh.triangles_center, mesh.area_faces
    a, b = mesh.face_adjacency.T
    same = (np.einsum("ij,ij->i", normals[a], normals[b]) > math.cos(math.radians(ANGLE_TOL_DEG))) & \
           (np.abs(np.einsum("ij,ij->i", normals[a], centers[a] - centers[b])) < PLANE_TOL)
    nf = len(mesh.faces)
    g = coo_matrix((np.ones(same.sum()), (a[same], b[same])), shape=(nf, nf))
    _, labels = connected_components(g, directed=False)

    face_region = np.full(nf, -1, dtype=np.int32)
    regions: dict[int, Region] = {}
    order = np.argsort(labels, kind="stable")
    splits = np.flatnonzero(np.diff(labels[order])) + 1
    for faces in np.split(order, splits):
        area = float(areas[faces].sum())
        if area < MIN_REGION_AREA:
            continue
        rid = len(regions)
        w = areas[faces][:, None]
        n = (normals[faces] * w).sum(0)
        n /= np.linalg.norm(n)
        origin = (centers[faces] * w).sum(0) / area
        u, v = _base_frame(n)
        reg = Region(rid, faces, n, origin, area, u, v, origin)
        if not _points_in_region(mesh, reg, u, v, origin, np.zeros((1, 2)))[0]:
            reg.anchor = centers[faces[np.argmax(areas[faces])]]
        regions[rid] = reg
        face_region[faces] = rid
    return Model(mesh, solid, face_region, regions)


def _points_in_region(mesh, region: Region, u, v, center, pts2d: np.ndarray) -> np.ndarray:
    """pts2d are (x, y) along (u, v) from center; True where on the region."""
    tri = mesh.triangles[region.faces] - center
    t2 = np.stack([tri @ u, tri @ v], axis=-1)           # (T, 3, 2)
    inside = np.zeros(len(pts2d), bool)
    for s in range(0, len(t2), 2048):
        a, b, c = t2[s:s + 2048, 0], t2[s:s + 2048, 1], t2[s:s + 2048, 2]
        p = pts2d[:, None, :]
        d = (b[:, 1] - c[:, 1]) * (a[:, 0] - c[:, 0]) + (c[:, 0] - b[:, 0]) * (a[:, 1] - c[:, 1])
        d = np.where(np.abs(d) < 1e-12, 1e-12, d)
        l1 = ((b[:, 1] - c[:, 1]) * (p[..., 0] - c[:, 0]) + (c[:, 0] - b[:, 0]) * (p[..., 1] - c[:, 1])) / d
        l2 = ((c[:, 1] - a[:, 1]) * (p[..., 0] - c[:, 0]) + (a[:, 0] - c[:, 0]) * (p[..., 1] - c[:, 1])) / d
        l3 = 1 - l1 - l2
        e = -1e-6
        inside |= ((l1 >= e) & (l2 >= e) & (l3 >= e)).any(1)
    return inside


def _square_samples(size: float, k: int = 24) -> np.ndarray:
    s = np.linspace(-size / 2, size / 2, k)
    xx, yy = np.meshgrid(s, s)
    edge = np.linspace(-size / 2, size / 2, 4 * k)
    ones = np.full_like(edge, size / 2)
    border = np.concatenate([np.stack([edge, ones], 1), np.stack([edge, -ones], 1),
                             np.stack([ones, edge], 1), np.stack([-ones, edge], 1)])
    return np.concatenate([np.stack([xx.ravel(), yy.ravel()], 1), border])


def project_to_plane(region: Region, point) -> np.ndarray:
    p = np.asarray(point, float)
    return p - region.normal * np.dot(p - region.origin, region.normal)


def fits(model: Model, region: Region, center, rotation_deg: float, size: float, margin: float = 0.0) -> bool:
    u, v, _ = tag_frame(region, rotation_deg)
    c = project_to_plane(region, center)
    return bool(_points_in_region(model.mesh, region, u, v, c, _square_samples(size + 2 * margin)).all())


def max_fit_size(model: Model, region: Region, center, rotation_deg: float, margin: float = 0.0) -> float:
    lo, hi = 0.0, float(np.ptp(model.mesh.triangles[region.faces].reshape(-1, 3), axis=0).max()) * 1.5
    if not fits(model, region, center, rotation_deg, 1e-3, margin):
        return 0.0
    for _ in range(30):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if fits(model, region, center, rotation_deg, mid, margin) else (lo, mid)
    return lo


def _tag_cross_section(tag: TagBitmap, size: float, eps: float = 0.01) -> mf.CrossSection:
    """Black modules as one 2D shape, tag-centred, x right / y up as read.
    Each square grows by eps so corner-touching modules fuse instead of
    meeting at a single non-manifold edge."""
    n = tag.n
    m = size / n
    squares = []
    for r in range(n):
        for c in range(n):
            if tag.grid[r, c]:
                x0, y1 = -size / 2 + c * m, size / 2 - r * m   # PNG row 0 = top
                squares.append(np.array([[x0 - eps, y1 - m - eps], [x0 + m + eps, y1 - m - eps],
                                         [x0 + m + eps, y1 + eps], [x0 - eps, y1 + eps]]))
    if not squares:
        raise ValueError("tag bitmap has no black modules -- check the fetched bitmap")
    return mf.CrossSection(squares)


def build(model: Model, region: Region, tag: TagBitmap, center, rotation_deg: float,
          size: float, pocket_depth: float = 0.4) -> tuple[trimesh.Trimesh, trimesh.Trimesh, dict]:
    u, v, n = tag_frame(region, rotation_deg)
    c = project_to_plane(region, center)
    xf = np.column_stack([u, v, n, c])                       # local tag frame -> model
    cs = _tag_cross_section(tag, size)
    pocket = cs.extrude(pocket_depth + 0.02).translate((0, 0, -pocket_depth - 0.01)).transform(xf)
    insert = cs.extrude(pocket_depth).translate((0, 0, -pocket_depth)).transform(xf)
    # Clip to the part, so a tag hanging over an edge can't leave insert
    # floating in air (fits() is what warns about that up front).
    insert = insert ^ model.solid
    body = model.solid - pocket
    info = {
        "center": c.tolist(), "x_axis": u.tolist(), "y_axis": v.tolist(), "normal": n.tolist(),
        "module": size / tag.n, "modules_per_side": tag.n,
        "body_volume": body.volume(), "insert_volume": insert.volume(),
        "body_parts": len(body.decompose()),
    }
    return _from_manifold(body), _from_manifold(insert), info


def render_insert(insert: trimesh.Trimesh, info: dict, size: float, margin_frac: float = 0.4,
                  px: int = 800) -> np.ndarray:
    """The insert's tag face as a camera looking at the face from outside
    sees it: black modules on white, x right / y up as in the tag frame."""
    u, v, n, c = (np.asarray(info[k]) for k in ("x_axis", "y_axis", "normal", "center"))
    half = size / 2 * (1 + 2 * margin_frac)
    scale = px / (2 * half)
    img = np.full((px, px), 255, np.uint8)
    facing = insert.face_normals @ n > 0.9
    for tri in insert.triangles[facing] - c:
        x, y = tri @ u, tri @ v
        pts = np.stack([(x + half) * scale, (half - y) * scale], 1)
        cv2.fillPoly(img, [np.round(pts).astype(np.int32)], 0)
    return img

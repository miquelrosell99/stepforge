"""Build Blender collections/objects from a StepDoc (see xcaf.py).

Mesh extraction: one mesh per prototype, shared by all its instances
(instance transforms become object matrices — CAD-instancing done right).
Colors land on obj.color (viewport) and optionally become shared materials.
"""
import datetime
import hashlib
import os
import time

import bpy
from mathutils import Matrix

from . import materials
from .xcaf import position_scale

SOURCE_PROP = "stepforge/source"
OPTIONS_PROP = "stepforge/options"


def sanitize(name):
    name = "".join(c if (c.isalnum() or c in "._- ") else "_" for c in (name or "")).strip()
    return name.replace(" ", "_") or "part"


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _t16_to_matrix(t16):
    return Matrix((t16[0:4], t16[4:8], t16[8:12], t16[12:16]))


def _cyl_key_and_bounds(face):
    """(radius, axis_dir, axis_point, u_span, v_span) for a cylindrical face."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools
    ad = BRepAdaptor_Surface(face, True)
    cyl = ad.Cylinder()
    ax = cyl.Axis()
    loc = ax.Location()
    d = ax.Direction()
    umin, umax, vmin, vmax = BRepTools.UVBounds_s(face)
    return (cyl.Radius(), (d.X(), d.Y(), d.Z()), (loc.X(), loc.Y(), loc.Z()),
            (umin, umax), (vmin, vmax))


def _overlap(a0, a1, b0, b1):
    ov = min(a1, b1) - max(a0, b0)
    span = min(a1 - a0, b1 - b0)
    return span > 1e-12 and ov / span > 0.3


def _same_axis(k1, k2, tol=1e-3):
    import math
    r1, d1, p1, _, _ = k1
    r2, d2, p2, _, _ = k2
    if abs(r1 - r2) > tol:
        return False
    dot = abs(d1[0] * d2[0] + d1[1] * d2[1] + d1[2] * d2[2])
    if dot < 0.999:
        return False
    # distance from p2 to axis line (p1, d1)
    vx, vy, vz = (p2[0] - p1[0], p2[1] - p1[1], p2[2] - p1[2])
    cx = vy * d1[2] - vz * d1[1]
    cy = vz * d1[0] - vx * d1[2]
    cz = vx * d1[1] - vy * d1[0]
    return math.sqrt(cx * cx + cy * cy + cz * cz) < tol


def _rendered_tri_cells(face, shape, cell=0.05):
    """Grid cells (cell mm) of the 3D centroids of the triangles this face
    would contribute to the render — i.e. after the full-torus exposed-
    quarter clip. Used by detector 3 to tell true duplicates (identical
    coverage) from complementary interlocking faces (disjoint coverage)."""
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.BRep import BRep_Tool
    from OCP.TopLoc import TopLoc_Location
    BRepMesh_IncrementalMesh(face, 0.05, False, 0.3, False)
    loc = TopLoc_Location()
    tri = BRep_Tool.Triangulation_s(face, loc)
    if tri is None:
        return set()
    trsf = loc.Transformation()
    span = full_torus_exposed_span(face, shape)
    cells = set()
    for t in range(1, tri.NbTriangles() + 1):
        if span is not None and tri.HasUVNodes() and \
                not tri_in_v_span(face, tri, t, span):
            continue
        try:
            a, b, c = tri.Triangle(t).Get()
        except TypeError:
            tt = tri.Triangle(t)
            a, b, c = tt.Get1(), tt.Get2(), tt.Get3()
        cx = cy = cz = 0.0
        for idx in (a, b, c):
            p = tri.Node(idx).Transformed(trsf)
            cx += p.X()
            cy += p.Y()
            cz += p.Z()
        cells.add((round(cx / 3.0 / cell), round(cy / 3.0 / cell),
                   round(cz / 3.0 / cell)))
    return cells


def _cell_near(cells, c):
    """True if cell c or any 26-neighbour is present (tessellation of the
    same region with a different node layout still lands within 1 cell)."""
    x, y, z = c
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for dz in (-1, 0, 1):
                if (x + dx, y + dy, z + dz) in cells:
                    return True
    return False


def remove_cosmetic_thread_faces(shape, tol=0.02, max_faces=12,
                                 detectors=(1, 2, 3)):
    """Drop PTC Creo cosmetic-thread geometry. Detectors:

    1) Detached shells: after sewing (BRepBuilderAPI_Sewing, `tol` in file
       units) the real body is one connected component; a cosmetic thread
       exported as a free tube (cylinder walls + ring cap) stays detached.
       Small non-largest components made only of cylinders/planes with at
       least one cylinder are dropped.
    2) Duplicate cylinder clusters: cosmetic threads sewn INTO the shell
       appear as several coaxial, co-radial cylinder faces whose angular
       AND axial spans overlap (legit split cylinders tile, they do not
       overlap). Every member of an overlapping cluster is dropped.
    3) Redundant tori: a torus face is dropped only when its rendered
       (post-clip) triangle coverage is already fully covered by another
       same-key torus — complementary interlocking faces survive.

    Returns (shape, removed_face_count).
    """
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Sewing
    from OCP.TopExp import TopExp_Explorer, TopExp
    from OCP.TopAbs import TopAbs_FACE, TopAbs_EDGE
    from OCP.TopTools import (TopTools_IndexedDataMapOfShapeListOfShape,
                              TopTools_IndexedMapOfShape)
    from OCP.TopoDS import TopoDS, TopoDS_Compound
    from OCP.BRep import BRep_Builder
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane

    sew = BRepBuilderAPI_Sewing(tol)
    sew.Add(shape)
    sew.Perform()
    sewn = sew.SewedShape()

    faces = []
    e = TopExp_Explorer(sewn, TopAbs_FACE)
    while e.More():
        faces.append(TopoDS.Face_s(e.Current()))
        e.Next()
    if len(faces) < 2:
        return sewn, 0
    fmap = TopTools_IndexedMapOfShape()
    for f in faces:
        fmap.Add(f)
    emap = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapesAndAncestors_s(sewn, TopAbs_EDGE, TopAbs_FACE, emap)
    parent = list(range(len(faces)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(1, emap.Extent() + 1):
        prev = -1
        for s in emap.FindFromIndex(i):
            idx = fmap.FindIndex(s) - 1
            if prev >= 0 and idx >= 0:
                ra, rb = find(prev), find(idx)
                if ra != rb:
                    parent[ra] = rb
            prev = idx

    comps = {}
    for i in range(len(faces)):
        comps.setdefault(find(i), []).append(i)
    largest = max(comps.values(), key=len)
    allowed = (GeomAbs_Cylinder, GeomAbs_Plane)
    drop = set()
    for comp in (comps.values() if 1 in detectors else []):
        if comp is largest or len(comp) > max_faces:
            continue
        types = [BRepAdaptor_Surface(faces[i], True).GetType() for i in comp]
        if GeomAbs_Cylinder in types and all(t in allowed for t in types):
            drop.update(comp)

    # detector 2: duplicate coaxial co-radial cylinder clusters (angular AND
    # axial overlap — legit splits/bands tile, they never overlap). NOTE:
    # fragmented banded cylinders are NOT dropped: real turned-thread roots
    # have exactly that shape (validated on deg0c0037, 2026-11-26).
    cyls = []
    for i, f in enumerate(faces):
        if i in drop:
            continue
        if BRepAdaptor_Surface(f, True).GetType() == GeomAbs_Cylinder:
            cyls.append((i, _cyl_key_and_bounds(f)))
    n = len(cyls)
    dup_parent = list(range(n))

    def dfind(x):
        while dup_parent[x] != x:
            dup_parent[x] = dup_parent[dup_parent[x]]
            x = dup_parent[x]
        return x

    for a in range(n):
        ia, ka = cyls[a]
        for b in range(a + 1, n):
            ib, kb = cyls[b]
            if not _same_axis(ka, kb):
                continue
            if _overlap(ka[3][0], ka[3][1], kb[3][0], kb[3][1]) and \
               _overlap(ka[4][0], ka[4][1], kb[4][0], kb[4][1]):
                ra, rb = dfind(a), dfind(b)
                if ra != rb:
                    dup_parent[ra] = rb
    clusters = {}
    for a in range(n):
        clusters.setdefault(dfind(a), []).append(a)
    if 2 in detectors:
        for cl in clusters.values():
            if len(cl) >= 2:
                for a in cl:
                    drop.add(cyls[a][0])

    # detector 3: redundant tori. Key identity (radii, axis, frame X, centre)
    # is NOT enough: Creo also exports COMPLEMENTARY interlocking torus faces
    # — same surface, same frame, same UV bbox, but each carries the exposed
    # fillet band over a DIFFERENT U range (det0c0076/det0c0079 head fillets:
    # one face covers U 180-360, the other U 0-180; dropping either deletes
    # half the visible ring, 2026-12-04). A torus face is dropped only when
    # everything it would RENDER (post-clip triangle centroids) is already
    # covered by another candidate — i.e. true z-fighting duplicates
    # (dep0c0039 donut) collapse, complementary halves survive.
    from OCP.GeomAbs import GeomAbs_Torus
    tori = []
    for i, f in enumerate(faces):
        if i in drop:
            continue
        if BRepAdaptor_Surface(f, True).GetType() == GeomAbs_Torus:
            tor = BRepAdaptor_Surface(f, True).Torus()
            ax = tor.Axis()
            loc = ax.Location()
            d = ax.Direction()
            xd = tor.Position().XDirection()
            tori.append((i, f, (round(tor.MajorRadius(), 3), round(tor.MinorRadius(), 3),
                                round(d.X(), 3), round(d.Y(), 3), round(d.Z(), 3),
                                round(xd.X(), 3), round(xd.Y(), 3), round(xd.Z(), 3),
                                round(loc.X(), 2), round(loc.Y(), 2), round(loc.Z(), 2))))
    by_key = {}
    for i, f, key in tori:
        by_key.setdefault(key, []).append((i, f))
    for key, group in (by_key.items() if 3 in detectors else []):
        if len(group) < 2:
            continue
        kept = {i: _rendered_tri_cells(f, sewn) for i, f in group}
        for i, f in group:
            ki = kept[i]
            if not ki:
                continue
            for j, f2 in group:
                if j == i or j in drop:
                    continue
                kj = kept[j]
                missing = sum(1 for c in ki if not _cell_near(kj, c))
                if missing <= max(2, int(0.1 * len(ki))):
                    drop.add(i)
                    break

    if not drop:
        return sewn, 0
    if os.environ.get("STEPFORGE_DEBUG"):
        from OCP.Bnd import Bnd_Box
        from OCP.BRepBndLib import BRepBndLib
        for i in sorted(drop):
            box = Bnd_Box()
            BRepBndLib.Add_s(faces[i], box)
            try:
                a, b = box.CornerMin(), box.CornerMax()
                pos = "(%.2f,%.2f,%.2f)-(%.2f,%.2f,%.2f)" % (
                    a.X(), a.Y(), a.Z(), b.X(), b.Y(), b.Z())
            except Exception:
                pos = "void"
            print("STEPFORGE drop F%d type=%s %s" % (
                i, BRepAdaptor_Surface(faces[i], True).GetType(), pos))
    out = TopoDS_Compound()
    BRep_Builder().MakeCompound(out)
    for i, f in enumerate(faces):
        if i not in drop:
            BRep_Builder().Add(out, f)
    return out, len(drop)


def face_node_normals(face, tri):
    """Per-node normals (1-indexed list of gp_Dir) for one tessellated face.

    Preferred: exact CAD surface normals via GeomLProp at each UV node
    (crisp hard edges; singularity nodes filled from tessellation
    averages). Fallback: Poly_Triangulation averages. Face orientation
    applied here; the caller rotates with the face location.
    Shared with the GMI step_build pipeline (single source).
    """
    from OCP.TopAbs import TopAbs_REVERSED
    from OCP.BRep import BRep_Tool
    fn = None
    from_cad = False
    if tri.HasUVNodes():
        try:
            from OCP.GeomLProp import GeomLProp_SLProps
            surf = BRep_Tool.Surface_s(face)
            fn = [None]
            for i in range(1, tri.NbNodes() + 1):
                uv = tri.UVNode(i)
                pr = GeomLProp_SLProps(surf, uv.X(), uv.Y(), 1, 1e-9)
                d = pr.Normal() if pr.IsNormalDefined() else None
                if d is not None and face.Orientation() == TopAbs_REVERSED:
                    d.Reverse()
                fn.append(d)
            if any(d is None for d in fn[1:]):
                if not tri.HasNormals():
                    tri.ComputeNormals()
                if tri.HasNormals():
                    for i in range(1, tri.NbNodes() + 1):
                        if fn[i] is None:
                            fn[i] = tri.Normal(i)
                if any(d is None for d in fn[1:]):
                    fn = None
            if fn is not None:
                from_cad = True
        except Exception:
            fn = None
    if fn is None:
        try:
            if not tri.HasNormals():
                tri.ComputeNormals()
            if tri.HasNormals():
                fn = [None] + [tri.Normal(i) for i in range(1, tri.NbNodes() + 1)]
        except Exception:
            fn = None
    if fn is None:
        return None, False
    return fn, from_cad


def full_torus_exposed_span(face, shape):
    """Creo exports round edges as FULL 360x360 deg torus faces; only one
    quarter is the visible fillet, the rest is buried in the material and
    renders as a bulge. Returns (q_mid_deg, half_span_deg) of the EXPOSED
    quarter in the face's absolute V frame (mod 360), or None when the
    face is not a full-V torus. Exposure test: rays along the surface
    normal from the quarter's midpoint ring — the exposed quarter sees
    open space, buried quarters immediately hit the part."""
    import math
    from OCP.GeomAbs import GeomAbs_Torus
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools
    from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
    from OCP.gp import gp_Pnt, gp_Dir, gp_Lin
    ad = BRepAdaptor_Surface(face, True)
    if ad.GetType() != GeomAbs_Torus:
        return None
    u0, u1, v0, v1 = BRepTools.UVBounds_s(face)
    if (v1 - v0) < math.radians(350):
        return None
    tor = ad.Torus()
    R, r = tor.MajorRadius(), tor.MinorRadius()
    ax3 = tor.Position()
    L, X, Y, Z = ax3.Location(), ax3.XDirection(), ax3.YDirection(), ax3.Direction()

    def pt_nrm(u, vdeg):
        v = math.radians(vdeg)
        cu, su = math.cos(u), math.sin(u)
        cv, sv = math.cos(v), math.sin(v)
        rx = cu * X.X() + su * Y.X()
        ry = cu * X.Y() + su * Y.Y()
        rz = cu * X.Z() + su * Y.Z()
        px = L.X() + (R + r * cv) * rx + r * sv * Z.X()
        py = L.Y() + (R + r * cv) * ry + r * sv * Z.Y()
        pz = L.Z() + (R + r * cv) * rz + r * sv * Z.Z()
        return (px, py, pz), (cv * rx + sv * Z.X(), cv * ry + sv * Z.Y(), cv * rz + sv * Z.Z())

    inter = IntCurvesFace_ShapeIntersector()
    inter.Load(shape, 1e-7)

    def quarter_exposed(vdeg):
        # probe well past the fillet: a buried quarter's normal eventually
        # meets the part (bore, socket, far wall); 2r was too short and
        # misclassified a buried quarter next to a cavity (det0c0079 head,
        # 2026-12-04)
        open_rays = 0
        for k in range(8):
            u = u0 + (u1 - u0) * (k + 0.5) / 8.0
            (px, py, pz), (nx, ny, nz) = pt_nrm(u, vdeg)
            p0 = gp_Pnt(px + nx * 1e-4, py + ny * 1e-4, pz + nz * 1e-4)
            ray = gp_Lin(p0, gp_Dir(nx, ny, nz))
            inter.Perform(ray, 1e-3, 6.0 * r)
            if inter.NbPnt() == 0:
                open_rays += 1
        return open_rays >= 6

    for q in (45.0, 135.0, 225.0, 315.0):
        if quarter_exposed(q):
            return q, 47.0  # 45 deg quarter half-width + 2 deg margin
    return 0.0, 47.0  # fallback: outer equator quarter


def torus_snap_fn(face, span):
    """Build a node-position snapper for a clipped full-V torus.

    The exposed quarter's TRUE boundary is at span_mid ± 45° (span carries
    a +2° margin). Kept triangles straddling the boundary leave a jagged
    edge whose amplitude scales with tube radius — the 30 µm seal weld
    cannot close it on large fillets (dep0c0039: ~50 µm gaps, 2026-12-04).
    Snapping every kept node beyond ±45° onto the exact boundary circle
    makes the band edge coincide with the adjacent wall/top rings:
    point-set watertight regardless of tube radius, and the buried
    sandwich overlaps disappear. Distortion is limited to the outermost
    triangle row at the tangent. Returns f(u_rad, v_rad, pnt) -> gp_Pnt.
    """
    import math
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.gp import gp_Pnt
    tor = BRepAdaptor_Surface(face, True).Torus()
    R, r = tor.MajorRadius(), tor.MinorRadius()
    ax3 = tor.Position()
    L, X, Y, Z = ax3.Location(), ax3.XDirection(), ax3.YDirection(), ax3.Direction()
    q_mid, _half = span
    edge_lo = q_mid - 45.0
    edge_hi = q_mid + 45.0

    def circle_pt(u, vdeg):
        v = math.radians(vdeg)
        cu, su = math.cos(u), math.sin(u)
        cv, sv = math.cos(v), math.sin(v)
        rx = cu * X.X() + su * Y.X()
        ry = cu * X.Y() + su * Y.Y()
        rz = cu * X.Z() + su * Y.Z()
        return gp_Pnt(L.X() + (R + r * cv) * rx + r * sv * Z.X(),
                      L.Y() + (R + r * cv) * ry + r * sv * Z.Y(),
                      L.Z() + (R + r * cv) * rz + r * sv * Z.Z())

    def snap(u, v_rad, p):
        v = math.degrees(v_rad) % 360.0
        d = (v - q_mid + 180.0) % 360.0 - 180.0
        if d > 45.0:
            return circle_pt(u, edge_hi)
        if d < -45.0:
            return circle_pt(u, edge_lo)
        return p

    return snap


class _SphereClip(object):
    """Mesh-time clip for a cosmetic FULL sphere whose real cap lives in
    partial sibling faces (same R, centre) — Creo apex balls (dea0c4009).
    Keeps only the wedge the siblings do not cover: triangles with
    mean-v <= vmax (the siblings' max latitude) and outside every sibling
    UV rect. Nodes past the edges snap onto the exact latitude circles so
    the patch meets the sibling caps without gaps. Buried/groove zones
    (v > vmax) drop out — no exposure raycast needed."""

    def __init__(self, R, C, X, Y, Z, rects, vmax):
        self.R = R
        self.C = C
        self.X, self.Y, self.Z = X, Y, Z
        self.rects = rects          # (u0, u1, v0, v1) in the full face's frame
        self.vmax = vmax
        import math
        self._2pi = 2.0 * math.pi

    def circle_pt(self, u, v):
        import math
        from OCP.gp import gp_Pnt
        cu, su = math.cos(u), math.sin(u)
        cv, sv = math.cos(v), math.sin(v)
        X, Y, Z, C, R = self.X, self.Y, self.Z, self.C, self.R
        rx = cu * X.X() + su * Y.X()
        ry = cu * X.Y() + su * Y.Y()
        rz = cu * X.Z() + su * Y.Z()
        return gp_Pnt(C[0] + (R * cv) * rx + R * sv * Z.X(),
                      C[1] + (R * cv) * ry + R * sv * Z.Y(),
                      C[2] + (R * cv) * rz + R * sv * Z.Z())

    def in_rects(self, mu, mv):
        for (u0, u1, v0, v1) in self.rects:
            du = (mu - u0) % self._2pi
            if du <= (u1 - u0) and (v0 - 1e-9) <= mv <= (v1 + 1e-9):
                return True
        return False

    def radial(self, u, v):
        import math
        cu, su = math.cos(u), math.sin(u)
        cv, sv = math.cos(v), math.sin(v)
        X, Y, Z = self.X, self.Y, self.Z
        return (cv * (cu * X.X() + su * Y.X()) + sv * Z.X(),
                cv * (cu * X.Y() + su * Y.Y()) + sv * Z.Y(),
                cv * (cu * X.Z() + su * Y.Z()) + sv * Z.Z())

    def patch(self, scale, exposure_shape=None, nu_full=64, dv=0.05):
        """Synthetic exact grid for the uncovered wedge region (the gap
        between the partial caps' rims and vmax): bands between sibling
        v1 edges, u-intervals complementary to the active rects per band,
        boundary nodes exactly on the rect edges. When exposure_shape is
        given (the part WITHOUT the cosmetic sphere), patch triangles
        whose outward ray hits the body within 0.25·R are dropped — the
        rect approximation over-covers where the real trim curves dip,
        and unfiltered triangles poke through the body as a thin fin
        (dea0c4009 apex, 2026-12-04). Returns (verts, faces, lnorms)."""
        import math
        v_edges = sorted({r[3] for r in self.rects})
        edges = v_edges + [self.vmax]
        bands = []
        for k in range(len(edges) - 1):
            va, vb = edges[k], edges[k + 1]
            if vb - va < 1e-6:
                continue
            mid = (va + vb) / 2.0
            active = [(r[0], r[1]) for r in self.rects
                      if r[2] - 1e-9 <= mid <= r[3] + 1e-9]
            if not active:
                # above every sibling cap: dropped zone, NOT a wedge —
                # treating it as gap produces a paper-thin full ring fin
                continue
            intervals = []
            for (u0, u1) in active:
                span = u1 - u0
                start = u0 % self._2pi
                if self._2pi - start < 1e-9:
                    start = 0.0  # -1e-16 % 2pi wraps to ~2pi, not 0
                end = start + span
                if end <= self._2pi + 1e-9:
                    intervals.append((start, min(end, self._2pi)))
                else:
                    intervals.append((start, self._2pi))
                    intervals.append((0.0, end - self._2pi))
            points = sorted({0.0, self._2pi} |
                            {x for iv in intervals for x in iv})
            for a, b in zip(points, points[1:]):
                mu = (a + b) / 2.0
                if b - a < 1e-6:
                    continue
                if any(iv0 - 1e-9 <= mu <= iv1 + 1e-9
                       for iv0, iv1 in intervals):
                    continue
                bands.append((va, vb, a, b))
        verts, faces, vrad = [], [], []
        for (va, vb, ua, ub) in bands:
            nu = max(2, int(round(nu_full * (ub - ua) / self._2pi)))
            nv = max(1, int(round((vb - va) / dv)))
            base = len(verts)
            for j in range(nv + 1):
                v = va + (vb - va) * j / nv
                for i in range(nu + 1):
                    u = ua + (ub - ua) * i / nu
                    p = self.circle_pt(u, v)
                    verts.append((p.X() * scale, p.Y() * scale,
                                  p.Z() * scale))
                    vrad.append(self.radial(u, v))
            for j in range(nv):
                for i in range(nu):
                    a = base + j * (nu + 1) + i
                    b = a + 1
                    c = a + (nu + 1)
                    d = c + 1
                    faces.append((a, c, b))
                    faces.append((b, c, d))
        if faces and exposure_shape is not None:
            from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
            from OCP.gp import gp_Pnt, gp_Dir, gp_Lin
            inter = IntCurvesFace_ShapeIntersector()
            inter.Load(exposure_shape, 1e-7)
            probe = 0.25 * self.R * scale
            off = 1e-4 * scale
            kept = []
            for f in faces:
                cx = sum(verts[i][0] for i in f) / 3.0
                cy = sum(verts[i][1] for i in f) / 3.0
                cz = sum(verts[i][2] for i in f) / 3.0
                nx = sum(vrad[i][0] for i in f)
                ny = sum(vrad[i][1] for i in f)
                nz = sum(vrad[i][2] for i in f)
                nl = (nx * nx + ny * ny + nz * nz) ** 0.5 or 1.0
                nx, ny, nz = nx / nl, ny / nl, nz / nl
                ray = gp_Lin(gp_Pnt(cx + nx * off, cy + ny * off, cz + nz * off),
                             gp_Dir(nx, ny, nz))
                inter.Perform(ray, 1e-6, probe)
                if inter.NbPnt() == 0:
                    kept.append(f)
            faces = kept
        if faces:
            # outward winding check on the first triangle
            (a, b, c) = faces[0]
            pa, pb, pc = verts[a], verts[b], verts[c]
            ab = (pb[0] - pa[0], pb[1] - pa[1], pb[2] - pa[2])
            ac = (pc[0] - pa[0], pc[1] - pa[1], pc[2] - pa[2])
            n = (ab[1] * ac[2] - ab[2] * ac[1],
                 ab[2] * ac[0] - ab[0] * ac[2],
                 ab[0] * ac[1] - ab[1] * ac[0])
            r = vrad[a]
            if (n[0] * r[0] + n[1] * r[1] + n[2] * r[2]) < 0:
                faces = [(f[0], f[2], f[1]) for f in faces]
        # per-corner CAD normals (radial), aligned with the final faces
        lnorms = []
        for f in faces:
            for vi in f:
                lnorms.append(vrad[vi])
        return verts, faces, lnorms


def sphere_cosmetic_clips(shape):
    """(per-face clip list, exposure_shape). The clip list follows
    explorer order (None for non-sphere / unclipped faces) with a
    _SphereClip for full-latitude sphere faces that have partial sphere
    siblings with the same (R, centre) — the cosmetic ball pattern.
    Partial caps and standalone spheres are left alone. exposure_shape
    is a compound of every face EXCEPT the clipped spheres (for the
    patch exposure raycast), or None when nothing is clipped."""
    import math
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopoDS import TopoDS
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Sphere
    from OCP.BRepTools import BRepTools
    infos = []
    face_objs = []
    exp = TopExp_Explorer(shape, TopAbs_FACE)
    while exp.More():
        f = TopoDS.Face_s(exp.Current())
        exp.Next()
        face_objs.append(f)
        ad = BRepAdaptor_Surface(f, True)
        if ad.GetType() != GeomAbs_Sphere:
            infos.append(None)
            continue
        sp = ad.Sphere()
        c = sp.Location()
        ax3 = sp.Position()
        u0, u1, v0, v1 = BRepTools.UVBounds_s(f)
        full = (u1 - u0) >= math.radians(350) and \
               (v1 - v0) >= math.radians(170)
        infos.append({
            "key": (round(sp.Radius(), 3), round(c.X(), 2),
                    round(c.Y(), 2), round(c.Z(), 2)),
            "R": sp.Radius(), "C": (c.X(), c.Y(), c.Z()),
            "X": ax3.XDirection(), "Z": ax3.Direction(),
            "uv": (u0, u1, v0, v1), "full": full})
    groups = {}
    for idx, info in enumerate(infos):
        if info:
            groups.setdefault(info["key"], []).append(idx)
    out = [None] * len(infos)
    for key, idxs in groups.items():
        fulls = [i for i in idxs if infos[i]["full"]]
        parts = [i for i in idxs if not infos[i]["full"]]
        if not fulls or not parts:
            continue
        for i in fulls:
            fi = infos[i]
            rects = []
            ok = True
            for j in parts:
                fj = infos[j]
                zdot = (fi["Z"].X() * fj["Z"].X() + fi["Z"].Y() * fj["Z"].Y()
                        + fi["Z"].Z() * fj["Z"].Z())
                if zdot < 0.9:
                    ok = False  # non-parallel frames: skip (ball stays)
                    break
                xd = fj["X"]
                cr = fi["Z"].X() * (fi["X"].Y() * xd.Z() - fi["X"].Z() * xd.Y()) \
                    + fi["Z"].Y() * (fi["X"].Z() * xd.X() - fi["X"].X() * xd.Z()) \
                    + fi["Z"].Z() * (fi["X"].X() * xd.Y() - fi["X"].Y() * xd.X())
                dt = fi["X"].X() * xd.X() + fi["X"].Y() * xd.Y() + fi["X"].Z() * xd.Z()
                off = math.atan2(cr, dt)
                u0, u1, v0, v1 = fj["uv"]
                rects.append((u0 + off, u1 + off, v0, v1))
            if not ok:
                continue
            vmax = max(r[3] for r in rects)
            Y = fi["Z"].Crossed(fi["X"])
            out[i] = _SphereClip(fi["R"], fi["C"], fi["X"], Y, fi["Z"],
                                 rects, vmax)
    exposure = None
    if any(c is not None for c in out):
        from OCP.BRep import BRep_Builder
        from OCP.TopoDS import TopoDS_Compound
        exposure = TopoDS_Compound()
        BRep_Builder().MakeCompound(exposure)
        for idx, f in enumerate(face_objs):
            if out[idx] is None:
                BRep_Builder().Add(exposure, f)
    return out, exposure


def tri_in_v_span(face, tri, t_idx, span):
    """True if triangle t_idx (1-based) of the tessellation sits inside the
    exposed V quarter. span = (q_mid_deg, half_span_deg)."""
    import math
    try:
        a, b, c = tri.Triangle(t_idx).Get()
    except TypeError:
        t = tri.Triangle(t_idx)
        a, b, c = t.Get1(), t.Get2(), t.Get3()
    vs = []
    for idx in (a, b, c):
        uv = tri.UVNode(idx)
        vs.append(uv.Y())
    mean_v = math.degrees(sum(vs) / 3.0) % 360.0
    d = abs(mean_v - span[0]) % 360.0
    d = min(d, 360.0 - d)
    return d <= span[1]


def heal_shape(shape, unify=False):
    """ShapeFix pass (tolerances, same-parameter, wireframe/orientation).

    unify=True additionally runs ShapeUpgrade_UnifySameDomain, merging faces
    that lie on the same surface. WARNING for Creo files: it collapses the
    interlocking torus pairs (and possibly cosmetic-thread cylinders onto the
    shank surface) into single faces — validate per part before enabling.
    """
    from OCP.ShapeFix import ShapeFix_Shape
    fix = ShapeFix_Shape(shape)
    fix.Perform()
    out = fix.Shape()
    if unify:
        from OCP.ShapeUpgrade import ShapeUpgrade_UnifySameDomain
        up = ShapeUpgrade_UnifySameDomain(out, True, True, False)
        up.Build()
        out = up.Shape()
    return out


def boundary_stats(faces):
    """(boundary_edges, nonmanifold_edges) of a triangle/quad face list —
    edges used by exactly 1 / more than 2 faces. The watertightness metric
    recorded in rebuild manifests (operator judges; nothing gates on it)."""
    use = {}
    for f in faces:
        n = len(f)
        for k in range(n):
            ek = (f[k], f[(k + 1) % n])
            if ek[0] > ek[1]:
                ek = (ek[1], ek[0])
            use[ek] = use.get(ek, 0) + 1
    boundary = sum(1 for c in use.values() if c == 1)
    nonmanifold = sum(1 for c in use.values() if c > 2)
    return boundary, nonmanifold


def _weld_boundary(verts, faces, lnorms, tol):
    """Merge boundary vertices closer than tol (model units — metres here).
    Targets the sliver rings the torus clip leaves between adjacent patches
    (band ends ~5 µm from the wall/top rings). Interior vertices are never
    touched, so fine detail (thread ridges) is safe. Faces collapsing to
    <3 distinct vertices are dropped (lnorms filtered in parallel).

    Returns (verts, faces, lnorms, welded_count)."""
    use = {}
    for f in faces:
        for k in range(3):
            ek = (f[k], f[(k + 1) % 3])
            if ek[0] > ek[1]:
                ek = (ek[1], ek[0])
            use[ek] = use.get(ek, 0) + 1
    bverts = {v for ek, c in use.items() if c == 1 for v in ek}
    if not bverts:
        return verts, faces, lnorms, 0
    # union-find over boundary verts within tol (grid + 27-neighbourhood)
    parent = {v: v for v in bverts}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    grid = {}
    for v in bverts:
        p = verts[v]
        cell = (int(p[0] / tol), int(p[1] / tol), int(p[2] / tol))
        grid.setdefault(cell, []).append(v)
    for (cx, cy, cz), members in grid.items():
        near = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    near.extend(grid.get((cx + dx, cy + dy, cz + dz), ()))
        for a in members:
            pa = verts[a]
            for b in near:
                if b <= a:
                    continue
                pb = verts[b]
                d2 = ((pa[0] - pb[0]) ** 2 + (pa[1] - pb[1]) ** 2 +
                      (pa[2] - pb[2]) ** 2)
                if d2 <= tol * tol:
                    ra, rb = find(a), find(b)
                    if ra != rb:
                        parent[ra] = rb
    groups = {}
    for v in bverts:
        groups.setdefault(find(v), []).append(v)
    remap = {}
    welded = 0
    new_verts = list(verts)
    for root_v, members in groups.items():
        if len(members) < 2:
            continue
        welded += len(members) - 1
        mx = sum(verts[v][0] for v in members) / len(members)
        my = sum(verts[v][1] for v in members) / len(members)
        mz = sum(verts[v][2] for v in members) / len(members)
        keep = min(members)
        new_verts[keep] = (mx, my, mz)
        for v in members:
            remap[v] = keep
    if not remap:
        return verts, faces, lnorms, 0
    out_faces, out_norms = [], []
    for fi, f in enumerate(faces):
        nf = tuple(remap.get(v, v) for v in f)
        if len(set(nf)) < 3:
            continue
        out_faces.append(nf)
        if lnorms:
            out_norms.extend(lnorms[fi * 3:fi * 3 + 3])
    return new_verts, out_faces, out_norms, welded


def _shape_arrays(shape, scale, smooth=False, seal=True, torus_clip=True):
    """Tessellation -> (verts, faces, lnorms, stats, content signature) in
    metres, or None when the shape has no usable faces.

    The signature hashes the tessellated content in the prototype's local
    space, so exploded exports (every instance its own product definition)
    still share one mesh datablock. torus_clip=False (Generic source
    program) keeps full-V torus faces whole — correct on non-Creo files,
    where a full torus is real geometry (o-rings), not a Creo round quirk.
    """
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopoDS import TopoDS
    from OCP.BRep import BRep_Tool
    from OCP.TopLoc import TopLoc_Location
    import hashlib

    verts, faces, seen = [], [], {}
    lnorms = []
    stats = {"cad_normal_faces": 0, "avg_normal_faces": 0, "degenerate_faces": 0}
    h = hashlib.sha1()
    sphere_clips, exposure_shape = sphere_cosmetic_clips(shape) \
        if torus_clip else (None, None)
    face_idx = 0
    exp = TopExp_Explorer(shape, TopAbs_FACE)
    while exp.More():
        face = TopoDS.Face_s(exp.Current())
        sclip = sphere_clips[face_idx] if sphere_clips else None
        face_idx += 1
        if sclip is not None:
            # cosmetic full sphere: replaced by an exact synthetic patch
            # for the uncovered wedge (appended after the loop)
            stats["clipped_sphere_faces"] = \
                stats.get("clipped_sphere_faces", 0) + 1
            exp.Next()
            continue
        loc = TopLoc_Location()
        tri = BRep_Tool.Triangulation_s(face, loc)
        if tri is not None:
            trsf = loc.Transformation()
            fn, from_cad = face_node_normals(face, tri)
            if from_cad:
                stats["cad_normal_faces"] += 1
            elif fn:
                stats["avg_normal_faces"] += 1
            vspan = full_torus_exposed_span(face, shape) if torus_clip else None
            snap = torus_snap_fn(face, vspan) \
                if (vspan is not None and tri.HasUVNodes()) else None
            nodes = []
            nn = []
            for i in range(1, tri.NbNodes() + 1):
                p = tri.Node(i).Transformed(trsf)
                if snap is not None:
                    uv = tri.UVNode(i)
                    p = snap(uv.X(), uv.Y(), p)
                key = (round(p.X(), 4), round(p.Y(), 4), round(p.Z(), 4))
                h.update(repr(key).encode())
                if key not in seen:
                    seen[key] = len(verts)
                    verts.append((p.X() * scale, p.Y() * scale, p.Z() * scale))
                nodes.append(seen[key])
                d = fn[i] if fn else None
                if d is not None:
                    d = d.Transformed(trsf)  # rotate with the face location
                nn.append(d)
            for i in range(1, tri.NbTriangles() + 1):
                if vspan is not None and tri.HasUVNodes() and \
                        not tri_in_v_span(face, tri, i, vspan):
                    stats["clipped_torus_tris"] = stats.get("clipped_torus_tris", 0) + 1
                    continue
                t = tri.Triangle(i)
                try:
                    a, b, c = t.Get()
                except TypeError:
                    a, b, c = t.Get1(), t.Get2(), t.Get3()
                # reversed winding: OCCT outward -> Blender CCW front face
                f = (nodes[c - 1], nodes[b - 1], nodes[a - 1])
                if len(set(f)) < 3:
                    # nodes weld to a zero-area triangle: invisible, and it
                    # crashes Blender's split-normals path on 5.4 alphas
                    stats["degenerate_faces"] += 1
                    continue
                h.update(repr(f).encode())
                faces.append(f)
                if fn:
                    for idx in (c, b, a):
                        d = nn[idx - 1]
                        lnorms.append((d.X(), d.Y(), d.Z()))
        exp.Next()
    if sphere_clips:
        for sclip in sphere_clips:
            if sclip is None:
                continue
            pv, pf, pn = sclip.patch(scale, exposure_shape)
            base = len(verts)
            verts.extend(pv)
            faces.extend([(a + base, b + base, c + base) for a, b, c in pf])
            lnorms.extend(pn)
    if not faces:
        return None
    stats["boundary_edges_before_seal"] = boundary_stats(faces)[0]
    if seal:
        # hermetic by default (booleans / print / sim): weld the torus-clip
        # sliver rings (30 µm, boundary verts only — closed meshes are
        # untouched). Coincident triangle sandwiches in the overlap zones
        # are LEFT in place: they are manifold-closed, and removing one
        # side would re-open the boundary.
        verts, faces, lnorms, welded = _weld_boundary(
            verts, faces, lnorms, tol=0.03 * scale)
        stats["sealed_verts"] = welded
    stats["boundary_edges"], stats["nonmanifold_edges"] = boundary_stats(faces)
    return verts, faces, lnorms, stats, h.hexdigest()


def _apply_smooth_shading(mesh, faces, lnorms):
    """Smooth shading WITH CAD split normals: curved surfaces shade like
    the CAD model, hard edges stay crisp.
    1) geometry orientation: recalc_face_normals makes winding
       consistent and outward (OCCT STEP orientation is unreliable).
       Loop normals are re-matched by vertex index afterwards.
    2) shading normals: CAD normal per corner, sign-matched to the
       outward polygon normal; zero/NaN -> polygon normal."""
    import bmesh
    import math as _math
    vmap = [{faces[fi][k]: lnorms[fi * 3 + k] for k in range(3)}
            for fi in range(len(faces))]
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    bm.to_mesh(mesh)
    bm.free()
    mesh.update()
    clean = []
    for p in mesh.polygons:
        pn = p.normal
        for li in range(p.loop_start, p.loop_start + p.loop_total):
            vid = mesh.loops[li].vertex_index
            n = vmap[p.index][vid]
            bad = n is None or not all(_math.isfinite(c) for c in n) or \
                (n[0] * n[0] + n[1] * n[1] + n[2] * n[2]) < 1e-12
            if bad:
                n = tuple(pn)
            elif (n[0] * pn.x + n[1] * pn.y + n[2] * pn.z) < 0:
                n = (-n[0], -n[1], -n[2])
            clean.append(n)
    mesh.polygons.foreach_set("use_smooth", [True] * len(mesh.polygons))
    mesh.normals_split_custom_set(clean)


def _set_mesh_stats(mesh, stats, seal):
    mesh["stepforge/cad_normal_faces"] = stats["cad_normal_faces"]
    mesh["stepforge/avg_normal_faces"] = stats["avg_normal_faces"]
    mesh["stepforge/degenerate_faces"] = stats["degenerate_faces"]
    mesh["stepforge/boundary_edges"] = stats["boundary_edges"]
    mesh["stepforge/nonmanifold_edges"] = stats["nonmanifold_edges"]
    mesh["stepforge/boundary_edges_before_seal"] = \
        stats["boundary_edges_before_seal"]
    if seal:
        mesh["stepforge/sealed_verts"] = stats["sealed_verts"]


def _mesh_from_shape(name, shape, scale, smooth=False, seal=True,
                     torus_clip=True):
    """Tessellation -> (mesh, content signature) in metres, or (None, None)."""
    arrays = _shape_arrays(shape, scale, smooth, seal, torus_clip)
    if arrays is None:
        return None, None
    verts, faces, lnorms, stats, sig = arrays
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts, [], faces)
    if smooth and lnorms and len(lnorms) == len(faces) * 3:
        _apply_smooth_shading(mesh, faces, lnorms)
    _set_mesh_stats(mesh, stats, seal)
    mesh.update()
    return mesh, sig


def detect_source_program(path):
    """Originating CAD program from the STEP header (FILE_NAME's
    originating-system fields). CREO for PTC Creo / Pro/ENGINEER exports,
    GENERIC otherwise."""
    try:
        with open(path, "r", errors="ignore") as fh:
            head = fh.read(8192).upper()
    except OSError:
        return "GENERIC"
    if "CREO" in head or "PTC" in head or "PRO/ENGINEER" in head or "PROE" in head:
        return "CREO"
    return "GENERIC"


def resolve_source_program(options, path):
    """Effective source program for an import: the explicit option, or the
    detected one when set to AUTO. Creo-specific fixes (cosmetic-thread
    cleanup, full-torus round clipping) only run under CREO."""
    prog = (options.get("source_program") or "AUTO").upper()
    if prog == "AUTO":
        return detect_source_program(path)
    return prog if prog in ("CREO", "GENERIC") else "GENERIC"


def heal_doc(doc, unify=False):
    """ShapeFix (+ optional UnifySameDomain) over every prototype."""
    for proto in doc.protos.values():
        proto.shape = heal_shape(proto.shape, unify=unify)


def remesh_in_place(root, linear=None, angular=None):
    """Re-tessellate an existing import at a new quality WITHOUT replacing
    objects: each unique mesh datablock is rebuilt in place from its
    prototype, so object identity, transforms, parenting, material slots
    and custom properties survive (the BlenderSTEP-style non-destructive
    re-mesh, sourced from the recorded STEP provenance).

    Returns a stats dict; raises RuntimeError when the source is gone."""
    import datetime
    import json
    import os
    from .xcaf import StepDoc
    src = root.get(SOURCE_PROP)
    if not src or not os.path.isfile(src):
        raise RuntimeError("Source STEP missing: %s" % src)
    try:
        options = json.loads(root.get(OPTIONS_PROP) or "{}")
    except ValueError:
        options = {}
    merged = default_options()
    merged.update(options)
    if linear is None:
        linear = float(merged.get("linear", 0.05))
    if angular is None:
        angular = float(merged.get("angular", 0.20))
    doc = StepDoc(src)
    program = resolve_source_program(merged, src)
    if merged.get("heal"):
        heal_doc(doc)
    if merged.get("clean_threads", True) and program == "CREO":
        tol = 0.00002 / doc.scale_m() if doc.scale_m() else 0.02
        for proto in doc.protos.values():
            proto.shape, _n = remove_cosmetic_thread_faces(proto.shape, tol=tol)
    from OCP.BRep import BRep_Builder
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.TopoDS import TopoDS_Compound
    compound = TopoDS_Compound()
    BRep_Builder().MakeCompound(compound)
    for proto in doc.protos.values():
        BRep_Builder().Add(compound, proto.shape)
    BRepMesh_IncrementalMesh(compound, linear, False, angular, True)
    scale = doc.scale_m() * float(merged.get("scale", 1.0))
    torus_clip = program == "CREO"
    seal = bool(merged.get("seal", merged.get("printable", True)))
    smooth = bool(merged.get("smooth", False))

    by_name = {}
    for proto in doc.protos.values():
        by_name.setdefault(proto.name, []).append(proto)

    def all_objects(coll):
        for ob in coll.objects:
            yield ob
        for ch in coll.children:
            for ob in all_objects(ch):
                yield ob

    stats = {"objects": 0, "meshes": 0, "skipped": 0,
             "tris_before": 0, "tris_after": 0}
    done = set()
    for obj in all_objects(root):
        if obj.type != "MESH":
            continue
        pname = obj.get("stepforge/proto")
        cands = by_name.get(pname) if pname else None
        if not cands or len(cands) > 1:
            stats["skipped"] += 1
            continue
        me = obj.data
        stats["objects"] += 1
        if me.name in done:
            continue
        done.add(me.name)
        stats["tris_before"] += len(me.polygons)
        arrays = _shape_arrays(cands[0].shape, scale, smooth, seal,
                               torus_clip)
        if arrays is None:
            stats["skipped"] += 1
            continue
        verts, faces, lnorms, mstats, _sig = arrays
        slots = list(me.materials)  # data-level slots; object-level survive
        me.clear_geometry()
        me.from_pydata(verts, [], faces)
        if slots and len(me.materials) == 0:
            for m in slots:
                me.materials.append(m)
        if smooth and lnorms and len(lnorms) == len(faces) * 3:
            _apply_smooth_shading(me, faces, lnorms)
        _set_mesh_stats(me, mstats, seal)
        me.update()
        stats["meshes"] += 1
        stats["tris_after"] += len(me.polygons)
    root["stepforge/remeshed"] = datetime.datetime.now().isoformat(timespec="seconds")
    root["stepforge/stats"] = "re-meshed %d mesh(es), %d -> %d tri(s) @ %.3f/%.2f" % (
        stats["meshes"], stats["tris_before"], stats["tris_after"],
        linear, angular)
    return stats


def seal_mesh_in_place(me, tol=3e-5):
    """Seal an EXISTING mesh datablock (weld boundary sliver rings) without
    touching anything else in the file — materials, rigs, transforms and
    custom split normals survive. This is the library-wide hermetic pass
    (prop_seal.py), NOT a rebuild.

    Returns (boundary_before, boundary_after, nonmanifold_after, welded, 0),
    or None when skipped (non-triangle faces, shape keys, no custom
    normals, or no open boundary to weld)."""
    if me.shape_keys:
        return None
    faces = [tuple(p.vertices) for p in me.polygons]
    if any(len(f) != 3 for f in faces):
        return None
    boundary_before, nonman_before = boundary_stats(faces)
    if boundary_before == 0:
        return None
    if not me.has_custom_normals:
        return None
    verts = [tuple(v.co) for v in me.vertices]
    corner = me.corner_normals
    lnorms = []
    for p in me.polygons:
        for li in range(p.loop_start, p.loop_start + p.loop_total):
            n = corner[li].vector
            lnorms.append((n.x, n.y, n.z))
    verts, faces, lnorms, welded = _weld_boundary(verts, faces, lnorms, tol)
    boundary_after, nonman_after = boundary_stats(faces)
    slots = list(me.materials)
    me.clear_geometry()
    me.from_pydata(verts, [], faces)
    if slots and len(me.materials) == 0:
        for m in slots:
            me.materials.append(m)
    _apply_smooth_shading(me, faces, lnorms)
    me["stepforge/sealed_verts"] = welded
    me["stepforge/boundary_edges"] = boundary_after
    me["stepforge/nonmanifold_edges"] = nonman_after
    me.update()
    return boundary_before, boundary_after, nonman_after, welded, 0


def default_options():
    return {
        "collection_mode": "TREE",     # TREE | FLAT
        "sort_alpha": True,
        "import_colors": True,
        "color_materials": False,
        "ruleset": "default",          # none | default | gmi | custom
        "custom_rules_path": "",
        "share_instances": True,
        "scale": 1.0,                  # extra user multiplier (unit scale is automatic)
        "smooth": False,
        "clean_threads": True,
        "heal": False,
        "seal": True,                  # hermetic meshes (booleans/print/sim)
        "source_program": "AUTO",      # AUTO | CREO | GENERIC
        "root_prefix": "",
        "gmi_register": True,
    }


class BuildResult(object):
    def __init__(self):
        self.root = None
        self.objects = []        # (obj, name, hexcolor) for material pass
        self.stats = {"instances": 0, "built": 0, "skipped_empty": 0,
                      "prototypes": 0, "unique_meshes": 0, "tris": 0}


def build(doc, options, parent_collection=None, root_collection=None):
    """Build doc into a root collection.

    parent_collection: where to link a NEW root (scene root when None).
    root_collection:   reuse an existing collection (re-import) — parent is
                       ignored, provenance and options props are refreshed.
    """
    res = BuildResult()
    t0 = time.time()
    scale = doc.scale_m() * float(options.get("scale", 1.0))
    program = resolve_source_program(options, doc.path)
    torus_clip = program == "CREO"
    scene = bpy.context.scene

    if root_collection is not None:
        root = root_collection
    else:
        parent = parent_collection or scene.collection
        stem = os.path.splitext(os.path.basename(doc.path))[0]
        root_name = options.get("root_prefix", "") + sanitize(stem)
        root = bpy.data.collections.new(root_name)
        parent.children.link(root)
    res.root = root

    mesh_cache = {}  # content signature -> mesh (share_instances=True)

    def mesh_for(proto):
        seal = options.get("seal", options.get("printable", True))
        if not options.get("share_instances", True):
            return _mesh_from_shape(sanitize(proto.name), proto.shape, scale,
                                    options.get("smooth", False),
                                    seal, torus_clip)[0]
        mesh, sig = _mesh_from_shape(sanitize(proto.name), proto.shape, scale,
                                     options.get("smooth", False),
                                     seal, torus_clip)
        if mesh is None:
            return None
        shared = mesh_cache.get(sig)
        if shared is None:
            mesh_cache[sig] = mesh
            return mesh
        bpy.data.meshes.remove(mesh)
        return shared

    def emit_leaf(node, coll, matrix_world, counter):
        proto = node.proto
        mesh = mesh_for(proto)
        if mesh is None:
            res.stats["skipped_empty"] += 1
            return
        obj = bpy.data.objects.new(sanitize(node.name), mesh)
        coll.objects.link(obj)
        obj.matrix_world = matrix_world
        obj["stepforge/proto"] = proto.name
        hexcolor = node.color or proto.color
        if options.get("import_colors", True) and hexcolor:
            h = hexcolor.lstrip("#")
            obj.color = tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)) + (1.0,)
        if options.get("smooth", False):
            mesh.polygons.foreach_set("use_smooth", [True] * len(mesh.polygons))
        res.objects.append((obj, node.name, hexcolor if options.get("import_colors", True) else None))
        res.stats["built"] += 1

    def walk(node, coll, parent_matrix, counter):
        matrix = parent_matrix @ _t16_to_matrix(position_scale(node.trsf, scale))
        if node.proto is not None:
            emit_leaf(node, coll, matrix, counter)
            return
        sub = coll
        if options.get("collection_mode", "TREE") == "TREE":
            sub = bpy.data.collections.new(sanitize(node.name))
            coll.children.link(sub)
        children = node.children
        if options.get("sort_alpha", True):
            children = sorted(children, key=lambda n: n.name.lower())
        for ch in children:
            walk(ch, sub, matrix, counter)

    roots = doc.roots
    if len(roots) > 1 and options.get("sort_alpha", True):
        roots = sorted(roots, key=lambda n: n.name.lower())
    for r in roots:
        walk(r, root, Matrix.Identity(4), [0])

    # stats
    st = doc.stats()
    res.stats["instances"] = st["instances"]
    res.stats["prototypes"] = st["prototypes"]
    unique = {m.name: m for o, _, _ in res.objects for m in [o.data]}
    res.stats["unique_meshes"] = len(unique)
    res.stats["tris"] = sum(len(m.polygons) for m in unique.values())

    # provenance + options snapshot (drives re-import)
    root[SOURCE_PROP] = os.path.abspath(doc.path)
    root["stepforge/sha256"] = sha256(doc.path)
    root["stepforge/unit"] = doc.unit
    root["stepforge/importer"] = "STEPforge"
    root["stepforge/version"] = _version_string()
    root["stepforge/source_program"] = program
    root["stepforge/date"] = datetime.datetime.now().isoformat(timespec="seconds")
    root["stepforge/stats"] = "%d instance(s), %d unique mesh(es), %d tri(s), %s" % (
        res.stats["built"], res.stats["unique_meshes"], res.stats["tris"], doc.unit)
    root[OPTIONS_PROP] = json_dumps(options)
    return res


def _version_string():
    try:
        from . import bl_info
        return ".".join(str(v) for v in bl_info["version"])
    except Exception:
        return "?"


def json_dumps(options):
    import json
    return json.dumps(options, sort_keys=True)


def find_root_collection(obj, scene):
    """Root collection (holding SOURCE_PROP) above obj, or None."""
    parents = {}
    for coll in bpy.data.collections:
        for child in coll.children:
            parents[child] = coll
    for coll in obj.users_collection:
        cur = coll
        while cur in parents and parents[cur] not in (None, scene.collection):
            cur = parents[cur]
        if cur.get(SOURCE_PROP):
            return cur
    return None

# SPDX-License-Identifier: GPL-3.0-or-later
"""Scattered copies: Geometry Nodes instances, hair / emitter particles and vertex / face instancing.

Each scatter keeps its source meshes (exported once) plus one compact list of transforms, which
Unreal turns into instanced components or foliage. Copies never become separate objects or get
merged into one mesh."""
import hashlib
import os
from contextlib import contextmanager

import bpy
import numpy as np
from mathutils import Matrix

# A collection instance (a kitbashed house) keeps its pieces as separate objects. If one piece
# repeats this often in it, there is a scatter inside.
MANY = 50
OWN_GEOMETRY = {'CURVE', 'FONT', 'SURFACE', 'META'}     # these list their own surface as an "instance"
Y_FLIP = np.diag([1.0, -1.0, 1.0])
X_FLIP = np.diag([-1.0, 1.0, 1.0])


# ---------------------------------------------------------------- what the user would see in a render
@contextmanager
def render_counts(context, objects):
    """Particle systems at their render amount (all particles, render child count) while inside."""
    saved = []

    def put(owner, prop, value):
        old = getattr(owner, prop)
        if old != value:
            try:
                setattr(owner, prop, value)
                saved.append((owner, prop, old))
            except Exception:                    # linked from another file: stays as it is
                pass

    for o in objects:
        for mod in o.modifiers:
            if mod.type != 'PARTICLE_SYSTEM':
                continue
            put(mod, "show_viewport", mod.show_render)
            st = mod.particle_system.settings
            put(st, "display_percentage", 100)
            if st.child_type != 'NONE':
                put(st, "child_percent", st.rendered_child_count)
    if saved:
        context.view_layer.update()
    try:
        yield context.evaluated_depsgraph_get()
    finally:
        for owner, prop, old in reversed(saved):
            setattr(owner, prop, old)
        if saved:
            context.view_layer.update()


def hides_itself(obj):
    """'Show Emitter' / 'Show Instancer' switched off for render: only the copies are visible."""
    copies = obj.instance_type in {'VERTS', 'FACES'} or any(m.type == 'PARTICLE_SYSTEM' for m in obj.modifiers)
    return copies and not obj.show_instancer_for_render


# ---------------------------------------------------------------- collecting
class Scatter:
    def __init__(self, parent, system, kind):
        self.parent, self.system, self.kind = parent, system, kind
        self.sources = {}             # source name -> {"obj", "rows"}

    @property
    def count(self):
        return sum(len(s["rows"]) for s in self.sources.values())


class _Generated:
    """Shapes made inside Geometry Nodes get a temporary object, one per different shape."""

    def __init__(self):
        self.by_pointer, self.by_content = {}, {}
        self.objects, self.counts = [], {}

    @staticmethod
    def _copy(src):
        """Copy of a mesh inside Geometry Nodes, with the real materials and without unused slots
        (the nodes put an empty slot in front of the material they set)."""
        mesh = src.copy()
        mats = [m.original if m else None for m in src.materials]
        idx = np.zeros(len(mesh.polygons), np.int32)
        mesh.polygons.foreach_get("material_index", idx)
        idx = np.clip(idx, 0, max(0, len(mats) - 1))
        used = sorted(set(idx.tolist())) if mats else []
        mesh.materials.clear()
        for i in used:
            mesh.materials.append(mats[i])
        if used:
            mesh.polygons.foreach_set("material_index", np.searchsorted(used, idx).astype(np.int32))
        mesh.update()
        return mesh

    def get(self, inst_obj, parent):
        ptr = inst_obj.data.as_pointer()
        if ptr in self.by_pointer:
            return self.by_pointer[ptr]
        src = inst_obj.data
        co = np.empty(len(src.vertices) * 3, np.float32)
        src.vertices.foreach_get("co", co)
        mats = tuple(m.name if m else "" for m in src.materials)
        key = (parent.name, len(src.polygons), mats, hashlib.sha1(np.round(co, 5).tobytes()).hexdigest())
        if len(src.polygons) == 0:
            obj = None
        elif key in self.by_content:
            obj = self.by_content[key]
        else:
            n = self.counts[parent.name] = self.counts.get(parent.name, 0) + 1
            mesh = self._copy(src)      # (new_from_object would give the parent's own mesh)
            mesh.name = f"{parent.name}_Piece{n}"
            obj = bpy.data.objects.new(mesh.name, mesh)
            self.objects.append(obj)
            self.by_content[key] = obj
        self.by_pointer[ptr] = obj
        return obj


def _kind(inst, parent):
    if inst.particle_system is not None:
        return 'HAIR' if inst.particle_system.settings.type == 'HAIR' else 'EMITTER'
    return 'INSTANCER' if parent.instance_type in {'VERTS', 'FACES'} else 'GEONODES'


def _same(a, b):
    return all(abs(x - y) < 1e-5 for ra, rb in zip(a, b) for x, y in zip(ra, rb))


def collect(depsgraph, chosen_names, mesh_types):
    """-> (loose, scatters, generated, skipped)
    loose: [(parent, source object, world matrix)] that stay separate objects;
    scatters: [Scatter]; generated: temporary objects to remove after the export;
    skipped: copies of things that aren't meshes (hair curves, point clouds, volumes)."""
    scatters, loose, held = {}, [], {}
    gen = _Generated()
    skipped = 0
    for inst in depsgraph.object_instances:
        if not inst.is_instance or inst.parent is None:
            continue
        parent = inst.parent.original
        if parent.name not in chosen_names:
            continue
        ob = inst.object
        src = ob.original
        if src.name == parent.name or bpy.data.objects.get(src.name) != src:
            if parent.type in OWN_GEOMETRY and _same(inst.matrix_world, parent.matrix_world):
                continue
            if ob.type != 'MESH':
                skipped += 1
                continue
            src = gen.get(ob, parent)
            if src is None:
                continue
            made = True
        else:
            made = False
        m = inst.matrix_world
        if src.type not in mesh_types:
            loose.append((parent, src, m.copy()))         # lights, cameras, empties
            continue
        row = (*m[0], *m[1], *m[2])
        if parent.instance_type == 'COLLECTION' and inst.particle_system is None and not made:
            held.setdefault((parent.name, src.name), (parent, src, []))[2].append(row)
            continue
        system = inst.particle_system.name if inst.particle_system is not None else ""
        key = (parent.name, system)
        sc = scatters.get(key)
        if sc is None:
            sc = scatters[key] = Scatter(parent, system, _kind(inst, parent))
        s = sc.sources.get(src.name)
        if s is None:
            s = sc.sources[src.name] = {"obj": src, "rows": []}
        s["rows"].append(row)
    for (pname, sname), (parent, src, rows) in held.items():
        if len(rows) < MANY:
            loose.extend((parent, src, Matrix((r[0:4], r[4:8], r[8:12], (0, 0, 0, 1)))) for r in rows)
            continue
        sc = scatters.setdefault((pname, ""), Scatter(parent, "", 'GEONODES'))
        sc.sources[sname] = {"obj": src, "rows": rows}
    return loose, [scatters[k] for k in sorted(scatters)], gen.objects, skipped


def cant_follow(objects, scatters):
    """Set-ups that look like scatters but can't come over as copies: (realized, strands) names."""
    have = {s.parent.name for s in scatters}
    realized, strands = [], []

    def uses(tree, idname, seen):
        if tree is None or tree.name in seen:
            return False
        seen.add(tree.name)
        return any(not n.mute and ((n.bl_idname == idname and n.inputs[0].is_linked)
                                   or (n.bl_idname == "GeometryNodeGroup" and uses(n.node_tree, idname, seen)))
                   for n in tree.nodes)

    for o in objects:
        for mod in o.modifiers:
            if mod.type == 'NODES' and mod.show_viewport and o.name not in have and mod.node_group \
                    and uses(mod.node_group, "GeometryNodeRealizeInstances", set()) \
                    and uses(mod.node_group, "GeometryNodeInstanceOnPoints", set()):
                realized.append(o.name)
            elif mod.type == 'PARTICLE_SYSTEM' and mod.show_render:
                st = mod.particle_system.settings
                if st.type == 'HAIR' and st.render_type == 'PATH':
                    strands.append(o.name)
        if o.type == 'CURVES' and o.name not in have:
            strands.append(o.name)
    return sorted(set(realized)), sorted(set(strands))


# ---------------------------------------------------------------- transforms
def origin_of(obj):
    """Where the scatter's actor stands: the object's place and rotation, without its scale."""
    loc, rot, _ = obj.matrix_world.decompose()
    return Matrix.LocRotScale(loc, rot, None)


def _quats(r):
    """Rotation matrices (n, 3, 3) -> quaternions (n, 4) as x, y, z, w."""
    m00, m11, m22 = r[:, 0, 0], r[:, 1, 1], r[:, 2, 2]
    w = np.sqrt(np.maximum(0.0, 1 + m00 + m11 + m22)) / 2
    x = np.sqrt(np.maximum(0.0, 1 + m00 - m11 - m22)) / 2
    y = np.sqrt(np.maximum(0.0, 1 - m00 + m11 - m22)) / 2
    z = np.sqrt(np.maximum(0.0, 1 - m00 - m11 + m22)) / 2
    best = np.argmax(np.stack([x, y, z, w], 1), 1)
    a, b, c = r[:, 2, 1] - r[:, 1, 2], r[:, 0, 2] - r[:, 2, 0], r[:, 1, 0] - r[:, 0, 1]
    d, e, f = r[:, 0, 1] + r[:, 1, 0], r[:, 0, 2] + r[:, 2, 0], r[:, 1, 2] + r[:, 2, 1]
    table = np.stack([np.stack([4 * x * x, d, e, a], 1), np.stack([d, 4 * y * y, f, b], 1),
                      np.stack([e, f, 4 * z * z, c], 1), np.stack([a, b, c, 4 * w * w], 1)], 1)
    q = table[np.arange(len(r)), best]
    return q / np.linalg.norm(q, axis=1, keepdims=True)


def transforms(rows, origin, unit):
    """World matrices of the copies -> Unreal location (cm) / quaternion / scale, relative to `origin`.
    Returns [(mirrored, array (n, 10))] and how many copies are slanted (closest fit used).
    Mirrored copies are given without their mirror: they go in a component scaled -1 on X."""
    m = np.asarray(rows, np.float64).reshape(-1, 3, 4)
    inv = np.array(origin.inverted())
    lin = Y_FLIP @ (inv[:3, :3] @ m[:, :, :3]) @ Y_FLIP
    loc = (m[:, :, 3] @ inv[:3, :3].T + inv[:3, 3]) * unit * np.array([1.0, -1.0, 1.0])
    out, slanted = [], 0
    size = np.linalg.norm(lin, axis=1)
    keep = size.min(axis=1) > 1e-6                      # copies scaled to nothing are invisible
    flipped = np.linalg.det(lin) < 0
    for mirrored in (False, True):
        pick = keep & (flipped == mirrored)
        if not pick.any():
            continue
        a, t = lin[pick], loc[pick]
        if mirrored:
            a, t = X_FLIP @ a, t * np.array([-1.0, 1.0, 1.0])
        scale = np.linalg.norm(a, axis=1)
        rot = a / scale[:, None, :]
        off = np.abs(np.einsum('nji,njk->nik', rot, rot) - np.eye(3)).max(axis=(1, 2)) > 1e-3
        if off.any():
            slanted += int(off.sum())
            u, _, vt = np.linalg.svd(a[off])
            rot[off] = u @ vt
            scale[off] = np.einsum('nji,nji->ni', rot[off], a[off])
        out.append((mirrored, np.concatenate([t, _quats(rot), scale], 1)))
    return out, slanted


class Matcher:
    """Finds scatters that are the same apart from float noise (two copies of one house with the same
    garden), so they can share a Blueprint. A rounded hash can't: with thousands of numbers one always
    lands on the other side of a rounding step."""

    def __init__(self):
        self.known = {}

    def key(self, parts):
        shape = tuple((p["mesh"], p["mirrored"], p["count"]) for p in parts)
        data = np.concatenate([p["data"] for p in parts])
        for other, key in self.known.setdefault(shape, []):
            turn = np.sign(np.sum(data[:, 3:7] * other[:, 3:7], 1, keepdims=True))       # q and -q are equal
            if np.abs(data[:, :3] - other[:, :3]).max() < 0.05 and np.abs(data[:, 7:] - other[:, 7:]).max() < 1e-3 \
                    and np.abs(data[:, 3:7] * turn - other[:, 3:7]).max() < 1e-3:
                return key
        key = hashlib.sha1(repr(shape).encode() + data.astype("<f8").tobytes()).hexdigest()
        self.known[shape].append((data, key))
        return key


def write(path, parts):
    """All copies of one scatter in one file: 10 little-endian doubles each."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    first = 0
    with open(path, "wb") as f:
        for p in parts:
            f.write(p.pop("data").astype("<f8").tobytes())
            p["first"] = first
            first += p["count"]

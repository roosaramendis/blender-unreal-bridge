"""Scatters on the Blender side: every copy ends up where Blender shows it (positions rebuilt from the
written file with Unreal's own transform order), counts, sharing, modes, and the scene left as it was."""
import collections
import json
import os
import sys
import time

import bpy
import numpy as np

sys.path.insert(0, "/home/claude/bridge/blender")
bpy.ops.wm.open_mainfile(filepath="/tmp/scat/scat.blend")
import unreal_bridge  # noqa: E402
unreal_bridge.register()
from unreal_bridge import exporter, scatter  # noqa: E402

C = bpy.context
s = C.scene.unreal_bridge
s.export_dir = "/tmp/exp"
COLL = bpy.data.objects


def state():
    out = [(k, len(getattr(bpy.data, k))) for k in ("objects", "meshes", "materials", "scenes")]
    for o in bpy.data.objects:
        for m in o.modifiers:
            if m.type == 'PARTICLE_SYSTEM':
                st = m.particle_system.settings
                out.append((o.name, m.show_viewport, st.display_percentage, st.child_percent, st.rendered_child_count))
    dg = C.evaluated_depsgraph_get()
    n = collections.Counter(i.parent.original.name for i in dg.object_instances if i.is_instance)
    return out + sorted(n.items())


def export(mode='SCENE', hier='AS_IS', by='PARENT', how='AUTO', name=None):
    s.mode, s.hierarchy, s.group_by, s.scatter_as = mode, hier, by, how
    s.export_name = name or f"scat_{hier}_{by}_{how}".lower()
    path, rep = exporter.run_export(C, s)
    return json.load(open(path)), rep, os.path.dirname(path)


def quat_rot(q, v):
    u, w = q[:, :3], q[:, 3:4]
    t = 2 * np.cross(u[:, None], v[None] if v.ndim == 2 else v)
    return v + w[:, None] * t + np.cross(u[:, None], t)


def unreal_points(sc, base, pts, root=None):
    """World positions (Blender metres) of `pts` (mesh points in Unreal cm) on every copy."""
    raw = np.fromfile(os.path.join(base, sc["file"]), "<f8").reshape(-1, 10)
    out = {}
    t = sc["unreal"]
    oq, ol = np.array([t["rotation_quat"]]), np.array(t["location"])
    assert np.allclose(t["scale"], 1)
    for p in sc["parts"]:
        d = raw[p["first"]:p["first"] + p["count"]]
        v = quat_rot(d[:, 3:7], d[:, None, 7:10] * pts[p["mesh"]][None]) + d[:, None, :3]
        if p["mirrored"]:
            v = v * np.array([-1.0, 1, 1])
        v = quat_rot(np.repeat(oq, len(v), 0), v) + ol
        out.setdefault(p["mesh"], []).append(v * np.array([.01, -.01, .01]))
    return {k: np.concatenate(v) for k, v in out.items()}


before = state()
t0 = time.time()
man, rep, base = export()
print(f"export took {time.time() - t0:.1f}s")
after = state()
assert before == after, [x for x in zip(before, after) if x[0] != x[1]]
for w in rep.warnings:
    print("  -", w[:260])

by_name = {x["instancer"]: x for x in man["scatters"]}
assert set(by_name) == {"GN_collection", "GN_object", "GN_primitive", "GN_uneven", "GN_flipped", "Hair_collection",
                        "Hair_children", "Emitter", "Garden0", "Garden1"}, sorted(by_name)
names = [o["name"] for o in man["objects"]]
assert not any("RockA." in n for n in names) and len(names) < 25, names
assert sum(n.startswith("KitCopy.") for n in names) == 3 and "Hair_children" not in names and "Text" in names, names
assert "GN_object" not in names and "GN_collection" in names

# render amounts, not viewport ones
assert by_name["Hair_collection"]["count"] == 100 and by_name["Hair_children"]["count"] == 240, \
    (by_name["Hair_collection"]["count"], by_name["Hair_children"]["count"])
assert {k: v["as"] for k, v in by_name.items() if v["as"] == "FOLIAGE"}.keys() == {"Hair_collection", "Hair_children"}
assert len(by_name["Hair_collection"]["parts"]) == 2
assert by_name["Garden0"]["blueprint"] == by_name["Garden1"]["blueprint"] != by_name["GN_object"]["blueprint"]
assert all(p["mirrored"] for p in by_name["GN_flipped"]["parts"])
text = " | ".join(rep.warnings)
for need in ("GN_realized", "Hair_strands", "GN_uneven", "slanted", "copies stay copies"):
    assert need in text, need
assert "GN_object' has no faces" not in text
prim = man["meshes"][by_name["GN_primitive"]["parts"][0]["mesh"]]
assert prim["polygons"] == 12 and [man["materials"][k]["name"] for k in prim["material_slots"]] == ["BlueMat"], prim
print("OK counts, sharing, render amounts, report, scene untouched")

# ---- positions against Blender's own instances
probe = np.array([[.1, 0, 0], [0, .1, 0], [0, 0, .1], [0, 0, 0]])
with scatter.render_counts(C, C.scene.objects) as dg:
    truth = collections.defaultdict(list)
    for i in dg.object_instances:
        if i.is_instance and i.object.type == 'MESH':
            m = np.array(i.matrix_world)
            src = i.object.original.name
            truth[(i.parent.original.name, src)].append((m[:3, :3] @ probe.T).T + m[:3, 3])
pts = collections.defaultdict(lambda: probe * np.array([100., -100, 100]))
worst = 0
for iname, sc in by_name.items():
    got = unreal_points(sc, base, pts)
    for mesh, g in got.items():
        src = iname if mesh.startswith("data:GN_primitive_Piece") else mesh.split(":")[1]
        ref = np.array(truth[(iname, src)])
        assert ref.shape == g.shape, (iname, mesh, ref.shape, g.shape)
        order = lambda a: np.lexsort(np.round(a[:, 3], 4).T)                    # noqa: E731
        err = np.linalg.norm(ref[order(ref)] - g[order(g)], axis=2).max()
        if iname == "GN_uneven":
            print(f"   uneven parent, closest fit: worst point {err * 100:.1f} cm off on a 20 cm rock")
            at = np.linalg.norm(ref[order(ref)][:, 3] - g[order(g)][:, 3], axis=1).max()
            assert at < 1e-5
            continue
        assert err < 1e-4, (iname, mesh, err)
        worst = max(worst, err)
print(f"OK every copy is where Blender has it (worst {worst * 1000:.4f} mm)")

# ---- modes
man, rep, _ = export(hier='BLUEPRINT')
u = {x["name"]: x for x in man["hierarchy"]["units"]}
assert u["House0"]["blueprint"] == u["House1"]["blueprint"], "identical houses with identical gardens share a Blueprint"
kinds = [n["kind"] for n in u["House0"]["nodes"]]
assert kinds.count("scatter") == 1, kinds
by_name = {x["instancer"]: x for x in man["scatters"]}
assert by_name["Garden0"]["unit"] is not None and by_name["Garden0"]["blueprint"] is None
assert by_name["Hair_collection"].get("unit") is None and by_name["Hair_collection"]["parts"][0]["foliage"]
assert "GN_object" in u and [n["kind"] for n in u["GN_object"]["nodes"]] == ["empty", "scatter"]
man, rep, _ = export(hier='GROUPED', how='FOLIAGE')
assert all(x["as"] == ("ACTOR" if x["instancer"] == "GN_flipped" else "FOLIAGE") for x in man["scatters"])
man, rep, _ = export(hier='GROUPED', by='COLLECTION', how='ACTOR')
assert all(x["as"] == "ACTOR" and x["blueprint"] for x in man["scatters"])
for o in C.scene.objects:
    o.select_set(o.name in ("GN_collection", "GN_primitive"))
man, rep, _ = export(mode='ASSETS', name="scat_assets")
assert not man["scatters"] and len(man["meshes"]) == 5, list(man["meshes"])
print("OK Blueprint / Grouped / Collection / Assets modes")
assert state() == before
print("OK scene still untouched")

# ---- 100,000 copies
big = bpy.data.objects["GN_object"]
big.modifiers[0].node_group.nodes["Distribute Points on Faces"].inputs["Density"].default_value = 6300
for o in C.scene.objects:
    o.select_set(o == big)
s.selected_only = True
t0 = time.time()
man, rep, base = export(name="scat_big")
dt = time.time() - t0
n = man["scatters"][0]["count"]
size = os.path.getsize(os.path.join(base, man["scatters"][0]["file"])) / 1e6
assert n > 100000 and dt < 30
print(f"OK {n:,} copies exported in {dt:.1f}s ({size:.1f} MB, manifest {os.path.getsize(base + '/manifest.json') / 1000:.0f} KB)")

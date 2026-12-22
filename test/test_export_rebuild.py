"""Export the trailer replica in every mode: Rebuild + Convert, all hierarchy modes, bake and
placeholder fallback. Armatures used as parents must just work."""
import sys, json, os, shutil
sys.path.insert(0, "/home/claude/bridge/blender")
import bpy
bpy.ops.wm.open_mainfile(filepath="/tmp/trailer/trailer.blend")
import unreal_bridge
unreal_bridge.register()
from unreal_bridge import exporter
sc = bpy.context.scene
s = sc.unreal_bridge
s.export_dir = "/tmp/exp"
s.mode = 'SCENE'
s.bake_resolution = '512'
results = {}
for mm, fb, hier, by in (('REBUILD', 'BAKE', 'AS_IS', 'PARENT'), ('REBUILD', 'PLACEHOLDER', 'BLUEPRINT', 'PARENT'),
                         ('REBUILD', 'BAKE', 'GROUPED', 'COLLECTION'), ('CONVERT', 'PLACEHOLDER', 'BLUEPRINT', 'PARENT')):
    s.material_mode, s.fallback, s.hierarchy, s.group_by = mm, fb, hier, by
    s.export_name = f"trailer_{mm.lower()}_{hier.lower()}"
    path, rep = exporter.run_export(bpy.context, s)
    m = json.load(open(path))
    g = m.get("graphs") or {"families": {}, "functions": {}}
    graph_mats = [e for e in m["materials"].values() if e.get("graph")]
    print(f"== {mm} / {fb} / {hier} / {by}: meshes {len(m['meshes'])}, objects {len(m['objects'])}, "
          f"materials {len(m['materials'])} ({len(graph_mats)} graph), families {len(g['families'])}, "
          f"functions {list(g['functions'])}, textures {len(m['textures'])}, units {len((m.get('hierarchy') or {}).get('units', []))}")
    for w in rep.warnings:
        if any(k in w for k in ("rebuilt", "baked", "converted", "Material", "armature", "Armature", "M_")):
            print("   ", w[:220])
    results[(mm, hier)] = m
r = results[('REBUILD', 'AS_IS')]
fam = next(f for f in r["graphs"]["families"].values() if len(f["members"]) > 2)
print("main family:", fam["name"], fam["members"])
mi = [e for e in r["materials"].values() if e.get("graph") and e["graph"]["family"] == fam["id"]]
print("instances of it:", [e["asset_name"] for e in mi])
assert len(mi) == len(fam["members"]) - 1, "the exact copy sm0000_Mat.001 shares one instance"
tex_names = set(r["textures"])
for e in mi:
    for t in e["graph"]["textures"].values():
        assert t in tex_names, t
print("texture classes:", sorted({(k, tuple(v["usage"])) for k, v in r["textures"].items() if k.startswith("sm0001")}))
print("objects under the armature:", [o["name"] for o in r["objects"] if o["parent"] == "Trailer_Rig"])
print("OK")

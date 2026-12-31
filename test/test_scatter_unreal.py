"""Unreal side of scatters in a fake Unreal (manifests written by test_scatter.py): instanced
components in Blueprints, foliage with exact world transforms, re-import, Keep Unreal, the
fallback when foliage doesn't arrive, and the Advanced Import list."""
import json
import os
import sys
import types
from unittest.mock import MagicMock

import numpy as np

sys.path.insert(0, "/home/claude/bridge/unreal/BlenderBridge/Content/Python")
u = types.ModuleType("unreal")
sys.modules["unreal"] = u
u.__getattr__ = lambda name: MagicMock(name=name)
for n in ("log", "log_warning", "log_error"):
    setattr(u, n, lambda *a: None)


class Vector:
    def __init__(self, x=0, y=0, z=0): self.v = (x, y, z)
class Quat:
    def __init__(self, x, y, z, w): self.q = (x, y, z, w)
    def rotator(self): return self
class Transform:
    def __init__(self, loc, rot, scale):
        assert isinstance(loc, Vector) and isinstance(rot, Quat) and isinstance(scale, Vector)
        self.row = (*loc.v, *rot.q, *scale.v)
class Asset:
    def __init__(self, path): self.path, self.p = path, {}
    def get_name(self): return self.path.split("/")[-1]
    def get_path_name(self): return self.path + "." + self.get_name()
    def set_editor_property(self, k, v): self.p[k] = v
    def get_editor_property(self, k): return self.p[k]
class ISM(Asset):
    def __init__(self, label): super().__init__(label); self.xf = []
    def set_static_mesh(self, m): self.p["static_mesh"] = m
    def add_instances(self, xf, should_return_indices, world_space=False, update_navigation=True):
        assert should_return_indices is False and world_space is False
        self.xf += list(xf)
    def add_instance(self, xf, world_space=False): self.xf.append(xf)
    def get_instance_count(self): return len(self.xf)
class SceneComponent(Asset): pass
class FoliageType(Asset): pass


store, meta, level = {}, {}, {"actors": [], "foliage": {}}
u.Vector, u.Quat, u.Transform = Vector, Quat, Transform
u.InstancedStaticMeshComponent, u.SceneComponent, u.FoliageType_InstancedStaticMesh = ISM, SceneComponent, FoliageType
u.EditorAssetLibrary = types.SimpleNamespace(
    does_asset_exist=lambda p: p in store, load_asset=lambda p: store.get(p),
    does_directory_exist=lambda d: any(k.startswith(d + "/") for k in store),
    list_assets=lambda d, recursive=False: [v.get_path_name() for k, v in store.items() if k.rsplit("/", 1)[0] == d],
    get_metadata_tag=lambda a, k: meta.get((a.path, k), ""), set_metadata_tag=lambda a, k, v: meta.__setitem__((a.path, k), v),
    load_blueprint_class=lambda p: store[p], save_loaded_asset=lambda *a: True)


def create_asset(name, folder, cls, factory):
    store[f"{folder}/{name}"] = a = cls(f"{folder}/{name}") if cls is FoliageType else Asset(f"{folder}/{name}")
    return a


u.AssetToolsHelpers = types.SimpleNamespace(get_asset_tools=lambda: types.SimpleNamespace(create_asset=create_asset))
LOSE = [0]              # copies the fake engine drops, to test the fallback


class InstancedFoliageActor:
    @classmethod
    def add_instances(cls, world, ft, xf):
        assert world == "world" and isinstance(ft, FoliageType)
        comp = level["foliage"].setdefault(ft, ISM(ft.path))
        comp.p["static_mesh"] = ft.p["mesh"]
        comp.xf += list(xf)[LOSE[0]:]
    @classmethod
    def remove_all_instances(cls, world, ft):
        level["foliage"].pop(ft, None)
    LISTS = True
    def get_instance_transforms(self, ft, level_=None):
        return list(level["foliage"][ft].xf) if self.LISTS and ft in level["foliage"] else []
    def get_components_by_class(self, c):
        return list(level["foliage"].values())


u.InstancedFoliageActor = InstancedFoliageActor
u.GameplayStatics = types.SimpleNamespace(get_all_actors_of_class=lambda w, c: [InstancedFoliageActor()])
u.UnrealEditorSubsystem = "UES"
u.get_editor_subsystem = lambda c: types.SimpleNamespace(get_editor_world=lambda: "world") if c == "UES" else MagicMock()

from blender_bridge import blueprints, plan, scatter  # noqa: E402
from blender_bridge.util import Log  # noqa: E402

built = {}


class Builder:
    def __init__(self, bp, log):
        self.bp, self.comps = bp, []
        built[bp.path] = self
        self.sds, self.root = MagicMock(), "root"
    def add(self, cls, parent, label):
        c = cls(label)
        self.comps.append((parent, c))
        return ("h", label), c


blueprints._Builder = Builder


class Actor:
    def __init__(self, cls, loc, rot): self.cls, self.loc, self.rot, self.label = cls, loc, rot, None
    def set_actor_scale3d(self, s): self.scale = s
    def set_actor_label(self, l): self.label = l
    def set_folder_path(self, f): pass


def spawn(cls, loc, rot):
    level["actors"].append(Actor(cls, loc, rot))
    return level["actors"][-1]


eas = types.SimpleNamespace(spawn_actor_from_class=spawn)


def finish(a, label, folder): a.label = label


def load_man(name):
    base = f"/tmp/exp/{name}"
    man = json.load(open(base + "/manifest.json"))
    root = man["unreal_root"]
    meshes = {k: Asset(f"{root}/Meshes/{v['asset_name']}") for k, v in man["meshes"].items()}
    return man, base, root, meshes


def place(man, base, root, meshes, options=None):
    log = Log()
    level["actors"].clear()
    n, placed = scatter.place(eas, man, base, root, meshes, finish, lambda e: "Blender", log, options)
    return n, placed, log


def raw(base, sc):
    return np.fromfile(os.path.join(base, sc["file"]), "<f8").reshape(-1, 10)


man, base, root, meshes = load_man("scat_as_is_parent_auto")
n, placed, log = place(man, base, root, meshes)
sc = {s["instancer"]: s for s in man["scatters"]}
assert not log.warnings, log.warnings
assert n == 8 and len(level["actors"]) == 8, n
assert len(built) == 7, "the two gardens share one Blueprint"
g = built[f"{root}/Blueprints/{sc['GN_collection']['blueprint']}"]
assert [c.path for _, c in g.comps] == ["ISM_RockA", "ISM_RockB"]
d = raw(base, sc["GN_collection"])
for part, (_, c) in zip(sc["GN_collection"]["parts"], g.comps):
    assert np.array_equal(np.array([t.row for t in c.xf]), d[part["first"]:part["first"] + part["count"]])
f = built[f"{root}/Blueprints/{sc['GN_flipped']['blueprint']}"].comps[0][1]
assert f.p["relative_scale3d"].v == (-1, 1, 1) and f.path.endswith("_Mirrored")
print("OK instanced actors:", log.notes[-1])

# foliage: world transforms = origin * relative, checked with matrices
def mat(q):
    x, y, z, w = np.moveaxis(np.atleast_2d(q), -1, 0)
    return np.stack([np.stack([1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)], -1),
                     np.stack([2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)], -1),
                     np.stack([2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)], -1)], -2)


WORST = [0.0]


def check_foliage(man, base, s):
    d, t = raw(base, s), s["unreal"]
    R, o = mat(t["rotation_quat"])[0], np.array(t["location"])
    for p in s["parts"]:
        got = np.array([x.row for x in level["foliage"][store[scatter.foliage_path(root, p)]].xf])
        rel = d[p["first"]:p["first"] + p["count"]]
        assert np.allclose(got[:, :3], rel[:, :3] @ R.T + o, atol=1e-6)
        turn = np.abs(mat(got[:, 3:7]) - R @ mat(rel[:, 3:7])).max()
        assert turn < 1e-6, turn          # Blender's origin rotation is single precision
        WORST[0] = max(WORST[0], turn)
        assert np.array_equal(got[:, 7:], rel[:, 7:])


assert len(level["foliage"]) == 3
check_foliage(man, base, sc["Hair_collection"])
check_foliage(man, base, sc["Hair_children"])
mf, bf, root, meshes_f = load_man("scat_grouped_parent_foliage")
level["foliage"].clear()
place(mf, bf, root, meshes_f)
check_foliage(mf, bf, next(s for s in mf["scatters"] if s["instancer"] == "GN_collection"))      # rotated ground
print("   worst rotation difference", WORST[0])
print("OK foliage at exact world transforms, also on rotated ground")

# ---- re-import
level["foliage"].clear()
for k in [k for k in store if "/Foliage/" in k]:
    del store[k]
root = man["unreal_root"]
place(man, base, root, meshes)
mine = FoliageType("/Game/Mine/FT_Grass")
mine.p["mesh"] = Asset("/Game/Mine/Grass")
store[mine.path] = mine
InstancedFoliageActor.add_instances("world", mine, [1, 2, 3])
place(man, base, root, meshes)
total = {k.get_name(): len(v.xf) for k, v in level["foliage"].items()}
assert total["FT_Grass"] == 3 and sum(total.values()) == 3 + 340, total
label = scatter.label_of(sc["Hair_children"])
ft = store[scatter.foliage_path(root, sc["Hair_children"]["parts"][0])]
assert scatter.foliage_state(root, sc["Hair_children"], True) == "same"
level["foliage"][ft].xf = level["foliage"][ft].xf[:200]          # the user erases 40 copies
assert scatter.foliage_state(root, sc["Hair_children"], True) == "unreal"
InstancedFoliageActor.LISTS = False          # an engine that doesn't list them: still noticed, by mesh
assert scatter.foliage_state(root, sc["Hair_children"], True) == "unreal"
InstancedFoliageActor.LISTS = True
items = {i["name"]: i for i in plan._scatters(man, root, lambda l: True, True, True)}
assert items[label]["status"] == plan.UNREAL and items[label]["choice"] == "unreal", items[label]
other = scatter.label_of(sc["Hair_collection"])
assert items[other]["status"] == plan.SAME and items["GN_object_Scatter"]["status"] == plan.PRESENT
fake_plan = {"groups": [{"items": list(items.values())}]}
opts = plan.options_from_plan(fake_plan)
place(man, base, root, meshes, opts)
assert len(level["foliage"][ft].xf) == 200, "Advanced Import, Keep Unreal: the edit stays"
items[label]["choice"] = "blender"
place(man, base, root, meshes, plan.options_from_plan(fake_plan))
assert len(level["foliage"][ft].xf) == 240, "Use Blender: back to Blender's copies"
level["foliage"][ft].xf = level["foliage"][ft].xf[:200]
place(man, base, root, meshes)
assert len(level["foliage"][ft].xf) == 240, "Quick Import: rebuilt"
items[label]["tick"] = False
level["foliage"][ft].xf = level["foliage"][ft].xf[:100]
place(man, base, root, meshes, plan.options_from_plan(fake_plan))
assert len(level["foliage"][ft].xf) == 100, "unticked: left alone"
print("OK re-import: no doubles, Keep Unreal / Use Blender / unticked / your own foliage untouched")

# Foliage turned into an actor in Blender: the old foliage must not stay underneath, in either import
import copy  # noqa: E402
m2 = copy.deepcopy(man)
for s in m2["scatters"]:
    s["as"] = "ACTOR"
    for p in s["parts"]:
        p.pop("foliage", None)
place(m2, base, root, meshes, {"scatters": {"skip": set(), "choice": {}}, "delete": []})
assert {k.get_name() for k in level["foliage"]} == {"FT_Grass"} and len(level["actors"]) == 10
# ... and a scatter deleted in Blender: Quick clears it, Advanced leaves it until ticked
place(man, base, root, meshes)
m3 = copy.deepcopy(man)
m3["scatters"] = [s for s in m3["scatters"] if s["instancer"] != "Hair_children"]
place(m3, base, root, meshes, {"scatters": {}, "delete": []})
assert ft in level["foliage"]
gone = [i for i in plan._gone(m3, root) if "Foliage" in i["name"]]
assert [i["id"] for i in gone] == ["gone:" + ft.path], gone
place(m3, base, root, meshes, {"scatters": {}, "delete": [ft.path]})
assert ft not in level["foliage"]
print("OK switching type and deleted scatters leave nothing behind")

# engine drops copies -> instanced actor instead, nothing half done
LOSE[0] = 5
n, placed, log = place(man, base, root, meshes)
assert len(level["actors"]) == 10 and {k.get_name() for k in level["foliage"]} == {"FT_Grass"}
assert sum("instanced actor instead" in w for w in log.warnings) == 2, log.warnings
LOSE[0] = 0
print("OK foliage that doesn't arrive becomes an instanced actor:", log.warnings[0])

# Blueprint mode: the garden is inside the house's Blueprint
mb, bb, rb, meshb = load_man("scat_blueprint_parent_auto")
built.clear()
n, placed, log = place(mb, bb, rb, meshb)
assert n == 0, "every instanced scatter belongs to a group here"
blueprints.place_blueprints(eas, mb, rb, meshb, log, bb)
assert not log.warnings, log.warnings
house = next(x for x in mb["hierarchy"]["units"] if x["name"] == "House0")
comps = built[f"{rb}/Blueprints/{house['blueprint']}"].comps
ism = [(p, c) for p, c in comps if isinstance(c, ISM)]
assert len(ism) == 1 and ism[0][0] is not None and len(ism[0][1].xf) == next(
    s["count"] for s in mb["scatters"] if s["instancer"] == "Garden0")
print("OK scatter inside its group's Blueprint")
print("OK scatters (Unreal side)")

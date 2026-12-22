"""Re-import clearing of Blueprint components, against a fake construction script that acts like
Unreal's: deleting a node with children promotes them, deleting a node whose parent is gone
raises the "ParentNode" ensure. Gather order is shuffled, attach checks tried both ways
(direct parent only, and any ancestor)."""
import random
import sys
import types

sys.path.insert(0, "/home/claude/bridge/unreal/BlenderBridge/Content/Python")
u = types.ModuleType("unreal")
sys.modules["unreal"] = u
for n in ("log", "log_warning", "log_error"):
    setattr(u, n, lambda *a: None)


class _Anything:
    """Stands in for every other unreal.* name the package touches at import time."""
    def __getattr__(self, k):
        return _Anything()
    def __call__(self, *a, **k):
        return _Anything()


u.__getattr__ = lambda name: _Anything()

from blender_bridge import blueprints  # noqa: E402


class Node:
    def __init__(self, name, parent):
        self.name, self.parent, self.alive = name, parent, True
    def get_name(self):
        return self.name


class Tree:
    def __init__(self, depth_spec):
        self.root = Node("DefaultSceneRoot_GEN_VARIABLE", None)
        self.nodes = [self.root]
        for name, parent in depth_spec:
            self.nodes.append(Node(name, self.find(parent) if parent else self.root))
        self.ensures = self.promotions = 0

    def find(self, name):
        return next(n for n in self.nodes if n.name == name)

    def children(self, n):
        return [c for c in self.nodes if c.alive and c.parent is n]

    def delete(self, n):
        if n.parent is not None and not n.parent.alive:
            self.ensures += 1
        kids = self.children(n)
        if kids:
            self.promotions += 1
            for k in kids:
                k.parent = n.parent
        n.alive = False


def run(recursive, seed):
    spec = [("Armature", None), ("Bone_A", "Armature"), ("Bone_B", "Bone_A"), ("Mesh_1", "Bone_B"),
            ("Mesh_2", "Bone_A"), ("Light", None), ("Socket", "Mesh_2"), ("Mesh_3", "Socket")]
    t = Tree(spec)
    order = t.nodes[1:]
    random.Random(seed).shuffle(order)
    handles = [t.root] + order      # handles are the nodes themselves

    def attached(data, h):
        p = data.parent
        while p is not None:
            if p is h:
                return True
            if not recursive:
                return False
            p = p.parent
        return False

    lib = types.SimpleNamespace(get_data=lambda h: h, get_object=lambda d: d, is_attached_to=attached,
                                is_handle_valid=lambda h: h.alive)
    sds = types.SimpleNamespace(delete_subobjects=lambda root, hs, bp: [t.delete(h) for h in hs])
    b = object.__new__(blueprints._Builder)
    b.bp, b.log, b.lib, b.sds, b.root = types.SimpleNamespace(get_name=lambda: "BP_test"), None, lib, sds, t.root
    b._clear(handles)
    left = [n.name for n in t.nodes if n.alive]
    assert t.ensures == 0 and t.promotions == 0, (recursive, seed, t.ensures, t.promotions)
    assert left == ["DefaultSceneRoot_GEN_VARIABLE"], left
    return t


for recursive in (True, False):
    for seed in range(200):
        run(recursive, seed)
print("OK: 400 shuffled re-imports, no ensures, no promotions, scene root kept")

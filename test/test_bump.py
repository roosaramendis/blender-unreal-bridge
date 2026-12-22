"""Bump node: the maths of the Custom node, done in Unreal's space (cm, Y flipped), must give
the normal Cycles gives. The height is a linear ramp, so screen derivatives are exact and the
answer doesn't depend on pixel size; Cycles bakes the object-space normal for comparison.
Also compiles the bump and Generated-coordinate Custom nodes with DXC."""
import sys

import bpy
import numpy as np

sys.path.insert(0, "/home/claude/bridge/blender")
sys.path.insert(0, "/home/claude/bridge/test")
from unreal_bridge import graph as G  # noqa: E402
import dxc_check  # noqa: E402

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.samples = 1
bpy.ops.mesh.primitive_plane_add(size=2.0)
plane = bpy.context.active_object
RES = 16
img = bpy.data.images.new("n", RES, RES, float_buffer=True)
img.colorspace_settings.name = "Non-Color"


def material(distance, strength, invert, axis):
    mat = bpy.data.materials.new("bump")
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    p = nt.nodes.new("ShaderNodeBsdfPrincipled")
    nt.links.new(p.outputs[0], out.inputs[0])
    tc = nt.nodes.new("ShaderNodeTexCoord")
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    nt.links.new(tc.outputs["Generated"], sep.inputs[0])
    b = nt.nodes.new("ShaderNodeBump")
    b.invert = invert
    b.inputs["Distance"].default_value = distance
    b.inputs["Strength"].default_value = strength
    nt.links.new(sep.outputs[axis], b.inputs["Height"])
    nt.links.new(b.outputs[0], p.inputs["Normal"])
    return mat


def cycles_normal(mat):
    plane.data.materials.clear()
    plane.data.materials.append(mat)
    t = mat.node_tree.nodes.new("ShaderNodeTexImage")
    t.image = img
    mat.node_tree.nodes.active = t
    plane.select_set(True)
    bpy.context.view_layer.objects.active = plane
    bpy.ops.object.bake(type="NORMAL", normal_space="OBJECT")
    px = np.array(img.pixels[:]).reshape(-1, 4)[:, :3] * 2 - 1
    return px[len(px) // 2 + RES // 2]          # a texel in the middle


def unreal_bump(height_grad_bl, dist_bl, strength, invert):
    """The Custom node's maths with exact derivatives, in Unreal space."""
    to_u = np.array([100.0, -100.0, 100.0])
    dPdx_bl, dPdy_bl = np.array([0.01, 0, 0]), np.array([0, 0.013, 0])   # any two screen steps
    dPdx, dPdy = dPdx_bl * to_u, dPdy_bl * to_u
    dHx, dHy = height_grad_bl @ dPdx_bl, height_grad_bl @ dPdy_bl
    N = np.array([0.0, 0.0, 1.0])
    Rx, Ry = np.cross(dPdy, N), np.cross(N, dPdx)
    det = dPdx @ Rx
    sg = dHx * Rx + dHy * Ry
    D = dist_bl * (-100.0 if invert else 100.0)
    r = np.abs(det) * N - D * np.sign(det) * sg
    r /= np.linalg.norm(r)
    r = N + (r - N) * max(strength, 0.0)
    r /= np.linalg.norm(r)
    return r * np.array([1.0, -1.0, 1.0])          # back to Blender space


worst = 0.0
for dist, strength, invert, axis in [(0.1, 1.0, False, 0), (0.3, 1.0, False, 1), (0.2, 0.5, True, 0),
                                     (0.5, 1.0, True, 1), (0.05, 2.0, False, 0)]:
    mat = material(dist, strength, invert, axis)
    ref = cycles_normal(mat)
    grad = np.zeros(3)
    grad[axis] = 1.0 / 2.0                          # Generated spans the 2 m plane
    got = unreal_bump(grad, dist, strength, invert)
    err = np.abs(got - ref).max()
    worst = max(worst, err)
    print(f"dist {dist} strength {strength} invert {invert} axis {'XY'[axis]}: "
          f"cycles {np.round(ref, 4)} unreal {np.round(got, 4)} err {err:.4f}")
    assert err < 2e-3, err

# The translator wires it up, and both Custom nodes compile with DXC
class Names:
    def __init__(s): s.used = set()
    def make(s, prefix, raw):
        s.used.add(prefix + raw); return prefix + raw


bm = material(0.1, 1.0, False, 0)
noise = bm.node_tree.nodes.new("ShaderNodeTexNoise")                  # plus a noise colour, Generated coords
bm.node_tree.links.new(noise.outputs["Color"], bm.node_tree.nodes["Principled BSDF"].inputs["Base Color"])
fams, fns, mems, failed = G.build_families([bm], lambda m: ["UVMap"], Names(), None)
assert not failed, failed
fam = next(iter(fams.values()))
ops = [n["op"] for n in fam["nodes"]]
assert "transform" in ops and "world_position" in ops and "vertex_normal" in ops, ops
assert "Normal" in fam["outputs"]
for n in fam["nodes"]:
    if n["op"] == "custom":
        dims = dict(zip(n["args"]["inputs"], n["args"]["sizes"]))
        dxc_check.check(n["args"]["code"], dims, n["args"]["dim"])
import json, os  # noqa: E402
os.makedirs("/tmp/exp", exist_ok=True)
json.dump({"families": fams, "functions": fns, "members": mems}, open("/tmp/exp/proc_graphs.json", "w"))
print(f"OK: Bump matches Cycles in Unreal space (worst {worst:.4f}), Custom nodes compile with DXC")

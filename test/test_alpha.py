"""Soft alpha vs hard cutout: the decision, in both material modes, with both Soft Alpha settings,
and that the values reaching Unreal's Opacity are the ones Cycles uses."""
import json
import os
import sys
import time

import bpy
import numpy as np

sys.path.insert(0, "/home/claude/bridge/blender")
bpy.ops.wm.read_factory_settings(use_empty=True)
import unreal_bridge  # noqa: E402
unreal_bridge.register()
from unreal_bridge import alpha as A, exporter  # noqa: E402

N = 512
yy, xx = np.mgrid[0:N, 0:N] / N


def image(name, values, cs="Non-Color", in_alpha=False, mode="CHANNEL_PACKED"):
    h, w = values.shape
    px = np.ones((h, w, 4), np.float32)
    if in_alpha:
        px[..., 3] = values
    else:
        px[..., :3] = values[..., None]
    im = bpy.data.images.new(name, w, h, alpha=True)
    im.colorspace_settings.name = cs
    im.alpha_mode = mode
    im.pixels.foreach_set(px.ravel())
    im.update()
    im.pack()
    return im


def soft_edge(d, width):                      # width in pixels
    return np.clip(0.5 - d * N / width, 0, 1)


rng = np.random.default_rng(1)
leaves = np.zeros((N, N))
for cx, cy, r in zip(rng.random(40), rng.random(40), rng.uniform(0.04, 0.09, 40)):
    leaves = np.maximum(leaves, soft_edge(np.hypot(xx - cx, (yy - cy) * 1.8) - r, 2.5))
smoke = np.clip(1.2 - 2.6 * np.hypot(xx - .5, yy - .5), 0, 1)
window = np.where((np.abs(xx - .5) < .4) & (np.abs(yy - .5) < .4), 0.3, 1.0)
IM = {"checker": image("checker", ((xx * 8).astype(int) + (yy * 8).astype(int)) % 2 * 1.0),
      "leaves": image("leaves", leaves), "leaves_a": image("leaves_a", leaves, "sRGB", True, "STRAIGHT"),
      "gradient": image("gradient", xx), "gradient_srgb": image("gradient_srgb", xx, "sRGB"),
      "smoke": image("smoke", smoke), "smoke_a": image("smoke_a", smoke, "sRGB", True),
      "window": image("window", window), "white": image("white", np.ones((64, 64))),
      "tiny": image("tiny", np.tile(np.linspace(0, 1, 16), (16, 1)))}


def mat(name, build, method=None):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    build(nt, nt.nodes["Principled BSDF"])
    if method:
        m.surface_render_method = method
    return m


def tex(nt, im):
    t = nt.nodes.new("ShaderNodeTexImage")
    t.image = IM[im]
    return t


def plug(im, out="Color"):
    return lambda nt, p: nt.links.new(tex(nt, im).outputs[out], p.inputs["Alpha"])


def const(v):
    return lambda nt, p: setattr(p.inputs["Alpha"], "default_value", v)


def math_after(im, op, b, b_im=None):
    def build(nt, p):
        n = nt.nodes.new("ShaderNodeMath")
        n.operation = op
        n.inputs[1].default_value = b
        nt.links.new(tex(nt, im).outputs[0], n.inputs[0])
        nt.links.new(n.outputs[0], p.inputs["Alpha"])
    return build


def ramp(interp):
    def build(nt, p):
        r = nt.nodes.new("ShaderNodeValToRGB")
        r.color_ramp.interpolation = interp
        r.color_ramp.elements[1].position = 0.6
        nt.links.new(tex(nt, "gradient").outputs[0], r.inputs[0])
        nt.links.new(r.outputs[0], p.inputs["Alpha"])
    return build


def in_group(im, step):
    def build(nt, p):
        g = bpy.data.node_groups.new("G", "ShaderNodeTree")
        g.interface.new_socket("In", in_out="INPUT", socket_type="NodeSocketFloat")
        g.interface.new_socket("Out", in_out="OUTPUT", socket_type="NodeSocketFloat")
        a, b, n = (g.nodes.new(t) for t in ("NodeGroupInput", "NodeGroupOutput", "ShaderNodeMath"))
        n.operation = 'GREATER_THAN' if step else 'MULTIPLY'
        n.inputs[1].default_value = 0.5 if step else 0.8
        g.links.new(a.outputs[0], n.inputs[0])
        g.links.new(n.outputs[0], b.inputs[0])
        gn = nt.nodes.new("ShaderNodeGroup")
        gn.node_tree = g
        nt.links.new(tex(nt, im).outputs[0], gn.inputs[0])
        nt.links.new(gn.outputs[0], p.inputs["Alpha"])
    return build


def mix_transparent(im):
    def build(nt, p):
        t, m = nt.nodes.new("ShaderNodeBsdfTransparent"), nt.nodes.new("ShaderNodeMixShader")
        p.inputs["Base Color"].default_value = (0.9, 0.05, 0.05, 1)
        nt.links.new(tex(nt, im).outputs[0], m.inputs[0])
        nt.links.new(t.outputs[0], m.inputs[1])
        nt.links.new(p.outputs[0], m.inputs[2])
        nt.links.new(m.outputs[0], nt.nodes["Material Output"].inputs["Surface"])
    return build


def noise_step(nt, p):
    n, g = nt.nodes.new("ShaderNodeTexNoise"), nt.nodes.new("ShaderNodeMath")
    g.operation = 'GREATER_THAN'
    nt.links.new(n.outputs[0], g.inputs[0])
    nt.links.new(g.outputs[0], p.inputs["Alpha"])


def noise_raw(nt, p):
    nt.links.new(nt.nodes.new("ShaderNodeTexNoise").outputs[0], p.inputs["Alpha"])


S, M, O = "translucent", "masked", "opaque"
# name: (build, render method, Rebuild result, Convert result or None if that mode can't follow the nodes)
CASES = {
    "plain": (lambda nt, p: None, None, O, O),
    "half": (const(0.5), None, S, S),
    "invisible": (const(0.0), None, M, M),
    "checker": (plug("checker"), None, M, M),
    "leaves": (plug("leaves"), None, M, M),
    "leaves_alpha_out": (plug("leaves_a", "Alpha"), None, M, M),
    "all_white": (plug("white"), None, M, M),
    "gradient": (plug("gradient"), None, S, S),
    "gradient_srgb": (plug("gradient_srgb"), None, S, S),
    "smoke": (plug("smoke"), None, S, S),
    "smoke_alpha_out": (plug("smoke_a", "Alpha"), None, S, S),
    "window": (plug("window"), None, S, S),
    "tiny_gradient": (plug("tiny"), None, S, S),
    "alpha_test": (math_after("gradient", 'GREATER_THAN', 0.5), None, M, None),
    "scaled": (math_after("leaves", 'MULTIPLY', 0.6), None, S, S),
    "sharpened": (math_after("gradient", 'MULTIPLY', 400.0), None, M, None),
    "ramp_linear": (ramp('LINEAR'), None, S, None),
    "ramp_constant": (ramp('CONSTANT'), None, M, None),
    "group_soft": (in_group("smoke", False), None, S, S),
    "group_step": (in_group("smoke", True), None, M, None),
    "mix_soft": (mix_transparent("smoke"), None, S, None),
    "mix_hard": (mix_transparent("leaves"), None, M, None),
    "noise_step": (noise_step, None, M, None),
    "noise_raw": (noise_raw, None, S, None),
    "blended_leaves": (plug("leaves"), 'BLENDED', S, S),
    "blended_plain": (lambda nt, p: None, 'BLENDED', O, O),
}
for i, (name, (build, method, *_)) in enumerate(CASES.items()):
    bpy.ops.mesh.primitive_plane_add(size=1, location=(i * 1.2, 0, 0))
    o = bpy.context.active_object
    o.name = "P_" + name
    o.data.materials.append(mat(name, build, method))

s = bpy.context.scene.unreal_bridge
assert s.soft_alpha == 'TRANSLUCENT'
s.export_dir, s.mode, s.fallback = "/tmp/exp", 'SCENE', 'PLACEHOLDER'


def export(name, **kw):
    for k, v in kw.items():
        setattr(s, k, v)
    s.export_name = name
    path, rep = exporter.run_export(bpy.context, s)
    return json.load(open(path)), rep, os.path.dirname(path)


bad = []
for soft in ('TRANSLUCENT', 'DITHERED'):
    for col, mode in ((2, 'REBUILD'), (3, 'CONVERT')):
        man, rep, _ = export(f"alpha_{mode}_{soft}".lower(), material_mode=mode, soft_alpha=soft)
        got = {e["name"]: e for e in man["materials"].values()}
        for name, case in CASES.items():
            want = case[col]
            if want is None or name not in got:      # exact duplicates share an entry
                assert want is None or name in ("blended_plain", "all_white"), name
                continue
            if soft == 'DITHERED' and want == S and case[1] != 'BLENDED':
                want = "dithered"
            have = got[name]["blend_mode"]
            if have != want:
                bad.append((soft, mode, name, have, want))
            if mode == 'REBUILD':
                fam = man["graphs"]["families"][got[name]["graph"]["family"]]
                out = {"translucent": "Opacity", "opaque": None}.get(want, "OpacityMask")
                assert fam["blend_mode"] == want or bad, (name, fam["blend_mode"])
                assert (out is None) == (not {"Opacity", "OpacityMask"} & set(fam["outputs"])), name
                assert out is None or out in fam["outputs"], (name, sorted(fam["outputs"]))
        if mode == 'CONVERT':
            assert "sRGB" in " ".join(got["gradient_srgb"]["warnings"]) and not got["gradient"]["warnings"]
        line = next(w for w in rep.warnings if "in-between alpha" in w)
        assert "smoke" in line and "leaves" not in line and "blended" not in line, line
    if soft == 'TRANSLUCENT':
        print("report:", line[:120])
assert not bad, bad
print(f"OK {len(CASES)} alpha setups decided right in Rebuild and Convert, Translucent and Dithered Mask")

# Rebuild: Transparent + Principled keeps the surface colour (no fading towards grey)
man, _, _ = export("alpha_rebuild_translucent", material_mode='REBUILD', soft_alpha='TRANSLUCENT')
e = next(e for e in man["materials"].values() if e["name"] == "mix_soft")
fam = man["graphs"]["families"][e["graph"]["family"]]
node = {n["id"]: n for n in fam["nodes"]}[fam["outputs"]["BaseColor"][0]]
assert node["op"] == "const" and np.allclose(node["args"]["value"][:3], (0.9, 0.05, 0.05)), node
print("OK mix with Transparent keeps its colour")

# Same node setup, one cutout and one soft -> two base materials; two soft ones -> one
f = {n: next(x for x in man["materials"].values() if x["name"] == n)["graph"]["family"]
     for n in ("leaves", "checker", "smoke", "window")}
assert f["leaves"] == f["checker"] != f["smoke"] == f["window"], f
print("OK shared setup: one masked base, one translucent base")

# The values: our reading of the alpha against Cycles' own evaluation
scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.samples = 1
scene.render.bake.margin = 0
target = bpy.data.images.new("bake", N, N, float_buffer=True)
target.colorspace_settings.name = "Non-Color"
worst = 0.0
for name in ("gradient", "gradient_srgb", "smoke", "smoke_alpha_out", "window", "scaled", "ramp_linear", "leaves"):
    m = bpy.data.materials[name]
    o = bpy.data.objects["P_" + name]
    nt = m.node_tree
    p, out = nt.nodes["Principled BSDF"], nt.nodes["Material Output"]
    em = nt.nodes.new("ShaderNodeEmission")
    nt.links.new(p.inputs["Alpha"].links[0].from_socket, em.inputs["Color"])
    nt.links.new(em.outputs[0], out.inputs["Surface"])
    t = nt.nodes.new("ShaderNodeTexImage")
    t.image = target
    nt.nodes.active = t
    for x in scene.objects:
        x.select_set(x == o)
    bpy.context.view_layer.objects.active = o
    bpy.ops.object.bake(type='EMIT')
    ref = np.array(target.pixels[:]).reshape(N, N, 4)[..., 0]
    nt.links.new(p.outputs[0], out.inputs["Surface"])
    ev = A._Eval(A.Reader(), m)
    ev.shape = ev._grid(p.inputs["Alpha"], ())
    got = np.clip(ev.value(p.inputs["Alpha"], ()), 0, 1)
    err = np.abs(got - np.clip(ref, 0, 1))[2:-2, 2:-2]
    worst = max(worst, float(np.percentile(err, 99)))
    assert np.percentile(err, 99) < 0.02, (name, np.percentile(err, 99))
print(f"OK alpha values match Cycles (worst 99th percentile difference {worst:.4f})")

# Convert mode with a bake: an alpha it can't follow is baked AND gets the right blend mode
for o in scene.objects:
    o.select_set(o.name in ("P_ramp_linear", "P_alpha_test"))
s.selected_only = True
man, _, d = export("alpha_bake", material_mode='CONVERT', soft_alpha='TRANSLUCENT', fallback='BAKE', bake_resolution='512')
got = {e.get("source_material") or e["name"]: e for e in man["materials"].values()}
assert got["ramp_linear"]["blend_mode"] == "translucent" and "alpha" in got["ramp_linear"]["baked"], got["ramp_linear"]["blend_mode"]
assert got["alpha_test"]["blend_mode"] == "masked", got["alpha_test"]["blend_mode"]
assert not any(k.startswith("_") for e in man["materials"].values() for k in e)
print("OK baked alpha gets Translucent / Masked too")

big = image("big", np.clip(np.hypot(*np.mgrid[0:4096, 0:4096] / 4096.0), 0, 1))
IM["big"] = big
m = mat("big", plug("big"))
t0 = time.time()
assert A.Reader().kind(m) == 'soft'
print(f"OK 4K texture checked in {time.time() - t0:.2f}s")

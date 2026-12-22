"""Does the rebuilt graph compute what Blender computes?

For each test material, Cycles bakes the value arriving at the Principled BSDF's Base Color,
Roughness, Metallic, Alpha and Emission inputs (rewired into an Emission shader). The rebuilt
graph is evaluated here with numpy at the same texels, with that material's instance values and
textures, exactly as the Unreal material would (sRGB textures decoded, Unreal UVs)."""
import sys, math, colorsys
import numpy as np
import bpy
sys.path.insert(0, "/home/claude/bridge/blender")
from unreal_bridge import graph as G

bpy.ops.wm.open_mainfile(filepath="/tmp/trailer/trailer.blend")
RES = 32


class Names:
    def __init__(s): s.used = set()
    def make(s, prefix, raw):
        n = prefix + raw; k = 2
        while n in s.used: n = f"{prefix}{raw}_{k}"; k += 1
        s.used.add(n); return n


class Rep:
    def warn(s, m): print("WARN", m)


fams, fns, mems, failed = G.build_families(list(bpy.data.materials), lambda m: ["UVMap0", "UVMap1"], Names(), Rep())

# ---------------------------------------------------------------- numpy evaluator
u_b = (np.arange(RES) + 0.5) / RES
U, V = np.meshgrid(u_b, u_b)               # Blender UV at texel centres (row 0 = v near 0)
U, V = U.ravel(), V.ravel()


def srgb_to_lin(c):
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


def img_pixels(name):
    im = bpy.data.images[name]
    w, h = im.size
    px = np.empty(w * h * 4, np.float32)
    im.pixels.foreach_get(px)
    return px.reshape(h, w, 4)


def sample(name, uv_ue, sampler):
    px = img_pixels(name)
    h, w = px.shape[:2]
    x = np.clip((uv_ue[0] * w).astype(int), 0, w - 1)
    y = np.clip(((1.0 - uv_ue[1]) * h).astype(int), 0, h - 1)       # Unreal V points down
    rgba = px[y, x]
    rgb = srgb_to_lin(rgba[:, :3]) if sampler == "color" else rgba[:, :3]
    return rgb, rgba[:, 3]


def as3(a):
    a = np.asarray(a, np.float64)
    if a.ndim == 0:
        return np.full((U.size, 3), float(a))
    if a.ndim == 1 and a.size == 3:
        return np.tile(a, (U.size, 1))
    if a.ndim == 1:
        return np.repeat(a[:, None], 3, axis=1)
    return a


def bc(a, b):
    a, b = np.asarray(a, float), np.asarray(b, float)
    if a.ndim == 2 or b.ndim == 2 or (a.ndim == 1 and a.size == 3) or (b.ndim == 1 and b.size == 3):
        if not (a.ndim == 1 and a.size == U.size and b.ndim == 1 and b.size == U.size):
            return as3(a), as3(b)
    return a, b


def hsv_shift(C, H, S, Vv, F):
    out = np.empty_like(C)
    for i, c in enumerate(C):
        h, s, v = colorsys.rgb_to_hsv(*np.maximum(c, 0))
        h = (h + H + 0.5) % 1.0
        s = min(max(s * S, 0), 1)
        v = v * Vv
        out[i] = np.maximum(colorsys.hsv_to_rgb(h, s, v), 0)
    return C + (out - C) * F


def premul_srgb(i):
    c = np.maximum(as3(i["C"]), 0); a = np.asarray(i["A"], float)[:, None]
    s_ = np.where(c >= 0.0031308, 1.055 * c ** (1 / 2.4) - 0.055, c * 12.92) * a
    return np.where(s_ >= 0.04045, ((s_ + 0.055) / 1.055) ** 2.4, s_ / 12.92)


def safe_div(i):
    a, b = bc(i["A"], i["B"])
    nz = np.abs(np.sign(b))
    return a * nz / (b + 1.0 - nz)


CUSTOM = {
    G.SAFE_DIV: safe_div,
    G.PREMUL_SRGB: premul_srgb,
    "return A > B ? 1.0 : 0.0;": lambda i: (np.asarray(i["A"]) > np.asarray(i["B"])).astype(float),
    "return A < B ? 1.0 : 0.0;": lambda i: (np.asarray(i["A"]) < np.asarray(i["B"])).astype(float),
    "return B != 0 ? A / B : 0;": lambda i: np.divide(*bc(i["A"], i["B"]), out=np.zeros_like(bc(i["A"], i["B"])[0]),
                                                       where=bc(i["A"], i["B"])[1] != 0),
    "return A >= 0 ? pow(A, B) : ((frac(B) == 0) ? pow(abs(A), B) * (fmod(abs(B), 2) == 1 ? -1 : 1) : 0);":
        lambda i: np.power(np.maximum(i["A"], 0), i["B"]),
    G.HSV_BOTH + G.HUE_SAT: lambda i: hsv_shift(as3(i["C"]), float(np.mean(i["H"])), float(np.mean(i["S"])),
                                                float(np.mean(i["V"])), float(np.mean(i["F2"]))),
}


def evaluate(nodes, member, fn_inputs=None, want=None):
    vals = {}

    def get(ref):
        nid, out = ref
        v = vals[nid]
        return v[out] if isinstance(v, dict) else v

    for n in nodes:
        op, a, ins = n["op"], n["args"], {k: get(r) for k, r in n["in"].items()}
        if op == "const":
            v = np.asarray(a["value"], float)
        elif op == "scalar_param":
            v = np.asarray(member["scalars"].get(a["name"], a["default"]) if member else a["default"], float)
        elif op == "vector_param":
            v = np.asarray((member["vectors"].get(a["name"], a["default"]) if member else a["default"])[:4], float)
        elif op == "mask":
            x = ins[""]
            x = np.asarray(x, float)
            idx = ["rgba".index(c) for c in a["channels"]]
            if x.ndim == 1 and x.size in (3, 4):
                v = x[idx[0]] if len(idx) == 1 else x[idx]
            elif x.ndim == 2:
                v = x[:, idx[0]] if len(idx) == 1 else x[:, idx]
            else:
                v = x
        elif op == "texcoord":
            v = np.stack([U, 1.0 - V], 1)
        elif op == "texture":
            uv = ins.get("UVs")
            uv = (U, 1.0 - V) if uv is None else (np.asarray(uv)[:, 0], np.asarray(uv)[:, 1])
            rgb, alpha = sample(member["textures"][a["param"]], uv, a["sampler"])
            v = {"RGB": rgb, "A": alpha, "": rgb}
        elif op in ("add", "sub", "mul", "div", "min", "max"):
            x, y = bc(ins["A"], ins["B"])
            v = {"add": np.add, "sub": np.subtract, "mul": np.multiply, "div": np.divide,
                 "min": np.minimum, "max": np.maximum}[op](x, y)
        elif op == "lerp":
            x, y = bc(ins["A"], ins["B"])
            t = np.asarray(ins["Alpha"], float)
            if x.ndim == 2 and t.ndim == 1:
                t = t[:, None]
            v = x + (y - x) * t
        elif op == "saturate":
            v = np.clip(ins[""], 0, 1)
        elif op == "oneminus":
            v = 1.0 - np.asarray(ins[""])
        elif op == "clamp":
            v = np.clip(ins[""], ins["Min"], ins["Max"])
        elif op == "pow":
            v = np.power(np.maximum(ins["Base"], 0), ins["Exponent"])
        elif op == "dot":
            x, y = bc(ins["A"], ins["B"])
            v = (x * y).sum(-1)
        elif op == "append":
            parts = []
            for k in ("A", "B"):
                p = np.asarray(ins[k], float)
                parts.append(p if p.ndim == 2 else (np.tile(p, (U.size, 1)) if p.ndim == 1 and p.size in (2, 3) and p.size != U.size
                                                    else (p[:, None] if p.ndim == 1 else np.full((U.size, 1), float(p)))))
            v = np.concatenate(parts, 1)
        elif op == "normalize":
            x = as3(ins[""]); v = x / np.linalg.norm(x, axis=1, keepdims=True)
        elif op == "abs":
            v = np.abs(ins[""])
        elif op == "custom":
            v = CUSTOM[a["code"]](ins)
        elif op == "call":
            f = fns[a["function"]]
            v = evaluate(f["nodes"], member, fn_inputs=[ins[i["name"]] for i in f["inputs"]])
        elif op == "fn_input":
            v = fn_inputs[a["index"]]
        elif op == "fn_output":
            vals.setdefault("__out__", {})[a["name"]] = ins[""]
            v = ins[""]
        else:
            raise NotImplementedError(op)
        vals[n["id"]] = v
    if fn_inputs is not None:
        return vals.get("__out__", {})
    return vals, get


# ---------------------------------------------------------------- Cycles reference
scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.samples = 1
scene.cycles.device = "CPU"


def bake_input(mat, socket_name):
    """Value arriving at the Principled input, baked through an Emission shader."""
    obj = next(o for o in bpy.data.objects if o.type == "MESH" and o.active_material == mat)
    m2 = mat.copy()
    nt = m2.node_tree
    p = next(n for n in nt.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled")
    out = next(n for n in nt.nodes if n.bl_idname == "ShaderNodeOutputMaterial")
    em = nt.nodes.new("ShaderNodeEmission")
    for ao in [n for n in nt.nodes if n.bl_idname == "ShaderNodeAmbientOcclusion"]:
        # live AO has no Unreal counterpart: compare with a fully lit AO (Color passes through, AO = 1)
        src = ao.inputs["Color"].links[0].from_socket if ao.inputs["Color"].is_linked else None
        for l in list(ao.outputs["Color"].links):
            to = l.to_socket
            nt.links.remove(l)
            if src is not None:
                nt.links.new(src, to)
        for l in list(ao.outputs["AO"].links):
            to = l.to_socket
            nt.links.remove(l)
            to.default_value = 1.0
    sock = p.inputs[socket_name]
    if sock.is_linked:
        nt.links.new(sock.links[0].from_socket, em.inputs["Color"])
    else:
        dv = sock.default_value
        em.inputs["Color"].default_value = tuple(dv) if hasattr(dv, "__len__") else (dv, dv, dv, 1)
    nt.links.new(em.outputs[0], out.inputs["Surface"])
    img = bpy.data.images.new("bake", RES, RES, float_buffer=True)
    tn = nt.nodes.new("ShaderNodeTexImage"); tn.image = img
    nt.nodes.active = tn
    old = obj.active_material
    obj.active_material = m2
    for o in bpy.data.objects:
        o.select_set(False)
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    bpy.ops.object.bake(type="EMIT")
    px = np.empty(RES * RES * 4, np.float32); img.pixels.foreach_get(px)
    obj.active_material = old
    bpy.data.materials.remove(m2)
    bpy.data.images.remove(img)
    return px.reshape(-1, 4)[:, :3]


CHECK = [("sm0001_Mat", "Base Color", "BaseColor"), ("sm0001_Mat", "Roughness", "Roughness"),
         ("sm0001_Mat", "Metallic", "Metallic"), ("sm0001_Mat", "Alpha", "OpacityMask"),
         ("sm0004_Mat", "Base Color", "BaseColor"),
         ("sm0143_LampStand01A_B", "Base Color", "BaseColor"),
         ("Light01_ON_TH", "Emission Color", "EmissiveColor"), ("Light01_ON_TH", "Base Color", "BaseColor"),
         ("Light01_ON_TH", "Roughness", "Roughness"),
         ("grass", "Alpha", "Opacity"), ("grass", "Roughness", "Roughness"),
         ("worn_metal_1", "Base Color", "BaseColor"), ("worn_metal_0", "Metallic", "Metallic")]
worst = 0.0
for mat_name, sock, prop in CHECK:
    member = mems[mat_name]
    fam = fams[member["family"]]
    vals, get = evaluate(fam["nodes"], member)
    ours = as3(get(fam["outputs"][prop]))
    if prop == "EmissiveColor":
        ours = ours / 2.0                              # strength 2 is folded into the emissive output
    ref = bake_input(bpy.data.materials[mat_name], sock)
    if ref.shape[1] == 3 and np.asarray(get(fam["outputs"][prop])).ndim == 1:
        ref = ref[:, :1].repeat(3, 1)
    err = float(np.abs(ours - ref).max())
    mean = float(np.abs(ours - ref).mean())
    worst = max(worst, err)
    worst_mean = max(globals().get("worst_mean", 0.0), mean)
    globals()["worst_mean"] = worst_mean
    print(f"{mat_name:24} {sock:15} -> {prop:13} max diff {err:.5f}  mean {mean:.5f}")
print("worst:", worst, "worst mean:", worst_mean)
# 8-bit textures sampled at texel centres: Blender's sRGB decode and filtering differ by about one step
assert worst < 0.015 and worst_mean < 0.002, (worst, worst_mean)
print("OK")

# the Unreal side's fallback (function inlined into the material) must compute the same thing
import json, os
if os.path.exists("/tmp/exp/flat.json"):
    d = json.load(open("/tmp/exp/flat.json"))
    member = mems["worn_metal_1"]
    _, get1 = evaluate(d["fam"]["nodes"], member)
    _, get2 = evaluate(d["flat"], member)
    diffs = [float(np.abs(as3(get1(d["fam"]["outputs"][k])) - as3(get2(d["flat_out"][k]))).max()) for k in d["fam"]["outputs"]]
    print("inlined function vs Material Function: max diff", max(diffs))
    assert max(diffs) < 1e-9
    print("OK inline")

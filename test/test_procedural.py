"""Procedural textures: does the HLSL that goes into Unreal compute what Cycles computes?

For each case a material with one texture node (Vector left empty, so Blender uses Generated
coordinates) is baked by Cycles. The same material goes through the translator; the resulting
graph is evaluated here with the Custom nodes run as real HLSL on the CPU (slangpy), fed with the
Generated coordinates Cycles baked for the same texels."""
import sys

import bpy
import numpy as np

sys.path.insert(0, "/home/claude/bridge/blender")
sys.path.insert(0, "/home/claude/bridge/test")
from unreal_bridge import graph as G  # noqa: E402
import slang_run as S  # noqa: E402
import dxc_check  # noqa: E402

RES = 48

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.samples = 1
scene.cycles.device = "CPU"
scene.render.bake.margin = 0

bpy.ops.mesh.primitive_plane_add(size=2.0)
plane = bpy.context.active_object
# a little depth so Generated z isn't constant
plane.data.vertices[0].co.z = -0.4
plane.data.vertices[3].co.z = 0.6
plane.data.update()

img = bpy.data.images.new("bake", RES, RES, float_buffer=True, alpha=False)
img.colorspace_settings.name = "Non-Color"


def bake(mat):
    plane.data.materials.clear()
    plane.data.materials.append(mat)
    nt = mat.node_tree
    t = nt.nodes.new("ShaderNodeTexImage")
    t.image = img
    nt.nodes.active = t
    for o in bpy.context.view_layer.objects:
        o.select_set(o == plane)
    bpy.context.view_layer.objects.active = plane
    bpy.ops.object.bake(type="EMIT")
    nt.nodes.remove(t)
    px = np.array(img.pixels[:]).reshape(RES * RES, 4)[:, :3]
    return px


def emission_material(name, build):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    em = nt.nodes.new("ShaderNodeEmission")
    nt.links.new(em.outputs[0], out.inputs[0])
    sock = build(nt)
    nt.links.new(sock, em.inputs["Color"])
    return mat


# Generated coordinates and world positions of every texel, from Cycles itself
GEN = bake(emission_material("gen", lambda nt: nt.nodes.new("ShaderNodeTexCoord").outputs["Generated"]))
plane.location = (0.3, 0.2, 0.1)
POS = bake(emission_material("pos", lambda nt: nt.nodes.new("ShaderNodeNewGeometry").outputs["Position"]))


def evaluate(nodes, outputs, member):
    vals = {}

    def get(ref):
        v = vals[ref[0]]
        return v[ref[1]] if isinstance(v, dict) else v

    n_px = GEN.shape[0]
    for n in nodes:
        op, a = n["op"], n["args"]
        ins = {k: get(r) for k, r in n["in"].items()}
        if op == "const":
            v = np.asarray(a["value"], float)
        elif op == "scalar_param":
            v = np.asarray(member["scalars"].get(a["name"], a["default"]), float)
        elif op == "vector_param":
            v = np.asarray(member["vectors"].get(a["name"], a["default"])[:3], float)
        elif op == "local_position":    # Unreal mesh space, matching the bounds below
            v = np.stack([GEN[:, 0], 1.0 - GEN[:, 1], GEN[:, 2]], 1)
        elif op == "world_position":    # Unreal world space: cm, Y flipped
            v = POS * np.array([100.0, -100.0, 100.0])
        elif op == "local_bounds":
            v = {"Min": np.zeros(3), "Max": np.ones(3)}
        elif op == "custom":
            v = S.run(a["code"], [(k, ins[k]) for k in a["inputs"]], a["dim"])
            v = v[:, 0] if a["dim"] == 1 else v
        elif op == "mul":
            v = np.asarray(ins["A"], float) * np.asarray(ins["B"], float)
        elif op == "add":
            v = np.asarray(ins["A"], float) + np.asarray(ins["B"], float)
        elif op == "mask":
            x = np.asarray(ins[""], float)
            idx = ["rgba".index(c) for c in a["channels"]]
            v = x[:, idx[0]] if len(idx) == 1 else x[:, idx]
        else:
            raise NotImplementedError(op)
        vals[n["id"]] = v
    e = np.asarray(get(outputs["EmissiveColor"]), float)
    if e.ndim == 1:
        e = np.repeat(e.reshape(-1, 1) if e.size == n_px else np.full((n_px, 1), float(e)), 3, 1)
    return np.broadcast_to(e, (n_px, 3))


class Names:
    def __init__(s): s.used = set()
    def make(s, prefix, raw):
        n = prefix + raw; k = 2
        while n in s.used: n = f"{prefix}{raw}_{k}"; k += 1
        s.used.add(n); return n


class Rep:
    def warn(s, m): print("WARN", m)


def case(label, bl_idname, out="Fac", props=None, inputs=None):
    def build(nt):
        node = nt.nodes.new(bl_idname)
        for k, v in (props or {}).items():
            setattr(node, k, v)
        for k, v in (inputs or {}).items():
            node.inputs[k].default_value = v
        return node.outputs[out]
    return label, build


CASES = [
    case("noise 3D fbm", "ShaderNodeTexNoise"),
    case("noise 3D fbm colour", "ShaderNodeTexNoise", "Color", inputs={"Detail": 3.5, "Distortion": 0.7}),
    case("noise 2D", "ShaderNodeTexNoise", props={"noise_dimensions": "2D"}, inputs={"Scale": 8.0}),
    case("noise 4D", "ShaderNodeTexNoise", props={"noise_dimensions": "4D"}, inputs={"W": 0.37}),
    case("noise 1D", "ShaderNodeTexNoise", props={"noise_dimensions": "1D"}, inputs={"W": 1.7}),
    case("noise not normalized", "ShaderNodeTexNoise", props={"normalize": False}, inputs={"Detail": 4.0}),
    case("noise ridged", "ShaderNodeTexNoise", props={"noise_type": "RIDGED_MULTIFRACTAL"}),
    case("noise hybrid", "ShaderNodeTexNoise", props={"noise_type": "HYBRID_MULTIFRACTAL"}),
    case("noise hetero", "ShaderNodeTexNoise", props={"noise_type": "HETERO_TERRAIN"}),
    case("noise multifractal", "ShaderNodeTexNoise", props={"noise_type": "MULTIFRACTAL"}),
    case("voronoi F1", "ShaderNodeTexVoronoi", "Distance"),
    case("voronoi colour", "ShaderNodeTexVoronoi", "Color", inputs={"Scale": 7.0}),
    case("voronoi F2 manhattan", "ShaderNodeTexVoronoi", "Distance", props={"feature": "F2", "distance": "MANHATTAN"}),
    case("voronoi smooth F1", "ShaderNodeTexVoronoi", "Distance", props={"feature": "SMOOTH_F1"}),
    case("voronoi edge", "ShaderNodeTexVoronoi", "Distance", props={"feature": "DISTANCE_TO_EDGE"}),
    case("voronoi 2D chebychev", "ShaderNodeTexVoronoi", "Distance", props={"voronoi_dimensions": "2D", "distance": "CHEBYCHEV"}),
    case("voronoi minkowski fractal", "ShaderNodeTexVoronoi", "Distance",
         props={"distance": "MINKOWSKI", "normalize": True}, inputs={"Exponent": 1.5, "Detail": 2.0}),
    case("voronoi radius", "ShaderNodeTexVoronoi", "Radius", props={"feature": "N_SPHERE_RADIUS"}),
    case("wave bands", "ShaderNodeTexWave"),
    case("wave rings saw distorted", "ShaderNodeTexWave", props={"wave_type": "RINGS", "rings_direction": "SPHERICAL",
                                                                 "wave_profile": "SAW"},
         inputs={"Distortion": 4.0, "Detail": 2.0}),
    case("wave tri diagonal", "ShaderNodeTexWave", props={"bands_direction": "DIAGONAL", "wave_profile": "TRI"}),
    case("checker", "ShaderNodeTexChecker", "Color", inputs={"Scale": 4.0}),
    case("gradient linear", "ShaderNodeTexGradient"),
    case("gradient easing", "ShaderNodeTexGradient", props={"gradient_type": "EASING"}),
    case("gradient radial", "ShaderNodeTexGradient", props={"gradient_type": "RADIAL"}),
    case("gradient sphere", "ShaderNodeTexGradient", props={"gradient_type": "QUADRATIC_SPHERE"}),
    case("magic", "ShaderNodeTexMagic", "Color", props={"turbulence_depth": 3}),
    case("brick", "ShaderNodeTexBrick", "Color"),
    case("white noise", "ShaderNodeTexWhiteNoise", "Color"),
]

worst, fails = 0.0, []
for label, build in CASES:
    mat = emission_material(label, build)
    ref = bake(mat)
    fams, fns, mems, failed = G.build_families([mat], lambda m: ["UVMap"], Names(), Rep())
    if failed:
        fails.append(f"{label}: fell back ({failed})")
        print(f"{label:28s} FELL BACK {failed}")
        continue
    member = mems[mat.name]
    fam = fams[member["family"]]
    for n in fam["nodes"]:
        if n["op"] == "custom":
            dims = dict(zip(n["args"]["inputs"], n["args"]["sizes"]))
            dxc_check.check(n["args"]["code"], dims, n["args"]["dim"])
    got = evaluate(fam["nodes"], fam["outputs"], member)
    if label.startswith("white noise"):
        # hashes the exact float bits of the position: the cm/m round trip can't stay bit-exact,
        # so check it is the same kind of noise (uniform 0..1, uncorrelated channels)
        ok = abs(got.mean() - 0.5) < 0.03 and abs(got.std() - 0.2887) < 0.02 and \
            abs(np.corrcoef(got[:, 0], got[:, 1])[0, 1]) < 0.1
        print(f"{label:28s} mean {got.mean():.3f} std {got.std():.3f} (Cycles {ref.mean():.3f} / {ref.std():.3f})"
              f"  {'OK' if ok else 'MISMATCH'}")
        if not ok:
            fails.append(label)
        continue
    d = np.abs(got - ref).max(1)
    # discontinuous patterns (cells, checks, bricks) can flip on a texel that sits on an edge
    p99, mean = np.percentile(d, 99), d.mean()
    ok = mean < 2e-3 and p99 < 2e-2
    print(f"{label:28s} mean {mean:.5f}  p99 {p99:.5f}  max {d.max():.4f}  {'OK' if ok else 'MISMATCH'}")
    if not ok:
        fails.append(label)
    worst = max(worst, mean)

assert not fails, fails
print(f"OK: {len(CASES)} procedural textures match Cycles (worst mean difference {worst:.5f})")

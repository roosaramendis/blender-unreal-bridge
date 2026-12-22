"""Unreal side, in a fake Unreal: base materials + Material Functions from the exported graphs,
instances with the right parent / parameters, unchanged bases skipped on re-import, and the
function-inlining fallback computing the same thing."""
import json, sys, types, glob
from unittest.mock import MagicMock

PINS_IN = {
    "MaterialExpressionAdd": ["A", "B"], "MaterialExpressionSubtract": ["A", "B"],
    "MaterialExpressionMultiply": ["A", "B"], "MaterialExpressionDivide": ["A", "B"],
    "MaterialExpressionMin": ["A", "B"], "MaterialExpressionMax": ["A", "B"],
    "MaterialExpressionDotProduct": ["A", "B"], "MaterialExpressionAppendVector": ["A", "B"],
    "MaterialExpressionLinearInterpolate": ["A", "B", "Alpha"], "MaterialExpressionClamp": ["", "Min", "Max"],
    "MaterialExpressionSaturate": [""], "MaterialExpressionOneMinus": [""], "MaterialExpressionAbs": [""],
    "MaterialExpressionFloor": [""], "MaterialExpressionCeil": [""], "MaterialExpressionNormalize": [""],
    "MaterialExpressionComponentMask": [""], "MaterialExpressionTextureSampleParameter2D": ["UVs"],
    "MaterialExpressionFunctionOutput": [""], "MaterialExpressionTransform": [""],
}
PINS_OUT = {"MaterialExpressionTextureSampleParameter2D": ["", "RGB", "R", "G", "B", "A", "RGBA"],
            "MaterialExpressionVertexColor": ["", "R", "G", "B", "A"],
            "MaterialExpressionObjectLocalBounds": ["Half Extents", "Full Extents", "Min", "Max"]}

u = types.ModuleType("unreal")
sys.modules["unreal"] = u


class Expr:
    def __init__(self, cls, owner):
        self.cls, self.owner, self.p = cls, owner, {}
    def set_editor_property(self, k, v):
        self.p[k] = v
    def get_editor_property(self, k):
        return self.p.get(k)
    def pins_in(self):
        if self.cls == "MaterialExpressionCustom":
            return [i.get_editor_property("input_name") for i in self.p.get("inputs", [])]
        if self.cls == "MaterialExpressionMaterialFunctionCall":
            fn = self.p.get("material_function")
            return [e.p["input_name"] for e in fn.exprs if e.cls == "MaterialExpressionFunctionInput"] if fn else []
        return PINS_IN.get(self.cls, [])
    def pins_out(self):
        if self.cls == "MaterialExpressionMaterialFunctionCall":
            fn = self.p["material_function"]
            return [e.p["output_name"] for e in fn.exprs if e.cls == "MaterialExpressionFunctionOutput"]
        return PINS_OUT.get(self.cls, [""])


class Asset:
    def __init__(self, path, kind):
        self.path, self.kind, self.exprs, self.p, self.props = path, kind, [], {}, {}
        self.compiles = 0
    def get_path_name(self):
        return self.path + "." + self.path.split("/")[-1]
    def set_editor_property(self, k, v):
        self.p[k] = v
    def get_editor_property(self, k):
        return self.p.get(k)


for cls in set(PINS_IN) | {"MaterialExpressionCustom", "MaterialExpressionMaterialFunctionCall",
                           "MaterialExpressionFunctionInput", "MaterialExpressionConstant",
                           "MaterialExpressionConstant3Vector", "MaterialExpressionScalarParameter",
                           "MaterialExpressionVectorParameter", "MaterialExpressionTextureCoordinate",
                           "MaterialExpressionVertexColor", "MaterialExpressionLocalPosition",
                           "MaterialExpressionObjectLocalBounds", "MaterialExpressionWorldPosition",
                           "MaterialExpressionVertexNormalWS"}:
    setattr(u, cls, cls)
store, meta, wires, props_wired = {}, {}, [], []


class AT:
    def create_asset(self, name, folder, cls, factory):
        a = Asset(f"{folder}/{name}", cls); store[a.path] = a; return a
u.AssetToolsHelpers = types.SimpleNamespace(get_asset_tools=lambda: AT())
u.Material, u.MaterialFunction = "Material", "MaterialFunction"
u.MaterialFactoryNew = u.MaterialFunctionFactoryNew = lambda: None
u.MaterialInstanceConstant, u.MaterialInstanceConstantFactoryNew = "MI", (lambda: None)
EAL = types.SimpleNamespace(
    load_asset=lambda p: store.get(p.split(".")[0]), does_asset_exist=lambda p: p.split(".")[0] in store,
    get_metadata_tag=lambda a, t: meta.get((id(a), t), ""), set_metadata_tag=lambda a, t, v: meta.__setitem__((id(a), t), v),
    save_loaded_asset=lambda *a: True)
u.EditorAssetLibrary = EAL


def new_expr(owner, cls, x, y):
    e = Expr(cls, owner); owner.exprs.append(e); return e


def connect(src, out, dst, pin):
    if src.owner is not dst.owner or pin not in dst.pins_in() or (out or "") not in src.pins_out():
        return False
    wires.append((src, out, dst, pin)); return True


def connect_prop(src, out, prop):
    if (out or "") not in src.pins_out():
        return False
    props_wired.append((src.owner, prop, src, out)); return True


u.MaterialEditingLibrary = types.SimpleNamespace(
    create_material_expression=new_expr, create_material_expression_in_function=new_expr,
    connect_material_expressions=connect, connect_material_property=connect_prop,
    delete_all_material_expressions=lambda a: a.exprs.clear(),
    delete_all_material_expressions_in_function=lambda a: a.exprs.clear(),
    layout_material_expressions=lambda a: None, layout_material_function_expressions=lambda a: None,
    update_material_function=lambda a: None, recompile_material=lambda a: setattr(a, "compiles", a.compiles + 1))
u.LinearColor = lambda *c: tuple(c)
class EditorOnlyStruct:
    """Like Unreal's Python for structs whose fields are editor-only (FCustomInput): the
    constructor takes no arguments, fields go through set_editor_property."""
    FIELDS = ()
    def __init__(self, *args, **kw):
        if args or kw:
            raise TypeError(f"call() takes at most 0 arguments ({len(args) + len(kw)} given)")
        self.p = {}
    def set_editor_property(self, k, v):
        if k not in self.FIELDS:
            raise AttributeError(f"no editor property '{k}'")
        self.p[k] = v
    def get_editor_property(self, k):
        return self.p.get(k)


class CustomInput(EditorOnlyStruct):
    FIELDS = ("input_name", "input")


u.CustomInput = CustomInput
u.CustomMaterialOutputType = types.SimpleNamespace(CMOT_FLOAT1=1, CMOT_FLOAT2=2, CMOT_FLOAT3=3)
u.MaterialSamplerType = types.SimpleNamespace(SAMPLERTYPE_COLOR="color", SAMPLERTYPE_LINEAR_COLOR="linear")
u.FunctionInputType = types.SimpleNamespace(FUNCTION_INPUT_SCALAR="scalar", FUNCTION_INPUT_VECTOR3="vec3")
u.TranslucencyLightingMode = types.SimpleNamespace(TLM_SURFACE_PER_PIXEL_LIGHTING="per_pixel")
u.BlendMode = types.SimpleNamespace(BLEND_OPAQUE="opaque", BLEND_MASKED="masked", BLEND_TRANSLUCENT="translucent")
u.MaterialProperty = types.SimpleNamespace(**{k: k for k in ("MP_BASE_COLOR", "MP_METALLIC", "MP_SPECULAR",
                                                              "MP_ROUGHNESS", "MP_EMISSIVE_COLOR", "MP_NORMAL",
                                                              "MP_OPACITY", "MP_OPACITY_MASK")})
for n in ("log", "log_warning", "log_error"):
    setattr(u, n, lambda *a: None)
sys.path.insert(0, "/home/claude/bridge/unreal/BlenderBridge/Content/Python")
import blender_bridge.masters as masters
masters.ensure_linear_white = lambda log: Asset("/Game/BlenderBridge/T_BB_LinearWhite", "tex")
from blender_bridge import graphs
from blender_bridge.util import Log

path = sorted(glob.glob("/tmp/exp/trailer_rebuild_as_is/manifest.json"))[0]
man = json.load(open(path))
tex_assets = {k: (Asset(f"{man['unreal_root']}/Textures/{v['asset_name']}", "tex"), "x") for k, v in man["textures"].items()}
log = Log()
bases = graphs.build_families(man, tex_assets, log)
fams = man["graphs"]["families"]
print("built:", sorted(b.path.split("/")[-1] for b in bases.values()), "| warnings:", log.warnings, "| notes:", log.notes)
assert len(bases) == len(fams) and not log.warnings
for fid, fam in fams.items():
    mat = bases[fid]
    want_edges = sum(len(n["in"]) for n in fam["nodes"])
    got_edges = sum(1 for w in wires if w[2].owner is mat)
    outs = {p for o, p, _, _ in props_wired if o is mat}
    assert len(mat.exprs) == len(fam["nodes"]) and got_edges == want_edges, (fam["name"], len(mat.exprs), got_edges, want_edges)
    assert outs == {graphs.OUTPUTS[k] for k in fam["outputs"]}, (outs, fam["outputs"])
    assert mat.p["blend_mode"] == fam["blend_mode"]
    tex_defaults = {e.p["parameter_name"]: e.p["texture"].path.split("/")[-1] for e in mat.exprs
                    if e.cls == "MaterialExpressionTextureSampleParameter2D"}
    print(f"  {fam['name']:34} {fam['blend_mode']:11} exprs {len(mat.exprs):3} wires {got_edges:3} outputs {sorted(fam['outputs'])} "
          f"textures {tex_defaults}")
fn = store[f"{man['unreal_root']}/Materials/Functions/MF_WearMask"]
print("function MF_WearMask:", [e.cls.replace("MaterialExpression", "") for e in fn.exprs])
call = next(e for b in bases.values() for e in b.exprs if e.cls == "MaterialExpressionMaterialFunctionCall")
assert call.p["material_function"] is fn

# re-import: nothing changed, nothing rebuilt
before = {fid: (len(b.exprs), b.compiles) for fid, b in bases.items()}
bases2 = graphs.build_families(man, tex_assets, Log())
assert all((len(bases2[f].exprs), bases2[f].compiles) == before[f] for f in before)
print("re-import with no changes: no base material rebuilt or recompiled")

# instances: parent + parameters
key, entry = next((k, e) for k, e in man["materials"].items() if e.get("graph") and e["name"] == "sm0003_Mat")
textures = {k: (a.path, c) for k, (a, c) in tex_assets.items()}
p = graphs.instance_params(entry, textures, graphs.base_path(man, entry["graph"]["family"]))
print("instance params of", entry["asset_name"], json.dumps(p)[:300])
assert p["parent"].endswith("M_sm0000_Mat_Base") and p["T:BaseMetalMap"].endswith("sm0003_ALBM")

# fallback: a function that can't be used is inlined, and computes the same thing
fam = next(f for f in fams.values() if f["functions"])
flat, flat_out = graphs.expand_calls(fam["nodes"], man["graphs"]["functions"], fam["outputs"])
assert not any(n["op"] in ("call", "fn_input", "fn_output") for n in flat)
print("inlined", fam["name"], ":", len(fam["nodes"]), "->", len(flat), "nodes")
json.dump({"fam": fam, "flat": flat, "flat_out": flat_out}, open("/tmp/exp/flat.json", "w"))
# and a base material built with the function inlined (as when the function can't be made)
mat = AT().create_asset("M_flat_test", "/Game/T", "Material", None)
graphs._build_material(mat, fam, flat, flat_out, {}, {}, Log())
assert len(mat.exprs) == len(flat) and {p for o, p, _, _ in props_wired if o is mat} == {graphs.OUTPUTS[k] for k in flat_out}
print("OK")

# ---- the importer's material step: every graph material becomes an instance of its base
class FakeMI(Asset):
    def __init__(self, path):
        super().__init__(path, "MI"); self.params = {}; self.parent = None
        self.p["base_property_overrides"] = types.SimpleNamespace(set_editor_property=lambda *a: None, get_editor_property=lambda *a: False)
def ca(name, folder, cls, factory, _orig=AT.create_asset):
    if cls == "MI":
        a = FakeMI(f"{folder}/{name}"); store[a.path] = a; return a
    return _orig(AT(), name, folder, cls, factory)
AT.create_asset = lambda self, *a: ca(*a)
mel = u.MaterialEditingLibrary
mel.clear_all_material_instance_parameters = lambda mi: mi.params.clear()
mel.set_material_instance_parent = lambda mi, p: setattr(mi, "parent", p)
mel.set_material_instance_scalar_parameter_value = lambda mi, n, v: mi.params.__setitem__("S:" + n, v)
mel.set_material_instance_vector_parameter_value = lambda mi, n, v: mi.params.__setitem__("V:" + n, v)
mel.set_material_instance_texture_parameter_value = lambda mi, n, v: mi.params.__setitem__("T:" + n, v)
mel.update_material_instance = lambda mi: None
for n in ("ScopedSlowTask", "Vector", "Rotator", "Transform", "StaticMesh", "Texture2D", "AssetImportTask"):
    setattr(u, n, MagicMock())
u.__getattr__ = lambda name: MagicMock(name=name)
import blender_bridge.importer as importer
masters.ensure_master = lambda kind, log: store.setdefault("/Game/BlenderBridge/Masters/M_BB_" + kind, Asset("/Game/BlenderBridge/Masters/M_BB_" + kind, "M"))
task = types.SimpleNamespace(enter_progress_frame=lambda *a: None)
log = Log()
mats = importer._build_materials(man, man["unreal_root"] + "/Materials", tex_assets, log, task, None, bases)
graph_keys = [k for k, e in man["materials"].items() if e.get("graph")]
for k in graph_keys:
    mi, entry = mats[k], man["materials"][k]
    assert mi.parent is bases[entry["graph"]["family"]], k
    assert all(("T:" + t) in mi.params for t in entry["graph"]["textures"]), (k, mi.params.keys())
plain = [k for k, e in man["materials"].items() if not e.get("graph")]
print("instances:", len(graph_keys), "on base materials,", len(plain), "on the old masters (fallback) | warnings:", log.warnings)
assert not log.warnings
print("OK importer")

# Notification pop-ups: off during the import, back to the old value after (even on errors),
# and left alone when the user already has them off or the engine lacks the setting.
cvars = {"Slate.bAllowNotifications": "1"}
cmds = []
def _exec(ctx, cmd):
    cmds.append(cmd); k, v = cmd.split(); cvars[k] = v
u.SystemLibrary = types.SimpleNamespace(get_console_variable_string_value=lambda k: cvars.get(k, ""),
                                        execute_console_command=_exec)
q = importer._Quiet(Log()); assert cvars["Slate.bAllowNotifications"] == "0"
try:
    try:
        raise RuntimeError("import blew up")
    finally:
        q.restore()
except RuntimeError:
    pass
assert cvars["Slate.bAllowNotifications"] == "1" and len(cmds) == 2, cmds
cvars["Slate.bAllowNotifications"] = "0"; cmds.clear()
importer._Quiet(Log()).restore(); assert not cmds and cvars["Slate.bAllowNotifications"] == "0"
del cvars["Slate.bAllowNotifications"]
importer._Quiet(Log()).restore(); assert not cmds
print("OK notifications off during import, restored after")

# Procedural textures + Bump (graph written by test_bump.py): every expression, wire and
# setting gets made, including the coordinate / transform expressions.
proc = json.load(open("/tmp/exp/proc_graphs.json"))
pman = {"unreal_root": "/Game/Proc", "graphs": {"families": proc["families"], "functions": proc["functions"]}}
plog = Log()
pbases = graphs.build_families(pman, {}, plog)
assert not plog.warnings, plog.warnings
for fid, fam in proc["families"].items():
    mat = pbases[fid]
    assert len(mat.exprs) == len(fam["nodes"])
    assert sum(1 for w in wires if w[2].owner is mat) == sum(len(n["in"]) for n in fam["nodes"])
    t = [e for e in mat.exprs if e.cls == "MaterialExpressionTransform"]
    assert {(str(e.p["transform_source_type"]), str(e.p["transform_type"])) for e in t} == {
        (str(u.MaterialVectorCoordTransformSource.TRANSFORMSOURCE_TANGENT), str(u.MaterialVectorCoordTransform.TRANSFORM_WORLD)),
        (str(u.MaterialVectorCoordTransformSource.TRANSFORMSOURCE_WORLD), str(u.MaterialVectorCoordTransform.TRANSFORM_TANGENT))} or len(t) == 1
    wp = next(e for e in mat.exprs if e.cls == "MaterialExpressionWorldPosition")
    assert "world_position_shader_offset" in wp.p
    kinds = sorted({e.cls.replace("MaterialExpression", "") for e in mat.exprs})
    print("procedural base material:", len(mat.exprs), "expressions:", kinds)
print("OK procedural + bump")

# Soft alpha (manifests written by test_alpha.py): blend mode, dither switch, lighting mode, right output pin
for soft in ("translucent", "dithered"):
    aman = json.load(open(f"/tmp/exp/alpha_rebuild_{soft}/manifest.json"))
    aman["unreal_root"] = "/Game/Alpha_" + soft
    alog = Log()
    ab = graphs.build_families(aman, {}, alog)
    assert not alog.warnings, alog.warnings
    seen = set()
    for fid, fam in aman["graphs"]["families"].items():
        p, kind = ab[fid].p, fam["blend_mode"]
        seen.add(kind)
        assert p["blend_mode"] == {"dithered": "masked"}.get(kind, kind), (fam["name"], p)
        assert p["dither_opacity_mask"] is (kind == "dithered")
        assert p.get("translucency_lighting_mode") == ("per_pixel" if kind == "translucent" else None)
        assert (p.get("opacity_mask_clip_value") == 0.5) == (kind in ("masked", "dithered"))
    assert seen == ({"opaque", "masked", "translucent"} | ({"dithered"} if soft == "dithered" else set())), seen
    # Convert mode: soft alpha feeds the texture into the master's alpha parameters
    cman = json.load(open(f"/tmp/exp/alpha_convert_{soft}/manifest.json"))
    key, e = next((k, e) for k, e in cman["materials"].items() if e["name"] == "smoke")
    look = importer.texture_lookup(cman, "/T")
    assert masters.master_path(e["blend_mode"]).endswith(f"M_BB_{soft.title()}_v{masters.VERSION}")
    for name, mask in (("smoke", [1, 0, 0, 0]), ("smoke_alpha_out", [0, 0, 0, 1])):
        key, e = next((k, e) for k, e in cman["materials"].items() if e["name"] == name)
        plog2 = Log()
        ps = importer.material_params(key, e, look, "master", plog2)
        assert ps["T:AlphaTex"] == look[e["channels"]["alpha"]["texture"]["image"]][0] and ps["S:Alpha"] == 1.0, ps
        assert ps["V:AlphaChannel"] == mask and not plog2.warnings, (ps, plog2.warnings)
print("OK soft alpha: translucent (lit per pixel) and dithered mask")

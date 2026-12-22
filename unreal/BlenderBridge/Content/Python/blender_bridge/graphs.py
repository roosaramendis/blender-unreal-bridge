"""Build the base materials and Material Functions described in manifest["graphs"].

Each family (Blender materials sharing one node setup) becomes one Material built from the
expression graph the Blender addon wrote; its Blender materials become Material Instances of it
(see importer._build_materials). A base material whose description hasn't changed since the last
import is left as it is, so re-imports don't recompile shaders for nothing."""
import hashlib
import json

import unreal

from . import masters
from .util import asset_tools, get_prop, load, set_prop

mel = unreal.MaterialEditingLibrary
TAG = "BlenderBridgeGraph"

CLASSES = {
    "const": None, "scalar_param": "MaterialExpressionScalarParameter",
    "vector_param": "MaterialExpressionVectorParameter",
    "texture": "MaterialExpressionTextureSampleParameter2D", "texcoord": "MaterialExpressionTextureCoordinate",
    "add": "MaterialExpressionAdd", "sub": "MaterialExpressionSubtract", "mul": "MaterialExpressionMultiply",
    "div": "MaterialExpressionDivide", "min": "MaterialExpressionMin", "max": "MaterialExpressionMax",
    "lerp": "MaterialExpressionLinearInterpolate", "saturate": "MaterialExpressionSaturate",
    "oneminus": "MaterialExpressionOneMinus", "clamp": "MaterialExpressionClamp",
    "dot": "MaterialExpressionDotProduct", "mask": "MaterialExpressionComponentMask",
    "append": "MaterialExpressionAppendVector", "normalize": "MaterialExpressionNormalize",
    "abs": "MaterialExpressionAbs", "floor": "MaterialExpressionFloor", "ceil": "MaterialExpressionCeil",
    "custom": "MaterialExpressionCustom", "vertex_color": "MaterialExpressionVertexColor",
    "call": "MaterialExpressionMaterialFunctionCall", "fn_input": "MaterialExpressionFunctionInput",
    "fn_output": "MaterialExpressionFunctionOutput", "pow": "MaterialExpressionCustom",
    "local_position": "MaterialExpressionLocalPosition", "local_bounds": "MaterialExpressionObjectLocalBounds",
    "world_position": "MaterialExpressionWorldPosition", "vertex_normal": "MaterialExpressionVertexNormalWS",
    "transform": "MaterialExpressionTransform",
}
# Output pins of multi-output expressions, Blender name -> Unreal pin name(s) to try
OUT_PINS = {"Min": ["Min", "Local Bounds Min", "Bounds Min", "LocalBoundsMin"],
            "Max": ["Max", "Local Bounds Max", "Bounds Max", "LocalBoundsMax"]}
# If no pin name of Object Local Bounds connects, read the bounds from the primitive data instead
BOUNDS_CODE = {"Min": "return GetPrimitiveData(Parameters).LocalObjectBoundsMin;",
               "Max": "return GetPrimitiveData(Parameters).LocalObjectBoundsMax;"}
_SPACES = {"tangent": ("TRANSFORMSOURCE_TANGENT", "TRANSFORM_TANGENT"),
           "world": ("TRANSFORMSOURCE_WORLD", "TRANSFORM_WORLD"),
           "local": ("TRANSFORMSOURCE_LOCAL", "TRANSFORM_LOCAL")}
OUTPUTS = {"BaseColor": "MP_BASE_COLOR", "Metallic": "MP_METALLIC", "Specular": "MP_SPECULAR",
           "Roughness": "MP_ROUGHNESS", "EmissiveColor": "MP_EMISSIVE_COLOR", "Normal": "MP_NORMAL",
           "Opacity": "MP_OPACITY", "OpacityMask": "MP_OPACITY_MASK"}
# Other spellings of an input, tried if the first doesn't connect
ALT_INPUTS = {"": ["", "Input", "VectorInput", "X"], "Exponent": ["Exp", "Exponent"]}


def _digest(obj):
    return hashlib.sha1(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def base_path(man, fid):
    fam = man["graphs"]["families"][fid]
    return f"{_root(man)}/Materials/Base/{fam['name']}"


def _root(man):
    return man["unreal_root"].rstrip("/")


def expand_calls(nodes, functions, outputs=None):
    """Copy of `nodes` with every function call replaced by the function's own nodes (used when a
    Material Function can't be made or used). Returns (nodes, outputs with their references moved)."""
    out, resolve = [], {}

    def ref(r):
        target = resolve[r[0]]
        return list(target[r[1]]) if isinstance(target, dict) else [target, r[1]]

    for n in nodes:
        fn = functions.get(n["args"].get("function")) if n["op"] == "call" else None
        if fn is None:
            resolve[n["id"]] = len(out)
            out.append(dict(n, id=len(out), **{"in": {k: ref(r) for k, r in n["in"].items()}}))
            continue
        local, results = {}, {}

        def here(r):
            t = local[r[0]]
            return list(t) if isinstance(t, list) else [t, r[1]]

        body, _ = expand_calls(fn["nodes"], functions)
        for b in body:
            if b["op"] == "fn_input":
                src = n["in"].get(fn["inputs"][b["args"]["index"]]["name"])
                if src is None:
                    local[b["id"]] = [len(out), ""]
                    out.append({"id": len(out), "op": "const", "in": {},
                                "args": {"value": 0.0 if b["args"]["dim"] == 1 else [0.0, 0.0, 0.0]}})
                else:
                    local[b["id"]] = ref(src)
            elif b["op"] == "fn_output":
                results[b["args"]["name"]] = here(b["in"][""])
            else:
                local[b["id"]] = len(out)
                out.append(dict(b, id=len(out), **{"in": {k: here(r) for k, r in b["in"].items()}}))
        resolve[n["id"]] = results
    return out, {k: ref(r) for k, r in (outputs or {}).items()}


class _Builder:
    """Creates expressions in a Material or Material Function and wires them."""

    def __init__(self, owner, is_function, textures, functions, log, label):
        self.owner, self.is_function = owner, is_function
        self.textures, self.functions, self.log, self.label = textures, functions, log, label
        self.exprs = {}
        self.ok = True

    def _new(self, cls_name, x, y):
        cls = getattr(unreal, cls_name)
        if self.is_function:
            return mel.create_material_expression_in_function(self.owner, cls, x, y)
        return mel.create_material_expression(self.owner, cls, x, y)

    def build(self, nodes):
        for i, n in enumerate(nodes):
            try:
                self.exprs[n["id"]] = self._create(n, -400 - 30 * i, 40 * i)
            except Exception as exc:
                raise RuntimeError(f"'{n['op']}' node: {exc}") from exc
        ops = {n["id"]: n["op"] for n in nodes}
        for n in nodes:
            target = self.exprs[n["id"]]
            for pin, ref in n["in"].items():
                src = self.exprs[ref[0]]
                if ops[ref[0]] == "local_bounds" and ref[1] in BOUNDS_CODE:
                    if self._try(src, ref[1], target, pin):
                        continue
                    src = self._bounds_fallback(ref[1])
                    self.connect(src, "", target, pin, n)
                    continue
                self.connect(src, ref[1], target, pin, n)

    def _try(self, src, out, dst, pin):
        for o in OUT_PINS.get(out, [out or ""]):
            for name in ALT_INPUTS.get(pin, [pin]):
                if mel.connect_material_expressions(src, o, dst, name):
                    return True
        return False

    def _bounds_fallback(self, which):
        key = "__bounds_" + which
        if key not in self.exprs:
            e = self._new("MaterialExpressionCustom", -900, 0)
            self._custom(e, BOUNDS_CODE[which], [], 3)
            self.exprs[key] = e
        return self.exprs[key]

    def connect(self, src, out, dst, pin, node):
        if self._try(src, out, dst, pin):
            return True
        self.ok = False
        self.log.warn(f"{self.label}: could not connect '{node['op']}' input '{pin}'")
        return False

    def _create(self, n, x, y):
        op, a = n["op"], n["args"]
        if op == "const":
            v = a["value"]
            if isinstance(v, list):
                e = self._new("MaterialExpressionConstant3Vector", x, y)
                set_prop(e, "constant", unreal.LinearColor(float(v[0]), float(v[1]), float(v[2]), 1.0))
            else:
                e = self._new("MaterialExpressionConstant", x, y)
                set_prop(e, "r", float(v))
            return e
        if op == "pow":
            e = self._new("MaterialExpressionCustom", x, y)
            self._custom(e, "return pow(max(Base, 0), Exponent);", ["Base", "Exponent"], a.get("dim", 3))
            return e
        cls = CLASSES.get(op)
        if cls is None:
            raise ValueError(f"unknown graph operation '{op}'")
        e = self._new(cls, x, y)
        if op == "scalar_param":
            set_prop(e, "parameter_name", a["name"])
            set_prop(e, "default_value", float(a["default"]))
        elif op == "vector_param":
            d = list(a["default"]) + [1.0] * (4 - len(a["default"]))
            set_prop(e, "parameter_name", a["name"])
            set_prop(e, "default_value", unreal.LinearColor(*[float(c) for c in d[:4]]))
        elif op == "texture":
            set_prop(e, "parameter_name", a["param"])
            linear = a["sampler"] == "linear"
            set_prop(e, "sampler_type", unreal.MaterialSamplerType.SAMPLERTYPE_LINEAR_COLOR if linear
                     else unreal.MaterialSamplerType.SAMPLERTYPE_COLOR)
            tex = self.textures.get(a["param"])
            if tex is None:
                tex = masters.ensure_linear_white(self.log) if linear else \
                    load("/Engine/EngineResources/DefaultTexture")
            if tex is not None:
                set_prop(e, "texture", tex)
        elif op == "texcoord":
            set_prop(e, "coordinate_index", int(a.get("index", 0)))
        elif op == "mask":
            for c in "rgba":
                set_prop(e, c, c in a["channels"])
        elif op == "custom":
            self._custom(e, a["code"], a["inputs"], a.get("dim", 3))
        elif op == "call":
            fn = self.functions.get(a["function"])
            if fn is None or not set_prop(e, "material_function", fn):
                self.ok = False
                self.log.warn(f"{self.label}: could not use Material Function {a['function']}")
        elif op == "fn_input":
            set_prop(e, "input_name", a["name"])
            kind = unreal.FunctionInputType.FUNCTION_INPUT_SCALAR if a["dim"] == 1 else \
                unreal.FunctionInputType.FUNCTION_INPUT_VECTOR3
            set_prop(e, "input_type", kind)
            set_prop(e, "sort_priority", int(a["index"]))
        elif op == "fn_output":
            set_prop(e, "output_name", a["name"])
            set_prop(e, "sort_priority", int(a["index"]))
        elif op == "world_position":
            # camera-relative keeps full float precision for the bump derivatives
            names = ["WPT_CAMERA_RELATIVE", "WPT_CAMERA_RELATIVE_WORLD_POSITION"] \
                if a.get("space") == "camera_relative" else ["WPT_DEFAULT"]
            for name in names:
                v = getattr(unreal.WorldPositionIncludedOffsets, name, None)
                if v is not None and set_prop(e, "world_position_shader_offset", v):
                    break
        elif op == "transform":
            src = getattr(unreal.MaterialVectorCoordTransformSource, _SPACES[a["from"]][0])
            dst = getattr(unreal.MaterialVectorCoordTransform, _SPACES[a["to"]][1])
            set_prop(e, "transform_source_type", src)
            set_prop(e, "transform_type", dst)
        return e

    @staticmethod
    def _custom(e, code, inputs, dim):
        set_prop(e, "code", code)
        out = {1: "CMOT_FLOAT1", 2: "CMOT_FLOAT2", 3: "CMOT_FLOAT3", 4: "CMOT_FLOAT4"}.get(dim, "CMOT_FLOAT3")
        set_prop(e, "output_type", getattr(unreal.CustomMaterialOutputType, out))
        set_prop(e, "description", "Blender")
        # FCustomInput's fields are editor-only, so Unreal's Python won't take them in the
        # constructor: make an empty one and set the name afterwards.
        pins = []
        for n in inputs:
            ci = unreal.CustomInput()
            ci.set_editor_property("input_name", n)
            pins.append(ci)
        set_prop(e, "inputs", pins)


def _clear(asset, is_function):
    try:
        if is_function:
            mel.delete_all_material_expressions_in_function(asset)
        else:
            mel.delete_all_material_expressions(asset)
    except Exception:
        pass


def _changed(asset, digest):
    try:
        return str(unreal.EditorAssetLibrary.get_metadata_tag(asset, TAG) or "") != digest
    except Exception:
        return True


def build_functions(man, log):
    """Material Functions, deepest first. Returns {name: MaterialFunction}."""
    fns = (man.get("graphs") or {}).get("functions") or {}
    folder = f"{_root(man)}/Materials/Functions"
    built, out = set(), {}

    def make(name, stack=()):
        if name in built or name not in fns or name in stack:
            return
        desc = fns[name]
        for sub in desc.get("calls", []):
            make(sub, stack + (name,))
        path = f"{folder}/{name}"
        asset = load(path)
        digest = _digest(desc)
        if asset is not None and not _changed(asset, digest):
            out[name] = asset
            built.add(name)
            return
        if asset is None:
            asset = asset_tools().create_asset(name, folder, unreal.MaterialFunction, unreal.MaterialFunctionFactoryNew())
        else:
            _clear(asset, True)
        b = _Builder(asset, True, {}, out, log, name)
        try:
            b.build(desc["nodes"])
            set_prop(asset, "description", "Built from a Blender node group by Blender Bridge")
            try:
                mel.layout_material_function_expressions(asset)
            except Exception:
                pass
            mel.update_material_function(asset)
            if b.ok:
                unreal.EditorAssetLibrary.set_metadata_tag(asset, TAG, digest)
                out[name] = asset
            else:
                log.warn(f"Material Function {name} is incomplete; its nodes are put straight into the materials")
        except Exception as exc:
            log.warn(f"Material Function {name} could not be built ({exc}); its nodes are put straight into the materials")
        built.add(name)

    for name in sorted(fns):
        make(name)
    return out


def build_families(man, tex_assets, log, task=None):
    """Base materials for every family. tex_assets: image key -> (Texture, class).
    Returns {family id: Material}."""
    graphs = man.get("graphs") or {}
    fams = graphs.get("families") or {}
    if not fams:
        return {}
    functions = build_functions(man, log)
    fn_desc = graphs.get("functions") or {}
    folder = f"{_root(man)}/Materials/Base"
    out, failed = {}, 0
    for fid, fam in sorted(fams.items(), key=lambda kv: kv[1]["name"]):
        if task is not None:
            task.enter_progress_frame(0, f"Base material {fam['name']}")
        nodes, outputs = fam["nodes"], fam["outputs"]
        missing = [f for f in fam.get("functions", []) if f not in functions]
        if missing:
            nodes, outputs = expand_calls(nodes, fn_desc, outputs)
        defaults = {}
        for t in fam.get("textures", []):
            found = tex_assets.get(t.get("default")) if t.get("default") else None
            if found is not None:
                defaults[t["name"]] = found[0]
        # "lit" makes translucent bases from before 0.19.2 (flat lighting) rebuild once
        digest = _digest([fam, sorted(missing), {k: str(v.get_path_name()) for k, v in defaults.items()}]
                         + (["lit"] if fam["blend_mode"] == "translucent" else []))
        path = f"{folder}/{fam['name']}"
        mat = load(path)
        if mat is not None and not _changed(mat, digest):
            out[fid] = mat
            continue
        if mat is None:
            mat = asset_tools().create_asset(fam["name"], folder, unreal.Material, unreal.MaterialFactoryNew())
        else:
            _clear(mat, False)
        try:
            _build_material(mat, fam, nodes, outputs, defaults, functions, log)
            unreal.EditorAssetLibrary.set_metadata_tag(mat, TAG, digest)
            out[fid] = mat
        except Exception as exc:
            failed += 1
            log.warn(f"base material {fam['name']} could not be built ({exc}); its instances get plain grey")
    if out or failed:
        log.notes.append(f"{len(out)} of {len(out) + failed} base material(s) built from Blender node setups"
                         + (f", {len(functions)} Material Function(s)" if functions else ""))
    return out


def _build_material(mat, fam, nodes, outputs, textures, functions, log):
    masters.set_blend(mat, fam["blend_mode"], log)
    set_prop(mat, "two_sided", bool(fam.get("two_sided")))
    if fam["blend_mode"] in ("masked", "dithered"):
        set_prop(mat, "opacity_mask_clip_value", float(fam.get("clip", 0.5)))
    b = _Builder(mat, False, textures, functions, log, fam["name"])
    b.build(nodes)
    for prop, ref in outputs.items():
        mp = masters.material_property(OUTPUTS[prop])
        if mp is None:
            log.warn(f"{fam['name']}: this engine has no '{prop}' material output")
            continue
        if not mel.connect_material_property(b.exprs[ref[0]], ref[1] or "", mp):
            log.warn(f"{fam['name']}: could not connect {prop}")
    try:
        mel.layout_material_expressions(mat)
    except Exception:
        pass
    mel.recompile_material(mat)


def instance_params(entry, textures, base):
    """Parameters for a family member's instance, in the form importer.apply_params uses."""
    gm = entry["graph"]
    p = {"parent": base}
    for name, v in gm.get("scalars", {}).items():
        p["S:" + name] = float(v)
    for name, v in gm.get("vectors", {}).items():
        p["V:" + name] = [float(c) for c in (list(v) + [1.0] * 4)[:4]]
    for name, image in gm.get("textures", {}).items():
        found = textures.get(image) if image else None
        if found is not None:
            p["T:" + name] = found[0]
    return p

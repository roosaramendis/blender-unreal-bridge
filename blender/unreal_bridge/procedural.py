"""Unreal Custom-node code for Blender's procedural textures.

The HLSL is Blender's own GLSL, translated by tools/gen_procedural_hlsl.py (procedural_lib.py).
For one texture node, `custom_code` collects just the functions that node needs, wraps them in a
local struct (Unreal Custom nodes can't declare free functions) and calls Blender's node function,
so Unreal computes the same pattern Blender does."""
import re

from . import procedural_lib as L

# Functions that exist once per dimension (1D..4D). Only the overload for the node's
# dimension is pasted in; everything else keeps all its overloads.
_PER_DIM = re.compile(r"^(noise_perlin|snoise|noise|noise_fbm|noise_multi_fractal|noise_hetero_terrain|"
                      r"noise_hybrid_multi_fractal|noise_ridged_multi_fractal|voronoi_\w+|fractal_voronoi_\w+|"
                      r"random_\w+_offset)$")
_FLOATS = ("float", "float2", "float3", "float4")


def _dim_type(code):
    head = code[code.index("(") + 1:code.index(")")]
    for part in head.split(","):
        words = [w for w in re.findall(r"\w+", part) if w not in ("in", "out", "inout", "const")]
        if words and words[0] in _FLOATS:
            return words[0]
    return ""


def _collect(entry, vec_type):
    funcs, structs, order, seen = [], [], [], set()

    def visit(name):
        if name in seen:
            return
        seen.add(name)
        if name in L.STRUCTS:
            for u in L.STRUCTS[name]["uses"]:
                visit(u)
            structs.append(L.STRUCTS[name]["code"])
            return
        defs = L.FUNCS[name]
        if _PER_DIM.match(name) and len(defs) > 1:
            pick = [d for d in defs if _dim_type(d["code"]) == vec_type]
            defs = pick or defs
        for d in defs:
            for u in d["uses"]:
                if u != name:
                    visit(u)
        funcs.extend(d["code"] for d in defs)
        order.append(name)

    visit(entry)
    return structs, funcs


def custom_code(entry, vec_type, body):
    """Code for an Unreal Custom node: Blender's functions in a struct `P`, then `body`, which
    calls P.<entry>(...) and returns the result."""
    structs, funcs = _collect(entry, vec_type)
    for name in re.findall(r"\b(\w+)\b", body):
        if name in L.STRUCTS and L.STRUCTS[name]["code"] not in structs:
            structs.append(L.STRUCTS[name]["code"])
    lines = list(structs)
    lines.append("struct BBP {")
    lines.extend(funcs)
    lines.append("};")
    lines.append("BBP P;")
    lines.append(body)
    return "\n".join(lines)


def known(entry):
    return entry in L.FUNCS

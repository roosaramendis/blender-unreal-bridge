"""Turns Blender's own GLSL for procedural textures into HLSL for Unreal Custom nodes.

    python3 tools/gen_procedural_hlsl.py

Reads tools/blender_glsl/*.glsl (copied from Blender 5.0, GPL-2.0-or-later) and writes
blender/unreal_bridge/procedural_lib.py: every function and struct, already in HLSL, with the
functions it calls, so the addon can paste just what one texture node needs into a Custom node.

Steps: expand the macros with the C preprocessor, split into top-level structs and functions,
then rewrite the GLSL-only bits (mix, fract, mod, splat constructors, ...) for HLSL."""
import os
import pprint
import re
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "blender_glsl")
OUT = os.path.join(HERE, "..", "blender", "unreal_bridge", "procedural_lib.py")

ORDER = ["gpu_shader_math_constants_lib.glsl", "gpu_shader_common_hash.glsl", "gpu_shader_math_base_lib.glsl",
         "gpu_shader_math_safe_lib.glsl", "gpu_shader_math_vector_safe_lib.glsl",
         "gpu_shader_material_noise.glsl", "gpu_shader_material_fractal_noise.glsl",
         "gpu_shader_material_tex_noise.glsl", "gpu_shader_material_voronoi.glsl",
         "gpu_shader_material_fractal_voronoi.glsl", "gpu_shader_material_tex_voronoi.glsl",
         "gpu_shader_material_tex_wave.glsl", "gpu_shader_material_tex_checker.glsl",
         "gpu_shader_material_tex_gradient.glsl", "gpu_shader_material_tex_magic.glsl",
         "gpu_shader_material_tex_brick.glsl", "gpu_shader_material_tex_white_noise.glsl"]

# Helpers GLSL has built in that HLSL doesn't (added as plain functions).
EXTRA = {
    "glsl_mod": [("float", "float glsl_mod(float a, float b) { return a - b * floor(a / b); }"),
                 ("float2", "float2 glsl_mod(float2 a, float b) { return a - b * floor(a / b); }"),
                 ("float3", "float3 glsl_mod(float3 a, float b) { return a - b * floor(a / b); }"),
                 ("float4", "float4 glsl_mod(float4 a, float b) { return a - b * floor(a / b); }"),
                 ("int", "int glsl_mod(int a, int b) { return a - b * (a / b); }")],
}
TYPES = ("float", "float2", "float3", "float4", "int", "int2", "int3", "int4", "uint", "bool")


def preprocess():
    text = []
    for f in ORDER:
        src = open(os.path.join(SRC, f)).read()
        src = re.sub(r'^\s*#\s*(include|pragma).*$', '', src, flags=re.M)
        text.append(src)
    joined = "\n".join(text)
    out = subprocess.run(["cpp", "-P", "-undef", "-nostdinc", "-DGPU_FRAGMENT_SHADER", "-DFLT_MAX=3.402823466e+38f", "-DFLT_MIN=1.175494351e-38f"],
                         input=joined, capture_output=True, text=True, check=True).stdout
    return out


def match_paren(s, i, open_c="(", close_c=")"):
    depth = 0
    for j in range(i, len(s)):
        if s[j] == open_c:
            depth += 1
        elif s[j] == close_c:
            depth -= 1
            if depth == 0:
                return j
    raise ValueError("unbalanced")


def split_top(src):
    """-> list of ('struct'|'func'|'other', name, text)."""
    items, i = [], 0
    while i < len(src):
        m = re.compile(r'\s*').match(src, i)
        i = m.end()
        if i >= len(src):
            break
        sm = re.compile(r'struct\s+(\w+)\s*\{').match(src, i)
        if sm:
            j = match_paren(src, sm.end() - 1, "{", "}")
            end = src.index(";", j) + 1
            items.append(("struct", sm.group(1), src[i:end]))
            i = end
            continue
        fm = re.compile(r'([\w]+)\s+(\w+)\s*\(').match(src, i)
        if fm:
            pe = match_paren(src, fm.end() - 1)
            k = pe + 1
            while src[k].isspace():
                k += 1
            if src[k] == "{":
                be = match_paren(src, k, "{", "}")
                items.append(("func", fm.group(2), src[i:be + 1]))
                i = be + 1
                continue
            if src[k] == ";":            # prototype
                i = k + 1
                continue
        end = src.find(";", i)
        end = len(src) if end < 0 else end + 1
        items.append(("other", None, src[i:end]))
        i = end
    return items


def fix_splats(s):
    """GLSL float3(x) with one argument -> ((float3)(x))."""
    out, i = [], 0
    pat = re.compile(r'\b(float[234]|int[234]|uint[234])\s*\(')
    while True:
        m = pat.search(s, i)
        if not m:
            out.append(s[i:])
            return "".join(out)
        open_i = m.end() - 1
        close_i = match_paren(s, open_i)
        inner = s[open_i + 1:close_i]
        depth, comma = 0, False
        for ch in inner:
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth -= 1
            elif ch == "," and depth == 0:
                comma = True
                break
        # GLSL lets float4(v3, w) etc.; those are fine in HLSL too. Only the 1-argument
        # scalar splat needs rewriting; a 1-argument vector of the same size is a no-op either way.
        inner_fixed = fix_splats(inner)
        if comma:
            out.append(s[i:m.start()] + m.group(1) + "(" + inner_fixed + ")")
        else:
            out.append(s[i:m.start()] + "((" + m.group(1) + ")(" + inner_fixed + "))")
        i = close_i + 1


def scope_loops(s):
    """HLSL 2018 keeps a for-loop's variable alive after the loop, so a second `for (int i ...`
    in the same function is a redefinition. Give every loop its own braces."""
    m = re.search(r'\bfor\s*\(', s)
    if not m:
        return s
    i = m.start()
    pe = match_paren(s, m.end() - 1)
    k = pe + 1
    while s[k].isspace():
        k += 1
    end = match_paren(s, k, "{", "}") if s[k] == "{" else s.index(";", k)
    return s[:i] + "{ for" + scope_loops(s[i + 3:end + 1]) + " }" + scope_loops(s[end + 1:])


def to_hlsl(code):
    code = re.sub(r'\bmix\s*\(', 'lerp(', code)
    code = re.sub(r'\bfract\s*\(', 'frac(', code)
    code = re.sub(r'\bmod\s*\(', 'glsl_mod(', code)
    code = re.sub(r'\bfloatBitsToUint\s*\(', 'asuint(', code)
    code = re.sub(r'\bfloatBitsToInt\s*\(', 'asint(', code)
    code = re.sub(r'\buintBitsToFloat\s*\(', 'asfloat(', code)
    code = re.sub(r'\batan\s*\(([^(),]+),', r'atan2(\1,', code)
    code = re.sub(r'\binversesqrt\s*\(', 'rsqrt(', code)
    code = fix_splats(code)
    code = scope_loops(code)
    return code


def init_outs(code):
    """Give every `out` parameter a value first, so no compiler warns about unset outputs."""
    head = code[code.index("(") + 1:match_paren(code, code.index("(")) ]
    outs = re.findall(r'\bout\s+(\w+)\s+(\w+)', head)
    if not outs:
        return code
    brace = code.index("{", code.index(")"))
    init = " ".join(f"{n} = ({t})0;" for t, n in outs)
    return code[:brace + 1] + "\n  " + init + code[brace + 1:]


def first_param_type(code):
    m = re.match(r'[\w]+\s+\w+\s*\(\s*(?:(?:in|out|inout|const)\s+)*(\w+)', code)
    return m.group(1) if m else ""


def main():
    src = preprocess()
    items = split_top(src)
    funcs, structs = {}, {}
    for kind, name, text in items:
        if kind == "func":
            funcs.setdefault(name, []).append(init_outs(to_hlsl(text)))
        elif kind == "struct":
            structs[name] = to_hlsl(text)
    for name, defs in EXTRA.items():
        funcs[name] = [code for _, code in defs]
    names = set(funcs) | set(structs)
    lib = {}
    for name, defs in funcs.items():
        entries = []
        for code in defs:
            body = code[code.index("("):]
            calls = sorted({c for c in re.findall(r'\b(\w+)\b', body) if c in names and c != name}
                           | ({name} if re.search(r'\b' + name + r'\s*\(', code[code.index("{"):]) else set()))
            entries.append({"first": first_param_type(code), "code": code, "uses": calls})
        lib[name] = entries
    struct_lib = {}
    for name, code in structs.items():
        struct_lib[name] = {"code": code, "uses": sorted({c for c in re.findall(r'\b(\w+)\b', code)
                                                          if c in structs and c != name})}
    with open(OUT, "w") as f:
        f.write('"""Generated by tools/gen_procedural_hlsl.py from Blender 5.0\'s GLSL (GPL-2.0-or-later).\n'
                'Do not edit by hand: change the generator and run it again."""\n')
        f.write("# flake8: noqa\n")
        f.write("FUNCS = ")
        f.write(pprint.pformat(lib, width=110))
        f.write("\n\nSTRUCTS = ")
        f.write(pprint.pformat(struct_lib, width=110))
        f.write("\n")
    print(f"{sum(len(v) for v in lib.values())} functions ({len(lib)} names), {len(struct_lib)} structs -> {OUT}")


if __name__ == "__main__":
    main()

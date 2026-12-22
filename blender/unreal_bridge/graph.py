"""Rebuild Blender node materials as Unreal material graphs.

Materials built from the same node setup form a *family*: one Unreal base material is built from
the nodes, and every Blender material of the family becomes an instance of it that sets its own
textures and values. A value becomes an instance parameter when it differs inside the family, or
when the user named it in Blender (Value / RGB node renamed, or a labelled node); every image
texture node is a texture parameter. Everything else is fixed inside the base material.

The result is an engine-neutral expression graph (see OPS in the Unreal plugin's graphs.py):
    {"id", "op", "args", "in": {input: [node id, output name]}}
Node groups with real logic become shared Material Functions; trivial pass-through groups and
groups that output shaders are opened up in place.
"""
import hashlib
import json
import math
import re

import bpy

from . import alpha as alpha_mod, procedural

LUMA = (0.2126, 0.7152, 0.0722)          # Blender's colour -> value conversion (Rec.709 luminance)
FUNCTION_MIN_NODES = 3                    # groups with at least this many real nodes become functions
DEFAULT_NAME = re.compile(r"^(Value|RGB|Group|Image Texture|Mix|Math|Clamp)(\.\d+)?$")


class Unsupported(Exception):
    """A node or setting with no Unreal counterpart yet; the material falls back."""


# --------------------------------------------------------------------------- values
class Lit:
    """A value known while building (folded away where possible)."""
    __slots__ = ("v",)

    def __init__(self, v):
        if isinstance(v, (list, tuple)):
            v = tuple(float(x) for x in v[:3])
            if len(v) < 3:
                v = v + (0.0,) * (3 - len(v))
        else:
            v = float(v)
        self.v = v

    @property
    def dim(self):
        return 3 if isinstance(self.v, tuple) else 1

    def comps(self):
        return self.v if isinstance(self.v, tuple) else (self.v,) * 3

    def __eq__(self, o):
        return isinstance(o, Lit) and self.v == o.v

    def __hash__(self):
        return hash(self.v)

    def is_(self, x):
        return all(abs(c - x) < 1e-9 for c in self.comps())


class N:
    """An output of a graph node."""
    __slots__ = ("id", "out", "dim")

    def __init__(self, id, out, dim):
        self.id, self.out, self.dim = id, out, dim


def _ew(f, a, b):
    if a.dim == 1 and b.dim == 1:
        return Lit(f(a.v, b.v))
    return Lit(tuple(f(x, y) for x, y in zip(a.comps(), b.comps())))


def _ew1(f, a):
    return Lit(f(a.v)) if a.dim == 1 else Lit(tuple(f(x) for x in a.v))


def _safe_div(a, b):
    return a / b if b != 0 else 0.0


class Graph:
    """Expression graph with constant folding and sharing of identical nodes."""

    def __init__(self):
        self.nodes = []
        self._same = {}

    def _ref(self, v):
        if isinstance(v, Lit):
            v = self.node("const", {"value": list(v.v) if v.dim == 3 else v.v}, {}, v.dim)
        return [v.id, v.out]

    def node(self, op, args, inputs, dim, out=""):
        ins = {k: self._ref(v) for k, v in inputs.items() if v is not None}
        key = json.dumps([op, args, ins], sort_keys=True)
        if key not in self._same:
            self._same[key] = len(self.nodes)
            self.nodes.append({"id": len(self.nodes), "op": op, "args": args, "in": ins})
        return N(self._same[key], out, dim)

    def output(self, nid, out, dim):
        return N(nid, out, dim)

    # ---- arithmetic (folds literals)
    def add(self, a, b):
        if isinstance(a, Lit) and isinstance(b, Lit):
            return _ew(lambda x, y: x + y, a, b)
        if isinstance(a, Lit) and a.is_(0) and a.dim <= b.dim:
            return b
        if isinstance(b, Lit) and b.is_(0) and b.dim <= a.dim:
            return a
        return self.node("add", {}, {"A": a, "B": b}, max(a.dim, b.dim))

    def sub(self, a, b):
        if isinstance(a, Lit) and isinstance(b, Lit):
            return _ew(lambda x, y: x - y, a, b)
        if isinstance(b, Lit) and b.is_(0) and b.dim <= a.dim:
            return a
        return self.node("sub", {}, {"A": a, "B": b}, max(a.dim, b.dim))

    def mul(self, a, b):
        if isinstance(a, Lit) and isinstance(b, Lit):
            return _ew(lambda x, y: x * y, a, b)
        for x, y in ((a, b), (b, a)):
            if isinstance(x, Lit) and x.is_(1) and x.dim <= y.dim:
                return y
            if isinstance(x, Lit) and x.is_(0):
                return Lit(0.0) if max(a.dim, b.dim) == 1 else Lit((0.0, 0.0, 0.0))
        return self.node("mul", {}, {"A": a, "B": b}, max(a.dim, b.dim))

    def div(self, a, b):
        if isinstance(a, Lit) and isinstance(b, Lit):
            return _ew(_safe_div, a, b)
        if isinstance(b, Lit) and b.is_(1) and b.dim <= a.dim:
            return a
        if isinstance(b, Lit) and all(c != 0 for c in b.comps()):
            return self.node("div", {}, {"A": a, "B": b}, max(a.dim, b.dim))
        # Blender's safe divide: x / 0 = 0 (written without vector ?: for newer HLSL compilers)
        return self.custom(SAFE_DIV, {"A": a, "B": b}, max(a.dim, b.dim))

    def lerp(self, a, b, t):
        if isinstance(t, Lit) and t.dim == 1:
            if t.v == 0:
                return a
            if t.v == 1:
                return b
        if isinstance(a, Lit) and isinstance(b, Lit) and a == b:
            return a
        if isinstance(a, Lit) and isinstance(b, Lit) and isinstance(t, Lit):
            return Lit(tuple(x + (y - x) * s for x, y, s in zip(a.comps(), b.comps(), t.comps()))) \
                if max(a.dim, b.dim, t.dim) == 3 else Lit(a.v + (b.v - a.v) * t.v)
        return self.node("lerp", {}, {"A": a, "B": b, "Alpha": t}, max(a.dim, b.dim))

    def unary(self, op, a, f):
        if isinstance(a, Lit):
            return _ew1(f, a)
        return self.node(op, {}, {"": a}, a.dim)

    def saturate(self, a):
        return self.unary("saturate", a, lambda x: min(max(x, 0.0), 1.0))

    def oneminus(self, a):
        return self.unary("oneminus", a, lambda x: 1.0 - x)

    def clamp(self, x, lo, hi):
        if isinstance(lo, Lit) and isinstance(hi, Lit) and lo.is_(0) and hi.is_(1):
            return self.saturate(x)
        if isinstance(x, Lit) and isinstance(lo, Lit) and isinstance(hi, Lit):
            return _ew(lambda v, m: min(v, m), _ew(lambda v, m: max(v, m), x, lo), hi)
        return self.node("clamp", {}, {"": x, "Min": lo, "Max": hi}, x.dim)

    def minmax(self, op, a, b):
        if isinstance(a, Lit) and isinstance(b, Lit):
            return _ew(min if op == "min" else max, a, b)
        return self.node(op, {}, {"A": a, "B": b}, max(a.dim, b.dim))

    def pow(self, a, b):
        if isinstance(a, Lit) and isinstance(b, Lit):
            return _ew(lambda x, y: x ** y if x > 0 or float(y).is_integer() else 0.0, a, b)
        if isinstance(b, Lit) and b.is_(1):
            return a
        return self.node("pow", {"dim": a.dim}, {"Base": a, "Exponent": b}, a.dim)

    def dot(self, a, b):
        if isinstance(a, Lit) and isinstance(b, Lit):
            return Lit(sum(x * y for x, y in zip(a.comps(), b.comps())))
        return self.node("dot", {}, {"A": a, "B": b}, 1)

    def mask(self, a, comps):
        if a.dim == 1:
            return a
        if isinstance(a, Lit):
            pick = ["rgb".index(c) for c in comps]
            return Lit(a.v[pick[0]]) if len(pick) == 1 else Lit(tuple(a.v[i] for i in pick))
        if comps == "rgb" and a.dim == 3 and a.out not in ("", None):
            return a
        return self.node("mask", {"channels": comps}, {"": a}, len(comps))

    def append(self, *parts):
        if all(isinstance(p, Lit) for p in parts):
            flat = []
            for p in parts:
                flat.extend([p.v] if p.dim == 1 else list(p.v))
            return Lit(tuple(flat[:3]))
        out = parts[0]
        for p in parts[1:]:
            out = self.node("append", {}, {"A": out, "B": p}, min(3, out.dim + p.dim))
        return out

    def custom(self, code, inputs, dim):
        sizes = [inputs[k].dim for k in inputs]
        return self.node("custom", {"code": code, "inputs": list(inputs), "sizes": sizes, "dim": dim}, inputs, dim)

    def to_value(self, v, from_type):
        """Blender's implicit colour/vector -> value conversion."""
        if v.dim == 1:
            return v
        if from_type == "RGBA":
            return self.dot(v, Lit(LUMA))
        return self.mul(self.dot(v, Lit((1.0, 1.0, 1.0))), Lit(1.0 / 3.0))


# --------------------------------------------------------------------------- compiler
def _sock_dim(sock):
    return 1 if sock.type in ("VALUE", "INT", "BOOLEAN") else 3


def _plain(v):
    try:
        return [float(x) for x in v][:4]
    except TypeError:
        return float(v)


def _real_nodes(tree):
    return [n for n in tree.nodes if n.bl_idname not in ("NodeGroupInput", "NodeGroupOutput", "NodeReroute", "NodeFrame")]


def _has_shader_io(tree):
    for it in tree.interface.items_tree:
        if getattr(it, "item_type", "") == "SOCKET" and it.socket_type == "NodeSocketShader":
            return True
    return False


def safe(name):
    return re.sub(r"[^A-Za-z0-9_]", "_", re.sub(r"\.\d{3}$", "", name)).strip("_") or "Material"


class Compiler:
    """Walks one material (or one node group) and builds its graph.

    mode 'collect': every value becomes a literal and is recorded in self.slots, in a fixed visiting
    order that is the same for every material of a family. mode 'build': `policy` decides per slot
    whether it stays a literal or becomes a parameter (and under which name)."""

    def __init__(self, uv_names=None, policy=None, as_function=None, inline=frozenset()):
        self.g = Graph()
        self.uv_names = uv_names or []
        self.policy = policy             # slot index -> ("lit"|"param", name)
        self.slots = []                  # {"value", "kind", "name", "named"}
        self.textures = []               # {"name", "image", "sampler"}
        self.groups = []                 # per group occurrence: (signature, tree name, is_function)
        self.calls = {}                  # function name -> group tree (for functions to build)
        self.inline = inline             # group occurrence indices that must be opened up
        self.as_function = as_function   # building a function body: interface handled by fn_input
        self.notes = []
        self._cache = {}

    # ---- values
    def slot(self, value, name, named):
        i = len(self.slots)
        kind = "vector" if isinstance(value, (list, tuple)) else "scalar"
        self.slots.append({"value": value, "kind": kind, "name": name, "named": bool(named)})
        if self.policy == "all":           # family fingerprint: every value is a placeholder
            return self.g.node("slot", {"i": i, "kind": kind}, {}, 1 if kind == "scalar" else 3)
        if self.policy is not None:
            how, pname = self.policy[i]
            if how == "param":
                if kind == "scalar":
                    return self.g.node("scalar_param", {"name": pname, "default": float(value)}, {}, 1)
                p = self.g.node("vector_param", {"name": pname, "default": list(value) + [1.0] * (4 - len(value))}, {}, 3)
                return self.g.node("mask", {"channels": "rgb"}, {"": p}, 3)
        if self.as_function is not None and named:
            if kind == "scalar":
                return self.g.node("scalar_param", {"name": name, "default": float(value)}, {}, 1)
            p = self.g.node("vector_param", {"name": name, "default": list(value) + [1.0] * (4 - len(value))}, {}, 3)
            return self.g.node("mask", {"channels": "rgb"}, {"": p}, 3)
        return Lit(value[:3] if kind == "vector" else value)

    def _incoming(self, node, sock):
        for link in sock.links:
            if link.is_valid and not link.is_muted:
                return link
        return None

    # ---- sockets
    def input(self, node, sock, ctx, want=None):
        """Value arriving at an input socket. want: 1 or 3 components."""
        want = want or _sock_dim(sock)
        link = self._incoming(node, sock) if sock.is_linked else None
        if link is None:
            if not hasattr(sock, "default_value"):
                return Lit(0.0) if want == 1 else Lit((0.0, 0.0, 0.0))
            value = _plain(sock.default_value)
            if isinstance(value, list):
                value = value[:3]
            label = node.label
            first = next((s for s in node.inputs if s.enabled and not s.hide_value), None)
            if label:
                name = label if first is not None and first.identifier == sock.identifier else f"{label} {sock.name}"
            else:
                name = f"{node.name} {sock.name}"
            v = self.slot(value, name, bool(label) and node.bl_idname == "ShaderNodeGroup")
            return self.fit(v, want, sock.type)
        v = self.output(link.from_node, link.from_socket, ctx)
        if isinstance(v, dict):
            raise Unsupported(f"a shader is plugged into a value socket ({node.name})")
        return self.fit(v, want, link.from_socket.type)

    def fit(self, v, want, from_type):
        if want == 1 and v.dim == 3:
            return self.g.to_value(v, from_type)
        return v

    def output(self, node, sock, ctx):
        key = (ctx, node.name, sock.identifier)
        if key not in self._cache:
            self._cache[key] = self._compute(node, sock, ctx)
        return self._cache[key]

    def _compute(self, node, sock, ctx):
        t = node.bl_idname
        if node.mute:
            for link in node.internal_links:
                if link.to_socket.identifier == sock.identifier:
                    return self.input(node, link.from_socket, ctx, _sock_dim(sock))
            return Lit(0.0) if _sock_dim(sock) == 1 else Lit((0.0, 0.0, 0.0))
        fn = getattr(self, "n_" + t, None)
        if fn is None:
            raise Unsupported(t)
        return fn(node, sock, ctx)

    # ---- shaders
    def shader(self, node_sock, ctx):
        """Shader closure -> dict of Unreal-style channels."""
        node, sock = node_sock
        t = node.bl_idname
        if t == "NodeReroute":
            link = self._incoming(node, node.inputs[0])
            return self.shader((link.from_node, link.from_socket), ctx) if link else None
        if node.mute:
            raise Unsupported(f"muted shader node {node.name}")
        I = node.inputs
        g = self.g
        if t == "ShaderNodeBsdfPrincipled":
            ch = {"base_color": self.input(node, I["Base Color"], ctx, 3),
                  "metallic": self.input(node, I["Metallic"], ctx, 1),
                  "roughness": self.input(node, I["Roughness"], ctx, 1),
                  "alpha": self.input(node, I["Alpha"], ctx, 1),
                  "normal": self.normal(node, I["Normal"], ctx)}
            if "Specular IOR Level" in I:
                ch["specular"] = self.input(node, I["Specular IOR Level"], ctx, 1)
            color = self.input(node, I["Emission Color"], ctx, 3)
            strength = self.input(node, I["Emission Strength"], ctx, 1)
            ch["emissive"] = g.mul(color, strength)
            for name in ("Transmission Weight", "Coat Weight", "Subsurface Weight", "Sheen Weight"):
                if name in I and (I[name].is_linked or _plain(I[name].default_value) > 0.01):
                    self.notes.append(f"{name} is not rebuilt (Unreal's default lit shading is used)")
            return ch
        if t == "ShaderNodeBsdfDiffuse":
            return {"base_color": self.input(node, I["Color"], ctx, 3), "roughness": Lit(1.0),
                    "specular": Lit(0.0), "normal": self.normal(node, I["Normal"], ctx)}
        if t == "ShaderNodeEmission":
            return {"base_color": Lit((0.0, 0.0, 0.0)),
                    "emissive": g.mul(self.input(node, I["Color"], ctx, 3), self.input(node, I["Strength"], ctx, 1))}
        if t == "ShaderNodeBsdfTransparent":
            self.input(node, I["Color"], ctx, 3)
            return {"alpha": Lit(0.0)}
        if t == "ShaderNodeMixShader":
            fac = self.input(node, I[0], ctx, 1)
            a = self.shader_in(node, I[1], ctx)
            b = self.shader_in(node, I[2], ctx)
            return self.mix_closures(a, b, fac)
        if t == "ShaderNodeGroup":
            return self.group_shader(node, sock, ctx)
        if t == "NodeGroupInput":
            raise Unsupported("shader passed into a node group")
        raise Unsupported(t)

    def shader_in(self, node, sock, ctx):
        link = self._incoming(node, sock) if sock.is_linked else None
        if link is None:
            return {}
        return self.shader((link.from_node, link.from_socket), ctx) or {}

    DEFAULTS = {"base_color": Lit((0.8, 0.8, 0.8)), "metallic": Lit(0.0), "roughness": Lit(0.5),
                "specular": Lit(0.5), "emissive": Lit((0.0, 0.0, 0.0)), "alpha": Lit(1.0), "normal": None}

    def mix_closures(self, a, b, fac):
        # Mixed with Transparent: the surface keeps its own look and only its alpha fades.
        for side, other, first in ((a, b, True), (b, a, False)):
            if set(side) == {"alpha"} and isinstance(side["alpha"], Lit) and side["alpha"].is_(0) \
                    and set(other) - {"alpha"}:
                full = other.get("alpha", Lit(1.0))
                return dict(other, alpha=self.g.lerp(Lit(0.0), full, fac) if first else self.g.lerp(full, Lit(0.0), fac))
        out = {}
        for k, default in self.DEFAULTS.items():
            if k not in a and k not in b:
                continue
            x, y = a.get(k, default), b.get(k, default)
            if k == "normal":
                if x is None and y is None:
                    out[k] = None
                    continue
                flat = Lit((0.0, 0.0, 1.0))
                out[k] = self.g.lerp(x if x is not None else flat, y if y is not None else flat, fac)
                continue
            if k == "alpha" and "alpha" not in a and "alpha" not in b:
                continue
            out[k] = self.g.lerp(x, y, fac)
        return out

    def normal(self, node, sock, ctx):
        """Tangent-space normal for Unreal (DirectX convention), or None."""
        link = self._incoming(node, sock) if sock.is_linked else None
        if link is None:
            return None
        src = link.from_node
        while src.bl_idname == "NodeReroute":
            link = self._incoming(src, src.inputs[0])
            if link is None:
                return None
            src = link.from_node
        key = (ctx, src.name, "__normal__")
        if key in self._cache:
            return self._cache[key]
        g = self.g
        if src.bl_idname == "ShaderNodeNormalMap":
            if src.space != "TANGENT":
                raise Unsupported(f"Normal Map in {src.space} space")
            color = self.input(src, src.inputs["Color"], ctx, 3)
            strength = self.input(src, src.inputs["Strength"], ctx, 1)
            n = g.sub(g.mul(color, Lit(2.0)), Lit(1.0))
            if getattr(src, "convention", "OPENGL") == "OPENGL":
                n = g.mul(n, Lit((1.0, -1.0, 1.0)))            # Unreal normals are DirectX style
            if not (isinstance(strength, Lit) and strength.is_(1)):
                n = g.node("normalize", {}, {"": g.lerp(Lit((0.0, 0.0, 1.0)), n, strength)}, 3)
            self._cache[key] = n
            return n
        if src.bl_idname == "ShaderNodeBump":
            n = self.bump(src, ctx)
            self._cache[key] = n
            return n
        if src.bl_idname == "ShaderNodeGroup":
            raise Unsupported("normal coming out of a node group")
        raise Unsupported(f"{src.bl_idname} into a shader's Normal")

    BUMP = ("float3 Nn = normalize(N); float3 dPdx = ddx(Pos); float3 dPdy = ddy(Pos); "
            "float3 Rx = cross(dPdy, Nn); float3 Ry = cross(Nn, dPdx); float det = dot(dPdx, Rx); "
            "if (abs(det) < 1e-12) return Nn; "
            "float3 sg = ddx(H) * Rx + ddy(H) * Ry; "
            "float3 r = normalize(abs(det) * Nn - Dist * sign(det) * sg); "
            "return normalize(lerp(Nn, r, max(Strength, 0.0)));")

    def bump(self, node, ctx):
        """Bump node -> tangent-space normal. Same maths as Blender (surface gradient from the
        height's screen-space derivatives), done in world space, then moved to tangent space."""
        g = self.g
        if node.inputs["Normal"].is_linked:
            tn = self.normal(node, node.inputs["Normal"], ctx)
            base = g.node("transform", {"from": "tangent", "to": "world"}, {"": tn}, 3) if tn is not None \
                else g.node("vertex_normal", {}, {}, 3)
        else:
            base = g.node("vertex_normal", {}, {}, 3)
        if not node.inputs["Height"].is_linked:
            self.input(node, node.inputs["Strength"], ctx, 1)
            self.input(node, node.inputs["Distance"], ctx, 1)
            return None if not node.inputs["Normal"].is_linked else self.normal(node, node.inputs["Normal"], ctx)
        height = self.input(node, node.inputs["Height"], ctx, 1)
        strength = self.input(node, node.inputs["Strength"], ctx, 1)
        dist = self.input(node, node.inputs["Distance"], ctx, 1)
        # Blender's distance is in metres, Unreal positions are in cm; invert flips the direction.
        dist = g.mul(dist, Lit(-100.0 if node.invert else 100.0))
        pos = g.node("world_position", {"space": "camera_relative"}, {}, 3)
        world = g.custom(self.BUMP, {"H": height, "Pos": pos, "N": base, "Strength": strength, "Dist": dist}, 3)
        return g.node("transform", {"from": "world", "to": "tangent"}, {"": world}, 3)

    # ---- groups
    def _group_sig(self, tree):
        parts = []
        for n in sorted(tree.nodes, key=lambda n: n.name):
            vals = []
            for s in n.inputs:
                if hasattr(s, "default_value") and not s.is_linked:
                    vals.append(repr(_plain(s.default_value)))
            img = getattr(n, "image", None)
            parts.append([n.bl_idname, n.name, vals, img.name if img else None,
                          getattr(getattr(n, "node_tree", None), "name", None),
                          repr([(getattr(n, p.identifier, None)) for p in n.bl_rna.properties
                                if p.type in ("ENUM", "BOOLEAN", "INT", "FLOAT") and not p.is_readonly
                                and p.identifier not in ("location", "width", "height", "select", "hide",
                                                         "mute", "show_options", "show_preview",
                                                         "show_texture", "use_custom_color")])])
        parts.append(sorted((l.from_node.name, l.from_socket.identifier, l.to_node.name, l.to_socket.identifier)
                            for l in tree.links))
        return hashlib.sha1(json.dumps(parts, default=str).encode()).hexdigest()[:12]

    def _group_occurrence(self, node):
        tree = node.node_tree
        idx = len(self.groups)
        is_fn = (tree is not None and len(_real_nodes(tree)) >= FUNCTION_MIN_NODES
                 and not _has_shader_io(tree) and idx not in self.inline)
        self.groups.append((self._group_sig(tree) if tree else None, tree.name if tree else None, is_fn))
        return idx, is_fn

    def n_ShaderNodeGroup(self, node, sock, ctx):
        tree = node.node_tree
        if tree is None:
            return Lit(0.0)
        gkey = (ctx, node.name, "__group__")
        if gkey not in self._cache:
            self._cache[gkey] = self._group_occurrence(node)
        idx, is_fn = self._cache[gkey]
        if is_fn:
            ckey = (ctx, node.name, "__call__")
            if ckey not in self._cache:
                fname = "MF_" + safe(tree.name)
                self.calls[fname] = tree
                ins = {}
                for s in node.inputs:
                    if s.type == "SHADER" or not s.enabled:
                        continue
                    ins[s.name] = self.input(node, s, ctx)
                outs = [(o.name, _sock_dim(o)) for o in node.outputs if o.type != "SHADER"]
                self._cache[ckey] = self.g.node("call", {"function": fname, "outputs": [o for o, _ in outs]}, ins,
                                                3)
            call = self._cache[ckey]
            return self.g.output(call.id, sock.name, _sock_dim(sock))
        return self._group_value(node, sock, ctx)

    def _group_value(self, node, sock, ctx):
        tree = node.node_tree
        out = next((n for n in tree.nodes if n.bl_idname == "NodeGroupOutput" and n.is_active_output), None) \
            or next((n for n in tree.nodes if n.bl_idname == "NodeGroupOutput"), None)
        if out is None:
            return Lit(0.0)
        inner = next((s for s in out.inputs if s.identifier == sock.identifier), None)
        if inner is None:
            return Lit(0.0)
        sub = ctx + (node.name,)
        self._groups_ctx = getattr(self, "_groups_ctx", {})
        self._groups_ctx[sub] = (node, ctx)
        return self.input(out, inner, sub, _sock_dim(sock))

    def group_shader(self, node, sock, ctx):
        tree = node.node_tree
        out = next((n for n in tree.nodes if n.bl_idname == "NodeGroupOutput"), None) if tree else None
        inner = next((s for s in out.inputs if s.identifier == sock.identifier), None) if out else None
        if inner is None:
            return {}
        sub = ctx + (node.name,)
        self._groups_ctx = getattr(self, "_groups_ctx", {})
        self._groups_ctx[sub] = (node, ctx)
        return self.shader_in(out, inner, sub)

    def n_NodeGroupInput(self, node, sock, ctx):
        if not ctx:
            if self.as_function is not None:
                kind = 1 if _sock_dim(sock) == 1 else 3
                index = [s.identifier for s in node.outputs if s.type != "SHADER"].index(sock.identifier)
                return self.g.node("fn_input", {"name": sock.name, "dim": kind, "index": index}, {}, kind)
            raise Unsupported("Group Input outside a group")
        group_node, parent_ctx = self._groups_ctx[ctx]
        outer = next((s for s in group_node.inputs if s.identifier == sock.identifier), None)
        if outer is None:
            return Lit(0.0)
        return self.input(group_node, outer, parent_ctx, _sock_dim(sock))

    def n_NodeReroute(self, node, sock, ctx):
        return self.input(node, node.inputs[0], ctx, _sock_dim(sock))

    # ---- inputs
    def n_ShaderNodeValue(self, node, sock, ctx):
        named = bool(node.label) or not DEFAULT_NAME.match(node.name)
        return self.slot(float(node.outputs[0].default_value), node.label or node.name, named)

    def n_ShaderNodeRGB(self, node, sock, ctx):
        named = bool(node.label) or not DEFAULT_NAME.match(node.name)
        return self.slot(list(node.outputs[0].default_value)[:3], node.label or node.name, named)

    def uv(self, index):
        """Blender-space UV (v up) as a 3-vector, for math before a texture."""
        tc = self.g.node("texcoord", {"index": index}, {}, 2)
        u = self.g.mask(tc, "r")
        v = self.g.oneminus(self.g.mask(tc, "g"))
        return self.g.append(u, v, Lit(0.0))

    def n_ShaderNodeUVMap(self, node, sock, ctx):
        name = node.uv_map
        index = self.uv_names.index(name) if name in self.uv_names else 0
        if name and name not in self.uv_names:
            self.notes.append(f"UV map '{name}' not found on the mesh; first UV map used")
        return self.uv(index)

    def n_ShaderNodeTexCoord(self, node, sock, ctx):
        if sock.identifier == "UV":
            return self.uv(0)
        if sock.identifier == "Generated":
            return self.coords("generated")
        if sock.identifier == "Object" and node.object is None:
            return self.coords("object")
        raise Unsupported(f"Texture Coordinate '{sock.name}'")

    def n_ShaderNodeVertexColor(self, node, sock, ctx):
        vc = self.g.node("vertex_color", {}, {}, 3)
        if sock.identifier == "Alpha":
            return self.g.output(vc.id, "A", 1)
        rgb = self.g.node("mask", {"channels": "rgb"}, {"": vc}, 3)
        return self.g.pow(rgb, Lit(2.2))                    # FBX writes colours as sRGB bytes

    def n_ShaderNodeAttribute(self, node, sock, ctx):
        if node.attribute_type != "GEOMETRY":
            raise Unsupported(f"Attribute ({node.attribute_type})")
        if sock.identifier == "Fac":
            return self.g.to_value(self.n_ShaderNodeVertexColor(node, node.outputs["Color"], ctx), "RGBA")
        return self.n_ShaderNodeVertexColor(node, sock if sock.identifier != "Vector" else node.outputs["Color"], ctx)

    def n_ShaderNodeLightPath(self, node, sock, ctx):
        # As seen by the camera: the visible look, never the shadow / bounce tricks.
        return Lit(1.0 if sock.identifier == "Is Camera Ray" else 0.0)

    def n_ShaderNodeAmbientOcclusion(self, node, sock, ctx):
        if sock.identifier == "AO":
            return Lit(1.0)                              # no live AO in an Unreal material: fully lit
        return self.input(node, node.inputs["Color"], ctx, 3)

    # ---- object-space coordinates (Unreal mesh space is Blender's in cm, with Y flipped)
    def coords(self, kind):
        g = self.g
        if kind == "generated":
            key = ("__coords__", "generated")
            if key not in self._cache:
                lp = g.node("local_position", {}, {}, 3)
                b = g.node("local_bounds", {}, {}, 3)
                code = ("float3 s = max(Mx - Mn, 1e-6); float3 c = (L - Mn) / s; "
                        "c.y = 1.0 - c.y; return c;")
                self._cache[key] = g.custom(code, {"L": lp, "Mn": g.output(b.id, "Min", 3),
                                                   "Mx": g.output(b.id, "Max", 3)}, 3)
            return self._cache[key]
        if kind == "object":
            return g.mul(g.node("local_position", {}, {}, 3), Lit((0.01, -0.01, 0.01)))
        if kind == "position":
            return g.mul(g.node("world_position", {"space": "absolute"}, {}, 3), Lit((0.01, -0.01, 0.01)))
        if kind == "normal":
            return g.mul(g.node("vertex_normal", {}, {}, 3), Lit((1.0, -1.0, 1.0)))
        raise Unsupported(f"{kind} coordinates")

    def n_ShaderNodeNewGeometry(self, node, sock, ctx):
        if sock.identifier == "Position":
            return self.coords("position")
        if sock.identifier == "Normal":
            return self.coords("normal")
        raise Unsupported(f"Geometry '{sock.name}'")

    # ---- procedural textures (Blender's own shader code, see procedural.py)
    def _tex_vector(self, node, ctx, name="Vector", default="generated"):
        sock = node.inputs.get(name)
        if sock is not None and sock.is_linked:
            return self.input(node, sock, ctx, 3)
        return self.coords(default)                  # Blender's default for procedural textures

    def _tex_value(self, node, name, ctx, dim=1):
        sock = node.inputs.get(name)
        if sock is None or not sock.enabled:
            return Lit(0.0) if dim == 1 else Lit((0.0, 0.0, 0.0))
        return self.input(node, sock, ctx, dim)

    def _procedural(self, node, entry, vec_type, args, out_decl, out_expr, dim, ctx, ins):
        """args: HLSL argument list for P.<entry>(...); ins: {pin name: value} for the Custom node."""
        if not procedural.known(entry):
            raise Unsupported(f"{node.bl_idname} ({entry})")
        body = f"{out_decl} P.{entry}({args}); return {out_expr};"
        return self.g.custom(procedural.custom_code(entry, vec_type, body), ins, dim)

    def n_ShaderNodeTexNoise(self, node, sock, ctx):
        types = {"FBM": "fbm", "MULTIFRACTAL": "multi_fractal", "RIDGED_MULTIFRACTAL": "ridged_multi_fractal",
                 "HYBRID_MULTIFRACTAL": "hybrid_multi_fractal", "HETERO_TERRAIN": "hetero_terrain"}
        dims = getattr(node, "noise_dimensions", "3D")
        kind = types.get(getattr(node, "noise_type", "FBM"))
        if kind is None:
            raise Unsupported(f"Noise Texture type {node.noise_type}")
        entry = f"node_noise_tex_{kind}_{dims.lower()}"
        vec = {"1D": "float", "2D": "float2", "3D": "float3", "4D": "float4"}[dims]
        ins = {"Co": self._tex_vector(node, ctx), "W": self._tex_value(node, "W", ctx)}
        for pin, name in (("Scale", "Scale"), ("Detail", "Detail"), ("Roughness", "Roughness"),
                          ("Lacunarity", "Lacunarity"), ("Offs", "Offset"), ("Gain", "Gain"),
                          ("Distortion", "Distortion")):
            ins[pin] = self._tex_value(node, name, ctx)
        norm = "1.0" if getattr(node, "normalize", True) else "0.0"
        args = f"Co, W, Scale, Detail, Roughness, Lacunarity, Offs, Gain, Distortion, {norm}, v, c"
        if sock.identifier == "Color":
            return self._procedural(node, entry, vec, args, "float v; float4 c;", "c.rgb", 3, ctx, ins)
        return self._procedural(node, entry, vec, args, "float v; float4 c;", "v", 1, ctx, ins)

    def n_ShaderNodeTexVoronoi(self, node, sock, ctx):
        features = {"F1": "f1", "F2": "f2", "SMOOTH_F1": "smooth_f1", "DISTANCE_TO_EDGE": "distance_to_edge",
                    "N_SPHERE_RADIUS": "n_sphere_radius"}
        metrics = {"EUCLIDEAN": 0, "MANHATTAN": 1, "CHEBYCHEV": 2, "MINKOWSKI": 3}
        dims = getattr(node, "voronoi_dimensions", "3D")
        entry = f"node_tex_voronoi_{features[node.feature]}_{dims.lower()}"
        vec = {"1D": "float", "2D": "float2", "3D": "float3", "4D": "float4"}[dims]
        ins = {"Co": self._tex_vector(node, ctx), "W": self._tex_value(node, "W", ctx)}
        for pin, name in (("Scale", "Scale"), ("Detail", "Detail"), ("Roughness", "Roughness"),
                          ("Lacunarity", "Lacunarity"), ("Smoothness", "Smoothness"), ("Expo", "Exponent"),
                          ("Randomness", "Randomness")):
            ins[pin] = self._tex_value(node, name, ctx)
        norm = "1.0" if getattr(node, "normalize", False) else "0.0"
        args = (f"Co, W, Scale, Detail, Roughness, Lacunarity, Smoothness, Expo, Randomness, "
                f"{float(metrics[node.distance])}, {norm}, d, c, p, w, r")
        decl = "float d; float4 c; float3 p; float w; float r;"
        pick = {"Distance": ("d", 1), "Color": ("c.rgb", 3), "Position": ("p", 3), "W": ("w", 1),
                "Radius": ("r", 1)}
        expr, dim = pick.get(sock.identifier, ("d", 1))
        return self._procedural(node, entry, vec, args, decl, expr, dim, ctx, ins)

    def n_ShaderNodeTexWave(self, node, sock, ctx):
        wave = {"BANDS": 0, "RINGS": 1}[node.wave_type]
        bands = {"X": 0, "Y": 1, "Z": 2, "DIAGONAL": 3}[node.bands_direction]
        rings = {"X": 0, "Y": 1, "Z": 2, "SPHERICAL": 3}[node.rings_direction]
        profile = {"SIN": 0, "SAW": 1, "TRI": 2}[node.wave_profile]
        ins = {"Co": self._tex_vector(node, ctx)}
        for pin, name in (("Scale", "Scale"), ("Distortion", "Distortion"), ("Detail", "Detail"),
                          ("DetailScale", "Detail Scale"), ("DetailRough", "Detail Roughness"),
                          ("Phase", "Phase Offset")):
            ins[pin] = self._tex_value(node, name, ctx)
        args = (f"Co, Scale, Distortion, Detail, DetailScale, DetailRough, Phase, {float(wave)}, "
                f"{float(bands)}, {float(rings)}, {float(profile)}, c, f")
        if sock.identifier == "Color":
            return self._procedural(node, "node_tex_wave", "float3", args, "float4 c; float f;", "c.rgb", 3, ctx, ins)
        return self._procedural(node, "node_tex_wave", "float3", args, "float4 c; float f;", "f", 1, ctx, ins)

    def n_ShaderNodeTexChecker(self, node, sock, ctx):
        ins = {"Co": self._tex_vector(node, ctx), "C1": self._tex_value(node, "Color1", ctx, 3),
               "C2": self._tex_value(node, "Color2", ctx, 3), "Scale": self._tex_value(node, "Scale", ctx)}
        args = "Co, float4(C1, 1.0), float4(C2, 1.0), Scale, c, f"
        if sock.identifier == "Color":
            return self._procedural(node, "node_tex_checker", "float3", args, "float4 c; float f;", "c.rgb", 3, ctx, ins)
        return self._procedural(node, "node_tex_checker", "float3", args, "float4 c; float f;", "f", 1, ctx, ins)

    def n_ShaderNodeTexGradient(self, node, sock, ctx):
        kinds = ["LINEAR", "QUADRATIC", "EASING", "DIAGONAL", "RADIAL", "QUADRATIC_SPHERE", "SPHERICAL"]
        ins = {"Co": self._tex_vector(node, ctx)}
        args = f"Co, {float(kinds.index(node.gradient_type))}, c, f"
        if sock.identifier == "Color":
            return self._procedural(node, "node_tex_gradient", "float3", args, "float4 c; float f;", "c.rgb", 3, ctx, ins)
        return self._procedural(node, "node_tex_gradient", "float3", args, "float4 c; float f;", "f", 1, ctx, ins)

    def n_ShaderNodeTexMagic(self, node, sock, ctx):
        ins = {"Co": self._tex_vector(node, ctx), "Scale": self._tex_value(node, "Scale", ctx),
               "Distortion": self._tex_value(node, "Distortion", ctx)}
        args = f"Co, Scale, Distortion, {float(node.turbulence_depth)}, c, f"
        if sock.identifier == "Color":
            return self._procedural(node, "node_tex_magic", "float3", args, "float4 c; float f;", "c.rgb", 3, ctx, ins)
        return self._procedural(node, "node_tex_magic", "float3", args, "float4 c; float f;", "f", 1, ctx, ins)

    def n_ShaderNodeTexBrick(self, node, sock, ctx):
        ins = {"Co": self._tex_vector(node, ctx), "C1": self._tex_value(node, "Color1", ctx, 3),
               "C2": self._tex_value(node, "Color2", ctx, 3), "Mortar": self._tex_value(node, "Mortar", ctx, 3)}
        for pin, name in (("Scale", "Scale"), ("MortarSize", "Mortar Size"), ("MortarSmooth", "Mortar Smooth"),
                          ("Bias", "Bias"), ("BrickWidth", "Brick Width"), ("RowHeight", "Row Height")):
            ins[pin] = self._tex_value(node, name, ctx)
        args = (f"Co, float4(C1, 1.0), float4(C2, 1.0), float4(Mortar, 1.0), Scale, MortarSize, MortarSmooth, "
                f"Bias, BrickWidth, RowHeight, {float(node.offset)}, {float(node.offset_frequency)}, "
                f"{float(node.squash)}, {float(node.squash_frequency)}, c, f")
        if sock.identifier == "Color":
            return self._procedural(node, "node_tex_brick", "float3", args, "float4 c; float f;", "c.rgb", 3, ctx, ins)
        return self._procedural(node, "node_tex_brick", "float3", args, "float4 c; float f;", "f", 1, ctx, ins)

    def n_ShaderNodeTexWhiteNoise(self, node, sock, ctx):
        dims = getattr(node, "noise_dimensions", "3D")
        vec = {"1D": "float", "2D": "float2", "3D": "float3", "4D": "float4"}[dims]
        ins = {"Co": self._tex_vector(node, ctx, default="position"), "W": self._tex_value(node, "W", ctx)}
        entry = f"node_white_noise_{dims.lower()}"
        if sock.identifier == "Color":
            return self._procedural(node, entry, vec, "Co, W, v, c", "float v; float4 c;", "c.rgb", 3, ctx, ins)
        return self._procedural(node, entry, vec, "Co, W, v, c", "float v; float4 c;", "v", 1, ctx, ins)

    # ---- textures
    def n_ShaderNodeTexImage(self, node, sock, ctx):
        key = (ctx, node.name, "__tex__")
        if key not in self._cache:
            img = node.image
            if img is not None and img.source == "TILED":
                raise Unsupported("UDIM image")
            if node.projection != "FLAT":
                raise Unsupported(f"image projection {node.projection}")
            vec = node.inputs["Vector"]
            if vec.is_linked:
                v = self.input(node, vec, ctx, 3)
                uvs = self.g.append(self.g.mask(v, "r"), self.g.oneminus(self.g.mask(v, "g")))
            else:
                uvs = None
            data = img is not None and (img.colorspace_settings.is_data or
                                        img.colorspace_settings.name in ("Non-Color", "Linear Rec.709", "Raw"))
            index = len(self.textures)
            name = self._unique_tex_name(node.label or node.name)
            self.textures.append({"name": name, "image": img.name if img else None,
                                  "sampler": "linear" if data else "color"})
            if img is None:
                self._cache[key] = None
            else:
                tex = self.g.node("texture", {"param": name, "sampler": "linear" if data else "color",
                                              "slot": index}, {"UVs": uvs} if uvs is not None else {}, 3)
                rgb, alpha = self.g.output(tex.id, "RGB", 3), self.g.output(tex.id, "A", 1)
                if img.alpha_mode == "STRAIGHT" and img.channels == 4:
                    # Blender multiplies colour by alpha for 'Straight' images (in sRGB for colour images);
                    # 'Channel Packed' and 'None' leave colour alone.
                    rgb = self.g.mul(rgb, alpha) if data else self.g.custom(PREMUL_SRGB, {"C": rgb, "A": alpha}, 3)
                self._cache[key] = (rgb, alpha)
        tex = self._cache[key]
        if tex is None:
            return Lit((1.0, 0.0, 1.0)) if sock.identifier == "Color" else Lit(0.0)
        return tex[1] if sock.identifier == "Alpha" else tex[0]

    def _unique_tex_name(self, name):
        taken = {t["name"] for t in self.textures}
        base, n = name, 2
        while name in taken:
            name = f"{base}_{n}"
            n += 1
        return name

    # ---- colour
    def n_ShaderNodeSeparateColor(self, node, sock, ctx):
        c = self.input(node, node.inputs[0], ctx, 3)
        mode = getattr(node, "mode", "RGB")
        if mode != "RGB":
            c = self.hsv(c, mode)
        return self.g.mask(c, {"Red": "r", "Green": "g", "Blue": "b"}.get(sock.identifier, "r"))

    def n_ShaderNodeSeparateRGB(self, node, sock, ctx):
        c = self.input(node, node.inputs[0], ctx, 3)
        return self.g.mask(c, {"R": "r", "G": "g", "B": "b"}[sock.identifier])

    def n_ShaderNodeSeparateXYZ(self, node, sock, ctx):
        c = self.input(node, node.inputs[0], ctx, 3)
        return self.g.mask(c, sock.identifier.lower())

    def n_ShaderNodeCombineColor(self, node, sock, ctx):
        parts = [self.input(node, s, ctx, 1) for s in node.inputs[:3]]
        c = self.g.append(*parts)
        mode = getattr(node, "mode", "RGB")
        if mode == "HSV":
            c = self.g.custom(HSV_TO_RGB + "return F.hsv2rgb(C);", {"C": c}, 3)
        elif mode != "RGB":
            raise Unsupported(f"Combine Color {mode}")
        return c

    def n_ShaderNodeCombineRGB(self, node, sock, ctx):
        return self.g.append(*[self.input(node, s, ctx, 1) for s in node.inputs[:3]])

    n_ShaderNodeCombineXYZ = n_ShaderNodeCombineRGB

    def hsv(self, c, mode):
        if mode != "HSV":
            raise Unsupported(f"Separate Color {mode}")
        return self.g.custom(RGB_TO_HSV + "return F.rgb2hsv(C);", {"C": c}, 3)

    def n_ShaderNodeRGBToBW(self, node, sock, ctx):
        return self.g.dot(self.input(node, node.inputs[0], ctx, 3), Lit(LUMA))

    def n_ShaderNodeInvert(self, node, sock, ctx):
        fac = self.input(node, node.inputs["Fac"], ctx, 1)
        c = self.input(node, node.inputs["Color"], ctx, 3)
        return self.g.lerp(c, self.g.oneminus(c), fac)

    def n_ShaderNodeGamma(self, node, sock, ctx):
        c = self.input(node, node.inputs["Color"], ctx, 3)
        gamma = self.input(node, node.inputs["Gamma"], ctx, 1)
        return self.g.pow(self.g.minmax("max", c, Lit(0.0)), gamma)

    def n_ShaderNodeBrightContrast(self, node, sock, ctx):
        c = self.input(node, node.inputs["Color"], ctx, 3)
        bright = self.input(node, node.inputs["Bright"], ctx, 1)
        contrast = self.input(node, node.inputs["Contrast"], ctx, 1)
        g = self.g
        a = g.add(Lit(1.0), contrast)
        b = g.sub(bright, g.mul(contrast, Lit(0.5)))
        return g.minmax("max", g.add(g.mul(a, c), b), Lit(0.0))

    def n_ShaderNodeHueSaturation(self, node, sock, ctx):
        I = node.inputs
        vals = {"H": self.input(node, I["Hue"], ctx, 1), "S": self.input(node, I["Saturation"], ctx, 1),
                "V": self.input(node, I["Value"], ctx, 1), "F2": self.input(node, I["Fac"], ctx, 1),
                "C": self.input(node, I["Color"], ctx, 3)}
        return self.g.custom(HSV_BOTH + HUE_SAT, vals, 3)

    def n_ShaderNodeValToRGB(self, node, sock, ctx):
        """Colour Ramp as a chain of blends; stop positions and colours are values like any other."""
        g = self.g
        x = self.input(node, node.inputs["Fac"], ctx, 1)
        ramp = node.color_ramp
        if ramp.color_mode != "RGB" or ramp.interpolation not in ("LINEAR", "CONSTANT", "EASE"):
            raise Unsupported(f"Color Ramp ({ramp.color_mode} / {ramp.interpolation})")
        key = (ctx, node.name, "__ramp__")
        if key not in self._cache:
            stops = sorted(ramp.elements, key=lambda e: e.position)
            pos = [self.slot(float(e.position), f"{node.label or node.name} stop {i + 1}", False)
                   for i, e in enumerate(stops)]
            cols = [self.slot(list(e.color)[:3], f"{node.label or node.name} color {i + 1}", False)
                    for i, e in enumerate(stops)]
            alphas = [self.slot(float(e.color[3]), f"{node.label or node.name} alpha {i + 1}", False)
                      for i, e in enumerate(stops)]
            col, alpha = cols[0], alphas[0]
            for i in range(1, len(stops)):
                if ramp.interpolation == "CONSTANT":
                    t = g.custom("return X >= P ? 1.0 : 0.0;", {"X": x, "P": pos[i]}, 1)
                else:
                    t = g.saturate(g.div(g.sub(x, pos[i - 1]), g.sub(pos[i], pos[i - 1])))
                    if ramp.interpolation == "EASE":
                        t = g.custom("return X * X * (3.0 - 2.0 * X);", {"X": t}, 1)
                col = g.lerp(col, cols[i], t)
                alpha = g.lerp(alpha, alphas[i], t)
            self._cache[key] = (col, alpha)
        col, alpha = self._cache[key]
        return alpha if sock.identifier == "Alpha" else col

    # ---- mixing
    def blend(self, mode, a, b, fac, clamp):
        g = self.g
        if mode == "MIX":
            out = g.lerp(a, b, fac)
        elif mode == "MULTIPLY":
            out = g.lerp(a, g.mul(a, b), fac)
        elif mode == "ADD":
            out = g.lerp(a, g.add(a, b), fac)
        elif mode == "SUBTRACT":
            out = g.lerp(a, g.sub(a, b), fac)
        elif mode == "SCREEN":
            out = g.oneminus(g.mul(g.oneminus(a), g.lerp(Lit(1.0), g.oneminus(b), fac)))
        elif mode == "DIVIDE":
            out = g.lerp(a, g.div(a, b), fac)
        elif mode == "DIFFERENCE":
            out = g.lerp(a, g.unary("abs", g.sub(a, b), abs), fac)
        elif mode == "DARKEN":
            out = g.lerp(a, g.minmax("min", a, b), fac)
        elif mode == "LIGHTEN":
            out = g.lerp(a, g.minmax("max", a, b), fac)
        elif mode == "OVERLAY":
            out = g.custom("float3 lo = 2.0 * A * B; float3 hi = 1.0 - 2.0 * (1.0 - A) * (1.0 - B);"
                           " return lerp(A, lerp(lo, hi, step(0.5, A)), F);", {"A": a, "B": b, "F": fac}, 3)
        elif mode == "SOFT_LIGHT":
            out = g.custom("float3 scr = 1.0 - (1.0 - B) * (1.0 - A);"
                           " return lerp(A, (1.0 - A) * B * A + A * scr, F);", {"A": a, "B": b, "F": fac}, 3)
        elif mode == "LINEAR_LIGHT":
            out = g.lerp(a, g.add(a, g.sub(g.mul(b, Lit(2.0)), Lit(1.0))), fac)
        else:
            raise Unsupported(f"Mix blend mode {mode}")
        return g.saturate(out) if clamp else out

    def n_ShaderNodeMixRGB(self, node, sock, ctx):
        I = node.inputs
        fac = self.input(node, I["Fac"], ctx, 1)
        a = self.input(node, I["Color1"], ctx, 3)
        b = self.input(node, I["Color2"], ctx, 3)
        return self.blend(node.blend_type, a, b, fac, node.use_clamp)

    def n_ShaderNodeMix(self, node, sock, ctx):
        dt = node.data_type
        ins = [s for s in node.inputs if s.enabled]
        fac_s = ins[0]
        want = 1 if dt == "FLOAT" else 3
        fac = self.input(node, fac_s, ctx, 1 if getattr(node, "factor_mode", "UNIFORM") == "UNIFORM" or dt != "VECTOR" else 3)
        if getattr(node, "clamp_factor", True):
            fac = self.g.saturate(fac)
        a = self.input(node, ins[1], ctx, want)
        b = self.input(node, ins[2], ctx, want)
        if dt == "RGBA":
            return self.blend(node.blend_type, a, b, fac, getattr(node, "clamp_result", False))
        if dt == "ROTATION":
            raise Unsupported("Mix (Rotation)")
        return self.g.lerp(a, b, fac)

    # ---- math
    MATH = {
        "ADD": lambda s, a, b, c: s.g.add(a, b),
        "SUBTRACT": lambda s, a, b, c: s.g.sub(a, b),
        "MULTIPLY": lambda s, a, b, c: s.g.mul(a, b),
        "DIVIDE": lambda s, a, b, c: s.g.div(a, b),
        "MULTIPLY_ADD": lambda s, a, b, c: s.g.add(s.g.mul(a, b), c),
        "POWER": lambda s, a, b, c: s.g.custom("return A >= 0 ? pow(A, B) : ((frac(B) == 0) ? pow(abs(A), B) * (fmod(abs(B), 2) == 1 ? -1 : 1) : 0);", {"A": a, "B": b}, 1),
        "LOGARITHM": lambda s, a, b, c: s.g.custom("return (A > 0 && B > 0) ? log(A) / log(B) : 0;", {"A": a, "B": b}, 1),
        "SQRT": lambda s, a, b, c: s.g.custom("return A > 0 ? sqrt(A) : 0;", {"A": a}, 1),
        "INVERSE_SQRT": lambda s, a, b, c: s.g.custom("return A > 0 ? rsqrt(A) : 0;", {"A": a}, 1),
        "ABSOLUTE": lambda s, a, b, c: s.g.unary("abs", a, abs),
        "EXPONENT": lambda s, a, b, c: s.g.custom("return exp(A);", {"A": a}, 1),
        "MINIMUM": lambda s, a, b, c: s.g.minmax("min", a, b),
        "MAXIMUM": lambda s, a, b, c: s.g.minmax("max", a, b),
        "LESS_THAN": lambda s, a, b, c: s.g.custom("return A < B ? 1.0 : 0.0;", {"A": a, "B": b}, 1),
        "GREATER_THAN": lambda s, a, b, c: s.g.custom("return A > B ? 1.0 : 0.0;", {"A": a, "B": b}, 1),
        "SIGN": lambda s, a, b, c: s.g.custom("return sign(A);", {"A": a}, 1),
        "COMPARE": lambda s, a, b, c: s.g.custom("return abs(A - B) <= max(C, 1e-5) ? 1.0 : 0.0;", {"A": a, "B": b, "C": c}, 1),
        "SMOOTH_MIN": lambda s, a, b, c: s.g.custom("if (C != 0) { float h = max(C - abs(A - B), 0.0) / C; return min(A, B) - h * h * h * C * (1.0 / 6.0); } return min(A, B);", {"A": a, "B": b, "C": c}, 1),
        "SMOOTH_MAX": lambda s, a, b, c: s.g.custom("if (C != 0) { float h = max(C - abs(A - B), 0.0) / C; return max(A, B) + h * h * h * C * (1.0 / 6.0); } return max(A, B);", {"A": a, "B": b, "C": c}, 1),
        "ROUND": lambda s, a, b, c: s.g.custom("return floor(A + 0.5);", {"A": a}, 1),
        "FLOOR": lambda s, a, b, c: s.g.unary("floor", a, math.floor),
        "CEIL": lambda s, a, b, c: s.g.unary("ceil", a, math.ceil),
        "TRUNC": lambda s, a, b, c: s.g.custom("return trunc(A);", {"A": a}, 1),
        "FRACT": lambda s, a, b, c: s.g.custom("return A - floor(A);", {"A": a}, 1),
        "MODULO": lambda s, a, b, c: s.g.custom("return B != 0 ? fmod(A, B) : 0;", {"A": a, "B": b}, 1),
        "FLOORED_MODULO": lambda s, a, b, c: s.g.custom("return B != 0 ? A - floor(A / B) * B : 0;", {"A": a, "B": b}, 1),
        "WRAP": lambda s, a, b, c: s.g.custom("float r = B - C; return r != 0 ? A - r * floor((A - C) / r) : C;", {"A": a, "B": b, "C": c}, 1),
        "SNAP": lambda s, a, b, c: s.g.custom("return B != 0 ? floor(A / B) * B : 0;", {"A": a, "B": b}, 1),
        "PINGPONG": lambda s, a, b, c: s.g.custom("return B != 0 ? abs(frac((A - B) / (B * 2.0)) * B * 2.0 - B) : 0;", {"A": a, "B": b}, 1),
        "SINE": lambda s, a, b, c: s.g.custom("return sin(A);", {"A": a}, 1),
        "COSINE": lambda s, a, b, c: s.g.custom("return cos(A);", {"A": a}, 1),
        "TANGENT": lambda s, a, b, c: s.g.custom("return tan(A);", {"A": a}, 1),
        "ARCSINE": lambda s, a, b, c: s.g.custom("return (A <= 1 && A >= -1) ? asin(A) : 0;", {"A": a}, 1),
        "ARCCOSINE": lambda s, a, b, c: s.g.custom("return (A <= 1 && A >= -1) ? acos(A) : 0;", {"A": a}, 1),
        "ARCTANGENT": lambda s, a, b, c: s.g.custom("return atan(A);", {"A": a}, 1),
        "ARCTAN2": lambda s, a, b, c: s.g.custom("return atan2(A, B);", {"A": a, "B": b}, 1),
        "SINH": lambda s, a, b, c: s.g.custom("return sinh(A);", {"A": a}, 1),
        "COSH": lambda s, a, b, c: s.g.custom("return cosh(A);", {"A": a}, 1),
        "TANH": lambda s, a, b, c: s.g.custom("return tanh(A);", {"A": a}, 1),
        "RADIANS": lambda s, a, b, c: s.g.mul(a, Lit(math.pi / 180.0)),
        "DEGREES": lambda s, a, b, c: s.g.mul(a, Lit(180.0 / math.pi)),
    }
    MATH_PY = {
        "POWER": lambda a, b, c: a ** b if a >= 0 or float(b).is_integer() else 0.0,
        "LESS_THAN": lambda a, b, c: 1.0 if a < b else 0.0,
        "GREATER_THAN": lambda a, b, c: 1.0 if a > b else 0.0,
        "SQRT": lambda a, b, c: math.sqrt(a) if a > 0 else 0.0,
        "FRACT": lambda a, b, c: a - math.floor(a),
        "ROUND": lambda a, b, c: math.floor(a + 0.5),
        "SINE": lambda a, b, c: math.sin(a), "COSINE": lambda a, b, c: math.cos(a),
        "MODULO": lambda a, b, c: math.fmod(a, b) if b != 0 else 0.0,
        "SIGN": lambda a, b, c: (a > 0) - (a < 0),
    }

    def n_ShaderNodeMath(self, node, sock, ctx):
        ins = [s for s in node.inputs if s.enabled]
        vals = [self.input(node, s, ctx, 1) for s in ins] + [Lit(0.0)] * 3
        a, b, c = vals[:3]
        op = node.operation
        if op not in self.MATH:
            raise Unsupported(f"Math {op}")
        if all(isinstance(v, Lit) for v in (a, b, c)) and op in self.MATH_PY:
            out = Lit(self.MATH_PY[op](a.v, b.v, c.v))
        else:
            out = self.MATH[op](self, a, b, c)
        return self.g.saturate(out) if node.use_clamp else out

    def n_ShaderNodeVectorMath(self, node, sock, ctx):
        op = node.operation
        ins = [s for s in node.inputs if s.enabled]
        vals = [self.input(node, s, ctx) for s in ins]
        g = self.g
        a = vals[0] if vals else Lit((0.0, 0.0, 0.0))
        b = vals[1] if len(vals) > 1 else Lit((0.0, 0.0, 0.0))
        simple = {"ADD": g.add, "SUBTRACT": g.sub, "MULTIPLY": g.mul, "DIVIDE": g.div}
        if op in simple:
            out = simple[op](a, b)
        elif op == "SCALE":
            out = g.mul(a, b)
        elif op == "DOT_PRODUCT":
            out = g.dot(a, b)
        elif op == "CROSS_PRODUCT":
            out = g.custom("return cross(A, B);", {"A": a, "B": b}, 3)
        elif op == "NORMALIZE":
            out = g.custom("float l = length(A); return l > 0 ? A / l : 0;", {"A": a}, 3)
        elif op == "LENGTH":
            out = g.custom("return length(A);", {"A": a}, 1)
        elif op == "DISTANCE":
            out = g.custom("return distance(A, B);", {"A": a, "B": b}, 1)
        elif op in ("MINIMUM", "MAXIMUM"):
            out = g.minmax("min" if op == "MINIMUM" else "max", a, b)
        elif op in ("FLOOR", "CEIL", "ABSOLUTE"):
            out = g.unary({"FLOOR": "floor", "CEIL": "ceil", "ABSOLUTE": "abs"}[op], a,
                          {"FLOOR": math.floor, "CEIL": math.ceil, "ABSOLUTE": abs}[op])
        elif op == "FRACTION":
            out = g.custom("return A - floor(A);", {"A": a}, 3)
        elif op == "MULTIPLY_ADD":
            out = g.add(g.mul(a, b), vals[2])
        else:
            raise Unsupported(f"Vector Math {op}")
        if sock.type == "VALUE" and out.dim == 3:
            out = g.to_value(out, "VECTOR")
        return out

    def n_ShaderNodeClamp(self, node, sock, ctx):
        x = self.input(node, node.inputs["Value"], ctx, 1)
        lo = self.input(node, node.inputs["Min"], ctx, 1)
        hi = self.input(node, node.inputs["Max"], ctx, 1)
        if node.clamp_type == "RANGE":
            return self.g.custom("return clamp(X, min(L, H), max(L, H));", {"X": x, "L": lo, "H": hi}, 1)
        return self.g.clamp(x, lo, hi)

    def n_ShaderNodeMapRange(self, node, sock, ctx):
        if node.data_type != "FLOAT":
            raise Unsupported("Map Range (vector)")
        I = node.inputs
        names = ["Value", "From Min", "From Max", "To Min", "To Max"]
        vals = {n: self.input(node, I[n], ctx, 1) for n in names}
        g = self.g
        x, a, b, c, d = (vals[n] for n in names)
        if node.interpolation_type == "LINEAR":
            t = g.div(g.sub(x, a), g.sub(b, a))
        elif node.interpolation_type == "STEPPED":
            steps = self.input(node, I["Steps"], ctx, 1)
            t = g.custom("float t = (B - A) != 0 ? (X - A) / (B - A) : 0; return S > 0 ? floor(t * (S + 1.0)) / S : t;",
                         {"X": x, "A": a, "B": b, "S": steps}, 1)
        else:
            k = "t * t * (3.0 - 2.0 * t)" if node.interpolation_type == "SMOOTHSTEP" else \
                "t * t * t * (t * (t * 6.0 - 15.0) + 10.0)"
            t = g.custom(f"float t = (B - A) != 0 ? saturate((X - A) / (B - A)) : 0; return {k};",
                         {"X": x, "A": a, "B": b}, 1)
        out = g.add(c, g.mul(t, g.sub(d, c)))
        if node.clamp and node.interpolation_type in ("LINEAR", "STEPPED"):
            out = g.custom("return clamp(X, min(C, D), max(C, D));", {"X": out, "C": c, "D": d}, 1)
        return out

    def n_ShaderNodeMapping(self, node, sock, ctx):
        I = node.inputs
        v = self.input(node, I["Vector"], ctx, 3)
        kind = node.vector_type
        loc = self.input(node, I["Location"], ctx, 3) if I["Location"].enabled else Lit((0.0, 0.0, 0.0))
        rot = self.input(node, I["Rotation"], ctx, 3)
        scale = self.input(node, I["Scale"], ctx, 3) if I["Scale"].enabled else Lit((1.0, 1.0, 1.0))
        g = self.g
        if isinstance(rot, Lit) and rot.is_(0):
            if kind == "POINT":
                return g.add(g.mul(v, scale), loc)
            if kind == "TEXTURE":
                return g.div(g.sub(v, loc), scale)
            if kind == "VECTOR":
                return g.mul(v, scale)
            return g.custom("float l = length(V / S); return l > 0 ? (V / S) / l : 0;", {"V": v, "S": scale}, 3)
        code = EULER + {
            "POINT": "return mul(F.euler(R), V * S) + L;",
            "TEXTURE": "return mul(transpose(F.euler(R)), (V - L)) / S;",
            "VECTOR": "return mul(F.euler(R), V * S);",
            "NORMAL": "float3 n = mul(F.euler(R), V / S); float l = length(n); return l > 0 ? n / l : 0;",
        }[kind]
        return g.custom(code, {"V": v, "L": loc, "R": rot, "S": scale}, 3)

    # ---- materials
    def material(self, mat):
        tree = mat.node_tree
        out = None
        for target in ("ALL", "EEVEE", "CYCLES"):
            out = tree.get_output_node(target) if tree else None
            if out is not None:
                break
        if out is None:
            raise Unsupported("no Material Output")
        surf = out.inputs["Surface"]
        if out.inputs.get("Volume") is not None and out.inputs["Volume"].is_linked and not surf.is_linked:
            raise Unsupported("volume-only material")
        ch = self.shader_in(out, surf, ())
        if not ch:
            raise Unsupported("no surface shader")
        if out.inputs.get("Displacement") is not None and out.inputs["Displacement"].is_linked:
            self.notes.append("Displacement is not rebuilt")
        return ch


# --------------------------------------------------------------------------- HLSL snippets
SAFE_DIV = "return A * abs(sign(B)) / (B + 1.0 - abs(sign(B)));"
PREMUL_SRGB = """
float3 c = max(C, 0);
float3 s = lerp(c * 12.92, 1.055 * pow(c, 1.0 / 2.4) - 0.055, step(0.0031308, c)) * A;
return lerp(s / 12.92, pow((s + 0.055) / 1.055, 2.4), step(0.04045, s));
"""
# Custom node bodies become the body of a function in Unreal's shader, so helper functions are
# wrapped in a local struct (the usual way to have functions inside a Custom node).
_RGB2HSV = """
    float3 rgb2hsv(float3 c) {
        float cmax = max(c.r, max(c.g, c.b)), cmin = min(c.r, min(c.g, c.b)), d = cmax - cmin;
        float h = 0, s = cmax != 0 ? d / cmax : 0;
        if (s != 0) {
            float3 cc = (cmax.xxx - c) / d;
            if (c.r == cmax) h = cc.b - cc.g; else if (c.g == cmax) h = 2.0 + cc.r - cc.b; else h = 4.0 + cc.g - cc.r;
            h /= 6.0; if (h < 0) h += 1.0;
        }
        return float3(h, s, cmax);
    }
"""
_HSV2RGB = """
    float3 hsv2rgb(float3 hsv) {
        float h = hsv.x, s = hsv.y, v = hsv.z;
        if (s == 0) return v.xxx;
        if (h == 1.0) h = 0.0;
        h *= 6.0; float i = floor(h), f = h - i;
        float p = v * (1.0 - s), q = v * (1.0 - s * f), t = v * (1.0 - s * (1.0 - f));
        if (i == 0) return float3(v, t, p); if (i == 1) return float3(q, v, p); if (i == 2) return float3(p, v, t);
        if (i == 3) return float3(p, q, v); if (i == 4) return float3(t, p, v); return float3(v, p, q);
    }
"""
RGB_TO_HSV = "struct BBF {" + _RGB2HSV + "}; BBF F;\n"
HSV_TO_RGB = "struct BBF {" + _HSV2RGB + "}; BBF F;\n"
HSV_BOTH = "struct BBF {" + _RGB2HSV + _HSV2RGB + "}; BBF F;\n"
HUE_SAT = """
float3 hsv = F.rgb2hsv(C);
hsv.x = frac(hsv.x + H + 0.5);
hsv.y = saturate(hsv.y * S);
hsv.z = hsv.z * V;
return lerp(C, max(F.hsv2rgb(hsv), 0), F2);
"""
EULER = """struct BBF {
    float3x3 euler(float3 r) {
        float cx = cos(r.x), sx = sin(r.x), cy = cos(r.y), sy = sin(r.y), cz = cos(r.z), sz = sin(r.z);
        return float3x3(cy * cz, sy * sx * cz - cx * sz, sy * cx * cz + sx * sz,
                        cy * sz, sy * sx * sz + cx * cz, sy * cx * sz - sx * cz,
                        -sy, cy * sx, cy * cx);
    }
}; BBF F;
"""


# --------------------------------------------------------------------------- families
def _close(a, b):
    if isinstance(a, list) or isinstance(b, list):
        return isinstance(a, list) and isinstance(b, list) and len(a) == len(b) and \
            all(abs(x - y) < 1e-6 for x, y in zip(a, b))
    return abs(a - b) < 1e-6


def _finish(compiler, ch, soft):
    """Material outputs + blend mode from the closure channels. soft: blend mode to use if the alpha
    isn't plain 1 (alpha.Reader.blend)."""
    g = compiler.g
    outputs = {}
    for k, prop in (("base_color", "BaseColor"), ("metallic", "Metallic"), ("specular", "Specular"),
                    ("roughness", "Roughness"), ("emissive", "EmissiveColor"), ("normal", "Normal")):
        v = ch.get(k)
        if v is None:
            continue
        if isinstance(v, Lit) and (k == "normal" or (k == "emissive" and v.is_(0))):
            continue
        outputs[prop] = g._ref(v)
    alpha = ch.get("alpha", Lit(1.0))
    if isinstance(alpha, Lit) and alpha.v >= 0.999:
        blend = "opaque"
    else:
        blend = soft
        outputs["Opacity" if blend == "translucent" else "OpacityMask"] = g._ref(alpha)
    return outputs, blend


def compile_function(tree, name):
    c = Compiler(as_function=name)
    out = next((n for n in tree.nodes if n.bl_idname == "NodeGroupOutput" and n.is_active_output), None) \
        or next((n for n in tree.nodes if n.bl_idname == "NodeGroupOutput"), None)
    inputs = []
    for it in tree.interface.items_tree:
        if getattr(it, "item_type", "") == "SOCKET" and it.in_out == "INPUT" and it.socket_type != "NodeSocketShader":
            inputs.append({"name": it.name, "dim": 1 if it.socket_type in ("NodeSocketFloat", "NodeSocketInt",
                                                                             "NodeSocketBool") else 3})
    outputs = []
    if out is not None:
        for s in out.inputs:
            if s.type in ("SHADER", "CUSTOM") or not s.name:
                continue
            v = c.input(out, s, (), _sock_dim(s))
            c.g.node("fn_output", {"name": s.name, "index": len(outputs)}, {"": v}, _sock_dim(s))
            outputs.append({"name": s.name, "dim": _sock_dim(s)})
    for i, inp in enumerate(inputs):           # inputs nobody reads still appear on the function
        c.g.node("fn_input", {"name": inp["name"], "dim": inp["dim"], "index": i}, {}, inp["dim"])
    return {"name": name, "nodes": c.g.nodes, "inputs": inputs, "outputs": outputs, "notes": c.notes,
            "textures": c.textures, "calls": sorted(c.calls)}, c.calls


def family_key(mat, uv_names, blend, alpha_group=None):
    """Same node setup (types, settings, wiring) + same blend settings = same family."""
    c = Compiler(uv_names, policy="all")
    ch = c.material(mat)
    outputs, _ = _finish(c, ch, blend)
    if alpha_group:                     # same nodes, but needs another base material
        outputs["alpha"] = alpha_group
    shape = json.dumps([[{k: v for k, v in n.items() if k != "id"} for n in c.g.nodes], outputs,
                        [(s["kind"]) for s in c.slots], [t["sampler"] for t in c.textures],
                        [(sig if fn else None) for sig, _, fn in c.groups],
                        getattr(mat, "surface_render_method", None), mat.use_backface_culling], sort_keys=True,
                       default=str)
    return hashlib.sha1(shape.encode()).hexdigest()[:12]


def build_families(mats, uv_lookup, names, report, alpha=None):
    """mats: Blender materials to rebuild. uv_lookup(mat) -> UV map names of a mesh using it.
    Returns (families, functions, members, failed) where
      families: {family id: base material description}
      functions: {function name: description}
      members: {material name: {"family", "scalars", "vectors", "textures", "blend_mode", "two_sided"}}
      failed: {material name: reason}"""
    keyed, failed = {}, {}
    alpha = alpha or alpha_mod.Reader()
    for mat in mats:
        try:
            keyed.setdefault(family_key(mat, uv_lookup(mat), alpha.blend(mat), alpha.group(mat)), []).append(mat)
        except Unsupported as exc:
            failed[mat.name] = str(exc)
        except Exception as exc:          # never let one odd material stop the export
            failed[mat.name] = f"could not be read ({exc})"
    families, functions, members = {}, {}, {}
    fn_trees = {}
    for fid, group in sorted(keyed.items(), key=lambda kv: sorted(m.name for m in kv[1])[0]):
        group = sorted(group, key=lambda m: m.name)
        result = _build_family(fid, group, uv_lookup, names, alpha)
        if result is None:              # values didn't line up: every material on its own
            for m in group:
                r = _build_family(fid + "_" + safe(m.name), [m], uv_lookup, names, alpha)
                if r is None:
                    failed[m.name] = "could not be rebuilt"
                    continue
                fam, mems, calls = r
                families[fam["id"]] = fam
                members.update(mems)
                fn_trees.update(calls)
            continue
        fam, mems, calls = result
        families[fam["id"]] = fam
        members.update(mems)
        fn_trees.update(calls)
    pending = dict(fn_trees)
    while pending:
        name, tree = pending.popitem()
        if name in functions:
            continue
        try:
            desc, calls = compile_function(tree, name)
        except Unsupported as exc:
            report.warn(f"node group '{tree.name}' can't become a Material Function ({exc})")
            continue
        functions[name] = desc
        for n, t in calls.items():
            if n not in functions:
                pending[n] = t
    return families, functions, members, failed


def _build_family(fid, group, uv_lookup, names, alpha):
    inline = set()
    for _ in range(3):
        collects = []
        for m in group:
            c = Compiler(uv_lookup(m), inline=frozenset(inline))
            ch = c.material(m)
            _finish(c, ch, alpha.blend(m))
            collects.append(c)
        n_slots = {len(c.slots) for c in collects}
        n_tex = {len(c.textures) for c in collects}
        if len(n_slots) != 1 or len(n_tex) != 1:
            return None
        # A group becomes a function only if every material uses identical copies of it.
        bad = {i for i in range(len(collects[0].groups))
               if collects[0].groups[i][2] and len({c.groups[i][0] for c in collects}) > 1}
        if not bad - inline:
            break
        inline |= bad
    first = collects[0]
    policy, params, taken = [], [], set()
    for i, s in enumerate(first.slots):
        values = [c.slots[i]["value"] for c in collects]
        varies = any(not _close(v, values[0]) for v in values[1:])
        if varies or s["named"]:
            base = re.sub(r"\s+", " ", s["name"]).strip() or f"Value{i}"
            name, k = base, 2
            while name in taken:
                name = f"{base}_{k}"
                k += 1
            taken.add(name)
            policy.append(("param", name))
            params.append({"name": name, "kind": s["kind"], "slot": i})
        else:
            policy.append(("lit", None))
    build = Compiler(uv_lookup(group[0]), policy=policy, inline=frozenset(inline))
    ch = build.material(group[0])
    outputs, blend = _finish(build, ch, alpha.blend(group[0]))
    base_name = names.make("M_", safe(group[0].name) + "_Base")
    tex_params = [{"name": t["name"], "sampler": t["sampler"], "default": t["image"]} for t in first.textures]
    fam = {"id": fid, "name": base_name, "blend_mode": blend, "two_sided": not group[0].use_backface_culling,
           "clip": 0.5, "nodes": build.g.nodes, "outputs": outputs,
           "scalars": [{"name": p["name"], "default": first.slots[p["slot"]]["value"]} for p in params if p["kind"] == "scalar"],
           "vectors": [{"name": p["name"], "default": list(first.slots[p["slot"]]["value"])[:3] + [1.0]}
                       for p in params if p["kind"] == "vector"],
           "textures": tex_params, "functions": sorted(build.calls), "notes": sorted(set(build.notes)),
           "members": [m.name for m in group]}
    mems = {}
    for m, c in zip(group, collects):
        mems[m.name] = {
            "family": fid, "blend_mode": blend, "two_sided": not m.use_backface_culling,
            "scalars": {p["name"]: float(c.slots[p["slot"]]["value"]) for p in params if p["kind"] == "scalar"},
            "vectors": {p["name"]: list(c.slots[p["slot"]]["value"])[:3] + [1.0] for p in params if p["kind"] == "vector"},
            "textures": {t["name"]: tex["image"] for t, tex in zip(first.textures, c.textures)},
            "samplers": {t["name"]: t["sampler"] for t in first.textures},
        }
    return fam, mems, build.calls

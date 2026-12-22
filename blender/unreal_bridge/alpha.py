# SPDX-License-Identifier: GPL-3.0-or-later
"""Is a material's alpha a hard cutout or does it have real in-between values?

Blender's default Render Method (Dithered) shows both correctly, so nobody changes it, but Unreal
needs to be told: Masked cuts every pixel to fully on or off, Translucent keeps the greys. This
follows the nodes behind the alpha, works the values out on a grid with numpy and looks at them.
Nodes it doesn't know count as "any value", so a Greater Than after them is still a cutout."""
import numpy as np

GRID = 1024                     # textures are looked at up to this size
LOW, HIGH = 0.05, 0.95          # values between these are "in between"
CORE_SHARE = 0.06               # in-between areas wider than a soft edge, as a share of the visible surface
MID_SHARE = 0.40                # or this much in-between in total (hair, noise)
STEPS = {'GREATER_THAN', 'LESS_THAN', 'COMPARE', 'SIGN', 'ROUND', 'FLOOR', 'CEIL', 'TRUNC'}
LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)


class _Unknown(Exception):
    pass


def _erode(m, r):
    """True only where everything within r pixels is True too."""
    for axis in (0, 1):
        src = m.copy()
        n = m.shape[axis]
        for d in range(1, min(r, n - 1) + 1):
            for sign in (1, -1):
                shifted = np.zeros_like(src)
                a, b = [slice(None)] * 2, [slice(None)] * 2
                a[axis], b[axis] = (slice(d, None), slice(None, -d)) if sign > 0 else (slice(None, -d), slice(d, None))
                shifted[tuple(a)] = src[tuple(b)]
                m = m & shifted
    return m


def classify(values):
    """'opaque', 'cutout' or 'soft' for a 2D array of alpha values; a single number can also be 'invisible'."""
    if np.ndim(values) == 0:
        v = float(values)
        return 'opaque' if v >= 0.999 else ('invisible' if v <= 0.001 else 'soft')
    a = np.clip(np.nan_to_num(values), 0.0, 1.0)
    visible = int((a > LOW).sum())
    if visible == 0:
        return 'cutout'
    mid = (a > LOW) & (a < HIGH)
    if mid.sum() / visible > MID_SHARE:
        return 'soft'
    core = _erode(mid, 2 if min(a.shape) >= 128 else 1)     # thin anti-aliased edges disappear here
    return 'soft' if core.sum() / visible > CORE_SHARE else 'cutout'


class Reader:
    """soft_alpha: what materials with in-between alpha become, 'TRANSLUCENT' or 'DITHERED'."""

    def __init__(self, soft_alpha='TRANSLUCENT'):
        self.soft_blend = "dithered" if soft_alpha == 'DITHERED' else "translucent"
        self._kinds = {}
        self._images = {}

    def blend(self, mat):
        """Unreal blend mode for a material whose alpha isn't plain 1."""
        if getattr(mat, "surface_render_method", 'DITHERED') == 'BLENDED':
            return "translucent"
        return self.soft_blend if self.kind(mat) == 'soft' else "masked"

    def group(self, mat):
        """What keeps this material from sharing a base with others of the same node setup and graph
        outputs: dithered vs masked, and fully invisible (alpha 0) vs opaque (alpha 1)."""
        if self.blend(mat) == "dithered":
            return "dithered"
        return "invisible" if self.kind(mat) == 'invisible' else None

    def kind(self, mat):
        if mat.name not in self._kinds:
            try:
                self._kinds[mat.name] = _Eval(self, mat).run()
            except Exception:                 # never let an odd node setup stop the export
                self._kinds[mat.name] = 'cutout'
        return self._kinds[mat.name]

    def pixels(self, img):
        """Image as (h, w, 4) float32, at most GRID pixels a side, or None if it has no pixels."""
        if img.name not in self._images:
            self._images[img.name] = self._load(img)
        return self._images[img.name]

    @staticmethod
    def _load(img):
        loaded = img.has_data
        w, h = img.size
        if w == 0 or h == 0 or img.channels == 0:
            return None
        px = np.empty(w * h * img.channels, np.float32)
        img.pixels.foreach_get(px)
        px = px.reshape(h, w, img.channels)
        gh, gw = min(h, GRID), min(w, GRID)
        px = px[np.arange(gh) * h // gh][:, np.arange(gw) * w // gw]
        if not loaded and not img.is_dirty:
            img.buffers_free()                # don't keep hundreds of textures in memory
        out = np.ones((gh, gw, 4), np.float32)
        n = px.shape[2]
        out[..., :3] = px[..., :3] if n >= 3 else px[..., :1]
        if n == 4 and img.alpha_mode != 'NONE':
            out[..., 3] = px[..., 3]
        if not img.is_float and not img.colorspace_settings.is_data:
            c = out[..., :3]
            out[..., :3] = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
        if n == 4 and img.alpha_mode == 'STRAIGHT':
            out[..., :3] *= out[..., 3:4]
        return out


def _incoming(sock):
    """(node, output socket) plugged into an input, reroutes skipped, or None."""
    for _ in range(64):
        link = next((l for l in sock.links if l.is_valid and not l.is_muted), None) if sock.is_linked else None
        if link is None:
            return None
        if link.from_node.bl_idname != "NodeReroute":
            return link.from_node, link.from_socket
        sock = link.from_node.inputs[0]
    return None


class _Eval:
    """Values are floats / (h, w) arrays, colours are 3-tuples of those. ctx: the group nodes we are inside."""

    def __init__(self, reader, mat):
        self.reader, self.mat = reader, mat
        self.shape = None
        self.cache = {}
        self.rng = np.random.default_rng(0)

    def run(self):
        tree = self.mat.node_tree
        out = None
        for target in ('ALL', 'EEVEE', 'CYCLES'):
            out = tree.get_output_node(target) if tree else None
            if out:
                break
        if out is None:
            return 'opaque'
        surface = out.inputs["Surface"]
        only = self._only_alpha(surface, ())
        if only is not None:
            if self._resolve(*only) is None:
                return classify(float(self.end.default_value))
            if self._is_step(*only):
                return 'cutout'               # no need to open any texture
        self.shape = self._grid(surface, ()) or (64, 64)
        return classify(self.shader(surface, ()))

    # ---- quick look: a single Principled whose alpha ends in a step
    def _only_alpha(self, sock, ctx):
        src = _incoming(sock)
        if src and src[0].bl_idname == "ShaderNodeBsdfPrincipled":
            return src[0].inputs["Alpha"], ctx
        return None

    def _is_step(self, sock, ctx):
        src = self._resolve(sock, ctx)
        if src is None:
            return False
        node, _, ctx = src
        if node.mute:
            return False
        if node.bl_idname == "ShaderNodeMath":
            return node.operation in STEPS
        return node.bl_idname == "ShaderNodeClamp" and self._is_step(node.inputs["Value"], ctx)

    def _grid(self, start, start_ctx):
        """Size to work at: the largest texture that has a say in the alpha."""
        h, w, seen, todo = 0, 0, set(), [(start, start_ctx)]
        while todo:
            src = self._resolve(*todo.pop())
            if src is None or (src[2], src[0].name) in seen:
                continue
            node, _, ctx = src
            seen.add((ctx, node.name))
            if node.bl_idname == "ShaderNodeTexImage":
                if node.image:
                    iw, ih = node.image.size
                    h, w = max(h, min(ih, GRID)), max(w, min(iw, GRID))
            elif node.bl_idname == "ShaderNodeBsdfPrincipled":
                todo.append((node.inputs["Alpha"], ctx))
            elif node.bl_idname == "ShaderNodeMixShader" or "Bsdf" not in node.bl_idname:
                todo.extend((s, ctx) for s in node.inputs)
        return (h, w) if h and w else None

    # ---- walking
    def _resolve(self, sock, ctx):
        """Node behind an input, stepping in and out of node groups -> (node, socket, ctx), or None when
        nothing is plugged in; then self.end is the socket whose own value counts."""
        for _ in range(64):
            src = _incoming(sock)
            if src is None:
                self.end = sock
                return None
            node, out = src
            if node.bl_idname == "ShaderNodeGroup" and not node.mute and node.node_tree:
                inner = next((n for n in node.node_tree.nodes
                              if n.bl_idname == "NodeGroupOutput" and n.is_active_output), None)
                if inner is None:
                    raise _Unknown("group without output")
                sock = next(s for s in inner.inputs if s.identifier == out.identifier)
                ctx = ctx + (node,)
            elif node.bl_idname == "NodeGroupInput" and ctx:
                sock = next(s for s in ctx[-1].inputs if s.identifier == out.identifier)
                ctx = ctx[:-1]
            else:
                return node, out, ctx
        raise _Unknown("chain too long")

    def shader(self, sock, ctx):
        """Alpha of whatever shader is plugged in."""
        src = self._resolve(sock, ctx)
        if src is None:
            return 1.0
        node, _, ctx = src
        t = node.bl_idname
        if t == "ShaderNodeBsdfPrincipled":
            return self.value(node.inputs["Alpha"], ctx)
        if t == "ShaderNodeBsdfTransparent":
            return 0.0
        if t == "ShaderNodeMixShader":
            f = np.clip(self.value(node.inputs[0], ctx), 0.0, 1.0)
            return self.shader(node.inputs[1], ctx) * (1.0 - f) + self.shader(node.inputs[2], ctx) * f
        return 1.0

    def value(self, sock, ctx):
        v = self.any(sock, ctx)
        return v[0] * LUMA[0] + v[1] * LUMA[1] + v[2] * LUMA[2] if isinstance(v, tuple) else v

    def color(self, sock, ctx):
        v = self.any(sock, ctx)
        return v if isinstance(v, tuple) else (v, v, v)

    def any(self, sock, ctx):
        src = self._resolve(sock, ctx)
        if src is None:
            v = getattr(self.end, "default_value", 0.0)
            return tuple(float(x) for x in v[:3]) if hasattr(v, "__len__") else float(v)
        node, out, ctx = src
        key = (ctx, node.name, out.identifier)
        if key not in self.cache:
            fn = getattr(self, "n_" + node.bl_idname, None)
            try:
                if fn is None or node.mute:
                    raise _Unknown(node.bl_idname)
                with np.errstate(all='ignore'):
                    self.cache[key] = fn(node, out, ctx)
            except _Unknown:                  # could be anything between 0 and 1
                noise = self.rng.random(self.shape, np.float32)
                self.cache[key] = noise if out.type == 'VALUE' else (noise, noise, noise)
        return self.cache[key]

    # ---- nodes
    def n_ShaderNodeTexImage(self, node, out, ctx):
        px = self.reader.pixels(node.image) if node.image else None
        if px is None:
            raise _Unknown("no pixels")
        h, w = self.shape
        if px.shape[:2] != (h, w):
            px = px[np.arange(h) * px.shape[0] // h][:, np.arange(w) * px.shape[1] // w]
        return px[..., 3] if out.identifier == "Alpha" else (px[..., 0], px[..., 1], px[..., 2])

    def n_ShaderNodeValue(self, node, out, ctx):
        return float(out.default_value)

    def n_ShaderNodeRGB(self, node, out, ctx):
        return tuple(float(x) for x in out.default_value[:3])

    def n_ShaderNodeLightPath(self, node, out, ctx):
        return 1.0 if out.identifier == "Is Camera Ray" else 0.0

    def n_ShaderNodeAmbientOcclusion(self, node, out, ctx):
        return 1.0 if out.identifier == "AO" else self.color(node.inputs["Color"], ctx)

    def n_ShaderNodeSeparateColor(self, node, out, ctx):
        if getattr(node, "mode", 'RGB') != 'RGB':
            raise _Unknown(node.mode)
        return self.color(node.inputs[0], ctx)[list(node.outputs).index(out)]

    n_ShaderNodeSeparateXYZ = n_ShaderNodeSeparateRGB = n_ShaderNodeSeparateColor

    def n_ShaderNodeCombineColor(self, node, out, ctx):
        if getattr(node, "mode", 'RGB') != 'RGB':
            raise _Unknown(node.mode)
        return tuple(self.value(node.inputs[i], ctx) for i in range(3))

    n_ShaderNodeCombineXYZ = n_ShaderNodeCombineRGB = n_ShaderNodeCombineColor

    def n_ShaderNodeRGBToBW(self, node, out, ctx):
        return self.value(node.inputs[0], ctx)

    def n_ShaderNodeInvert(self, node, out, ctx):
        f = self.value(node.inputs["Fac"], ctx)
        return tuple(c * (1.0 - f) + (1.0 - c) * f for c in self.color(node.inputs["Color"], ctx))

    def n_ShaderNodeGamma(self, node, out, ctx):
        g = self.value(node.inputs["Gamma"], ctx)
        return tuple(np.power(np.maximum(c, 0.0), g) for c in self.color(node.inputs["Color"], ctx))

    def n_ShaderNodeBrightContrast(self, node, out, ctx):
        bright = self.value(node.inputs["Bright"], ctx)
        contrast = self.value(node.inputs["Contrast"], ctx)
        a, b = 1.0 + contrast, bright - contrast * 0.5
        return tuple(np.maximum(a * c + b, 0.0) for c in self.color(node.inputs["Color"], ctx))

    def n_ShaderNodeClamp(self, node, out, ctx):
        v, lo, hi = (self.value(node.inputs[n], ctx) for n in ("Value", "Min", "Max"))
        if node.clamp_type == 'RANGE':
            lo, hi = np.minimum(lo, hi), np.maximum(lo, hi)
        return np.minimum(np.maximum(v, lo), hi)

    def n_ShaderNodeMapRange(self, node, out, ctx):
        if node.data_type != 'FLOAT' or node.interpolation_type != 'LINEAR':
            raise _Unknown("map range")
        v, a, b, c, d = (self.value(node.inputs[i], ctx) for i in range(5))
        f = np.where(np.equal(b, a), 0.0, (v - a) / np.where(np.equal(b, a), 1.0, b - a))
        if node.clamp:
            f = np.clip(f, 0.0, 1.0)
        r = c + f * (d - c)
        return r if np.ndim(r) else float(r)

    def n_ShaderNodeValToRGB(self, node, out, ctx):
        v = np.asarray(self.value(node.inputs[0], ctx), np.float32)
        xs = np.linspace(0.0, 1.0, 1025)
        table = np.array([node.color_ramp.evaluate(float(x))[:] for x in xs], np.float32)
        i = np.rint(np.clip(np.nan_to_num(v), 0.0, 1.0) * 1024).astype(int)
        return table[i, 3] if out.identifier == "Alpha" else tuple(table[i, k] for k in range(3))

    def _blend(self, mode, a, b, f):
        ops = {'MIX': lambda: b, 'MULTIPLY': lambda: a * b, 'ADD': lambda: a + b, 'SUBTRACT': lambda: a - b,
               'SCREEN': lambda: 1.0 - (1.0 - a) * (1.0 - b), 'DARKEN': lambda: np.minimum(a, b),
               'LIGHTEN': lambda: np.maximum(a, b), 'DIFFERENCE': lambda: np.abs(a - b),
               'DIVIDE': lambda: np.where(np.equal(b, 0.0), a, a / np.where(np.equal(b, 0.0), 1.0, b))}
        if mode not in ops:
            raise _Unknown(mode)
        return a * (1.0 - f) + ops[mode]() * f

    def n_ShaderNodeMixRGB(self, node, out, ctx):
        f = np.clip(self.value(node.inputs[0], ctx), 0.0, 1.0)
        a, b = self.color(node.inputs[1], ctx), self.color(node.inputs[2], ctx)
        r = tuple(self._blend(node.blend_type, x, y, f) for x, y in zip(a, b))
        return tuple(np.clip(c, 0.0, 1.0) for c in r) if node.use_clamp else r

    def n_ShaderNodeMix(self, node, out, ctx):
        s = {i.identifier: i for i in node.inputs}
        f = self.value(s["Factor_Float"], ctx)
        if node.clamp_factor:
            f = np.clip(f, 0.0, 1.0)
        if node.data_type == 'FLOAT':
            a, b = self.value(s["A_Float"], ctx), self.value(s["B_Float"], ctx)
            return a * (1.0 - f) + b * f
        if node.data_type != 'RGBA':
            raise _Unknown(node.data_type)
        r = tuple(self._blend(node.blend_type, x, y, f) for x, y in
                  zip(self.color(s["A_Color"], ctx), self.color(s["B_Color"], ctx)))
        return tuple(np.clip(c, 0.0, 1.0) for c in r) if node.clamp_result else r

    MATH = {
        'ADD': lambda a, b, c: a + b, 'SUBTRACT': lambda a, b, c: a - b, 'MULTIPLY': lambda a, b, c: a * b,
        'DIVIDE': lambda a, b, c: np.where(np.equal(b, 0.0), 0.0, a / np.where(np.equal(b, 0.0), 1.0, b)),
        'MULTIPLY_ADD': lambda a, b, c: a * b + c, 'POWER': lambda a, b, c: np.power(np.maximum(a, 0.0), b),
        'SQRT': lambda a, b, c: np.sqrt(np.maximum(a, 0.0)), 'ABSOLUTE': lambda a, b, c: np.abs(a),
        'MINIMUM': lambda a, b, c: np.minimum(a, b), 'MAXIMUM': lambda a, b, c: np.maximum(a, b),
        'GREATER_THAN': lambda a, b, c: np.greater(a, b) * 1.0, 'LESS_THAN': lambda a, b, c: np.less(a, b) * 1.0,
        'COMPARE': lambda a, b, c: (np.abs(a - b) <= np.maximum(c, 1e-5)) * 1.0,
        'SIGN': lambda a, b, c: np.sign(a), 'ROUND': lambda a, b, c: np.floor(a + 0.5),
        'FLOOR': lambda a, b, c: np.floor(a), 'CEIL': lambda a, b, c: np.ceil(a), 'TRUNC': lambda a, b, c: np.trunc(a),
        'FRACT': lambda a, b, c: a - np.floor(a),
        'SNAP': lambda a, b, c: np.floor(a / b) * b if np.ndim(b) or b else 0.0,
    }

    def n_ShaderNodeMath(self, node, out, ctx):
        fn = self.MATH.get(node.operation)
        if fn is None:
            raise _Unknown(node.operation)
        v = [self.value(s, ctx) for s in node.inputs[:3]]
        r = fn(*(v + [0.0] * 3)[:3])
        r = np.clip(r, 0.0, 1.0) if node.use_clamp else r
        return r if np.ndim(r) else float(r)

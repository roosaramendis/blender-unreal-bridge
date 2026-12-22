"""Runs Unreal Custom-node HLSL on the CPU with slangpy, the way Unreal wraps it:

    float<out> CustomExpressionN(<inputs>) { <code> }

run(code, [(name, array (N,) or (N,d))], out_dim) -> numpy (N, out_dim)."""
import hashlib

import numpy as np
import slangpy as spy

_dev = None
_kernels = {}


def _device():
    global _dev
    if _dev is None:
        _dev = spy.create_device(type=spy.DeviceType.cpu)
    return _dev


def _t(d):
    return "float" if d == 1 else f"float{d}"


def kernel(code, dims, out_dim):
    key = hashlib.sha1((code + repr(dims) + str(out_dim)).encode()).hexdigest()
    if key in _kernels:
        return _kernels[key]
    names = list(dims)
    params = ", ".join(f"{_t(dims[n])} {n}" for n in names)
    stride = sum(dims.values())
    loads, off = [], 0
    for n in names:
        d = dims[n]
        comps = ", ".join(f"inp[i * {stride} + {off + k}]" for k in range(d))
        loads.append(f"{_t(d)}({comps})" if d > 1 else comps)
        off += d
    outs = "; ".join(f"outp[i * {out_dim} + {k}] = r{'' if out_dim == 1 else '.' + 'xyzw'[k]}" for k in range(out_dim))
    src = f"""
{_t(out_dim)} bb_custom({params}) {{
{code}
}}
RWStructuredBuffer<float> inp; RWStructuredBuffer<float> outp; uniform uint n;
[shader("compute")][numthreads(32,1,1)]
void cs_main(uint3 tid: SV_DispatchThreadID) {{
  uint i = tid.x; if (i >= n) return;
  {_t(out_dim)} r = bb_custom({", ".join(loads)});
  {outs};
}}
"""
    dev = _device()
    m = dev.load_module_from_source("bb_" + key[:12], src)
    prog = dev.link_program([m], [m.entry_point("cs_main")])
    k = dev.create_compute_kernel(prog)
    _kernels[key] = k
    return k


def run(code, inputs, out_dim):
    n = max((np.asarray(a).shape[0] for _, a in inputs if np.ndim(a) > 0), default=1)
    cols, dims = [], {}
    for name, a in inputs:
        a = np.asarray(a, np.float32)
        if a.ndim == 0:
            a = np.full((n, 1), float(a), np.float32)
        elif a.ndim == 1:
            a = a.reshape(-1, 1) if a.shape[0] == n else np.tile(a, (n, 1))
        dims[name] = a.shape[1]
        cols.append(a)
    data = np.ascontiguousarray(np.concatenate(cols, 1), np.float32) if cols else np.zeros((n, 1), np.float32)
    k = kernel(code, dims, out_dim)
    dev = _device()
    usage = spy.BufferUsage.shader_resource | spy.BufferUsage.unordered_access
    bi = dev.create_buffer(size=max(4, data.nbytes), struct_size=4, usage=usage, data=data)
    bo = dev.create_buffer(size=n * out_dim * 4, struct_size=4, usage=usage)
    k.dispatch(thread_count=[n, 1, 1], vars={"inp": bi, "outp": bo, "n": n})
    return bo.to_numpy().view(np.float32).reshape(n, out_dim).astype(float)

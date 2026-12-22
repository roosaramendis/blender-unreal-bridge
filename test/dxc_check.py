"""Compile Custom-node code with Microsoft's DXC the way Unreal wraps it, so code that only
Slang would accept is caught here and not in the editor.

check(code, {input name: dim}, out_dim) -> None, raises RuntimeError with DXC's messages."""
import os
import subprocess
import tempfile

DXC = os.environ.get("DXC", "/tmp/dxc/bin/dxc")


def _t(d):
    return "float" if d == 1 else f"float{d}"


def check(code, dims, out_dim, versions=("2018", "2021")):
    params = "".join(f", {_t(d)} {n}" for n, d in dims.items())
    args = "".join(f", ({_t(d)})0.5" for d in dims.values())
    src = f"""
#define MaterialFloat float
#define MaterialFloat2 float2
#define MaterialFloat3 float3
#define MaterialFloat4 float4
struct FMaterialPixelParameters {{ float3 WorldNormal; float TwoSidedSign; }};
{_t(out_dim)} CustomExpression0(FMaterialPixelParameters Parameters{params})
{{
{code}
}}
float4 main(float4 pos : SV_Position) : SV_Target
{{
    FMaterialPixelParameters Parameters = (FMaterialPixelParameters)0;
    {_t(out_dim)} r = CustomExpression0(Parameters{args});
    return float4(r{'' if out_dim == 4 else (', ' + ', '.join(['0'] * (4 - out_dim)) if out_dim > 1 else ', 0, 0, 0')});
}}
"""
    with tempfile.NamedTemporaryFile("w", suffix=".hlsl", delete=False) as f:
        f.write(src)
        path = f.name
    try:
        for hv in versions:
            r = subprocess.run([DXC, "-T", "ps_6_0", "-E", "main", "-HV", hv, "-WX", "-Wno-unused-value", path],
                               capture_output=True, text=True,
                               env=dict(os.environ, LD_LIBRARY_PATH=os.path.join(os.path.dirname(DXC), "..", "lib")))
            if r.returncode != 0:
                raise RuntimeError(f"DXC (HLSL {hv}) rejected the code:\n{r.stderr[:3000]}")
    finally:
        os.unlink(path)

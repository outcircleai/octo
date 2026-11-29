#!/usr/bin/env python3
"""Pack real binary STL and ASCII PLY (with RGB vertex colors) into compact
Int16-quantized, gzip(level=9)+base64 payloads for standalone (< 1 MB) Three.js HTML files.

Precision: 0.01 mm (Int16 centered on X/Y, base-aligned on Z_min).
Browser decoding: native `DecompressionStream("gzip")` -> `THREE.BufferGeometry`.

Usage:
  python3 pack_meshes_template.py --stl v1=path/to/a.stl --ply temp=path/to/temp.ply --out meshes.json
"""
from __future__ import annotations

import argparse
import base64
import gzip
import json
import struct
import sys
from pathlib import Path


def pack_stl_quantized(path: Path, scale: float = 100.0) -> str:
    """Quantize a binary STL file to Int16 (0.01 mm at scale=100) + gzip(9) + base64."""
    raw = path.read_bytes()
    if len(raw) < 84:
        raise ValueError(f"Invalid binary STL (too small): {path}")
    ntri = struct.unpack_from("<I", raw, 80)[0]
    expected_len = 84 + ntri * 50
    if len(raw) < expected_len:
        raise ValueError(f"Truncated binary STL ({len(raw)} < {expected_len}): {path}")

    coords: list[float] = []
    min_x = min_y = min_z = 1e9
    max_x = max_y = max_z = -1e9
    off = 84
    for _ in range(ntri):
        v = struct.unpack_from("<9f", raw, off + 12)
        off += 50
        for j in range(0, 9, 3):
            x, y, z = v[j], v[j + 1], v[j + 2]
            if x < min_x: min_x = x
            if x > max_x: max_x = x
            if y < min_y: min_y = y
            if y > max_y: max_y = y
            if z < min_z: min_z = z
            if z > max_z: max_z = z
        coords.extend(v)

    cx, cy, cz = 0.5 * (min_x + max_x), 0.5 * (min_y + max_y), min_z
    out = bytearray(4 + ntri * 9 * 2)
    struct.pack_into("<I", out, 0, ntri)
    idx = 4
    for k in range(0, len(coords), 3):
        ix = max(-32767, min(32767, int(round((coords[k] - cx) * scale))))
        iy = max(-32767, min(32767, int(round((coords[k + 1] - cy) * scale))))
        iz = max(-32767, min(32767, int(round((coords[k + 2] - cz) * scale))))
        struct.pack_into("<3h", out, idx, ix, iy, iz)
        idx += 6
    return base64.b64encode(gzip.compress(bytes(out), compresslevel=9)).decode("ascii")


def pack_ply_quantized(path: Path, scale: float = 100.0) -> str:
    """Quantize an ASCII PLY with RGB vertex colors to Int16+Uint8RGB + Uint16 indices + gzip(9) + base64."""
    lines = path.read_text(encoding="ascii", errors="ignore").splitlines()
    n_verts = n_faces = hdr_end = 0
    for i, ln in enumerate(lines):
        if ln.startswith("element vertex"):
            n_verts = int(ln.split()[-1])
        elif ln.startswith("element face"):
            n_faces = int(ln.split()[-1])
        elif ln.strip() == "end_header":
            hdr_end = i + 1
            break
    if hdr_end == 0 or n_verts <= 0:
        raise ValueError(f"Invalid ASCII PLY header: {path}")
    if n_verts > 65535:
        raise ValueError(f"PLY vertex count ({n_verts}) exceeds Uint16 index range (65535): {path}")

    verts: list[tuple[float, float, float]] = []
    cols: list[tuple[int, int, int]] = []
    min_x = min_y = min_z = 1e9
    max_x = max_y = max_z = -1e9
    for ln in lines[hdr_end:hdr_end + n_verts]:
        p = ln.split()
        x, y, z = float(p[0]), float(p[1]), float(p[2])
        r, g, b = int(p[3]), int(p[4]), int(p[5])
        if x < min_x: min_x = x
        if x > max_x: max_x = x
        if y < min_y: min_y = y
        if y > max_y: max_y = y
        if z < min_z: min_z = z
        if z > max_z: max_z = z
        verts.append((x, y, z))
        cols.append((r, g, b))

    cx, cy, cz = 0.5 * (min_x + max_x), 0.5 * (min_y + max_y), min_z
    tris: list[tuple[int, int, int]] = []
    for ln in lines[hdr_end + n_verts:hdr_end + n_verts + n_faces]:
        p = ln.split()
        cnt = int(p[0])
        if cnt == 3:
            tris.append((int(p[1]), int(p[2]), int(p[3])))
        elif cnt == 4:
            a, b, c, d = int(p[1]), int(p[2]), int(p[3]), int(p[4])
            tris.append((a, b, c))
            tris.append((a, c, d))

    out = bytearray(8 + n_verts * 9 + len(tris) * 6)
    struct.pack_into("<II", out, 0, n_verts, len(tris))
    off = 8
    for (x, y, z), (r, g, b) in zip(verts, cols):
        ix = max(-32767, min(32767, int(round((x - cx) * scale))))
        iy = max(-32767, min(32767, int(round((y - cy) * scale))))
        iz = max(-32767, min(32767, int(round((z - cz) * scale))))
        struct.pack_into("<3h3B", out, off, ix, iy, iz, r, g, b)
        off += 9
    for a, b, c in tris:
        struct.pack_into("<3H", out, off, a, b, c)
        off += 6
    return base64.b64encode(gzip.compress(bytes(out), compresslevel=9)).decode("ascii")


BROWSER_DECODER_JS = r"""
// Native browser gzip+Base64 -> THREE.BufferGeometry decoder (zero external decompressor)
async function gunzipBase64(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const ds = new DecompressionStream("gzip");
  const writer = ds.writable.getWriter();
  writer.write(bytes);
  writer.close();
  return new Uint8Array(await new Response(ds.readable).arrayBuffer());
}

async function decodeStlGeometry(b64, scale = 100.0) {
  const buf = await gunzipBase64(b64);
  const dv = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  const ntri = dv.getUint32(0, true);
  const pos = new Float32Array(ntri * 9);
  let off = 4;
  for (let i = 0; i < ntri * 9; i++) {
    pos[i] = dv.getInt16(off, true) / scale;
    off += 2;
  }
  const geo = new THREE.BufferGeometry();
  geo.setAttribute("position", new THREE.BufferAttribute(pos, 3));
  geo.computeVertexNormals();
  return geo;
}

async function decodePlyGeometry(b64, scale = 100.0) {
  const buf = await gunzipBase64(b64);
  const dv = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  const nVerts = dv.getUint32(0, true);
  const nTris = dv.getUint32(4, true);
  const pos = new Float32Array(nVerts * 3);
  const col = new Float32Array(nVerts * 3);
  let off = 8;
  for (let i = 0; i < nVerts; i++) {
    pos[i * 3] = dv.getInt16(off, true) / scale;
    pos[i * 3 + 1] = dv.getInt16(off + 2, true) / scale;
    pos[i * 3 + 2] = dv.getInt16(off + 4, true) / scale;
    col[i * 3] = dv.getUint8(off + 6) / 255.0;
    col[i * 3 + 1] = dv.getUint8(off + 7) / 255.0;
    col[i * 3 + 2] = dv.getUint8(off + 8) / 255.0;
    off += 9;
  }
  const idx = new Uint16Array(nTris * 3);
  for (let i = 0; i < nTris * 3; i++) {
    idx[i] = dv.getUint16(off, true);
    off += 2;
  }
  const geo = new THREE.BufferGeometry();
  geo.setAttribute("position", new THREE.BufferAttribute(pos, 3));
  geo.setAttribute("color", new THREE.BufferAttribute(col, 3));
  geo.setIndex(new THREE.BufferAttribute(idx, 1));
  geo.computeVertexNormals();
  return geo;
}
"""


def parse_named_paths(items: list[str]) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    for item in items:
        if "=" not in item:
            raise ValueError(f"Expected name=path format, got: {item}")
        name, raw_path = item.split("=", 1)
        out.append((name.strip(), Path(raw_path.strip())))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Quantize and pack STL/PLY meshes for standalone Three.js HTML")
    parser.add_argument("--stl", action="append", default=[], help="Named binary STL: key=/path/to/file.stl")
    parser.add_argument("--ply", action="append", default=[], help="Named ASCII PLY (RGB): key=/path/to/file.ply")
    parser.add_argument("--scale", type=float, default=100.0, help="Quantization scale (default 100.0 = 0.01 mm)")
    parser.add_argument("--out", type=Path, default=None, help="Output JSON path (prints summary to stdout)")
    parser.add_argument("--print-js-decoder", action="store_true", help="Print browser DecompressionStream JS snippet")
    args = parser.parse_args(argv)

    if args.print_js_decoder:
        print(BROWSER_DECODER_JS.strip())
        return 0

    payload: dict[str, str] = {}
    for name, path in parse_named_paths(args.stl):
        payload[name] = pack_stl_quantized(path, scale=args.scale)
    for name, path in parse_named_paths(args.ply):
        payload[name] = pack_ply_quantized(path, scale=args.scale)

    encoded = json.dumps(payload, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(encoded, encoding="utf-8")
        print(json.dumps({
            "written": str(args.out),
            "meshes": {k: len(v) for k, v in payload.items()},
            "total_b64_kb": round(len(encoded) / 1024.0, 1),
        }, indent=2))
    else:
        print(encoded)
    return 0


if __name__ == "__main__":
    sys.exit(main())

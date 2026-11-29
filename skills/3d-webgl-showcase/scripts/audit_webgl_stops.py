#!/usr/bin/env python3
"""Headless Chrome/Chromium WebGL visual audit harness for 3D WebGL Showcases.

Renders every stop (`#stop=0..N-1`) and an optional open Engineering X-Ray Drawer
(`#stop=K&details=1`) to 1600x900 PNGs for Pattern #12 Blind-Review.

Usage:
  python3 audit_webgl_stops.py --html showcase.html --stops 8 --drawer-stop 5 --out-dir audit_pngs/
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path


def find_chrome() -> str:
    for candidate in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(candidate)
        if found:
            return found
    raise FileNotFoundError("No Chrome/Chromium binary found in PATH (tried google-chrome, chromium, chromium-browser)")


def render_shot(
    chrome_bin: str,
    file_url: str,
    out_png: Path,
    width: int = 1600,
    height: int = 900,
    budget_ms: int = 5500,
) -> None:
    cmd = [
        chrome_bin,
        "--headless=new",
        "--no-sandbox",
        "--enable-webgl",
        "--use-gl=angle",
        "--use-angle=swiftshader",
        "--enable-unsafe-swiftshader",
        "--ignore-gpu-blocklist",
        f"--window-size={width},{height}",
        f"--virtual-time-budget={budget_ms}",
        f"--screenshot={out_png}",
        file_url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0 or not out_png.exists() or out_png.stat().st_size < 1024:
        err = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise RuntimeError(f"Failed rendering {file_url} -> {out_png} (rc={proc.returncode}): {err}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capture headless WebGL screenshots for all showcase stops")
    parser.add_argument("--html", required=True, type=Path, help="Path to standalone showcase HTML file")
    parser.add_argument("--stops", type=int, default=8, help="Number of stops (0..stops-1)")
    parser.add_argument("--drawer-stop", type=int, default=5, help="Stop index to also capture with &details=1 (-1 to skip)")
    parser.add_argument("--out-dir", required=True, type=Path, help="Directory for output PNGs")
    parser.add_argument("--width", type=int, default=1600)
    parser.add_argument("--height", type=int, default=900)
    parser.add_argument("--budget-ms", type=int, default=5500)
    args = parser.parse_args(argv)

    html_path = args.html.resolve()
    if not html_path.is_file():
        print(f"ERROR: HTML file not found: {html_path}", file=sys.stderr)
        return 2

    chrome_bin = find_chrome()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    base_url = html_path.as_uri()

    rendered: list[str] = []
    for i in range(args.stops):
        out_png = args.out_dir / f"stop_{i}.png"
        render_shot(chrome_bin, f"{base_url}#stop={i}", out_png, args.width, args.height, args.budget_ms)
        rendered.append(str(out_png))
        print(f"  [OK] {out_png.name} ({out_png.stat().st_size // 1024} KB)")

    if args.drawer_stop >= 0:
        out_png = args.out_dir / f"stop_{args.drawer_stop}_drawer.png"
        render_shot(
            chrome_bin,
            f"{base_url}#stop={args.drawer_stop}&details=1",
            out_png,
            args.width,
            args.height,
            args.budget_ms,
        )
        rendered.append(str(out_png))
        print(f"  [OK] {out_png.name} ({out_png.stat().st_size // 1024} KB)")

    print(f"Rendered {len(rendered)} WebGL audit screenshots into {args.out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

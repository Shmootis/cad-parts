"""Support planning for Bambu Studio: measure a part's overhangs, then write a Bambu project (.3mf) with chosen
support settings and painted support enforcers / blockers. The user opens it in Bambu Studio and slices it there.

Run from the parts folder on the warm worker (numpy comes with build123d):

  uv run --python 3.12 <app>/run.py <app>/supports.py analyze <part>/<file>.stl [--angle 45]
      Lists the downward-facing regions steeper than --angle from horizontal (default 45): id, area, height,
      flatness, whether support under it would land on the bed or on the part, and where it is.

  uv run --python 3.12 <app>/run.py <app>/supports.py build <part>/.supports/<file>.json
      Plan file (JSON):
        {"stl": "<part>/<file>.stl",           the model, already in its print orientation
         "angle": 45,                           the --angle the region ids came from (same as analyze)
         "filament": "Bambu PETG HF @BBL X2D 0.4 nozzle",   a stock Bambu filament profile (see `profiles`)
         "printer": "Bambu Lab X2D 0.4 nozzle", "process": "0.20mm Standard @BBL X2D",       optional
         "settings": {"enable_support": "1", "support_type": "tree(auto)", ...},   Bambu process keys
         "enforce": [1, 4],  "block": [2],      region ids from analyze: paint "support here" / "no support here"
         "why": "one or two sentences"}         shown back to the user, stored in the project
      Writes <part>/.supports/<file>.3mf next to the plan. The dashboard's Open in Slicer opens it.

  uv run --python 3.12 <app>/run.py <app>/supports.py profiles [filter]
      Lists the stock Bambu printer / process / filament profiles on this PC.

support_type: "tree(auto)" / "normal(auto)" support every overhang past support_threshold_angle (plus enforced
regions; blocked regions get none). "tree(manual)" / "normal(manual)" support ONLY the enforced regions.
"""
from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import numpy as np

BBL = Path(os.environ.get("APPDATA", "")) / "BambuStudio" / "system" / "BBL"
DEFAULTS = {"printer": "Bambu Lab X2D 0.4 nozzle", "process": "0.20mm Standard @BBL X2D",
            "filament": "Bambu PLA Basic @BBL X2D 0.4 nozzle"}
BAMBU_EXE = [Path(os.environ.get(k, "")) / "Bambu Studio" / "bambu-studio.exe" for k in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)")]
SUPPORT_DIR = ".supports"


# ---------------------------------------------------------------- mesh
def load_stl(path: Path) -> np.ndarray:
    """Triangles as an (n, 3, 3) array, binary or ASCII STL."""
    data = path.read_bytes()
    if len(data) >= 84:
        n = struct.unpack("<I", data[80:84])[0]
        if 84 + n * 50 == len(data):
            rec = np.frombuffer(data[84:84 + n * 50], dtype=np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]))
            return rec["v"].astype(np.float64)
    nums = [list(map(float, ln.split()[1:4])) for ln in data.decode("utf-8", "replace").splitlines() if ln.strip().startswith("vertex")]
    return np.array(nums, dtype=np.float64).reshape(-1, 3, 3)


def weld(tris: np.ndarray):
    """Shared vertices: (verts, faces) with faces as vertex indices."""
    key = np.round(tris.reshape(-1, 3), 4)
    verts, inv = np.unique(key, axis=0, return_inverse=True)
    return verts, inv.reshape(-1, 3)


def analyse(stl: Path, angle: float) -> dict:
    tris = load_stl(stl)
    if not len(tris):
        raise SystemExit(f"{stl}: no triangles")
    verts, faces = weld(tris)
    v = verts[faces]
    cr = np.cross(v[:, 1] - v[:, 0], v[:, 2] - v[:, 0])
    area = np.linalg.norm(cr, axis=1) / 2
    nrm = cr / np.maximum(2 * area, 1e-12)[:, None]
    z0 = float(verts[:, 2].min())
    zmin_f = v[:, :, 2].min(axis=1)
    on_bed = (v[:, :, 2].max(axis=1) < z0 + 0.05) & (nrm[:, 2] < -0.99)
    slope = np.degrees(np.arccos(np.clip(-nrm[:, 2], -1, 1)))  # 0 = flat, facing straight down
    over = (nrm[:, 2] < -np.cos(np.radians(angle)) - 1e-4) & ~on_bed  # exactly-at-the-angle faces (chamfers) print fine & (area > 1e-9)
    idx = np.nonzero(over)[0]
    # regions: overhang faces that share an edge
    parent = {int(i): int(i) for i in idx}

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    edges = {}
    for i in idx:
        f = faces[i]
        for a, b in ((f[0], f[1]), (f[1], f[2]), (f[2], f[0])):
            k = (min(a, b), max(a, b))
            if k in edges:
                ra, rb = find(int(i)), find(edges[k])
                if ra != rb:
                    parent[ra] = rb
            else:
                edges[k] = int(i)
    groups: dict[int, list[int]] = {}
    for i in idx:
        groups.setdefault(find(int(i)), []).append(int(i))
    regions = []
    for members in groups.values():
        m = np.array(members)
        a = float(area[m].sum())
        pts = v[m].reshape(-1, 3)
        c = (v[m].mean(axis=1) * area[m][:, None]).sum(axis=0) / max(a, 1e-12)
        # where would support under it stand? cast rays straight down from up to 24 of its biggest faces
        probe = m[np.argsort(-area[m])[:24 if a >= 1 else 3]]  # tiny regions: a quick look is enough
        lands = [_ray_down(v, v[i].mean(axis=0), skip=i) for i in probe]
        on_model = [z for z in lands if z is not None and z > z0 + 0.1]
        regions.append({
            "faces": members, "area": round(a, 1),
            "z": [round(float(pts[:, 2].min()) - z0, 2), round(float(pts[:, 2].max()) - z0, 2)],
            "x": [round(float(pts[:, 0].min()), 1), round(float(pts[:, 0].max()), 1)],
            "y": [round(float(pts[:, 1].min()), 1), round(float(pts[:, 1].max()), 1)],
            "center": [round(float(c[0]), 1), round(float(c[1]), 1)],
            "slope_min": round(float(slope[m].min()), 1),
            "slope_avg": round(float((slope[m] * area[m]).sum() / max(a, 1e-12)), 1),
            "lands_on_model": round(len(on_model) / max(len(lands), 1), 2),
            "model_below_z": round(max(on_model) - z0, 1) if on_model else None,
        })
    regions.sort(key=lambda r: (-r["area"], r["z"][0], r["center"][0], r["center"][1]))
    for i, r in enumerate(regions, 1):
        r["id"] = i
    lo, hi = verts.min(axis=0), verts.max(axis=0)
    return {"stl": stl, "angle": angle, "verts": verts, "faces": faces, "regions": regions,
            "size": [round(float(x), 1) for x in hi - lo], "bed_area": round(float(area[on_bed].sum()), 1),
            "x_range": [round(float(lo[0]), 1), round(float(hi[0]), 1)], "y_range": [round(float(lo[1]), 1), round(float(hi[1]), 1)]}


def _ray_down(v: np.ndarray, p: np.ndarray, skip: int) -> float | None:
    """Highest z below point p where a vertical ray hits the mesh (None: reaches the bed)."""
    a, b, c = v[:, 0], v[:, 1], v[:, 2]
    p = p - np.array([0, 0, 1e-3])
    d = np.array([0.0, 0.0, -1.0])
    e1, e2 = b - a, c - a
    h = np.cross(np.broadcast_to(d, e2.shape), e2)
    det = (e1 * h).sum(axis=1)
    ok = np.abs(det) > 1e-12
    inv = np.where(ok, 1 / np.where(ok, det, 1), 0)
    s = p - a
    u = (s * h).sum(axis=1) * inv
    q = np.cross(s, e1)
    w = (q * d).sum(axis=1) * inv
    t = (e2 * q).sum(axis=1) * inv
    hit = ok & (u >= 0) & (w >= 0) & (u + w <= 1) & (t > 1e-6)
    hit[skip] = False
    return float((p[2] - t[hit]).max()) if hit.any() else None


# ---------------------------------------------------------------- profiles
def _profile(kind: str, name: str) -> dict:
    p = BBL / kind / f"{name}.json"
    if not p.is_file():
        raise SystemExit(f"No stock Bambu {kind} profile called '{name}'. Run `supports.py profiles` to list them.")
    d = json.loads(p.read_text(encoding="utf-8"))
    if d.get("inherits"):
        base = _profile(kind, d["inherits"])
        base.update(d)
        d = base
    return d


def project_settings(printer: str, process: str, filament: str, settings: dict) -> dict:
    m, pr, f = _profile("machine", printer), _profile("process", process), _profile("filament", filament)
    # Stock profiles only list what differs from Bambu's built-in defaults, so names aren't checked here:
    # cmd_build checks what Bambu Studio kept after it re-saves the project.
    out = {}
    for d in (m, pr, f):
        out.update(d)
    for k in ("name", "from", "instantiation", "setting_id", "filament_id", "inherits", "description"):
        out.pop(k, None)
    out.update({k: (str(v) if not isinstance(v, list) else v) for k, v in settings.items()})
    out.update({"printer_settings_id": printer, "print_settings_id": process, "filament_settings_id": [filament],
                "from": "project", "version": "02.09.00.83",
                # which process settings differ from the stock preset: without this list Bambu Studio puts the stock
                # values back when it opens the project (support showed as off; only the per-object copy stayed)
                "different_settings_to_system": [";".join(sorted(k for k, v in settings.items() if str(pr.get(k)) != str(v))), "", ""]})
    return out, m


# ---------------------------------------------------------------- 3MF
def write_3mf(out: Path, name: str, verts: np.ndarray, faces: np.ndarray, paint: dict[int, str], obj_settings: dict,
              proj: dict, machine: dict, why: str) -> None:
    area = [list(map(float, p.split("x"))) for p in machine.get("printable_area", ["0x0", "256x0", "256x256", "0x256"])]
    cx = (min(a[0] for a in area) + max(a[0] for a in area)) / 2
    cy = (min(a[1] for a in area) + max(a[1] for a in area)) / 2
    lo, hi = verts.min(axis=0), verts.max(axis=0)
    shift = np.array([cx - (lo[0] + hi[0]) / 2, cy - (lo[1] + hi[1]) / 2, -lo[2]])
    vs = verts + shift
    vx = "\n".join(f'     <vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>' for x, y, z in vs)
    tx = "\n".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"' + (f' paint_supports="{paint[i]}"' if i in paint else "") + "/>"
                   for i, (a, b, c) in enumerate(faces))
    esc = lambda s: str(s).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
    model = f'''<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" xmlns:BambuStudio="http://schemas.bambulab.com/package/2021">
 <metadata name="Application">BambuStudio-{proj["version"]}</metadata>
 <metadata name="BambuStudio:3mfVersion">1</metadata>
 <metadata name="Title">{esc(name)}</metadata>
 <metadata name="Description">{esc("Support plan from CAD Parts: " + why)}</metadata>
 <resources>
  <object id="1" type="model">
   <mesh>
    <vertices>
{vx}
    </vertices>
    <triangles>
{tx}
    </triangles>
   </mesh>
  </object>
 </resources>
 <build>
  <item objectid="1" printable="1"/>
 </build>
</model>'''
    meta = "\n".join(f'    <metadata key="{esc(k)}" value="{esc(v)}"/>' for k, v in obj_settings.items())
    cfg = f'''<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="1">
    <metadata key="name" value="{esc(name)}"/>
    <metadata key="extruder" value="1"/>
{meta}
    <part id="1" subtype="normal_part">
      <metadata key="name" value="{esc(name)}"/>
    </part>
  </object>
</config>'''
    ct = '''<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
 <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
 <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
 <Default Extension="png" ContentType="image/png"/>
</Types>'''
    rels = '''<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>'''
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", rels)
        z.writestr("3D/3dmodel.model", model)
        z.writestr("Metadata/model_settings.config", cfg)
        z.writestr("Metadata/project_settings.config", json.dumps(proj, indent=1))


def bambu_resave(path: Path) -> str:
    """Let Bambu Studio load the project and save it again (no slicing): it fills in what a hand-made file lacks
    and adds the plate pictures. Returns '' or why it was skipped (the hand-made file still opens)."""
    exe = next((p for p in BAMBU_EXE if p.is_file()), None)
    if not exe:
        return "Bambu Studio not found, kept the plain project"
    tmp = Path(tempfile.mkdtemp(prefix="cadparts-bambu-"))
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run([str(exe), "--export-3mf", "out.3mf", "--outputdir", str(tmp), str(path)],
                           capture_output=True, timeout=180, creationflags=flags)
        res = tmp / "out.3mf"
        if r.returncode == 0 and res.is_file() and zipfile.is_zipfile(res):
            with zipfile.ZipFile(res) as z:
                if not any("paint_supports" in z.read(n).decode("utf-8", "replace") for n in z.namelist() if n.endswith(".model")) \
                        and "paint_supports" in zipfile.ZipFile(path).read("3D/3dmodel.model").decode():
                    return "Bambu Studio dropped the painted regions on re-save, kept the plain project"
            shutil.copyfile(res, path)
            return ""
        return f"Bambu Studio couldn't re-save it (code {r.returncode}), kept the plain project"
    except (OSError, subprocess.SubprocessError) as e:
        return f"Bambu Studio re-save failed ({e}), kept the plain project"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- commands
def cmd_analyze(args: list[str]) -> None:
    if not args:
        raise SystemExit(__doc__)
    angle = float(args[args.index("--angle") + 1]) if "--angle" in args else 45.0
    a = analyse(Path(args[0]), angle)
    rs = a["regions"]
    print(f"{a['stl']}: {a['size'][0]} x {a['size'][1]} x {a['size'][2]} mm (x {a['x_range']}, y {a['y_range']}), "
          f"{a['bed_area']} mm2 on the bed. Overhangs flatter than {angle} deg from horizontal: {len(rs)} region(s), "
          f"{round(sum(r['area'] for r in rs), 1)} mm2.")
    print("slope = degrees from horizontal (0 = flat ceiling). height = above the bed. below = what support under it would stand on.")
    shown = [r for r in rs if r["area"] >= 1][:60]
    for r in shown:
        below = "bed" if r["lands_on_model"] == 0 else f"the part at z={r['model_below_z']} ({int(r['lands_on_model'] * 100)}%)"
        flat = " FLAT" if r["slope_min"] < 3 else ""
        print(f"  #{r['id']}: {r['area']} mm2, height {r['z'][0]}-{r['z'][1]}, slope {r['slope_min']}-{r['slope_avg']} deg{flat}, "
              f"x {r['x'][0]}..{r['x'][1]} y {r['y'][0]}..{r['y'][1]}, below: {below}")
    rest = rs[len(shown):]
    if rest:
        print(f"  ...and {len(rest)} smaller region(s), {round(sum(r['area'] for r in rest), 1)} mm2 in all (ids #{rest[0]['id']}-#{rest[-1]['id']})")
    print("Hints: a FLAT region spanning under ~10 mm between walls usually bridges fine without support. Tiny regions "
          "(< ~5 mm2) are often fine too. Support standing on the part leaves scars there.")


def cmd_build(args: list[str]) -> None:
    if not args:
        raise SystemExit(__doc__)
    plan_path = Path(args[0])
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    stl = Path(plan["stl"])
    a = analyse(stl, float(plan.get("angle", 45)))
    by_id = {r["id"]: r for r in a["regions"]}
    bad = [i for i in [*plan.get("enforce", []), *plan.get("block", [])] if i not in by_id]
    if bad:
        raise SystemExit(f"No region(s) {bad} at angle {plan.get('angle', 45)} (there are {len(by_id)}). Run analyze again.")
    paint = {}
    for i in plan.get("enforce", []):
        for f in by_id[i]["faces"]:
            paint[f] = "4"  # Bambu / PrusaSlicer triangle state: 4 = support enforcer
    for i in plan.get("block", []):
        for f in by_id[i]["faces"]:
            paint[f] = "8"  # 8 = support blocker
    settings = {k: v for k, v in (plan.get("settings") or {}).items()}
    proj, machine = project_settings(plan.get("printer") or DEFAULTS["printer"], plan.get("process") or DEFAULTS["process"],
                                     plan.get("filament") or DEFAULTS["filament"], settings)
    out = plan_path.with_suffix(".3mf")
    write_3mf(out, stl.stem, a["verts"], a["faces"], paint, {k: str(v) for k, v in settings.items()}, proj, machine,
              plan.get("why", ""))
    note = bambu_resave(out)
    if not note:  # Bambu re-saved it: every setting it doesn't know or rejects is missing or changed now
        kept = json.loads(zipfile.ZipFile(out).read("Metadata/project_settings.config"))
        bad = [f"{k}={v!r} ({'not a Bambu setting' if k not in kept else 'Bambu kept ' + repr(kept[k])})"
               for k, v in settings.items() if str(kept.get(k)) != str(v)]
        if bad:
            raise SystemExit("Bambu Studio didn't accept: " + "; ".join(bad) + ". Fix or drop these and build again.")
    enf = sum(by_id[i]["area"] for i in plan.get("enforce", []))
    blk = sum(by_id[i]["area"] for i in plan.get("block", []))
    print(f"Wrote {out} ({proj['printer_settings_id']}, {proj['print_settings_id']}, {proj['filament_settings_id'][0]}). "
          f"Painted: support on {len(plan.get('enforce', []))} region(s) / {round(enf, 1)} mm2, blocked on "
          f"{len(plan.get('block', []))} / {round(blk, 1)} mm2. Settings: {json.dumps(settings)}." + (f" Note: {note}." if note else ""))


def cmd_profiles(args: list[str]) -> None:
    flt = (args[0] if args else "X2D").lower()
    for kind in ("machine", "process", "filament"):
        names = sorted(p.stem for p in (BBL / kind).glob("*.json") if flt in p.stem.lower()
                       and json.loads(p.read_text(encoding="utf-8")).get("instantiation") == "true")
        print(f"{kind} ({len(names)}): " + "; ".join(names))


def main() -> None:
    try:
        if len(sys.argv) < 2 or sys.argv[1] not in ("analyze", "build", "profiles"):
            raise SystemExit(__doc__)
        {"analyze": cmd_analyze, "build": cmd_build, "profiles": cmd_profiles}[sys.argv[1]](sys.argv[2:])
    except SystemExit as e:  # print the reason: the warm worker doesn't pass SystemExit text through
        if isinstance(e.code, str):
            print("ERROR: " + e.code, flush=True)
            raise SystemExit(1)
        raise


if __name__ == "__main__":
    main()

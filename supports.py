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
         "filament": "Bambu PETG HF @BBL X2D 0.4 nozzle",   the part's filament: a stock Bambu profile (see `profiles`)
         "support_filament": "Bambu PLA Basic @BBL X2D 0.4 nozzle",   optional 2nd filament (AMS) for supports or
                                                its interface: then set support_interface_filament / support_filament
                                                to "2" (0 = same as the part). Filament settings given once apply
                                                to filament 1; give a list [f1, f2] to set both.
         "printer": "Bambu Lab X2D 0.4 nozzle", "process": "0.20mm Standard @BBL X2D",       optional
         "settings": {"enable_support": "1", "support_type": "tree(auto)", ...},   Bambu process keys
         "enforce": [1, 4],  "block": [2],      region ids from analyze: paint "support here" / "no support here"
         "why": "one or two sentences"}         shown back to the user, stored in the project
      Writes <part>/.supports/<file>.3mf next to the plan. The dashboard's Open in Slicer opens it.

  A PLATE (several parts printed together, one project): give "objects" instead of "stl" / "enforce" / "block":
        {"objects": [{"stl": "<part>/<file>.stl", "angle": 45, "copies": 1,
                      "settings": {"support_type": "tree(manual)", "wall_loops": "3", ...},   this part's own
                      "enforce": [1], "block": []}, ...],                                  process settings
         "filament": ..., "support_filament": ..., "printer": ..., "process": ...,
         "settings": {...},   plate-wide: bed, filaments, prime tower, and defaults for every part
         "why": "..."}
      The parts are laid out on the plate (copies included); it stops if they don't fit.

  build ... --tower auto|on|off --support tree|normal
      The prime tower is decided here, not in the plan: the tool works out which layers switch to filament 2
      (interface or support in the second filament), how high the switches go and how much plastic each choice
      wastes, then sets enable_prime_tower, prime_tower_width, flush_into_infill / flush_into_support and the
      no-tower prime. auto (default) picks; on = a tower whenever filaments or nozzles switch; off = never.

  uv run --python 3.12 <app>/run.py <app>/supports.py profiles [filter]
      Lists the stock Bambu printer / process / filament profiles on this PC.

  uv run --python 3.12 <app>/run.py <app>/supports.py settings [words...] [--filament NAME] [--process NAME]
      Every Bambu setting whose name contains one of the words, with its stock value for that combination.
      "settings" in a plan may hold any of them (process, filament or project ones such as curr_bed_type).

support_type: "tree(auto)" / "normal(auto)" support every overhang past support_threshold_angle (plus enforced
regions; blocked regions get none). "tree(manual)" / "normal(manual)" support ONLY the enforced regions.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import math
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
    vol = float(abs((v[:, 0] * np.cross(v[:, 1], v[:, 2])).sum()) / 6)
    up = nrm[:, 2] > 0.99
    return {"stl": stl, "angle": angle, "verts": verts, "faces": faces, "regions": regions, "volume": round(vol / 1000, 1),
            "top_area": round(float(area[up].sum()), 1), "outer_area": round(float(area.sum()), 1),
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


def _stock(printer: str, process: str, filament: str) -> dict:
    """The stock profiles merged (only what they list: Bambu's built-in defaults fill in the rest)."""
    out = {}
    for d in (_profile("machine", printer), _profile("process", process), _profile("filament", filament)):
        out.update(d)
    for k in ("name", "from", "instantiation", "setting_id", "filament_id", "inherits", "description"):
        out.pop(k, None)
    out.update({"printer_settings_id": printer, "print_settings_id": process, "filament_settings_id": [filament],
                "from": "project", "version": "02.09.00.83"})
    return out


REF_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "CAD Parts" / "bambu-settings"


def reference(printer: str, process: str, filaments: list[str]) -> dict | None:
    """Every setting Bambu Studio has (600+) with its stock value for this printer / process / filament(s): Bambu's
    own command line builds a project from a cube with those presets. Cached per combination and Bambu version."""
    exe = next((p for p in BAMBU_EXE if p.is_file()), None)
    if not exe:
        return None
    key = hashlib.sha1(f"{printer}|{process}|{'|'.join(filaments)}|{exe.stat().st_mtime}|2".encode()).hexdigest()[:16]
    cache = REF_DIR / f"{key}.json"
    if cache.is_file():
        return json.loads(cache.read_text(encoding="utf-8"))
    tmp = Path(tempfile.mkdtemp(prefix="cadparts-ref-"))

    def flat(kind, name):
        d = _profile(kind, name)
        d.pop("inherits", None)
        d.update({"from": "system", "name": name})
        f = tmp / f"{kind}-{len(list(tmp.iterdir()))}.json"
        f.write_text(json.dumps(d), encoding="utf-8")
        return str(f)
    try:
        pts = [(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0), (0, 0, 10), (10, 0, 10), (10, 10, 10), (0, 10, 10)]
        tris = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
        (tmp / "cube.stl").write_text("solid c\n" + "".join(
            "facet normal 0 0 0\nouter loop\n" + "".join("vertex %g %g %g\n" % pts[i] for i in t) + "endloop\nendfacet\n"
            for t in tris) + "endsolid c\n", encoding="ascii")
        cmd = [str(exe), "--load-settings", f"{flat('machine', printer)};{flat('process', process)}",
               "--load-filaments", ";".join(flat("filament", f) for f in filaments),
               "--export-3mf", "ref.3mf", "--outputdir", str(tmp), str(tmp / "cube.stl")]
        subprocess.run(cmd, capture_output=True, timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = tmp / "ref.3mf"
        if not (out.is_file() and zipfile.is_zipfile(out)):
            return None
        ref = json.loads(zipfile.ZipFile(out).read("Metadata/project_settings.config"))
        REF_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(ref), encoding="utf-8")
        return ref
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _kind(k: str, printer: str, filament: str) -> int:
    """Slot in different_settings_to_system: 0 process, 1 filament, 2 printer."""
    return 1 if k in _profile("filament", filament) else 2 if k in _profile("machine", printer) else 0


def project_settings(printer: str, process: str, filaments: list[str], settings: dict) -> dict:
    """The project's settings: Bambu's full stock set for this printer / process / filament(s), with the plan's
    changes. Filament 1 is the part's; filament 2 (optional) is for supports or their interface."""
    filament, nf = filaments[0], len(filaments)
    ref = reference(printer, process, filaments)
    out = dict(ref) if ref else _stock(printer, process, filament)
    if ref:
        unknown = [k for k in settings if k not in ref]
        if unknown:
            hint = lambda k: difflib.get_close_matches(k, list(ref), 3, 0.6)
            raise SystemExit("Not Bambu setting names: " + "; ".join(
                k + (f" (did you mean {', '.join(hint(k))}?)" if hint(k) else "") for k in unknown)
                + ". `settings <word>` lists the real ones.")
    for k, v in settings.items():
        base = out.get(k)
        if isinstance(v, list) or not isinstance(base, list) or not base:
            out[k] = v if isinstance(v, list) else str(v)
        elif _kind(k, printer, filament) == 1 and nf > 1 and len(base) % nf == 0:
            per = len(base) // nf  # a filament setting given once is for the part's filament (filament 1) only
            out[k] = [str(v)] * per + base[per:]
        else:  # one value for a per-nozzle list setting fills every slot
            out[k] = [str(v)] * len(base)
    if nf > 1:  # one colour and nozzle per filament (Bambu's command line leaves these at one entry)
        cols = [(_profile("filament", f).get("default_filament_colour") or [""])[0] or c
                for f, c in zip(filaments, ["#00AE42", "#FFFFFF", "#F2754E", "#2850E0"])]
        out["filament_colour"] = cols
        # purge table: one nf x nf block per nozzle, nothing on the diagonal (the command line leaves a 4-filament table)
        n_ext = len(out["extruder_type"]) if isinstance(out.get("extruder_type"), list) else 1
        if "flush_volumes_matrix" not in settings:
            out["flush_volumes_matrix"] = ["0" if i == j else "280" for _ in range(n_ext) for i in range(nf) for j in range(nf)]
        for k in ("filament_map", "filament_map_2", "filament_nozzle_map", "filament_volume_map", "default_filament_colour"):
            if isinstance(out.get(k), list) and len(out[k]) == 1:
                out[k] = out[k] * nf if k != "default_filament_colour" else [""] * nf
    changed = [k for k in settings if str(out[k]) != str((ref or {}).get(k)) and k != "curr_bed_type"]
    diff = [";".join(sorted(k for k in changed if _kind(k, printer, filament) == slot)) for slot in range(2)]
    diff = [diff[0]] + [diff[1]] + [""] * (nf - 1) + [";".join(sorted(k for k in changed if _kind(k, printer, filament) == 2))]
    # without this list Bambu Studio puts the stock values back when it opens the project
    out.update({"printer_settings_id": printer, "print_settings_id": process, "filament_settings_id": list(filaments),
                "from": "project", "different_settings_to_system": diff})
    return out, _profile("machine", printer)


# ---------------------------------------------------------------- 3MF
def plate_area(machine: dict) -> tuple[float, float, float, float]:
    """The printable rectangle: (x0, y0, x1, y1)."""
    area = [list(map(float, p.split("x"))) for p in machine.get("printable_area", ["0x0", "256x0", "256x256", "0x256"])]
    return (min(a[0] for a in area), min(a[1] for a in area), max(a[0] for a in area), max(a[1] for a in area))


def arrange(sizes: list[tuple[float, float]], box: tuple[float, float, float, float], gap: float = 10.0,
            edge: float = 8.0) -> list[tuple[float, float]] | int:
    """Shelf-pack footprints (x, y sizes) on the plate, biggest first, rows from the front. Returns each one's lower
    left corner (in the given order), or the index of the first one that doesn't fit."""
    x0, y0, x1, y1 = box[0] + edge, box[1] + edge, box[2] - edge, box[3] - edge
    order = sorted(range(len(sizes)), key=lambda i: (-sizes[i][1], -sizes[i][0]))
    pos: dict[int, tuple[float, float]] = {}
    x, y, row = x0, y0, 0.0
    for i in order:
        w, d = sizes[i]
        if w > x1 - x0 or d > y1 - y0:
            return i
        if x + w > x1:  # next row
            x, y, row = x0, y + row + gap, 0.0
        if y + d > y1:
            return i
        pos[i] = (x, y)
        x, row = x + w + gap, max(row, d)
    # centre the whole layout on the plate
    used_x = max(pos[i][0] + sizes[i][0] for i in pos) - x0
    used_y = max(pos[i][1] + sizes[i][1] for i in pos) - y0
    dx, dy = (x1 - x0 - used_x) / 2, (y1 - y0 - used_y) / 2
    return [(pos[i][0] + dx, pos[i][1] + dy) for i in range(len(sizes))]


def write_3mf(out: Path, name: str, objects: list[dict], proj: dict, machine: dict, why: str) -> None:
    """objects: {"name", "verts", "faces", "paint", "settings", "at": [(x, y), ...] lower-left corner per copy, or
    None to centre one copy}. Each object's mesh is stored with its lower corner at the origin."""
    esc = lambda s: str(s).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
    box = plate_area(machine)
    res, items, cfg_objs = [], [], []
    for n, o in enumerate(objects, 1):
        lo, hi = o["verts"].min(axis=0), o["verts"].max(axis=0)
        vs = o["verts"] - lo
        vx = "\n".join(f'     <vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>' for x, y, z in vs)
        tx = "\n".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"' + (f' paint_supports="{o["paint"][i]}"' if i in o["paint"] else "") + "/>"
                       for i, (a, b, c) in enumerate(o["faces"]))
        res.append(f'''  <object id="{n}" type="model">
   <mesh>
    <vertices>
{vx}
    </vertices>
    <triangles>
{tx}
    </triangles>
   </mesh>
  </object>''')
        size = hi - lo
        spots = o.get("at") or [((box[0] + box[2] - size[0]) / 2, (box[1] + box[3] - size[1]) / 2)]
        items += [f'  <item objectid="{n}" transform="1 0 0 0 1 0 0 0 1 {x:.4f} {y:.4f} 0" printable="1"/>' for x, y in spots]
        meta = "\n".join(f'    <metadata key="{esc(k)}" value="{esc(v)}"/>' for k, v in o["settings"].items())
        cfg_objs.append(f'''  <object id="{n}">
    <metadata key="name" value="{esc(o["name"])}"/>
    <metadata key="extruder" value="1"/>
{meta}
    <part id="1" subtype="normal_part">
      <metadata key="name" value="{esc(o["name"])}"/>
    </part>
  </object>''')
    nl = "\n"
    model = f'''<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" xmlns:BambuStudio="http://schemas.bambulab.com/package/2021">
 <metadata name="Application">BambuStudio-{proj["version"]}</metadata>
 <metadata name="BambuStudio:3mfVersion">1</metadata>
 <metadata name="Title">{esc(name)}</metadata>
 <metadata name="Description">{esc("Support plan from CAD Parts: " + why)}</metadata>
 <resources>
{nl.join(res)}
 </resources>
 <build>
{nl.join(items)}
 </build>
</model>'''
    cfg = f'''<?xml version="1.0" encoding="UTF-8"?>
<config>
{nl.join(cfg_objs)}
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


def bambu_resave(path: Path, need_paint: bool = True) -> str:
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
                if need_paint and not any("paint_supports" in z.read(n).decode("utf-8", "replace") for n in z.namelist() if n.endswith(".model")) \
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
    if "--json" in args:  # for the app: the report plus a short summary, as one JSON line
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            a = _report(args)
        rs = [r for r in a["regions"] if r["area"] >= 5]
        flat = [r for r in rs if r["slope_min"] < 3]
        width = lambda r: min(r["x"][1] - r["x"][0], r["y"][1] - r["y"][0])
        base = max(a["bed_area"], 1e-6) ** 0.5
        print(json.dumps({"text": buf.getvalue(), "summary": {
            "size": a["size"], "spots": len(rs), "area": round(sum(r["area"] for r in rs)),
            "largest": round(max((r["area"] for r in rs), default=0)),
            "on_part": sum(1 for r in rs if r["lands_on_model"] > 0.5),
            "bridge_max": round(max((width(r) for r in flat), default=0), 1),
            "curved": sum(1 for r in rs if r["slope_avg"] - r["slope_min"] > 6 and r["z"][1] - r["z"][0] > 1),
            "tall": a["size"][2] / base > 3, "height": a["size"][2], "base": round(base, 1)}}))
        return
    _report(args)


def _report(args: list[str]) -> dict:
    angle = float(args[args.index("--angle") + 1]) if "--angle" in args else 45.0
    a = analyse(Path(args[0]), angle)
    rs = a["regions"]
    print(f"{a['stl']}: {a['size'][0]} x {a['size'][1]} x {a['size'][2]} mm (x {a['x_range']}, y {a['y_range']}), "
          f"{a['bed_area']} mm2 on the bed. Overhangs flatter than {angle} deg from horizontal: {len(rs)} region(s), "
          f"{round(sum(r['area'] for r in rs), 1)} mm2.")
    base = max(a["bed_area"], 1e-6) ** 0.5
    print(f"Part: {a['volume']} cm3, {a['size'][2]} mm tall, {a['bed_area']} mm2 touching the bed (about {round(base, 1)} mm square), "
          f"height / base = {round(a['size'][2] / base, 1)}" + ("  TALL ON A SMALL BASE: may wobble or tip, think brim" if a["size"][2] / base > 3 else "")
          + f". Flat top surfaces: {a['top_area']} mm2.")
    print("slope = degrees from horizontal (0 = flat ceiling). height = above the bed. width = narrower side of the region "
          "(the span a bridge has to cross if it's a FLAT roof). below = what support under it would stand on.")
    shown = [r for r in rs if r["area"] >= 1][:60]
    for r in shown:
        below = "bed" if r["lands_on_model"] == 0 else f"the part at z={r['model_below_z']} ({int(r['lands_on_model'] * 100)}%)"
        flat = " FLAT" if r["slope_min"] < 3 else ""
        curved = " CURVED (round hole / arch roof)" if r["slope_avg"] - r["slope_min"] > 6 and r["z"][1] - r["z"][0] > 1 else ""
        width = round(min(r["x"][1] - r["x"][0], r["y"][1] - r["y"][0]), 1)
        print(f"  #{r['id']}: {r['area']} mm2, height {r['z'][0]}-{r['z'][1]}, slope {r['slope_min']}-{r['slope_avg']} deg{flat}{curved}, "
              f"width {width} mm, x {r['x'][0]}..{r['x'][1]} y {r['y'][0]}..{r['y'][1]}, below: {below}")
    rest = rs[len(shown):]
    if rest:
        print(f"  ...and {len(rest)} smaller region(s), {round(sum(r['area'] for r in rest), 1)} mm2 in all (ids #{rest[0]['id']}-#{rest[-1]['id']})")
    print("Hints: a FLAT region spanning under ~10 mm between walls usually bridges fine without support; longer bridges "
          "want thick_bridges, slower bridge_speed / filament_bridge_speed, bridge_flow ~0.9 and full overhang fan. "
          "A CURVED roof (sideways hole) droops at its top: slower overhang speeds and more fan help. Tiny regions "
          "(< ~5 mm2) are often fine too. Support standing on the part leaves scars there.")
    return a


BUILD_REV = 3  # 2: tower at Bambu's real size; 3: and no gyroid. The dashboard rebuilds projects below this
HEAVY_INFILL = {"gyroid": "cubic"}  # Bambu's preview lags badly with gyroid (measured 2026-12-02: a 160 mm rack sliced
# to 450k moves with gyroid, 162k with cubic, same weight and time); cubic is as strong in every direction


def _light_infill(st: dict) -> None:
    """Swap infill patterns that make Bambu Studio's preview lag for a light one that's just as strong."""
    for k in ("sparse_infill_pattern",):
        if str(st.get(k, "")).lower() in HEAVY_INFILL:
            st[k] = HEAVY_INFILL[str(st[k]).lower()]


def _force_style(st: dict, style: str) -> None:
    """support_type set to tree / normal, keeping (auto) or (manual) as planned; a part without supports stays so."""
    cur = str(st.get("support_type") or "")
    if cur or str(st.get("enable_support", "0")) == "1":
        st["support_type"] = f"{style}({'auto' if cur.endswith('(auto)') else 'manual'})"


def cmd_build(args: list[str]) -> None:
    if not args:
        raise SystemExit(__doc__)
    plan_path = Path(args[0])
    mode = args[args.index("--tower") + 1] if "--tower" in args and args.index("--tower") + 1 < len(args) else "auto"
    mode = mode if mode in ("auto", "on", "off") else "auto"
    style = args[args.index("--support") + 1] if "--support" in args and args.index("--support") + 1 < len(args) else ""
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    for st in [plan.get("settings") or {}] + [o.get("settings") or {} for o in plan.get("objects") or []]:
        _light_infill(st)
    if style in ("tree", "normal"):  # the Print Setup form's choice wins over the plan (painted or auto stays as planned)
        _force_style(plan.get("settings") or {}, style)
        for o in plan.get("objects") or []:
            _force_style(o.get("settings") or {}, style)
    if plan.get("objects"):
        return build_plate(plan_path, plan, mode)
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
    fils = [plan.get("filament") or DEFAULTS["filament"]] + ([plan["support_filament"]] if plan.get("support_filament") else [])
    if len(fils) > 1 and "2" not in (str(settings.get("support_filament", "0")), str(settings.get("support_interface_filament", "0"))):
        raise SystemExit('The plan loads a second filament ("support_filament") but no support uses it: set '
                         'support_interface_filament "2" (just the contact layers) and/or support_filament "2" (the whole support).')
    if len(fils) == 1 and "2" in (str(settings.get("support_filament", "0")), str(settings.get("support_interface_filament", "0"))):
        raise SystemExit('Supports are set to filament 2, but the plan has no "support_filament" profile for it.')
    for k in TOWER_KEYS:  # the tower is decided below, from the switch analysis
        settings.pop(k, None)
    proc_name = plan.get("process") or DEFAULTS["process"]
    ref = reference(plan.get("printer") or DEFAULTS["printer"], proc_name, fils)
    tower, tower_note = plan_tower([(a, plan, {**(ref or {}), **settings})], fils, settings,
                                   _layer_height(settings, ref, proc_name), mode)
    machine0 = _profile("machine", plan.get("printer") or DEFAULTS["printer"])
    full = plate_area(machine0)
    size = a["verts"].max(axis=0) - a["verts"].min(axis=0)
    px, py = (full[0] + full[2] - size[0]) / 2, (full[1] + full[3] - size[1]) / 2  # write_3mf centres the part
    box, two = reach_box(machine0, ref, {**settings, **tower})
    fp = tower_footprint({**(ref or {}), **settings, **tower}, _layer_height(settings, ref, proc_name), float(size[2]), len(fils))
    spot, spot_note = tower_spot(tower, box, two, [(px, py, px + size[0], py + size[1])], fp)
    tower.update(spot)
    tower_note += spot_note
    settings.update(tower)
    proj, machine = project_settings(plan.get("printer") or DEFAULTS["printer"], proc_name, fils, settings)
    out = plan_path.with_suffix(".3mf")
    printer, filament = plan.get("printer") or DEFAULTS["printer"], plan.get("filament") or DEFAULTS["filament"]
    obj = {k: str(v) for k, v in settings.items()  # the object also carries the process ones (Objects tab)
           if not isinstance(proj[k], list) and _kind(k, printer, filament) == 0 and k != "curr_bed_type"}
    write_3mf(out, stl.stem, [{"name": stl.stem, "verts": a["verts"], "faces": a["faces"], "paint": paint, "settings": obj}],
              proj, machine, plan.get("why", ""))
    note = bambu_resave(out, need_paint=bool(paint))
    # planner 2 marks a full print-ready plan (the dashboard redoes older, supports-only ones); build_rev 3 says the
    # tower was placed at Bambu's real size and the infill is preview-light (the dashboard redoes older projects once)
    if plan.get("planner") != 2 or plan.get("build_rev") != BUILD_REV:
        plan["planner"], plan["build_rev"] = 2, BUILD_REV
        plan.pop("tower_fit", None)
        plan_path.write_text(json.dumps(plan, indent=2), encoding="utf-8")
    if not note:  # Bambu re-saved it: every setting it doesn't know or rejects is missing or changed now
        kept = json.loads(zipfile.ZipFile(out).read("Metadata/project_settings.config"))
        bad = [f"{k}={v!r} ({'not a Bambu setting' if k not in kept else 'Bambu kept ' + repr(kept[k])})"
               for k, v in settings.items() if str(kept.get(k)) != str(proj[k])]
        if bad:
            raise SystemExit("Bambu Studio didn't accept: " + "; ".join(bad) + ". Fix or drop these and build again.")
    enf = sum(by_id[i]["area"] for i in plan.get("enforce", []))
    blk = sum(by_id[i]["area"] for i in plan.get("block", []))
    print(f"Wrote {out} ({proj['printer_settings_id']}, {proj['print_settings_id']}, {' + '.join(proj['filament_settings_id'])}). "
          f"Painted: support on {len(plan.get('enforce', []))} region(s) / {round(enf, 1)} mm2, blocked on "
          f"{len(plan.get('block', []))} / {round(blk, 1)} mm2. Settings: {json.dumps(settings)}." + (f" Note: {note}." if note else "")
          + "\n" + tower_note)


def _paint(a: dict, plan: dict, label: str) -> dict[int, str]:
    by_id = {r["id"]: r for r in a["regions"]}
    bad = [i for i in [*plan.get("enforce", []), *plan.get("block", [])] if i not in by_id]
    if bad:
        raise SystemExit(f"{label}: no region(s) {bad} at angle {plan.get('angle', 45)} (there are {len(by_id)}). Run analyze again.")
    paint = {}
    for i in plan.get("enforce", []):
        for f in by_id[i]["faces"]:
            paint[f] = "4"  # support enforcer
    for i in plan.get("block", []):
        for f in by_id[i]["faces"]:
            paint[f] = "8"  # support blocker
    return paint


def build_plate(plan_path: Path, plan: dict, mode: str = "auto") -> None:
    """Several parts on one plate: plate-wide settings for the project, each part's own (process) settings and
    painted regions on its object, laid out on the plate with copies."""
    printer, process = plan.get("printer") or DEFAULTS["printer"], plan.get("process") or DEFAULTS["process"]
    filament = plan.get("filament") or DEFAULTS["filament"]
    fils = [filament] + ([plan["support_filament"]] if plan.get("support_filament") else [])
    settings = {k: v for k, v in (plan.get("settings") or {}).items()}
    uses2 = lambda st: "2" in (str(st.get("support_filament", "0")), str(st.get("support_interface_filament", "0")))
    objs_in = plan["objects"]
    any2 = uses2(settings) or any(uses2(o.get("settings") or {}) for o in objs_in)
    if len(fils) > 1 and not any2:
        raise SystemExit('The plan loads a second filament ("support_filament") but no part\'s support uses it: set '
                         'support_interface_filament "2" (and/or support_filament "2") on the parts that should use it.')
    if len(fils) == 1 and any2:
        raise SystemExit('Supports are set to filament 2, but the plan has no "support_filament" profile for it.')
    for k in TOWER_KEYS:  # the tower is decided below, from every part's switches
        settings.pop(k, None)
    ref = reference(printer, process, fils)
    lh = _layer_height(settings, ref, process)
    pre = []
    for o in objs_in:
        own = {k: v for k, v in (o.get("settings") or {}).items() if k not in TOWER_KEYS}
        o["settings"] = own
        pre.append((analyse(Path(o["stl"]), float(o.get("angle", plan.get("angle", 45)))), o, {**(ref or {}), **settings, **own}))
    tower, tower_note = plan_tower(pre, fils, settings, lh, mode)
    machine0 = _profile("machine", printer)
    box, two = reach_box(machine0, ref, settings)
    lay_box = box if two else plate_area(machine0)
    sizes0 = []
    max_h = max(float((a0["verts"].max(axis=0) - a0["verts"].min(axis=0))[2]) for a0, _, _ in pre)
    fp = tower_footprint({**(ref or {}), **settings, **tower}, lh, max_h, len(fils))
    for a0, o0, _ in pre:
        sz = a0["verts"].max(axis=0) - a0["verts"].min(axis=0)
        sizes0 += [(float(sz[0]), float(sz[1]))] * max(1, min(20, int(o0.get("copies", 1))))
    if tower.get("enable_prime_tower") == "1":  # keep a strip at the back free for the tower
        keep = fp[1] + 2 * (fp[2] + 2) + 15
        spots0 = arrange(sizes0, (lay_box[0], lay_box[1], lay_box[2], lay_box[3] - keep))
        if isinstance(spots0, int):  # too tight with the strip: use the whole area, the tower finds a corner
            spots0 = arrange(sizes0, lay_box)
    else:
        spots0 = arrange(sizes0, lay_box)
    if not isinstance(spots0, int):
        spot, spot_note = tower_spot(tower, box, two, [(x, y, x + w, y + d) for (x, y), (w, d) in zip(spots0, sizes0)], fp)
        tower.update(spot)
        tower_note += spot_note
    settings.update(tower)
    proj, machine = project_settings(printer, process, fils, settings)
    objects, sizes, owners, lines = [], [], [], []
    for n, o in enumerate(objs_in):
        stl = Path(o["stl"])
        label = f"{stl.parent.name}/{stl.name}"
        a = pre[n][0]
        paint = _paint(a, o, label)
        own = {k: str(v) for k, v in (o.get("settings") or {}).items()}
        wrong = [k for k in own if ref and k not in ref]
        if wrong:
            raise SystemExit(f"{label}: not Bambu setting names: {', '.join(wrong)}. `settings <word>` lists the real ones.")
        plate_wide = [k for k in own if isinstance(proj.get(k), list) or _kind(k, printer, filament) != 0 or k == "curr_bed_type"]
        if plate_wide:
            raise SystemExit(f"{label}: {', '.join(plate_wide)} can't differ per part (filament, nozzle and plate settings "
                             f"are the same for the whole plate): put them in the plan's top-level \"settings\".")
        # the object carries the plate-wide process values too, then its own (what Bambu's Objects tab shows)
        obj = {k: str(v) for k, v in settings.items() if not isinstance(proj[k], list) and _kind(k, printer, filament) == 0
               and k != "curr_bed_type"}
        obj.update(own)
        copies = max(1, min(20, int(o.get("copies", 1))))
        size = a["verts"].max(axis=0) - a["verts"].min(axis=0)
        objects.append({"name": stl.stem, "verts": a["verts"], "faces": a["faces"], "paint": paint, "settings": obj, "at": []})
        for _ in range(copies):
            sizes.append((float(size[0]), float(size[1])))
            owners.append(n)
        lines.append(f"{label} x{copies}: {len(o.get('enforce', []))} support / {len(o.get('block', []))} blocked region(s), "
                     f"own settings {json.dumps(own)}")
    spots = spots0  # laid out above, where the nozzles reach and clear of the tower
    if isinstance(spots, int):
        o = objects[owners[spots]]
        raise SystemExit(f"Not everything fits on one plate: {o['name']} (and anything after it) has no room. "
                         f"Use fewer parts or copies, or turn a long part.")
    for (x, y), n in zip(spots, owners):
        objects[n]["at"].append((x, y))
    out = plan_path.with_suffix(".3mf")
    write_3mf(out, plan.get("name") or "plate", objects, proj, machine, plan.get("why", ""))
    note = bambu_resave(out, need_paint=any(o["paint"] for o in objects))
    if plan.get("planner") != 2 or plan.get("build_rev") != BUILD_REV:
        plan["planner"], plan["build_rev"] = 2, BUILD_REV
        plan.pop("tower_fit", None)
        plan_path.write_text(json.dumps(plan, indent=2), encoding="utf-8")
    if not note:  # Bambu re-saved it: check it kept the plate-wide settings and every part's own ones
        with zipfile.ZipFile(out) as z:
            kept = json.loads(z.read("Metadata/project_settings.config"))
            cfg = z.read("Metadata/model_settings.config").decode("utf-8", "replace")
        bad = [f"{k}={v!r} ({'not a Bambu setting' if k not in kept else 'Bambu kept ' + repr(kept[k])})"
               for k, v in settings.items() if str(kept.get(k)) != str(proj[k])]
        for o in objects:
            for k, v in o["settings"].items():
                esc = str(v).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
                if f'key="{k}" value="{esc}"' not in cfg:
                    bad.append(f"{o['name']}: {k}={v!r} (dropped by Bambu Studio)")
        if bad:
            raise SystemExit("Bambu Studio didn't accept: " + "; ".join(bad) + ". Fix or drop these and build again.")
    print(f"Wrote {out} ({proj['printer_settings_id']}, {proj['print_settings_id']}, {' + '.join(proj['filament_settings_id'])}), "
          f"{len(sizes)} object(s) on the plate. Plate settings: {json.dumps(settings)}.\n" + "\n".join(lines)
          + (f"\nNote: {note}." if note else "") + "\n" + tower_note)


# ---------------------------------------------------------------- prime tower: from the layers that switch
TOWER_KEYS = ("enable_prime_tower", "prime_tower_width", "flush_into_infill", "flush_into_support", "filament_prime_volume_nc")


def _first(v, default=""):
    if isinstance(v, list):
        v = v[0] if v else default
    return default if v in (None, "") else v


def _num(v, default: float) -> float:
    try:
        return float(str(_first(v, default)).rstrip("%"))
    except ValueError:
        return default


def switch_layers(a: dict, plan_obj: dict, s: dict, lh: float) -> set[int]:
    """Layer numbers where this part prints something in filament 2: support interface layers (top, and bottom where
    support stands on the part) when support_interface_filament is 2, or every support layer when support_filament
    is 2. s = the settings that apply to this part (stock + plate + its own)."""
    if str(_first(s.get("enable_support"), "0")) != "1":
        return set()
    if2, sup2 = str(_first(s.get("support_interface_filament"), "0")) == "2", str(_first(s.get("support_filament"), "0")) == "2"
    if not (if2 or sup2):
        return set()
    blocked, enforced = set(plan_obj.get("block") or []), set(plan_obj.get("enforce") or [])
    manual = "manual" in str(_first(s.get("support_type"), ""))
    regions = [r for r in a["regions"] if (r["id"] in enforced if manual else (r["id"] not in blocked and r["area"] >= 5))]
    top_n = int(_num(s.get("support_interface_top_layers"), 2))
    bot_n = int(_num(s.get("support_interface_bottom_layers"), -1))
    bot_n = top_n if bot_n < 0 else bot_n
    gap = _num(s.get("support_top_z_distance"), 0.2)
    lay = lambda z: max(0, int(round(z / lh)))
    out: set[int] = set()
    for r in regions:
        top = r["z"][0] - gap  # support ends just under the overhang
        if top <= lh:
            continue
        base = (r["model_below_z"] or 0) + gap if r["lands_on_model"] > 0.5 else 0.0
        if sup2:  # the whole support in filament 2: every support layer
            out.update(range(lay(base), lay(top) + 1))
            continue
        out.update(lay(top - k * lh) for k in range(top_n))
        if base > 0:
            out.update(lay(base + k * lh) for k in range(bot_n))
    return out


def reach_box(machine: dict, ref: dict | None, settings: dict) -> tuple[tuple[float, float, float, float], bool]:
    """Where the nozzles the print uses can all reach, and whether it uses two nozzles. On the X2D the second
    nozzle can't reach the left strip of the plate (extruder_printable_area), so a tower or a part that uses it
    has to stay out of there."""
    full = plate_area(machine)
    fmap = settings.get("filament_map") or []
    two = isinstance(fmap, list) and len(fmap) > 1 and str(fmap[1]) != str(fmap[0])
    areas = (ref or {}).get("extruder_printable_area") or machine.get("extruder_printable_area") or []
    if not two or not isinstance(areas, list) or len(areas) < 2:
        return full, two
    x0, y0, x1, y1 = full
    for a in areas[:2]:
        pts = [list(map(float, q.split("x"))) for q in str(a).split(",") if "x" in q]
        if pts:
            x0, y0 = max(x0, min(q[0] for q in pts)), max(y0, min(q[1] for q in pts))
            x1, y1 = min(x1, max(q[0] for q in pts)), min(y1, max(q[1] for q in pts))
    return (x0, y0, x1, y1), two


def tower_footprint(st: dict, lh: float, max_h: float, n_fil: int) -> tuple[float, float, float]:
    """The prime tower's size as Bambu Studio itself works it out (Print::wipe_tower_data and
    PartPlate::estimate_wipe_tower_size, read from its source 2026-12): (width, depth, brim) of the tower body;
    wipe_tower_x / _y is the body's lower-left corner and the brim goes all round it. On the X2D the tower has rib
    walls, which Bambu makes SQUARE: its size comes from the prime volume, not prime_tower_width."""
    lists = lambda k, d: [_num(v, d) for v in st.get(k)] if isinstance(st.get(k), list) and st.get(k) else [_num(st.get(k), d)]
    prime = max(lists("filament_prime_volume", 45))
    if "sav" in str(_first(st.get("prime_volume_mode"), "")).lower():
        prime = 15.0
    nozzles = len(st["nozzle_diameter"]) if isinstance(st.get("nozzle_diameter"), list) and st.get("nozzle_diameter") else 1
    change = max(lists("filament_change_length", 0)) * math.pi * max(lists("filament_diameter", 1.75)) ** 2 / 4
    volume = prime * (n_fil if nozzles == 2 else n_fil - 1) + (change * (n_fil // 2) if nozzles == 2 else 0)
    gap = _num(st.get("prime_tower_infill_gap"), 150) / 100
    # WipeTower::min_depth_per_height {5:5, 100:20, 250:40, 350:60}, linear in between
    steps = [(5, 5), (100, 20), (250, 40), (350, 60)]
    min_d = steps[-1][1] if max_h >= steps[-1][0] else steps[0][1]
    for (h0, d0), (h1, d1) in zip(steps, steps[1:]):
        if h0 <= max_h < h1:
            min_d = d0 + (max_h - h0) / (h1 - h0) * (d1 - d0)
    lh = max(lh, 0.04)
    if str(_first(st.get("prime_tower_rib_wall"), "1")) not in ("0", "false"):
        d = max(min_d, math.sqrt(volume / lh * gap))
        w = dep = d + _num(st.get("prime_tower_rib_width"), 8) / math.sqrt(2) + _num(st.get("prime_tower_extra_rib_length"), 0)
    else:
        w = _num(st.get("prime_tower_width"), 35)
        dep = max(min_d, volume / (lh * w) * gap)
    brim = _num(st.get("prime_tower_brim_width"), -1)
    if brim < 0:  # auto: grows with height, 8 mm from 100 mm up
        brim = min(8.0, max_h / 100 * 8)
    return w, dep, brim


def place_tower(box: tuple[float, float, float, float], fp: tuple[float, float, float],
                taken: list[tuple[float, float, float, float]], margin: float = 5.0) -> tuple[float, float] | None:
    """The tower's lower-left corner (wipe_tower_x / _y): the first corner of the reachable area (back right, back
    left, front right, front left, back middle) where the whole tower, brim and all, fits and touches no part."""
    x0, y0, x1, y1 = box
    w, d, brim = fp
    pad = brim + 2  # brim, plus a little for the ribs' real outline
    fw, fd = w + 2 * pad, d + 2 * pad
    cands = [(x1 - fw - margin, y1 - fd - margin), (x0 + margin, y1 - fd - margin), (x1 - fw - margin, y0 + margin),
             (x0 + margin, y0 + margin), ((x0 + x1 - fw) / 2, y1 - fd - margin)]
    clear = lambda a, b: a[2] + 5 <= b[0] or b[2] + 5 <= a[0] or a[3] + 5 <= b[1] or b[3] + 5 <= a[1]
    for fx, fy in cands:
        rect = (fx, fy, fx + fw, fy + fd)
        if fx >= x0 and fy >= y0 and rect[2] <= x1 and rect[3] <= y1 and all(clear(rect, t) for t in taken):
            return round(fx + pad, 1), round(fy + pad, 1)
    return None


def tower_spot(tower: dict, box: tuple[float, float, float, float], two: bool,
               taken: list[tuple[float, float, float, float]], fp: tuple[float, float, float]) -> tuple[dict, str]:
    """wipe_tower_x / _y for a tower that's on, and a few words for the report. Without a free corner the build
    stops: Bambu would put the tower where it can't print."""
    if tower.get("enable_prime_tower") != "1":
        return {}, ""
    spot = place_tower(box, fp, taken)
    if not spot:
        raise SystemExit(f"The prime tower (about {fp[0]:.0f} x {fp[1]:.0f} mm plus a {fp[2]:.0f} mm brim) doesn't fit "
                         "beside the part(s) where every nozzle used can reach. Turn the tower off, or use fewer parts.")
    where = " where both nozzles reach" if two else ""
    return ({"wipe_tower_x": [f"{spot[0]:g}"], "wipe_tower_y": [f"{spot[1]:g}"]},
            f" Bambu makes it about {fp[0]:.0f} x {fp[1]:.0f} mm; it sits at x {spot[0]:g}, y {spot[1]:g}{where}, all on the plate.")


def plan_tower(parts: list[tuple[dict, dict, dict]], fils: list[str], settings: dict, lh: float, mode: str) -> tuple[dict, str]:
    """parts: (analysis, plan object, settings that apply to it). Returns the tower settings and one report line."""
    layers: set[int] = set()
    sup2_any = False
    for a, o, st in parts:
        layers |= switch_layers(a, o, st, lh)
        sup2_any = sup2_any or str(_first(st.get("support_filament"), "0")) == "2"
    if len(fils) < 2:
        return {"enable_prime_tower": "0"}, "Prime tower: none needed, the print uses one filament."
    if not layers and mode != "on":
        return {"enable_prime_tower": "0"}, "Prime tower: none needed, no layer switches filament or nozzle."
    if not layers:  # On was chosen: a small tower anyway (Bambu decides the switches when it slices)
        return ({"enable_prime_tower": "1", "prime_tower_width": "15", "flush_into_infill": "1", "flush_into_support": "1"},
                "Prime tower: ON as chosen, 15 mm wide (the analysis found no layers that switch, so it's the smallest size).")
    fmap = settings.get("filament_map") or []
    two_nozzles = isinstance(fmap, list) and len(fmap) > 1 and str(fmap[1]) != str(fmap[0])
    n = len(layers)
    lo, hi = min(layers) * lh, max(layers) * lh
    switches = n + 1  # Bambu alternates which filament starts each layer: about one switch per such layer
    first = parts[0][2]
    prime = _num(first.get("filament_prime_volume"), 30)  # mm3 primed on the tower per switch
    prime_nc = 120.0  # with no tower: the nozzle that switches in primes this much down the chute
    flush = 0.0 if two_nozzles else _num(settings.get("flush_volumes_matrix", ["0", "280"])[1] if isinstance(settings.get("flush_volumes_matrix"), list) else 280, 280)
    # tower size: wide enough to take a prime in one layer, wider as it gets taller (stability)
    w = int(round(min(35, max(15, (prime * 1.6 / lh) ** 0.5, 15 + 0.1 * hi))))
    shell = 4 * w * 0.42 * lh * 2  # walls + rib per tower layer, mm3
    g = lambda mm3: mm3 * 1.25 / 1000
    tower_g = g(switches * prime + (hi / lh) * shell + switches * flush)
    none_g = g(switches * ((0 if two_nozzles else flush) + prime_nc))
    many = n >= (8 if two_nozzles else 4) or (hi - lo) >= 15 or sup2_any
    cheaper = tower_g <= none_g  # a short tower can waste less than priming down the chute at every switch
    use = mode == "on" or (mode == "auto" and (many or cheaper))
    where = "the auxiliary nozzle" if two_nozzles else "an AMS swap on the main nozzle"
    head = (f"Prime tower: {n} layer(s) switch to filament 2 ({where}), from {lo:.1f} to {hi:.1f} mm, about {switches} switches. ")
    if use:
        why = ("Prime tower set to On" if mode == "on" else "enough switches that a tower keeps each one clean"
               if many else "it wastes no more than priming down the chute, and every switch stays clean")
        out = {"enable_prime_tower": "1", "prime_tower_width": str(w), "flush_into_infill": "1", "flush_into_support": "1"}
        return out, (head + f"Tower ON ({why}): {w} mm wide (sized for {hi:.0f} mm of height and a {prime:.0f} mm3 prime), "
                     f"purges go into infill and support where they can. About {tower_g:.1f} g of waste "
                     f"(no tower would be about {none_g:.1f} g, with more risk of a blob at each switch).")
    why = "Prime tower set to Off" if mode == "off" else "too few switches to be worth a tower"
    nc = ["60", str(int(prime_nc))] if len(fils) == 2 else ["60"] + [str(int(prime_nc))] * (len(fils) - 1)
    out = {"enable_prime_tower": "0", "flush_into_support": "1", "filament_prime_volume_nc": nc}
    return out, (head + f"Tower OFF ({why}): the switching nozzle primes {prime_nc:.0f} mm3 down the chute instead and "
                 f"leftovers go into the support. About {none_g:.1f} g of waste (a tower would be about {tower_g:.1f} g).")


def _layer_height(settings: dict, ref: dict | None, process: str) -> float:
    if settings.get("layer_height"):
        return _num(settings["layer_height"], 0.2)
    if ref and ref.get("layer_height"):
        return _num(ref["layer_height"], 0.2)
    try:
        return float(process.split("mm")[0])
    except ValueError:
        return 0.2


def cmd_pieces(args: list[str]) -> None:
    """Split an STL into its separate bodies (pieces that don't touch), left to right, each saved as its own STL in
    <part>/.pieces/<stem>__p<n>.stl. Prints one JSON line: {"pieces": [{"file", "size"}, ...]} (empty if it's one body)."""
    stl = Path(args[0])
    tris = load_stl(stl)
    verts, faces = weld(tris)
    parent = np.arange(len(verts))

    def find(a):
        root = a
        while parent[root] != root:
            root = parent[root]
        while parent[a] != root:
            parent[a], a = root, parent[a]
        return root
    for a, b, c in faces:  # triangles that share a corner are the same body
        ra, rb, rc = find(a), find(b), find(c)
        parent[rb] = ra
        parent[find(rc)] = ra
    roots = np.array([find(i) for i in range(len(verts))])
    body = roots[faces[:, 0]]
    groups = [np.nonzero(body == r)[0] for r in np.unique(body)]
    groups = [g for g in groups if len(g) >= 4]  # stray slivers aren't pieces
    if len(groups) < 2:
        print(json.dumps({"pieces": []}))
        return
    groups.sort(key=lambda g: (tris[g][:, :, 0].mean(), tris[g][:, :, 1].mean()))
    out = stl.parent / ".pieces"
    out.mkdir(exist_ok=True)
    res = []
    for n, g in enumerate(groups, 1):
        t = tris[g].astype(np.float32)
        f = out / f"{stl.stem}__p{n}.stl"
        nrm = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
        nrm /= np.maximum(np.linalg.norm(nrm, axis=1), 1e-12)[:, None]
        rec = np.zeros(len(t), dtype=np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]))
        rec["n"], rec["v"] = nrm, t
        f.write_bytes(b"CAD Parts piece".ljust(80, b" ") + struct.pack("<I", len(t)) + rec.tobytes())
        lo, hi = t.reshape(-1, 3).min(axis=0), t.reshape(-1, 3).max(axis=0)
        res.append({"file": f".pieces/{f.name}", "size": [round(float(x), 1) for x in hi - lo]})
    print(json.dumps({"pieces": res}))


def cmd_settings(args: list[str]) -> None:
    opt = lambda name, d: args[args.index(name) + 1] if name in args else d
    printer, process, filament = opt("--printer", DEFAULTS["printer"]), opt("--process", DEFAULTS["process"]), opt("--filament", DEFAULTS["filament"])
    words = [a.lower() for i, a in enumerate(args) if not a.startswith("--") and (i == 0 or not args[i - 1].startswith("--"))]
    fils = [filament] + ([opt("--support-filament", "")] if "--support-filament" in args else [])
    ref = reference(printer, process, fils)
    if not ref:
        raise SystemExit("Bambu Studio isn't installed here, so its settings can't be listed.")
    keys = sorted(k for k in ref if not words or any(w in k.lower() for w in words))
    print(f"Stock values for {printer} / {process} / {' + '.join(fils)} ({len(keys)} of {len(ref)} settings"
          f"{' matching ' + ', '.join(words) if words else ''}). Lists are per nozzle / per filament: one value fills them all.")
    for k in keys:
        print(f"  {k} = {json.dumps(ref[k])[:120]}")


def cmd_profiles(args: list[str]) -> None:
    flt = (args[0] if args else "X2D").lower()
    for kind in ("machine", "process", "filament"):
        names = sorted(p.stem for p in (BBL / kind).glob("*.json") if flt in p.stem.lower()
                       and json.loads(p.read_text(encoding="utf-8")).get("instantiation") == "true")
        print(f"{kind} ({len(names)}): " + "; ".join(names))


def main() -> None:
    try:
        if len(sys.argv) < 2 or sys.argv[1] not in ("analyze", "build", "profiles", "settings", "pieces"):
            raise SystemExit(__doc__)
        {"analyze": cmd_analyze, "build": cmd_build, "profiles": cmd_profiles, "settings": cmd_settings, "pieces": cmd_pieces}[sys.argv[1]](sys.argv[2:])
    except SystemExit as e:  # print the reason: the warm worker doesn't pass SystemExit text through
        if isinstance(e.code, str):
            print("ERROR: " + e.code, flush=True)
            raise SystemExit(1)
        raise


if __name__ == "__main__":
    main()

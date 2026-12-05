"""Craft registry + headless demo runners.

[RATIONALE] One module owns every Craft app's install path, CLI shape, and
demo #1 so the MCP tool, the REST API, and the webapp all read the same
truth. No per-app snowflakes, no hardcoded lists in the frontend.

Every demo = optional AI step (Ollama, declared) + real CLI subprocess.
Structured errors beat fake artifacts: engine failures return the real
stderr; `needs_account` exists for the day an engine gates a feature.
Verified 2026-10-15: no generative verbs in any of the 13 CLIs.

Family tiers (2026-11-01): `core` apps are Storytold's ArtCraft suite; `community`
apps are third-party members of the family (SolidCraft by Tangency Labs first).
Demos added since then live in `recipes.py`, dispatched before the legacy chain.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from . import __version__, recipes, texture_demo
from .compat import probe_version
from .windows import (
    CADCraftLiveClient,
    DeckCraftLiveClient,
    FigCraftLiveClient,
    FilmCraftLiveClient,
    GridCraftLiveClient,
    PhotoCraftLiveClient,
    SoundCraftLiveClient,
    VectorCraftLiveClient,
    WordCraftLiveClient,
    ensure_foreground,
    open_file_in_gui,
)

PROGRAM_FILES = Path(os.getenv("DEMOCRAFT_PROGRAM_FILES", r"C:\Program Files"))
OLLAMA_URL = os.getenv("DEMOCRAFT_OLLAMA_URL", "http://127.0.0.1:11434")
DEFAULT_MODEL = os.getenv("DEMOCRAFT_MODEL", "gemma4:e4b")
CLI_TIMEOUT_S = 120
AI_TIMEOUT_S = int(os.getenv("DEMOCRAFT_AI_TIMEOUT", "3"))


@dataclass(frozen=True)
class Demo:
    id: str
    title: str
    blurb: str
    ai_prompt: str
    requires: str = "cli"  # cli | artcraft-account
    topics: tuple[str, ...] = ()  # combobox choices; empty = free text only
    topic_prompt: str = ""  # {topic} template used when a topic is picked; else ai_prompt
    live: bool = False  # worth watching step by step ("hands-in")
    added: str = ""  # ISO date the demo shipped, for the webapp's "new" markers


def _grid_data(ai: dict, topic: str) -> dict:
    """Parse the AI JSON table or fall back to a real sales mini-table (declared)."""
    import json as _json

    fallback = {
        "title": topic or "Sales report 2025",
        "headers": ["Month", "Revenue", "Units"],
        "rows": [
            ["Jan", "12400", "312"],
            ["Feb", "11800", "298"],
            ["Mar", "14200", "351"],
            ["Apr", "13900", "340"],
            ["May", "15100", "377"],
            ["Jun", "14800", "365"],
        ],
    }
    txt = ai.get("text", "") if ai.get("success") else ""
    start, end = txt.find("{"), txt.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = _json.loads(txt[start : end + 1])
            headers = [str(h)[:40] for h in obj.get("headers", [])][:8]
            rows = [[str(v)[:40] for v in row][:8] for row in obj.get("rows", [])][:20]
            if headers and rows and all(rows):
                return {
                    "title": str(obj.get("title", topic or "Report"))[:80],
                    "headers": headers,
                    "rows": rows,
                }
        except Exception:
            pass
    fallback["title"] = topic or fallback["title"]
    return fallback


def _ai_json(text: str) -> dict:
    """Brace-slice + parse one JSON object from model chatter. Returns {} on failure."""
    import json as _json

    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        obj = _json.loads(text[start : end + 1])
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _labeled_lines(text: str, labels: dict[str, str]) -> dict[str, str]:
    """Parse 'Label: value' lines. Values capped; missing labels stay absent."""
    out: dict[str, str] = {}
    lowered = {k: v.lower() for k, v in labels.items()}
    for line in text.splitlines():
        s = line.strip().lstrip("#*- ").strip()
        if ":" not in s:
            continue
        head, _, tail = s.partition(":")
        head = head.strip().lower()
        for key, label in lowered.items():
            if head == label.rstrip(":").lower() and tail.strip():
                out.setdefault(key, tail.strip()[:160])
                break
    return out


BENCH_MODELS: tuple[str, ...] = ("qwen3.8-tools", "mistral-nemo:12b")


def _save_svg(text: str, path) -> bool:
    """Slice <svg>...</svg> out of model chatter. False when there is no SVG."""
    start, end = text.find("<svg"), text.find("</svg>")
    if start >= 0 and end > start:
        path.write_text(text[start : end + len("</svg>")], encoding="utf-8")
        return True
    if start >= 0:
        path.write_text(text[start:], encoding="utf-8")
        return True
    return False


def _model_tag(model: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in model).strip("-")[:40]


FREECADCMD = Path(
    os.getenv(
        "DEMOCRAFT_FREECADCMD",
        r"D:\Dev\repos\FreeCAD\FreeCAD_1.1.1-Windows-x86_64-py311\bin\freecadcmd.exe",
    )
)
FREECAD_REST = os.getenv("DEMOCRAFT_FREECAD_REST", "http://127.0.0.1:10944/api/v1/control/tool")


def _freecad_bridge_probe(steps: list[dict]) -> None:
    """Record freecad-mcp REST reachability (read-only, 5s). Never fails the demo."""
    import httpx

    try:
        r = httpx.post(FREECAD_REST, json={"tool": "bim_status", "arguments": {}}, timeout=5)
        bridge = f"freecad-mcp reachable ({r.status_code})" if r.status_code == 200 else "down"
    except Exception as e:
        bridge = f"unreachable ({type(e).__name__})"
    steps.append(
        {
            "argv": ["freecad-mcp", "bim_status"],
            "returncode": 0,
            "stdout": bridge,
            "stderr": "",
            "ms": 0,
            "success": True,
            "note": "bridge probe - model build below is direct freecadcmd",
        }
    )


def _freecad_iso_boxes(
    run_dir: Path,
    steps: list[dict],
    name: str,
    boxes: list[tuple[tuple, tuple]],
    scale: float = 12.0,
) -> bool:
    """Build boxes in FreeCAD, fuse, TechDraw ISO view. True on real SVG output."""
    if not FREECADCMD.is_file():
        steps.append(
            {
                "argv": ["freecadcmd"],
                "returncode": 1,
                "stdout": "",
                "stderr": "freecadcmd not found - set DEMOCRAFT_FREECADCMD",
                "ms": 0,
                "success": False,
                "error_type": "wrappee_missing",
            }
        )
        return False
    out_svg = run_dir / f"{name}-fragments.svg"
    script = run_dir / f"{name}_fc.py"
    lines = [
        "import FreeCAD, Part, TechDraw",
        f'doc = FreeCAD.newDocument("{name}")',
        "objs = []",
        "i = 0",
    ]
    for n, (p, d) in enumerate(boxes):
        lines += [
            f"p{n} = {p!r}",
            f"d{n} = {d!r}",
            f"b = doc.addObject('Part::Box', 'Block{n}')",
            f"b.Placement.Base = FreeCAD.Vector(*p{n})",
            f"b.Length, b.Width, b.Height = d{n}",
            "objs.append(b)",
        ]
    lines += [
        "doc.recompute()",
        "fused = doc.addObject('Part::MultiFuse','Solid')",
        "fused.Shapes = objs",
        "doc.recompute()",
        "page = doc.addObject('TechDraw::DrawPage','Page')",
        "template = doc.addObject('TechDraw::DrawTemplate','Template')",
        "template.Width = 297.0",
        "template.Height = 210.0",
        "template.Orientation = 'Landscape'",
        "page.Template = template",
        "iso = doc.addObject('TechDraw::DrawViewPart','ViewIso')",
        "iso.Source = [fused]",
        "iso.Direction = (1,-1,1)",
        f"iso.Scale = {scale}",
        "page.addView(iso)",
        "doc.recompute()",
        f"open(r'{out_svg}', 'w').write(TechDraw.viewPartAsSvg(iso))",
        "print('ISO-OK')",
    ]
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    res = cli_run(FREECADCMD, [str(script)], run_dir, timeout_s=300)
    res["argv"] = ["freecadcmd", f"{name}_fc.py"]
    steps.append(res)
    if not res.get("success") or not out_svg.is_file():
        res.setdefault("note", "FreeCAD iso failed - 2D set above is the demo")
        return False
    frag = out_svg.read_text(encoding="utf-8")
    (run_dir / f"{name}.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="-6 -4.5 12 9" width="720" height="540">'
        '<rect x="-6" y="-4.5" width="12" height="9" fill="white"/>'
        '<g fill="none" stroke="#111" stroke-width="0.08">' + frag + "</g></svg>",
        encoding="utf-8",
    )
    return True


def _freecad_iso(run_dir: Path, steps: list[dict]) -> dict:
    """True isometric via FreeCAD: wall shell + slab, TechDraw ISO view.

    Crossconnect (1-hop, soft degradation): probes the freecad-mcp REST bridge
    first and records reachability; the model build itself runs headless
    freecadcmd (verified, no server dependency). BIM round-trip
    (wall JSON -> bim_create_wall -> IFC) is demo #2 once verified live.
    """
    _freecad_bridge_probe(steps)
    boxes = [
        ((0, 0, -0.15), (7.28, 5.46, 0.15)),
        ((0, 0, 0), (7.28, 0.24, 2.6)),
        ((0, 5.22, 0), (7.28, 0.24, 2.6)),
        ((0, 0.24, 0), (0.24, 4.98, 2.6)),
        ((7.04, 0.24, 0), (0.24, 4.98, 2.6)),
    ]
    ok = _freecad_iso_boxes(run_dir, steps, "iso", boxes)
    if not ok:
        return {"success": False, "message": "FreeCAD iso failed - 2D set above is the demo"}
    return {"success": True, "message": "true isometric rendered"}


def _fit_viewbox(svg_path, frag_path) -> None:
    """Tighten an iso SVG viewBox to its drawn bounds (else tiny models blow up strokes).

    Bounds come from the raw fragment file so header/rect numbers cannot pollute them.
    """
    import re as _re

    frag = frag_path.read_text(encoding="utf-8")
    ds = _re.findall(r'd="([^"]+)"', frag)
    nums: list[float] = []
    for d in ds:
        nums += [float(n) for n in _re.findall(r"-?\d+(?:\.\d+)?", d)]
    pairs = list(zip(nums[::2], nums[1::2], strict=False))
    if not pairs:
        return
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    pad = max((x1 - x0), (y1 - y0), 0.1) * 0.08
    w, h = (x1 - x0) + pad * 2, (y1 - y0) + pad * 2
    stroke = max(min(w, h) / 120.0, 0.005)
    head = (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="{x0 - pad:.3f} {y0 - pad:.3f} {w:.3f} {h:.3f}" width="720" height="540">'
        f'<rect x="{x0 - pad:.3f}" y="{y0 - pad:.3f}" width="{w:.3f}" '
        f'height="{h:.3f}" fill="white"/>'
        f'<g fill="none" stroke="#111" stroke-width="{stroke:.3f}">'
    )
    svg_path.write_text(head + frag + "</g></svg>", encoding="utf-8")


def _first_numeric_col(rows: list[list[str]], ncols: int) -> int:
    for c in range(ncols):
        try:
            [float(r[c].replace(",", "")) for r in rows if len(r) > c]
            return c
        except (ValueError, IndexError):
            continue
    return -1


FIG_TOPICS: tuple[str, ...] = (
    "Pelican bike shop",
    "Vienna coffee map",
    "Sourdough bakery",
    "Danube cycling guide",
    "Watch repair atelier",
    "Community tool library",
    "Night tram photography",
    "Small-house architects",
    "Secondhand bookshop",
    "Urban beekeeping co-op",
    "Kids bike school",
    "Lake swimming guide",
)


GRID_TOPICS: tuple[str, ...] = (
    "Sales report 2025 (monthly revenue + units)",
    "Pelican census (Danube counts by month)",
    "Bike shop inventory (models, stock, price)",
    "Household energy 2025 (kWh by month)",
    "Reading log 2025 (books, pages, rating)",
    "Marathon training (week, km, long run)",
    "Sourdough log (bake, hydration, score)",
    "Vienna rents (district, sqm, euros)",
    "Coffee spending 2025 (month, cups, euros)",
    "Fleet demo runs (app, seconds, artifacts)",
    "Garden harvest (crop, kg, week)",
    "Rainy days 2025 (month, days, mm)",
)


WORD_TOPICS: tuple[str, ...] = (
    "Why headless demos beat screenshots",
    "A field guide to DXF",
    "The quiet craft of release notes",
    "What EDLs remember",
    "Danube floodplains: a cyclist's notes",
    "Vienna's coffee-house WiFi, ranked",
    "How spreadsheets lie",
    "The 56-second ident",
    "Pelicans: a short natural history",
    "Bike lanes I have loved",
    "What print still does better",
    "Fonts that survive fax",
    "A defense of plain text",
    "The backup that saved October",
    "Reading a floorplan",
    "Why every demo needs a failure mode",
    "The care and feeding of local LLMs",
    "Small houses, big ideas",
    "What I learned bouncing stems",
    "Port registries and other love letters",
)


CAD_TOPICS: tuple[str, ...] = (
    "Machiya townhouse",
    "Alpine hut",
    "Danube houseboat",
    "Courtyard house",
    "Tiny cabin",
    "Corner bakery",
    "Bike workshop",
    "Lakeside sauna",
)


DECK_TOPICS: tuple[str, ...] = (
    "Democraft pitch",
    "Pelican bike shop launch",
    "Sourdough bakery plan",
    "Vienna coffee map",
    "Night tram photo show",
    "Urban beekeeping",
    "Kids bike school",
    "Tool library opening",
)


DESIGN_TOPICS: tuple[str, ...] = (
    "Pelican + house spread",
    "Bakery menu spread",
    "Bike catalog spread",
    "Photo essay spread",
    "Coffee map spread",
    "Garden year spread",
    "Lake guide spread",
    "Workshop manual spread",
)


EFFECT_TOPICS: tuple[str, ...] = (
    "Democraft title",
    "Pelican reveal",
    "Bakery morning",
    "Night tram",
    "Lake dawn",
    "Bike race",
    "Bread oven",
    "Rain window",
)


FILM_TOPICS: tuple[str, ...] = (
    "Pelican storyboard",
    "Bakery morning",
    "Night tram",
    "Danube crossing",
    "Market day",
    "Lake swim",
    "Bike commute",
    "Storm front",
)


SOUND_TOPICS: tuple[str, ...] = (
    "Groove analysis",
    "Mix balance",
    "Drum sound",
    "Bass line",
    "Hat patterns",
    "Stereo image",
    "Dynamics",
    "Arrangement",
)


PDF_TOPICS: tuple[str, ...] = (
    "Demo outputs portfolio",
    "Bakery docs",
    "Bike catalog",
    "Photo set",
    "Coffee map pack",
    "Garden year",
    "Lake guide",
    "Workshop manual",
)


LIGHT_TOPICS: tuple[str, ...] = (
    "Punchy daylight",
    "Moody evening",
    "Warm print",
    "Cool screen",
    "High contrast",
    "Soft pastel",
    "B&W conversion",
    "Vivid color",
)


PHOTO_TOPICS: tuple[str, ...] = (
    "Pelican on a bike",
    "House by the Danube",
    "Coffee cup steaming",
    "Bike leaning on a wall",
    "Sailboat at dawn",
    "Cat on a windowsill",
    "Sourdough loaf",
    "Tram at night",
    "Mountain hut",
    "Lighthouse",
)


VECTOR_TOPICS: tuple[str, ...] = PHOTO_TOPICS

MATERIAL_TOPICS: tuple[str, ...] = (
    "Red brick wall with aged mortar",
    "Polished Carrara marble tiles",
    "Weathered board-formed concrete",
    "Exterior timber cladding slats",
    "Corrugated rusted iron plates",
    "Hexagonal paving stone tiles",
    "Brushed bronze architectural panel",
    "Terracotta roof tiles with moss",
)
MATERIAL_PROMPT = (
    "Describe procedural material parameters for '{topic}' as JSON: "
    '{"template": str, "roughness": float, "tint": str}. No prose.'
)


@dataclass(frozen=True)
class CraftApp:
    key: str
    name: str
    cli: str  # exe name under C:\Program Files\<Name>\
    tagline: str
    demos: tuple[Demo, ...] = field(default_factory=tuple)
    clone_of: str = ""
    description: str = ""
    gaps: tuple[str, ...] = ()
    family: str = "core"  # core (Storytold ArtCraft) | community (third-party members)
    maker: str = "Storytold"
    install_dir: str = ""  # Program Files folder when it differs from name

    @property
    def cli_path(self) -> Path:
        pf = PROGRAM_FILES / (self.install_dir or self.name) / self.cli
        if pf.is_file():
            return pf
        repo_base = Path(r"D:\Dev\repos")
        for folder in (self.name.lower(), self.key, f"{self.key}craft"):
            v_exe = repo_base / folder / ".venv" / "Scripts" / self.cli
            if v_exe.is_file():
                return v_exe
            r_exe = repo_base / folder / "target" / "release" / self.cli
            if r_exe.is_file():
                return r_exe
            d_exe = repo_base / folder / "target" / "debug" / self.cli
            if d_exe.is_file():
                return d_exe
        return pf

    def installed(self) -> bool:
        return self.cli_path.is_file()

    def runnable(self) -> bool:
        return self.installed()


APPS: tuple[CraftApp, ...] = (
    CraftApp(
        "cad",
        "CADCraft",
        "cadcraft-cli.exe",
        "CAD: DXF/DWG plans, headless sample + script runs.",
        (
            Demo(
                "house-plan",
                "Demo 1: small house set (pick a type)",
                "Scripted metric plan (rooms, labels, dims) + south elevation: "
                "DXF, PNG, PDF, SVG. Topic titles the sheet. 2D engine: no true isometric.",
                "List rooms of a small Japanese house plan (genkan, washitsu, "
                "engawa, LD, bath) as JSON list of {room, note}. No prose.",
                topics=CAD_TOPICS,
                topic_prompt="Return JSON for a '{topic}' small house: {{\"title\": str, "
                '"rooms": [{{name, note}} x5]}}. No prose.',
                live=True,
            ),
        ),
    ),
    CraftApp(
        "deck",
        "DeckCraft",
        "deckcraft-cli.exe",
        "Slides: sample render + scripted runs.",
        (
            Demo(
                "transition-reel",
                "Demo 1: transition reel (three AI plates)",
                "Three slides, three transitions (push, wipe, split). DeckCraft "
                "exports the deck, a slide GIF, per-slide PNGs, and renders the "
                "real transition frames; a 12-frame GIF is assembled from those "
                "frames. Deterministic, no AI step.",
                "",
                "cli",
                live=True,
            ),
            Demo(
                "pitch-deck",
                "Demo 2: pitch deck (pick a subject)",
                "Render the sample deck to PNGs; local AI outlines 5 slides "
                "for your subject, saved as outline.md.",
                "Outline a 5-slide pitch deck for 'democraft-mcp' as JSON "
                "list of {slide, bullets}. No prose.",
                topics=DECK_TOPICS,
                topic_prompt="Outline a 5-slide pitch deck for '{topic}' as JSON "
                "list of {{slide, bullets}}. No prose.",
            ),
        ),
    ),
    CraftApp(
        "design",
        "DesignCraft",
        "designcraft-cli.exe",
        "Page layout: threaded stories, PDF/X-4 + EPUB.",
        (
            Demo(
                "print-spread",
                "Demo 1: print spread (pick a subject)",
                "Sample magazine render to PNGs; local AI describes the "
                "spread for your subject, saved as brief.md.",
                "Describe a 2-page spread (house plan + pelican) as JSON "
                "{left, right, palette}. No prose.",
                topics=DESIGN_TOPICS,
                topic_prompt="Describe a 2-page print spread about '{topic}' as JSON "
                "{{left, right, palette}}. No prose.",
            ),
            Demo(
                "fleet-poster-a2",
                "Demo 2: Fleet Exhibition Poster A2 (Glossy 300 DPI)",
                "Generates the official ISO 216 A2 (420 x 594 mm) full-color exhibition "
                "poster for all 28 Craft engines, complete with crop marks, CMYK-grade "
                "layout, and 300 DPI printmaster PNG for shop printing.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
    ),
    CraftApp(
        "effect",
        "EffectCraft",
        "effectcraft-cli.exe",
        "Motion graphics: engine info + still renders.",
        (
            Demo(
                "title-card",
                "Demo 1: title-card still (pick a subject)",
                "Demo project still render; local AI writes the title spec "
                "for your subject, saved as brief.md.",
                "Write a title-card spec (text, palette, timing) as JSON. No prose.",
                topics=EFFECT_TOPICS,
                topic_prompt="Write a title-card spec for '{topic}' (text, palette, "
                "timing) as JSON. No prose.",
            ),
        ),
    ),
    CraftApp(
        "fig",
        "FigCraft",
        "figcraft-cli.exe",
        "Interface design: templates headless.",
        (
            Demo(
                "landing-page",
                "Demo 1: landing page + copy brief (pick a topic)",
                "Landing-page template built headless; 14 text nodes (brand, "
                "hero, features, cards, quote, CTA) set from your topic "
                "before render + PNG. Stats/person/buttons stay template.",
                "Write a landing-page copy brief as markdown: # headline, "
                "3 sections with one line each, one call to action.",
                topics=FIG_TOPICS,
                topic_prompt="Write landing-page copy for '{topic}' as labeled lines, "
                "one per line, no extra text: Headline: ... / Sub: ... / Features title: ... / "
                "Features sub: ... / F1 title: ... / F1 text: ... / F2 title: ... / F2 text: ... / "
                "F3 title: ... / F3 text: ... / Quote: ... (illustrative) / CTA title: ... / "
                "CTA sub: ... Keep every line under 25 words.",
                live=True,
            ),
            Demo(
                "retro-board",
                "Demo 2: retrospective board (stickies, stamp, table)",
                "A FigCraft board built headless from the Retrospective template: "
                "three sticky notes, a stamp and a small action table, saved as "
                ".figcraft and rendered to PNG. Deterministic, no AI step.",
                "",
                "cli",
            ),
        ),
    ),
    CraftApp(
        "film",
        "FilmCraft",
        "filmcraft-cli.exe",
        "Video: project inspect + scripted runs.",
        (
            Demo(
                "timeline-cut",
                "Demo 1: timeline cut (NLE)",
                "Imports two demo clips, builds a 24 fps sequence, applies a "
                "12-frame cross dissolve, exports H.264 and renders two frames. "
                "Real non-linear editing, no AI step.",
                "",
                "cli",
                live=True,
            ),
            Demo(
                "storyboard",
                "Demo 2: storyboard + AI board (pick a subject)",
                "Real EDL export; local AI boards 3 shots for your subject, "
                "saved as brief.md. Assembly stays project-gated.",
                "Board a 3-shot storyboard (pelican, bike, reveal) as JSON "
                "list of {shot, lens, action}. No prose.",
                topics=FILM_TOPICS,
                topic_prompt="Board a 3-shot storyboard about '{topic}' as JSON "
                "list of {{shot, lens, action}}. No prose.",
            ),
            Demo(
                "interchange-kit",
                "Demo 3: interchange kit (EDL, FCP7 XML, FCPXML)",
                "Builds a cut, then hands it to other tools: EDL, FCP7 XML and "
                "FCPXML, each with the exporter's own report of what cannot be "
                "represented. Real handoff files, honest gaps.",
                "",
                "cli",
                live=True,
            ),
            Demo(
                "captions-roundtrip",
                "Demo 4: captions round-trip (SRT in and out)",
                "Imports a two-cue SRT onto the demo sequence, reads the caption "
                "track back with its style and timing, exports SRT again and "
                "checks the text survived.",
                "",
                "cli",
            ),
            Demo(
                "poster-strip",
                "Demo 5: poster strip (three frames)",
                "Renders three stills from the cut at 0s, 3s and 6s - the frames "
                "a README, depot card or thumbnail rail actually needs.",
                "",
                "cli",
            ),
        ),
    ),
    CraftApp(
        "grid",
        "GridCraft",
        "gridcraft-cli.exe",
        "Spreadsheets: AI-filled data, formatting, charts, sparklines, PDF.",
        (
            Demo(
                "homepage-grid",
                "Demo 1: topic report sheet (try Sales report 2025)",
                "Pick a topic: local AI fills the data, the engine formats, "
                "charts, sparklines, and exports XLSX + PDF.",
                'Return JSON only: {"title": str, "headers": [3-5 short column '
                'names], "rows": [[6-10 rows of short plain values, numbers '
                "bare]]}. No prose.",
                topics=GRID_TOPICS,
                topic_prompt="Return JSON only about '{topic}': {{\"title\": str, "
                '"headers": [3-5 short column names], "rows": [[6-10 rows of '
                "short plain values, numbers bare]]}}. No prose.",
                live=True,
            ),
            Demo(
                "pivot-report",
                "Demo 2: pivot report (PivotTable, calculated field, chart)",
                "A regional sales table becomes a PivotTable (rows Region, columns "
                "Product, sum of Sales), gains a calculated field (Sales / Units) "
                "and a PivotChart bound to the report, then exports XLSX and PDF. "
                "Deterministic, no AI step.",
                "",
                "cli",
            ),
            Demo(
                "macro-replay",
                "Demo 3: Macro replay with dry runs",
                "One typed macro (amber header, SUM total row, conditional bold) is "
                "saved into the workbook, dry-run with macro.check (footprint, no "
                "writes), run on one table, refused on a second that holds text in a "
                "number column (the refusal names the cell), then run again after the "
                "fix. XLSX, PDF, CSV and the macro JSON. Deterministic, no AI step.",
                "",
                "cli",
                added="2026-11-01",
            ),
            Demo(
                "vba-to-macro",
                "Demo 4: VBA module to typed macros",
                "A four-procedure VBA module goes to the local model, which translates "
                "each procedure into a GridCraft macro. Every macro is saved, dry-run "
                "with macro.check and only then run. The report says per procedure "
                "whether it validated, was refused (with the engine's reason) or cannot "
                "be a macro at all (the one that shells out). VBA is never executed.",
                "",
                "cli",
                added="2026-11-01",
            ),
        ),
    ),
    CraftApp(
        "texture",
        "TextureCraft",
        "texturecraft-cli.exe",
        "PBR texturing: smart materials, ORM maps, glTF export for game engines.",
        (
            Demo(
                "godot-prop",
                "Demo 1: textured prop for Godot (pick a prop)",
                "A built-in mesh gets a smart material, exports Godot 4 (ORM) maps "
                "plus a glTF mesh, and a local Godot imports it headless. The report "
                "lists the surfaces and texture slots Godot actually filled. "
                "Deterministic, no AI step.",
                "",
                "cli",
                topics=texture_demo.PROP_TOPICS,
                added="2026-11-01",
            ),
            Demo(
                "material-pick",
                "Demo 2: the model picks mesh and material",
                "Describe a prop; the local model chooses a built-in mesh and a smart "
                "material from fixed lists (answers outside the lists are rejected and "
                "the report says so), then the same export and Godot import runs.",
                "Pick a mesh and material for a game prop as JSON. No prose.",
                topics=texture_demo.AI_TOPICS,
                topic_prompt=texture_demo.AI_PROMPT,
                added="2026-11-01",
            ),
        ),
    ),
    CraftApp(
        "material",
        "MaterialCraft",
        "materialcraft-cli.exe",
        "Procedural PBR materials: node graphs, multi-channel PBR, beauty renders.",
        (
            Demo(
                "facade-material",
                "Demo 1: Architectural facade material",
                "Synthesizes a procedural architectural material package (.mcraft) "
                "from a template (brick wall, marble, stone tiles, or metal), cooks "
                "the PBR channels (albedo, normal, roughness, metallic, height, AO), "
                "and renders a 3D beauty pass (--hq) on a material ball primitive.",
                "Describe architectural material parameters as JSON. No prose.",
                "cli",
                topics=MATERIAL_TOPICS,
                topic_prompt=MATERIAL_PROMPT,
                added="2026-11-03",
            ),
        ),
    ),
    CraftApp(
        "sound",
        "SoundCraft",
        "soundcraft-cli.exe",
        "Audio: demo project inspect + bounce.",
        (
            Demo(
                "melody-vst3",
                "Demo 1: melody, dry vs VST3 reverb",
                "Imports a 16-note MIDI melody, bounces it dry on the built-in "
                "synth, then inserts Valhalla Supermassive (VST3) and bounces it "
                "wet. Frames: waveform and piano roll. No AI writes the notes.",
                "",
                "cli",
                live=True,
            ),
            Demo(
                "ident-jingle",
                "Demo 2: Midnight Groove bounce (~56s)",
                "Bundled demo project rendered locally to WAV. No AI composes "
                "music; the AI step writes only the words describing it.",
                "Brief the bounced groove (tempo, key, layers heard) as JSON. No prose.",
                topics=SOUND_TOPICS,
                topic_prompt="Brief the bounced groove with focus on '{topic}' "
                "(tempo, key, layers) as JSON. No prose.",
                live=True,
            ),
        ),
    ),
    CraftApp(
        "word",
        "WordCraft",
        "wordcraft-cli.exe",
        "Documents: md/docx/pdf round-trips.",
        (
            Demo(
                "demo-report",
                "Demo 1: one-page report, your topic",
                "Pick a topic (or write your own): local AI drafts the report, "
                "WordCraft's Report template styles it to DOCX + PDF.",
                "Draft a one-page report as markdown: a # title line, then 4-6 short paragraphs.",
                topics=WORD_TOPICS,
                topic_prompt="Write a one-page report on '{topic}' as markdown: a # title "
                "line, then 4-6 short paragraphs. No preamble.",
                live=True,
            ),
            Demo(
                "scale-fonts",
                "Demo 2: scale the type (+25% across every style)",
                "A short brief is converted to DOCX, rendered, then every style's "
                "font size is scaled by 25% with design.scaleFontSizes, saved and "
                "rendered again so before and after sit side by side. "
                "Deterministic, no AI step.",
                "",
                "cli",
            ),
        ),
    ),
    CraftApp(
        "pdf",
        "PdfCraft",
        "pdfcraft-cli.exe",
        "PDF: combine, render, anatomy.",
        (
            Demo(
                "portfolio",
                "Demo 1: portfolio PDF (pick a subject)",
                "Combine demo PDFs into one portfolio + thumbnail render; "
                "local AI names the sections for your subject, saved as brief.md.",
                "Name 4 portfolio sections for craft demo outputs as JSON list. No prose.",
                topics=PDF_TOPICS,
                topic_prompt="Name 4 portfolio sections for '{topic}' documents "
                "as JSON list. No prose.",
            ),
            Demo(
                "auto-bookmarks",
                "Demo 2: Rebuild a lost outline",
                "WordCraft writes a sectioned report to PDF with an outline; the "
                "outline is deleted, then PdfCraft reads the text styles and rebuilds "
                "bookmarks from the heading styles alone. The original outline is the "
                "answer key: the report scores titles and nesting recovered. Pick a "
                "subject and local AI writes the report; without AI the built-in one runs.",
                "",
                "cli",
                topics=recipes.PDF_TOPICS,
                topic_prompt="Write a short markdown report about '{topic}': one '# ' "
                "title, three '## ' sections, each with two '### ' subsections, and one "
                "plain sentence under every heading. Markdown only, no code fences.",
                added="2026-11-01",
            ),
        ),
    ),
    CraftApp(
        "light",
        "LightCraft",
        "lightcraft-cli.exe",
        "Photo grade: headless develop runs.",
        (
            Demo(
                "grade-pelican",
                "Demo 1: grade with intent (pick one)",
                "Grade pass over the demo PNG; local AI suggests tweaks for "
                "your intent, saved as brief.md.",
                "Suggest exposure/contrast/saturation tweaks for a flat PNG "
                "as JSON {exposure, contrast, saturation, note}. No prose.",
                topics=LIGHT_TOPICS,
                topic_prompt="Suggest exposure/contrast/saturation tweaks for a flat "
                "PNG aiming at '{topic}' as JSON {{exposure, contrast, "
                "saturation, note}}. No prose.",
            ),
        ),
    ),
    CraftApp(
        "photo",
        "PhotoCraft",
        "photocraft-cli.exe",
        "Photo: non-destructive adjustment stacks, masks, filters, batch.",
        (
            Demo(
                "plate-grade",
                "Demo 1: plate restoration (BÃ¶cklin, 1880)",
                "A real public-domain plate through PhotoCraft's non-destructive "
                "stack: Black & White, Curves and Gradient Map adjustment layers, "
                "saved as .pcraft with the layer tree intact, then flattened to "
                "PNG/JPG. Deterministic recipe; the AI step only writes the note.",
                "Write a three-line restoration note for a 19th-century painting "
                "plate: tone, grain, contrast. No other text.",
                "cli",
                live=True,
            ),
            Demo(
                "batch-treatment",
                "Demo 2: batch treatment (three 2024 AI plates)",
                "PhotoCraft's batch/actions engine: one recorded action (Black & "
                "White, Curves, Gaussian grain) applied to three AI generations "
                "from 2024, re-encoded as JPEG. Deterministic, no AI step.",
                "",
                "cli",
                live=True,
            ),
            Demo(
                "lighthouse-live",
                "Demo 3: lighthouse, drawn live",
                "Nine stroke stages on a blank 1200x800 canvas - sea, tower, bands, "
                "gallery, lantern, beam, rocks, waves, rain. Each stage saves and "
                "exports a frame, so hands-in playback is the drawing itself. No AI.",
                "",
                "cli",
                live=True,
            ),
            Demo(
                "pelican-photo",
                "Demo 4: pelican benchmark (Simon Willison)",
                "Willison's deliberately awkward prompt: a pelican on a bicycle "
                "is hard to draw and easy to compare. Same prompt on every "
                "contender model, rendered through convert/info; the ugliness is "
                "the measurement.",
                "Draw an SVG of a pelican riding a bicycle. Raw SVG only.",
                "cli",
                topics=PHOTO_TOPICS,
                topic_prompt="Draw an SVG of {topic}. Raw SVG only.",
                live=True,
            ),
        ),
    ),
    CraftApp(
        "vector",
        "VectorCraft",
        "vectorcraft-cli.exe",
        "Vector: run + export pipeline.",
        (
            Demo(
                "pelican-vector",
                "Demo 1: pelican benchmark (Simon Willison)",
                "Willison's deliberately awkward prompt, rendered through "
                "run/export. Compare with photo: same prompt, different pipeline.",
                "Draw an SVG of a pelican riding a bicycle. Raw SVG only.",
                "cli",
                topics=VECTOR_TOPICS,
                topic_prompt="Draw an SVG of {topic}. Raw SVG only.",
                live=True,
            ),
            Demo(
                "cleanup-pass",
                "Demo 2: Artwork cleanup pass",
                "Artwork Cleanup's health check, fix-all and keep-shape simplify on a "
                "traced drawing (dense polylines plus six planted defects), the "
                "VectorCraft icon from upstream, or any SVG path you type. Reports "
                "issues and anchors before and after, file size, and a pixel diff of the "
                "two renders so 'looks the same' is a number. No AI step.",
                "",
                "cli",
                topics=recipes.VECTOR_TOPICS,
                live=True,
                added="2026-11-01",
            ),
        ),
    ),
    CraftApp(
        "solid",
        "SolidCraft",
        "solidcraft-cli.exe",
        "Parametric 3D CAD: sketches, features, STEP/STL/3MF, renders.",
        (
            Demo(
                "parametric-bracket",
                "Demo 1: Parametric bracket, three variants",
                "One script defines an L-bracket from five user parameters; three "
                "variants change only the parameters and SolidCraft rebuilds the "
                "timeline. STEP + STL + iso render per variant, mass and size from "
                "solidcraft-cli eval, a variants table and a contact strip. No AI step.",
                "",
                "cli",
                live=True,
                added="2026-11-01",
            ),
            Demo(
                "enclosure-fit",
                "Demo 2: Enclosure fitted to a board",
                "SolidCraft's own sensor-enclosure acceptance project (case + lid, "
                "standoffs, USB cut-out, snap fit), refitted to a board by changing its "
                "parameters. STEP + 3MF, iso, section and x-ray renders, mass per body. "
                "Type 'W x D inset N' in mm for your own board. No AI step.",
                "",
                "cli",
                topics=recipes.SOLID_BOARD_TOPICS,
                live=True,
                added="2026-11-01",
            ),
        ),
        family="community",
        maker="Tangency Labs",
    ),
    CraftApp(
        "anything",
        "CraftAnything",
        "craft-anything-cli.exe",
        "Autonomous clean-room software reconstruction: Study -> Build -> Check -> Ready.",
        (
            Demo(
                "study-and-spec",
                "Demo 1: Clean-room study and specification",
                "Observes an app, website or file without inspecting proprietary code; "
                "extracts visual tokens, typography, routes, and layout, then emits "
                "a formal clean-room engineering specification (SPEC.md).",
                "",
                "cli",
                live=True,
                added="2026-11-01",
            ),
            Demo(
                "oracle-check",
                "Demo 2: Oracle verification and perceptual diff",
                "Runs loopback headless verification comparing the target against "
                "the reconstructed clone across 3 responsive viewports, computing "
                "perceptual pixel diffs and route parity verdict.",
                "",
                "cli",
                added="2026-11-01",
            ),
        ),
        family="community",
        maker="Storytold",
        install_dir="Craft Anything",
    ),
    CraftApp(
        "database",
        "DatabaseCraft",
        "databasecraft-cli.exe",
        "Embedded unified multi-model store: vector, relational, key-value, graph, and spatial.",
        (
            Demo(
                "store-health",
                "Demo 1: Multi-model store health and query yardstick",
                "Queries the embedded multi-model store for vector index status, table schemas, "
                "and executes deterministic relational benchmark queries.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "backup-roundtrip",
                "Demo 2: Atomic backup, hash verification, and restore",
                "Creates an atomic database copy with active B-tree verification, checksumming, "
                "and non-destructive offline diagnostics.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "schema-diff",
                "Demo 3: Relational schema diff and column evolution",
                "Synthesizes structural schema diff across database versions, isolating added, "
                "dropped, or mutated columns and constraints.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "virt",
        "VirtuCraft",
        "virtucraft-cli.exe",
        "Hypervisor and virtual machine workstation: Hyper-V, VirtualBox, sandboxes.",
        (
            Demo(
                "list-and-info",
                "Demo 1: Virtual machine inventory and telemetry",
                "Queries the active hypervisor for registered VMs, inspects memory and state.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "sandbox-echo",
                "Demo 2: Isolated ephemeral sandbox code execution",
                "Executes isolated ephemeral code in the VirtuCraft sandbox runtime "
                "without hypervisor overhead.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "snapshot-roundtrip",
                "Demo 3: Snapshot and checkpoint lifecycle roundtrip",
                "Creates a named test checkpoint, validates registry presence, and purges it.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "rev",
        "ReveCraft",
        "revecraft-cli.exe",
        "Binary reverse-engineering, PE static triage, entropy analysis, and DKI tools.",
        (
            Demo(
                "strings-entropy",
                "Demo 1: Static triage, entropy calculation, and string extraction",
                "Analyzes Shannon entropy, printable string tables, and Windows PE headers.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "die-capa-smoke",
                "Demo 2: External engine triage across Detect It Easy and Mandiant capa",
                "Executes compiler and capability detection, gracefully reporting tool receipt.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "dki-decode",
                "Demo 3: Directmedia .DKI decompression and stream recovery",
                "Decompresses zlib/gzip chunked payloads from Directmedia archives.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "doc",
        "DocCraft",
        "doccraft-cli.exe",
        "Office document workstation: Word, Excel, PowerPoint, ODF, and PDF automation.",
        (
            Demo(
                "convert-roundtrip",
                "Demo 1: Headless document format conversion",
                "Converts source documents across Office, HTML, Markdown, and PDF formats.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "text-extract",
                "Demo 2: Document text and word count extraction",
                "Extracts structured readable text, page counts, and vocabulary statistics.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "combine-split",
                "Demo 3: Multi-document PDF merging and consolidation",
                "Merges multiple distinct documents into a unified output PDF artifact.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "file",
        "FileCraft",
        "filecraft-cli.exe",
        "Filesystem, disk usage, volume analytics, regex search, and integrity workstation.",
        (
            Demo(
                "hash-grep",
                "Demo 1: Cryptographic file hashing and code regex search",
                "Computes cryptographic checksums and performs high-speed recursive code search.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "du-top10",
                "Demo 2: Disk usage breakdown and top-consumers telemetry",
                "Analyzes directory subtree byte footprints and identifies largest "
                "storage consumers.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "find-dups",
                "Demo 3: Content-addressable duplicate file identification",
                "Finds identical redundant files using two-pass size and SHA-256 hash clustering.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "git",
        "GitCraft",
        "gitcraft-cli.exe",
        "Git and GitHub fleet repository craft workstation: telemetry, PRs, and dirty scanning.",
        (
            Demo(
                "status-clean-check",
                "Demo 1: Non-mutating repository status and tracking inspection",
                "Queries git working tree, ahead/behind tracking metrics, and branch info.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "log-recent",
                "Demo 2: Structured commit history parsing and telemetry",
                "Extracts structured commit history, author identities, and commit metadata.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "pr-list-fleet",
                "Demo 3: Fleet pull request discovery and repository audit",
                "Queries pull requests and scans local repositories for dirty working trees.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "container",
        "ContainerCraft",
        "containercraft-cli.exe",
        "Container workstation over docker/podman: ps, logs, exec, images, compose.",
        (
            Demo(
                "list",
                "Demo 1: Live container inventory and daemon probe",
                "Probes the engine and lists every container with its state; reports "
                "`down` when no daemon answers.",
                "",
                "cli",
                live=True,
                added="2026-11-05",
            ),
            Demo(
                "logs-tail",
                "Demo 2: Tail logs from a running container",
                "Reads the last lines of the first running container's log, read-only.",
                "",
                "cli",
                live=True,
                added="2026-11-05",
            ),
            Demo(
                "exec-echo",
                "Demo 3: Throwaway echo container, never pulls",
                "Runs echo in a network-less container if the image is already local; "
                "otherwise records an honest skipped receipt.",
                "",
                "cli",
                live=True,
                added="2026-11-05",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "book",
        "BookCraft",
        "bookcraft-cli.exe",
        "Calibre libraries as documents: search, inspect, convert, and ingest saved pages.",
        (
            Demo(
                "search-and-info",
                "Demo 1: Search a library and read one record",
                "Builds a small fixture Calibre library, searches it, and dumps the "
                "book's metadata, format files and measured counts.",
                "",
                "cli",
                live=True,
                added="2026-11-05",
            ),
            Demo(
                "convert-roundtrip",
                "Demo 2: EPUB to TXT and PDF with measured bytes",
                "Converts a fixture EPUB twice through Calibre's ebook-convert and "
                "reports the real on-disk sizes and engine timings; reports `down` "
                "when Calibre is not installed.",
                "",
                "cli",
                live=True,
                added="2026-11-05",
            ),
            Demo(
                "fulltext-find",
                "Demo 3: Full-text find with an honest engine receipt",
                "Queries the fixture's full-text-search.db, then reports which engine "
                "answered, the hit count and a real snippet.",
                "",
                "cli",
                live=True,
                added="2026-11-05",
            ),
            Demo(
                "readly-ingest-sim",
                "Demo 4: Saved magazine page to Markdown, no browser",
                "Turns a local HTML fixture into a Markdown artifact and checks that "
                "script and style payloads were removed. No network, no token.",
                "",
                "cli",
                live=True,
                added="2026-11-05",
            ),
            Demo(
                "manage-roundtrip",
                "Demo 5: Backup, add, update, verify, remove",
                "Builds an empty scratch library, then backs it up, adds a record, "
                "updates it, reads it back and removes it - every step measured "
                "from the engine, no real library touched.",
                "",
                "cli",
                live=True,
                added="2026-11-05",
            ),
            Demo(
                "catalog-roundtrip",
                "Demo 6: Rename, bulk edit, analytics, export, excerpt",
                "Renames a tag across the scratch library, bulk-updates three books, "
                "then reports duplicates, series gaps, unread, reading stats, a CSV "
                "export, a chapter excerpt and a saved-collection run.",
                "",
                "cli",
                live=True,
                added="2026-11-05",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "app",
        "AppCraft",
        "appcraft-cli.exe",
        "Visual enterprise desktop app builder: widgets, bindings, flows, telemetry.",
        (
            Demo(
                "build-layout",
                "Demo 1: Synthesize adaptive responsive layout",
                "Synthesizes an adaptive multi-pane dashboard layout with reactive widgets "
                "and data bindings.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "scaffold-smoke",
                "Demo 2: Headless surgery-app scaffold",
                "Initializes a Medical & Dental Surgery Clinic app from the surgery "
                "blueprint into a temp workspace: manifest, egui viewer, README, "
                "SQLite file with seeded tables — verified file by file.",
                "",
                "cli",
                live=True,
                added="2026-11-05",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "robot",
        "RobotCraft",
        "robotcraft-cli.exe",
        "Robotics workstation: 3D kinematics, virtual space, teleop, CAD boms.",
        (
            Demo(
                "robot-kinematics",
                "Demo 1: Saschibot and NoriRobotics 3D kinematics reachability",
                "Evaluates forward kinematics and reachability envelopes for Saschibot "
                "and Nori A3 in virtual space.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "money",
        "MoneyCraft",
        "moneycraft-cli.exe",
        "Financial analytics, ledger reconciliation, portfolios, cashflow forecasts.",
        (
            Demo(
                "ledger-reconcile",
                "Demo 1: Portfolio reconciliation and forecast",
                "Computes cashflow projections and multi-currency reconciliations "
                "with Monte Carlo simulation.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "stripe-reconcile-sim",
                "Demo 2: Stripe billing mirror reconcile on recorded fixtures",
                "Syncs recorded Stripe fixtures into a scratch billing DB, then "
                "reconciles against a drifted set — no network, no keys.",
                "",
                "cli",
                live=False,
                added="2026-11-05",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "dj",
        "DJCraft",
        "djcraft-cli.exe",
        "DJ performance console, stems, beatgrid sync, controller mappings.",
        (
            Demo(
                "beatgrid-sync",
                "Demo 1: Harmonic mix analysis and stems separation",
                "Performs 4-stem waveform isolation, tempo locking, and harmonic key matching "
                "across two tracks.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "mod",
        "ModCraft",
        "modcraft-cli.exe",
        "Modding and binary reverse engineering, patch pipelines, hook inject.",
        (
            Demo(
                "patch-analysis",
                "Demo 1: Binary symbol mapping and hooking dry-run",
                "Analyzes executable sections, maps virtual function tables, "
                "and verifies patch safety.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "writer",
        "WriterCraft",
        "writercraft-cli.exe",
        "Creative authoring studio, worldbuilding bible, character graphs, chapters.",
        (
            Demo(
                "character-graph",
                "Demo 1: Narrative arc timeline and entity relation graph",
                "Generates entity relation graphs, pacing curves, and continuity audits "
                "for long-form prose.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "coder",
        "CoderCraft",
        "codercraft-cli.exe",
        "Autonomous code studio, MCP hub, git workflows, AST inspections.",
        (
            Demo(
                "ast-refactor",
                "Demo 1: Multi-crate AST inspection and MCP tool calling",
                "Parses workspace crates, inspects syntax trees, and invokes MCP servers "
                "for static diagnostics.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "travel",
        "TravelCraft",
        "travelcraft-cli.exe",
        "Travel planner, itinerary builder, flight/train routing, budget calculator.",
        (
            Demo(
                "itinerary-opt",
                "Demo 1: Multi-city multimodal itinerary optimization",
                "Optimizes multimodal routes, layover buffers, and regional transit costs "
                "across destinations.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "maker",
        "MakerCraft",
        "makercraft-cli.exe",
        "Hardware maker workstation, CNC/3D print g-code, laser sheet layouts.",
        (
            Demo(
                "gcode-nesting",
                "Demo 1: Sheet metal 2D nesting and toolpath generation",
                "Nests 2D sheet metal profiles with kerf compensation and computes "
                "optimized laser toolpaths.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "sports",
        "SportsCraft",
        "sportscraft-cli.exe",
        "Athletic training telemetry, biomechanics analysis, workout plans.",
        (
            Demo(
                "training-load",
                "Demo 1: Biomechanical load and aerobic strain evaluation",
                "Evaluates power-duration curves, heart-rate zones, and acute-to-chronic "
                "training load ratios.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
        ),
        family="core",
        maker="Storytold",
    ),
    CraftApp(
        "splat",
        "SplatCraft",
        "splatcraft-cli.exe",
        "3D Gaussian Splats & radiance fields: inspection, SPZ conversion, "
        "GLB colliders, local 4090 training.",
        (
            Demo(
                "info-inspect",
                "Demo 1: 3D Gaussian Splat inspection & bounds",
                "Fast header inspection of PLY/SPZ files: extracts vertex count, "
                "SH degrees, and scene bounding box.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "convert-spz",
                "Demo 2: Compact SPZ format compression",
                "Compresses uncompressed 3D Gaussian Splat PLY files into compact SPZ format, "
                "measuring compression ratio.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "collider-extract",
                "Demo 3: Binary GLB collider extraction for gamecraft",
                "Extracts scene bounds and synthesizes a binary GLTF 2.0 (.glb) box collider mesh "
                "for game engines.",
                "",
                "cli",
                live=True,
                added="2026-11-04",
            ),
            Demo(
                "recolor-grey",
                "Demo 4: Grey splat recolor and texturecraft bridge",
                "Tints a synthetic grey scene with the ghibli recipe and writes the "
                "texturecraft bridge JSON beside the recolored ply.",
                "",
                "cli",
                live=True,
                added="2026-11-13",
            ),
        ),
        family="community",
        maker="Storytold / Fleet",
    ),
)

HERO: dict[str, dict[str, object]] = {
    "splat": {
        "clone_of": "World Labs Marble / Nerfstudio",
        "description": "3D Gaussian Splat & radiance field workstation: unifies cloud generation "
        "(World Labs Marble) and local zero-cost RTX 4090 training (Nerfstudio/Postshot).",
        "gaps": (
            "Nerfstudio local training requires 4090 VRAM and capture dataset",
            "Marble API requires WORLDLABS_API_KEY for live generations",
        ),
    },
    "anything": {
        "clone_of": "REA (morluto/rea, rea.tools)",
        "description": "Autonomous clean-room software reconstruction in pure Rust: "
        "observes running targets, orchestrates coding agents, and verifies perceptual parity.",
        "gaps": (
            "Deep Mode requires authorized private access token",
            "Local unattended agent loop requires Claude Code CLI or Ollama",
        ),
    },
    "cad": {
        "clone_of": "AutoCAD / BricsCAD",
        "description": "2D drafting with a scripted command surface: metric plans, "
        "elevations, room schedules, DXF/PDF/SVG export.",
        "gaps": (
            "AutoLISP: core language, defun c:, command, entmake; no VLAX/ActiveX",
            "2D engine: no true isometric or 3D solids",
            "No dynamic-block parametrics in the catalog",
        ),
    },
    "deck": {
        "clone_of": "Microsoft PowerPoint / Keynote",
        "description": "Slide decks rendered headless from the CLI, with an AI outline "
        "step that writes the brief before the engine draws.",
        "gaps": (
            "No Office round-trip verified (pptx import/export)",
            "No third-party template ecosystem",
        ),
    },
    "design": {
        "clone_of": "Adobe InDesign",
        "description": "Page layout with threaded stories, facing pages, styles, "
        "tables, footnotes, PDF and EPUB export.",
        "gaps": (
            "No master-page command surface (parent pages are script-level)",
            "No cloud collaboration or review",
            "Book sync is script-level, not a UI workflow",
        ),
    },
    "effect": {
        "clone_of": "Adobe After Effects",
        "description": "Motion-graphics projects rendered headless: keyframes, "
        "expressions, cameras, audio, export.",
        "gaps": (
            "No particle system in the command catalog",
            "No third-party plugin ecosystem",
        ),
    },
    "fig": {
        "clone_of": "Figma",
        "description": "Interface design with frames, auto layout, components, "
        "variants, styles and prototyping.",
        "gaps": (
            "No multiplayer editing",
            "No community/plugin marketplace",
            "No cloud file history",
        ),
    },
    "film": {
        "clone_of": "Adobe Premiere Pro",
        "description": "Timeline editing with keyframes, audio, transitions, color, "
        "subtitles and proxy workflows.",
        "gaps": (
            "No hardware-accelerated proxy pipeline verified",
            "No third-party plugin ecosystem",
        ),
    },
    "grid": {
        "clone_of": "Microsoft Excel",
        "description": "Workbook engine: formulas, charts, pivots, typed macros with dry "
        "runs and input checks, import and export.",
        "gaps": (
            "No VBA: an .xlsm keeps its VBA project but never runs it (by design)",
            "No Office Scripts compatibility",
        ),
    },
    "texture": {
        "clone_of": "Substance 3D Painter",
        "description": "Layered PBR texturing with smart materials and engine-ready "
        "exports (Godot, glTF, Unreal, Unity, Blender, OpenPBR).",
        "gaps": (
            "Procedural fills outside brick, tile and weave kinds do not tile seamlessly",
            "No UDIM-free atlas packing across several props",
        ),
    },
    "material": {
        "clone_of": "Autodesk Material Editor / Substance 3D Designer",
        "description": "Procedural node-based PBR material synthesis, real-time 3D preview, "
        "and beauty rendering (--hq) with height displacement and AO.",
        "gaps": (
            "No direct BIM thermal / structural parameter simulation",
            "No proprietary .adsklib binary container export",
        ),
    },
    "light": {
        "clone_of": "Blender / Cinema 4D (lighting)",
        "description": "Scene lighting and rendering from the command surface.",
        "gaps": (
            "No material or HDRI authoring in the catalog",
            "No bake pipeline",
        ),
    },
    "pdf": {
        "clone_of": "Adobe Acrobat Pro",
        "description": "PDF operations from the CLI: the working set the other "
        "crafts hand their exports to.",
        "gaps": (
            "Catalog is `tools` (JSON Schemas), not a `commands` verb like the others",
            "Bookmarks from text styles go under a new 'Untitled' root",
        ),
    },
    "photo": {
        "clone_of": "Adobe Photoshop",
        "description": "Raster editing with layers, masks, filters, RAW handling and batch export.",
        "gaps": (
            "No generative fill (editor, not generator)",
            "No cloud asset sync",
        ),
    },
    "sound": {
        "clone_of": "Ableton Live / Pro Tools",
        "description": "Session audio: MIDI, mixing, effects, recording and export.",
        "gaps": (
            "No VST plugin hosting verified",
            "No cloud collaboration",
        ),
    },
    "vector": {
        "clone_of": "Adobe Illustrator",
        "description": "Vector paths, compound shapes, gradient presets, text, artwork "
        "cleanup and SVG/PDF export.",
        "gaps": (
            "Bundled add-ons only (Artwork Cleanup, Path Tools); no third-party plugins",
            "No cloud libraries",
        ),
    },
    "solid": {
        "clone_of": "Autodesk Fusion",
        "description": "Parametric 3D CAD: constrained sketches, a feature timeline, "
        "parameters, assemblies, sheet metal, STEP/IGES/3MF/STL, GPU renders.",
        "gaps": (
            "ArtCraft community project (Tangency Labs), not a Storytold build",
            "Self-updates in place: expect the engine version to move between runs",
            "No CAM or simulation workspaces",
        ),
    },
    "word": {
        "clone_of": "Microsoft Word",
        "description": "Document editing with styles, tables and PDF export.",
        "gaps": (
            "No DOCX import/export in the catalog",
            "No image-placement verbs",
        ),
    },
    "database": {
        "clone_of": "Supabase / DBeaver / SurrealDB",
        "description": "Embedded multi-model unified datastore with vector indexing "
        "and relational tables.",
        "gaps": (
            "No multi-region active-active master replication",
            "No foreign data wrappers for external cloud warehouses",
        ),
    },
    "virt": {
        "clone_of": "VMware Workstation / VirtualBox / Proxmox",
        "description": "Hypervisor abstraction and virtual machine management "
        "across Hyper-V and VirtualBox.",
        "gaps": (
            "Live VM migration across remote hypervisor hosts requires Proxmox bridge",
            "Nested virtualization requires host hardware enablement",
        ),
    },
    "rev": {
        "clone_of": "IDA Pro / Ghidra / Detect It Easy / capa",
        "description": "Binary reverse-engineering, PE static triage, entropy analysis, "
        "and DKI tools.",
        "gaps": (
            "Interactive Ghidra GUI integration requires running headless or local bridge",
            "Dynamic emulation requires Unicorn/Frida runtime enablement",
        ),
    },
    "doc": {
        "clone_of": "Microsoft 365 / LibreOffice / Adobe Acrobat",
        "description": "Office document conversion, text extraction, and PDF manipulation.",
        "gaps": (
            "Real-time collaborative editing requires live UNO extension bridge",
            "VBA macro execution sandboxed in headless mode",
        ),
    },
    "file": {
        "clone_of": "Everything / TreeSize / ripgrep / GNU coreutils",
        "description": "High-performance filesystem analytics, recursive search, and hashing.",
        "gaps": (
            "Direct NTFS USN journal streaming requires administrator privileges",
            "Remote SMB/NFS share browsing relies on Windows network provider mount",
        ),
    },
    "git": {
        "clone_of": "GitKraken / GitHub Desktop / Magit",
        "description": "Git and GitHub fleet repository craft workstation and telemetry.",
        "gaps": (
            "Deep GitHub Actions log streaming requires elevated OAuth scopes",
            "Submodule recursive auto-resolution sandboxed in read-only mode",
        ),
    },
    "container": {
        "clone_of": "Docker Desktop / Portainer / Podman Desktop",
        "description": "Container, image, and compose inspection over docker or podman.",
        "gaps": (
            "Kubernetes cluster verbs are not fused yet; kubectl stays a separate tool",
            "Image pulls are deliberately never issued by recipes",
        ),
    },
    "book": {
        "clone_of": "Calibre / Readly",
        "description": "Read-only Calibre library workbench: search, inspect, convert "
        "and ingest saved pages, with a receipt for whichever search engine answered.",
        "gaps": (
            "No live Readly scraping; ingest takes a saved HTML page (readly-mcp owns the browser)",
            "No Calibre metadata writes (calibre-mcp owns mutation)",
            "No L3 desktop shelf yet",
        ),
    },
    "app": {
        "clone_of": "Retool / FlutterFlow / AppSmith",
        "description": "Visual desktop app synthesizer with reactive components, binding graphs, "
        "and UI telemetry.",
        "gaps": (
            "No web-assembly compilation target in current headless runner",
            "Third-party component marketplace currently in read-only mode",
        ),
    },
    "robot": {
        "clone_of": "MoveIt / ROS2 RViz / RoboDK",
        "description": "Robotics design, 3D kinematics evaluation, virtual space workflows, "
        "and teleop control.",
        "gaps": (
            "Full physics dynamics require headless Gazebo or MuJoCo sidecar",
            "Direct CAN bus hardware execution requires elevated administrator privilege",
        ),
    },
    "money": {
        "clone_of": "Bloomberg Terminal / QuickBooks / Firefly III",
        "description": "Financial analytics, ledger reconciliation, portfolio forecasts, "
        "and multi-currency budgeting.",
        "gaps": (
            "Live market tick feeds require external broker API credentials",
            "Tax compliance modules currently limited to standard GAAP / IFRS profiles",
        ),
    },
    "dj": {
        "clone_of": "Pioneer Rekordbox / Serato DJ Pro / Traktor",
        "description": "Digital DJ workstation with 4-channel mixing, stem isolation, "
        "beatgrid analysis, and Three.js hardware views.",
        "gaps": (
            "Real-time DVS vinyl timecode input requires low-latency ASIO hardware",
            "Direct streaming to online radio servers requires Icecast endpoint configuration",
        ),
    },
    "mod": {
        "clone_of": "Ghidra / IDA Pro / Cheat Engine",
        "description": "Binary reverse engineering, executable patching, disassembly inspection, "
        "and hooking simulation.",
        "gaps": (
            "Kernel-mode driver analysis requires isolated VM sandbox harness",
            "Dynamic debugger attach restricted on protected anti-cheat game binaries",
        ),
    },
    "writer": {
        "clone_of": "Scrivener / Ulysses / World Anvil",
        "description": "Creative authoring studio with character graph tracking, "
        "worldbuilding codex, and chapter pacing analysis.",
        "gaps": (
            "Direct e-book store publishing requires retailer API tokens",
            "Multiplayer real-time co-authoring requires central relay server",
        ),
    },
    "coder": {
        "clone_of": "Claude Desktop / Cursor / OpenCode",
        "description": "Autonomous engineering studio with AST analysis, multi-agent workspaces, "
        "and MCP server orchestration.",
        "gaps": (
            "Remote SSH terminal remoting requires configured keypair identities",
            "LSP autocompletion latency depends on background indexing cache",
        ),
    },
    "travel": {
        "clone_of": "TripIt / Google Flights / Wanderlog",
        "description": "Multimodal travel planning, route optimization, reservation tracking, "
        "and itinerary budgeting.",
        "gaps": (
            "Live airline GDS booking requires certified IATA credentials",
            "Real-time transit delay alerts depend on regional GTFS-RT feed availability",
        ),
    },
    "maker": {
        "clone_of": "LightBurn / PrusaSlicer / Vectric Aspire",
        "description": "Hardware fabrication studio for CNC routing, 3D printing slicing, "
        "laser cutting, and sheet nesting.",
        "gaps": (
            "5-axis continuous toolpath generation currently experimental",
            "Direct GRBL USB serial streaming requires local COM port assignment",
        ),
    },
    "sports": {
        "clone_of": "Strava / TrainingPeaks / GoldenCheetah",
        "description": "Athletic telemetry analytics, power profiling, fatigue modeling, "
        "and endurance training periodization.",
        "gaps": (
            "Direct ANT+ dongle communication requires WinUSB driver binding",
            "VO2max algorithmic estimation requires calibrated lab reference samples",
        ),
    },
}

CAPABILITY_DEMO = Demo(
    "capability-map",
    "Capability map",
    "Dumps the app's real command catalog (or --help fallback) to capabilities.txt. "
    "No AI step: this is the surface the other demos choose from.",
    "",
)

APPS = tuple(
    replace(
        app,
        clone_of=str(HERO.get(app.key, {}).get("clone_of", "")),
        description=str(HERO.get(app.key, {}).get("description", app.tagline)),
        gaps=tuple(HERO.get(app.key, {}).get("gaps", ())),
        demos=(*app.demos, CAPABILITY_DEMO),
    )
    for app in APPS
)

BY_KEY = {a.key: a for a in APPS}

_DEMO_SRT = """1
00:00:01,000 --> 00:00:03,000
First caption line.

2
00:00:04,000 --> 00:00:06,000
Second caption line.
"""

_FALLBACK_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="300">'
    '<ellipse cx="200" cy="120" rx="90" ry="60"/>'
    '<circle cx="280" cy="80" r="28"/>'
    '<rect x="60" y="200" width="280" height="12" rx="6"/>'
    '<circle cx="120" cy="240" r="34"/><circle cx="280" cy="240" r="34"/></svg>'
)


def ai_step(
    prompt: str, model: str = DEFAULT_MODEL, timeout: int = AI_TIMEOUT_S, chars: int = 4000
) -> dict:
    """One local-LLM call. Never raises: failure is a declared skip."""
    if not prompt or not prompt.strip():
        return {
            "success": False,
            "model": model,
            "skipped": True,
            "reason": "no AI step",
            "ms": 0,
        }
    import httpx

    started = time.time()
    try:
        r = httpx.post(
            f"{OLLAMA_URL}/api/generate",
            json={"model": model, "prompt": prompt, "stream": False},
            timeout=timeout,
        )
        r.raise_for_status()
        return {
            "success": True,
            "model": model,
            "text": r.json().get("response", "")[:chars],
            "ms": int((time.time() - started) * 1000),
            "skipped": False,
        }
    except Exception as e:
        return {
            "success": False,
            "model": model,
            "skipped": True,
            "error": f"{type(e).__name__}: {e}",
            "ms": int((time.time() - started) * 1000),
        }


def cli_run(
    exe: Path,
    argv: list[str],
    cwd: Path,
    timeout_s: int = CLI_TIMEOUT_S,
    keep_stdout: int = 6000,
) -> dict:
    """Run one CLI argv. Returns the real result, including real failures.

    ``keep_stdout`` lets a recipe parse a long JSON report; it trims the stored
    copy back afterwards (recipes._trim).
    """
    started = time.time()
    try:
        p = subprocess.run(
            [str(exe), *argv],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        return {
            "success": p.returncode == 0,
            "argv": argv,
            "returncode": p.returncode,
            "stdout": p.stdout[-keep_stdout:],
            "stderr": p.stderr[-2000:],
            "ms": int((time.time() - started) * 1000),
        }
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "argv": argv,
            "error_type": "timeout",
            "error": f"exceeded {timeout_s}s",
            "ms": timeout_s * 1000,
        }
    except Exception as e:
        return {
            "success": False,
            "argv": argv,
            "error_type": "spawn",
            "error": f"{type(e).__name__}: {e}",
        }


def _engine_stamp(app_key: str) -> dict:
    """Which installed build produced this run.

    The version is read from the binary itself at run time, not from a release
    feed: measured 2026-10-20 the launcher wrote new builds into
    ``C:\\Program Files`` about four hours before GitHub published the tags.
    """
    app = BY_KEY.get(app_key)
    if app is None or not app.installed():
        return {"installed": False}
    ver = probe_version(app.cli_path)
    return {
        "installed": True,
        "cli": str(app.cli_path),
        "version": ver.get("version"),
        "built": ver.get("modified"),
        "bytes": ver.get("size"),
        "probe": "cli --version at run time",
    }


def _write_manifest(
    run_dir: Path,
    app_key: str,
    demo_id: str,
    topic: str,
    started_at: str,
    inputs: list[str] | None = None,
    focus: dict | None = None,
) -> dict:
    """Provenance for one run: what ran, when, which files, and which build."""
    files = sorted(
        str(f.relative_to(run_dir)).replace("\\", "/")
        for f in run_dir.rglob("*")
        if f.is_file() and f.name != "run.json"
    )
    data = {
        "app": app_key,
        "demo": demo_id,
        "topic": topic,
        "started": started_at,
        "finished": datetime.now(UTC).isoformat(timespec="seconds"),
        "artifacts": files,
        "inputs": inputs or [],
        "democraft": __version__,
        "engine": _engine_stamp(app_key),
    }
    if focus is not None:
        data["focus"] = focus
    (run_dir / "run.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    return data


class DemoCancelled(Exception):
    """Raised between CLI steps when a job was cancelled."""


def _find_vst3(cli: Path, work: Path, name: str) -> str:
    """Look up a VST3 class id by display name; fall back to the built-in synth."""
    res = cli_run(cli, ["run", "--demo", "--cmd", "engine.vst3_plugins"], work)
    for line in (res.get("stdout") or "").splitlines():
        if not line.startswith("engine.vst3_plugins:"):
            continue
        try:
            plugins = json.loads(line.split(":", 1)[1])
        except ValueError:
            continue
        for plugin in plugins:
            if plugin.get("name") == name:
                return str(plugin.get("id"))
    return "subtractive_synth"


def _film_build_cut(app, run_dir: Path, do) -> bool:
    """Build the two-clip cut the handoff/poster demos work from."""
    build = [
        {"id": "file.newProject", "params": {"name": "Demo Cut"}},
        {"id": "file.importDemoFootage", "params": {"scene": "OceanSunset"}},
        {"id": "file.importDemoFootage", "params": {"scene": "Aurora"}},
        {
            "id": "file.newSequence",
            "params": {
                "name": "Demo Cut",
                "width": 1280,
                "height": 720,
                "fps": 24,
                "fromItems": [1, 2],
            },
        },
    ]
    (run_dir / "build.jsonl").write_text(
        "\n".join(json.dumps(step) for step in build) + "\n", encoding="utf-8"
    )
    do(["run", "build.jsonl", "--save-as", "cut.fcproj", "--compact"])
    return (run_dir / "cut.fcproj").is_file()


def run_demo(
    app_key: str,
    demo_id: str,
    outbox: Path,
    model: str = DEFAULT_MODEL,
    topic: str = "",
    on_step=None,
    should_cancel=None,
    run_dir: Path | None = None,
    focus: bool = False,
) -> dict:
    """Run a demo end to end. Returns dialogic {success, message, ...}."""
    app = BY_KEY.get(app_key)
    if app is None:
        return {
            "success": False,
            "message": f"unknown app '{app_key}'",
            "error_type": "unknown_app",
            "known_apps": sorted(BY_KEY),
        }
    demo = next((d for d in app.demos if d.id == demo_id), None)
    if demo is None:
        return {
            "success": False,
            "message": f"unknown demo '{demo_id}' for {app_key}",
            "known_demos": [d.id for d in app.demos],
        }
    if not app.runnable():
        return {
            "success": False,
            "message": f"{app.name} not installed at {app.cli_path}",
            "error_type": "wrappee_missing",
            "recovery": f"Install {app.name}, then retry. See docs/ONBOARDING.md.",
        }
    outbox.mkdir(parents=True, exist_ok=True)
    if run_dir is None:
        run_dir = outbox / app_key / demo_id
        started_at = datetime.now(UTC).isoformat(timespec="seconds")
        # keep every run: archive the previous contents before this one starts
        if run_dir.exists() and any(run_dir.iterdir()):
            history = outbox / "_history" / app_key / demo_id
            history.mkdir(parents=True, exist_ok=True)
            stamp = datetime.fromtimestamp(run_dir.stat().st_mtime).strftime("%Y%m%d_%H%M%S")
            dest = history / stamp
            suffix = 1
            while dest.exists():
                dest = history / f"{stamp}-{suffix}"
                suffix += 1
            shutil.move(str(run_dir), str(dest))
    else:
        started_at = datetime.now(UTC).isoformat(timespec="seconds")
    run_dir.mkdir(parents=True, exist_ok=True)

    # Hands-in: put the app on screen before the work starts. Off by default -
    # an agent or a flow must not steal the foreground.
    focus_info = ensure_foreground(app.cli_path) if focus else None
    if focus_info is not None and on_step:
        on_step({"kind": "focus", "focus": focus_info})

    if demo.id == "capability-map":
        res = cli_run(app.cli_path, ["commands"], run_dir)
        text = (res.get("stdout") or "") + (res.get("stderr") or "")
        if not res.get("success") or not text.strip():
            res = cli_run(app.cli_path, ["--help"], run_dir)
            text = (res.get("stdout") or "") + (res.get("stderr") or "")
        (run_dir / "capabilities.txt").write_text(text[:200000] or "(no output)", encoding="utf-8")
        if on_step:
            on_step(
                {
                    "kind": "step",
                    "argv": res.get("argv") or ["commands"],
                    "success": bool(res.get("success")),
                    "returncode": res.get("returncode"),
                    "ms": res.get("ms"),
                    "artifacts": ["capabilities.txt"],
                }
            )
        _write_manifest(run_dir, app_key, demo_id, topic, started_at, [], focus=focus_info)
        arts = [str(p) for p in sorted(run_dir.rglob("*")) if p.is_file()]
        return {
            "success": bool(res.get("success")),
            "message": f"{app.name} capability map written ({len(text)} chars).",
            "ai_step": {"skipped": True, "model": model, "reason": "no AI step"},
            "cli_steps": [res],
            "artifacts": arts,
            "all_cli_ok": bool(res.get("success")),
            "run_dir": str(run_dir),
            "focus": focus_info,
        }

    ai = ai_step(
        demo.ai_prompt
        if not topic
        else (demo.topic_prompt.format(topic=topic) if demo.topic_prompt else demo.ai_prompt),
        model,
    )
    if on_step:
        on_step(
            {
                "kind": "ai",
                "success": bool(ai.get("success")),
                "skipped": bool(ai.get("skipped")),
                "model": ai.get("model"),
                "ms": ai.get("ms"),
            }
        )
    steps: list[dict] = []
    artifacts: list[str] = []
    inputs: list[str] = []

    if (
        demo.topics
        and ai.get("success")
        and ai.get("text")
        and app_key
        in (
            "cad",
            "deck",
            "design",
            "effect",
            "film",
            "sound",
            "pdf",
            "light",
        )
    ):
        (run_dir / "brief.md").write_text(ai["text"][:4000], encoding="utf-8")

    def do_with(
        exe: Path, argv: list[str], timeout_s: int = CLI_TIMEOUT_S, keep_stdout: int = 6000
    ) -> dict:
        """One reported CLI step for any app's binary (recipes chain apps)."""
        if should_cancel and should_cancel():
            raise DemoCancelled()
        res = cli_run(exe, argv, run_dir, timeout_s=timeout_s, keep_stdout=keep_stdout)
        if exe != app.cli_path:
            res["app"] = exe.stem.replace("-cli", "")
        steps.append(res)
        for f in sorted(run_dir.rglob("*")):
            if f.is_file() and str(f) not in artifacts:
                artifacts.append(str(f))
        if on_step:
            on_step(
                {
                    "kind": "step",
                    "argv": argv,
                    "success": bool(res.get("success")),
                    "returncode": res.get("returncode"),
                    "ms": res.get("ms"),
                    "artifacts": [
                        str(Path(a).relative_to(run_dir)).replace("\\", "/") for a in artifacts
                    ][-12:],
                }
            )
        return res

    def do(argv: list[str]) -> dict:
        return do_with(app.cli_path, argv)

    k = app_key
    recipe = recipes.RECIPES.get((k, demo.id))
    if recipe is not None:
        early = recipe(
            recipes.RunCtx(
                app_key=k,
                cli=app.cli_path,
                run_dir=run_dir,
                topic=topic,
                ai=ai,
                do_with=do_with,
                inputs=inputs,
                program_files=PROGRAM_FILES,
                model=model,
                focus=focus,
            )
        )
        if early is not None:
            return early
    elif k == "cad":
        plan = [
            ["style", '{"name": "ArialTT", "font": "Arial"}'],
            [
                "dimstyle",
                '{"name": "ISO-25", "DIMTXT": 0.25, "arrowSize": 0.3, "DIMTXSTY": "ArialTT"}',
            ],
            ["rectang", '{"p1": [0, 0], "p2": [7.28, 0.24]}'],
            ["rectang", '{"p1": [0, 5.22], "p2": [7.28, 5.46]}'],
            ["rectang", '{"p1": [0, 0.24], "p2": [0.24, 5.22]}'],
            ["rectang", '{"p1": [7.04, 0.24], "p2": [7.28, 5.22]}'],
            ["rectang", '{"p1": [1.82, 0.24], "p2": [1.94, 2.06]}'],
            ["rectang", '{"p1": [0.24, 1.94], "p2": [7.04, 2.06]}'],
            ["rectang", '{"p1": [3.64, 2.06], "p2": [3.76, 5.22]}'],
            ["rectang", '{"p1": [5.46, 0.24], "p2": [5.58, 2.06]}'],
            ["hatch", '{"points": [[3.64, 0.12]], "pattern": "SOLID"}'],
            ["hatch", '{"points": [[3.64, 5.34]], "pattern": "SOLID"}'],
            ["hatch", '{"points": [[0.12, 2.7]], "pattern": "SOLID"}'],
            ["hatch", '{"points": [[7.16, 2.7]], "pattern": "SOLID"}'],
            ["hatch", '{"points": [[1.88, 1.0]], "pattern": "SOLID"}'],
            ["hatch", '{"points": [[3.0, 2.0]], "pattern": "SOLID"}'],
            ["hatch", '{"points": [[3.7, 3.6]], "pattern": "SOLID"}'],
            ["hatch", '{"points": [[5.52, 1.0]], "pattern": "SOLID"}'],
            [
                "mtext",
                '{"at": [1.03, 1.0], "text": "genkan", "height": 0.16, '
                '"style": "ArialTT", "align": "center"}',
            ],
            [
                "mtext",
                '{"at": [3.7, 1.0], "text": "hall", "height": 0.2, '
                '"style": "ArialTT", "align": "center"}',
            ],
            [
                "mtext",
                '{"at": [1.94, 3.64], "text": "washitsu", "height": 0.2, '
                '"style": "ArialTT", "align": "center"}',
            ],
            [
                "mtext",
                '{"at": [5.4, 3.64], "text": "LD", "height": 0.2, '
                '"style": "ArialTT", "align": "center"}',
            ],
            [
                "mtext",
                '{"at": [6.31, 1.0], "text": "bath", "height": 0.2, '
                '"style": "ArialTT", "align": "center"}',
            ],
            [
                "table",
                '{"at": [8.0, 5.4], "rows": 5, "cols": 2, "title": "Room schedule", '
                '"header": ["Room", "Finish"], "cells": [["genkan", "stone"], '
                '["hall", "wood"], ["washitsu", "tatami"], ["LD", "wood"], '
                '["bath", "tile"]]}',
            ],
            ["mleader", '{"points": [[5.0, 5.46], [5.0, 6.2]], "text": "window w1.5"}'],
            ["dimlinear", '{"p1": [0, 0], "p2": [7.28, 0], "at": [3.64, -1.2]}'],
            ["dimlinear", '{"p1": [0, 0], "p2": [0, 5.46], "at": [-0.6, 2.73]}'],
        ]
        if topic:
            import json as _json

            plan.insert(
                0,
                ["text", _json.dumps({"at": [0, 6.6], "text": topic[:40], "height": 0.3})],
            )

        # Hands-in live streaming to CADCraft GUI
        cad_client = CADCraftLiveClient() if focus else None
        if cad_client and cad_client.connect():
            import json as _json
            import time as _time

            cad_client.execute_command("cmdline.input", {"text": "METRIC"})
            for cid, params in plan[:10]:
                try:
                    p = _json.loads(params) if isinstance(params, str) else params
                    cad_client.execute_command(cid, p)
                    _time.sleep(0.3)
                except Exception:
                    pass

        argv: list[str] = ["run", "--metric"]
        for cid, params in plan:
            argv += ["--cmd", f"{cid} {params}"]
        do([*argv, "--save", "house.dxf", "--export", "house-plan.png"])
        do(["convert", "house.dxf", "house-plan.pdf"])
        do(["convert", "house.dxf", "house-plan.svg"])
        do(["info", "house.dxf"])
        if focus:
            open_file_in_gui(app.cli_path, run_dir / "house.dxf")
        if cad_client:
            cad_client.close()
        elev = [
            ["line", '{"points": [[-1, 0], [8.28, 0]]}'],
            ["rectang", '{"p1": [0, 0], "p2": [7.28, 2.6]}'],
            ["line", '{"points": [[-0.5, 2.6], [3.64, 4.1]]}'],
            ["line", '{"points": [[3.64, 4.1], [7.78, 2.6]]}'],
            ["rectang", '{"p1": [1.0, 1.0], "p2": [2.5, 2.0]}'],
            ["rectang", '{"p1": [4.5, 0], "p2": [5.5, 2.1]}'],
            ["text", '{"at": [3.64, 4.5], "text": "SOUTH ELEVATION", "height": 0.25}'],
            ["dimlinear", '{"p1": [0, 0], "p2": [7.28, 0], "at": [3.64, -0.6]}'],
        ]
        argv = ["run", "--metric"]
        for cid, params in elev:
            argv += ["--cmd", f"{cid} {params}"]
        do([*argv, "--save", "elevation-south.dxf", "--export", "elevation-south.png"])
        do(["convert", "elevation-south.dxf", "elevation-south.pdf"])
        iso = _freecad_iso(run_dir, steps)
        if isinstance(iso, dict) and iso.get("success"):
            do(["convert", "iso.svg", "iso.png"])
    elif k == "deck" and demo.id == "transition-reel":
        import json as _json

        root = Path(__file__).resolve().parents[2]
        plates = [
            ("demon-christ.jpg", "Demon Christ", "push"),
            ("postapoc-city.jpg", "Postapocalyptic City", "wipe"),
            ("ruins.jpg", "Ruins", "split"),
        ]
        for name, _title, _kind in plates:
            src = root / "assets" / "ai-art" / name
            if not src.is_file():
                return {
                    "success": False,
                    "message": f"demo asset missing: {src}",
                    "error_type": "asset_missing",
                    "recovery": "Restore assets/ai-art/.",
                }
            shutil.copy2(src, run_dir / name)
            inputs.append(name)

        cmds = ['slide.delete={"index":0}']
        for name, title, _kind in plates:
            cmds.append(f"slide.new={_json.dumps({'layout': 'titleOnly', 'title': title})}")
            cmds.append(
                f"insert.picture={_json.dumps({'path': name, 'rect': [80, 150, 420, 280]})}"
            )
        for i, (_n, _t, kind) in enumerate(plates):
            cmds.append(
                f"transition.set={_json.dumps({'kind': kind, 'duration': 900, 'index': i})}"
            )
        # Hands-in live streaming into DeckCraft GUI
        deck_client = DeckCraftLiveClient() if focus else None
        if deck_client and deck_client.connect():
            import time as _time

            deck_client.execute_command("file.new", {})
            _time.sleep(0.4)
            for _name, title, kind in plates:
                deck_client.execute_command("slide.new", {"layout": "titleOnly", "title": title})
                _time.sleep(0.4)
                deck_client.execute_command(
                    "shape.insert",
                    {
                        "preset": "roundRect",
                        "rect": [80, 150, 420, 280],
                        "text": f"[{kind.upper()}] {title}",
                    },
                )
                _time.sleep(0.3)

        argv = ["run"]
        for c in cmds:
            argv += ["--cmd", c]
        argv += [
            "--save",
            "reel.deckcraft",
            "--export",
            "reel.gif",
            "--export-params",
            _json.dumps({"width": "large", "secondsPerSlide": 2, "loop": True}),
        ]
        do(argv)
        do(["convert", "reel.deckcraft", "reel.pptx"])
        do(["render", "reel.deckcraft", "--all", "slides"])
        if focus:
            open_file_in_gui(app.cli_path, run_dir / "reel.pptx")
        if deck_client:
            deck_client.close()
        for i in (1, 2):
            do(
                [
                    "render-transition",
                    "reel.deckcraft",
                    "--slide",
                    str(i),
                    "--t",
                    "0,0.2,0.4,0.6,0.8,1",
                    f"tr{i}.png",
                ]
            )
        from PIL import Image

        frames = []
        for i in (1, 2):
            for t in ("0.000", "0.200", "0.400", "0.600", "0.800", "1.000"):
                p = run_dir / f"tr{i}-t{t}.png"
                if p.is_file():
                    with Image.open(p) as im:
                        frames.append(im.convert("P", palette=Image.ADAPTIVE))
        if frames:
            frames[0].save(
                run_dir / "transitions.gif",
                save_all=True,
                append_images=frames[1:],
                duration=[120] * (len(frames) - 1) + [1500],
                loop=0,
                disposal=2,
            )
            artifacts.append(str(run_dir / "transitions.gif"))
    elif k == "fig" and demo.id == "retro-board":
        import json as _json

        board_steps = [
            {"command": "file.newBoard", "params": {"name": "Retro"}},
            {"command": "board.template", "params": {"name": "retrospective", "x": 0, "y": 0}},
            {
                "command": "board.sticky",
                "params": {"x": 80, "y": 140, "text": "Headless runs are fast", "color": "green"},
            },
            {
                "command": "board.sticky",
                "params": {
                    "x": 420,
                    "y": 140,
                    "text": "Modals hide inside egui windows",
                    "color": "orange",
                },
            },
            {
                "command": "board.sticky",
                "params": {"x": 860, "y": 140, "text": "Probe every app", "color": "blue"},
            },
            {"command": "board.stamp", "params": {"x": 300, "y": 200, "stamp": "thumbsUp"}},
            {
                "command": "board.table",
                "params": {
                    "x": 80,
                    "y": 640,
                    "cells": [
                        ["Owner", "Action"],
                        ["Sandra", "Quarantine autosaves"],
                        ["Claude", "Probe all GUIs"],
                    ],
                },
            },
        ]
        script = run_dir / "board.jsonl"
        script.write_text("\n".join(_json.dumps(s) for s in board_steps) + "\n", encoding="utf-8")
        built = do(["run", str(script), "--out", "board.figcraft"])
        if built.get("success") and (run_dir / "board.figcraft").is_file():
            do(["render", str(run_dir / "board.figcraft"), "-o", "board.png"])
    elif k == "fig":
        import json as _json

        # Template text-node map (landing-page, verified by node.get walk):
        # 8 brand, 24 headline, 25 subline, 39/40 features title/sub,
        # 47/48, 54/55, 61/62 feature cards, 79 quote, 90/91 CTA.
        # Untouched template furniture (declared on the page): nav links,
        # hero picture, Figures stats, quote person, buttons, footer.
        copy: dict[str, str] = {}
        brief_text = ""
        if ai.get("success") and ai.get("text"):
            copy = _labeled_lines(
                ai["text"],
                {
                    "headline": "Headline:",
                    "sub": "Sub:",
                    "features_title": "Features title:",
                    "features_sub": "Features sub:",
                    "f1t": "F1 title:",
                    "f1b": "F1 text:",
                    "f2t": "F2 title:",
                    "f2b": "F2 text:",
                    "f3t": "F3 title:",
                    "f3b": "F3 text:",
                    "quote": "Quote:",
                    "cta_title": "CTA title:",
                    "cta_sub": "CTA sub:",
                },
            )
            brief_text = ai["text"][:4000]
            if len(copy) < 4:
                order = [
                    "headline",
                    "sub",
                    "features_title",
                    "features_sub",
                    "f1t",
                    "f1b",
                    "f2t",
                    "f2b",
                    "f3t",
                    "f3b",
                    "quote",
                    "cta_title",
                    "cta_sub",
                ]
                bare = [
                    ln.strip().lstrip("#*- ").strip()
                    for ln in ai["text"].splitlines()
                    if ln.strip()
                ]
                for key, line in zip(order, bare, strict=False):
                    copy.setdefault(key, line[:160])
        headline = copy.get("headline", "")[:60] or topic or "democraft"
        sub = copy.get("sub", "")[:120]
        sets = [
            (8, topic or "democraft"),
            (24, headline),
            (25, sub or headline),
            (39, copy.get("features_title", "")),
            (40, copy.get("features_sub", "")),
            (47, copy.get("f1t", "")),
            (48, copy.get("f1b", "")),
            (54, copy.get("f2t", "")),
            (55, copy.get("f2b", "")),
            (61, copy.get("f3t", "")),
            (62, copy.get("f3b", "")),
            (79, copy.get("quote", "")),
            (90, copy.get("cta_title", "")),
            (91, copy.get("cta_sub", "")),
        ]
        lines = ['{"command": "file.newFromTemplate", "params": {"template": "landing-page"}}']
        customized = bool(topic)
        if customized:
            for nid, text in sets:
                if text:
                    lines.append(
                        '{"command": "text.set", "params": {"id": '
                        + str(nid)
                        + ", "
                        + f'"characters": {_json.dumps(text)}'
                        + "}}"
                    )
        script = run_dir / "landing.jsonl"
        script.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # Hands-in live streaming into FigCraft GUI
        fig_client = FigCraftLiveClient() if focus else None
        if fig_client and fig_client.connect():
            import time as _time

            fig_client.execute_command("file.newFromTemplate", {"template": "landing-page"})
            _time.sleep(0.5)
            for nid, text in sets:
                if text:
                    fig_client.execute_command("text.set", {"id": nid, "characters": text})
                    _time.sleep(0.2)

        built = do(["run", str(script), "--out", "landing.figcraft"])
        if customized and not built.get("success"):
            steps[-1].setdefault("note", "copy text.set failed - template render is the demo")
        if (run_dir / "landing.figcraft").is_file():
            do(["render", str(run_dir / "landing.figcraft"), "-o", "landing.png"])
        if focus:
            open_file_in_gui(app.cli_path, run_dir / "landing.figcraft")
        if fig_client:
            fig_client.close()
        brief = run_dir / "copy-brief.md"
        if brief_text:
            brief.write_text(brief_text, encoding="utf-8")
        else:
            brief.write_text(
                f"# Landing copy: {topic or 'democraft'}\n\n- Hero: one line.\n"
                "- Three sections.\n- One call to action.\n",
                encoding="utf-8",
            )
    elif k == "film" and demo.id == "timeline-cut":
        build = [
            {"id": "file.newProject", "params": {"name": "Hands-in Cut"}},
            {"id": "file.importDemoFootage", "params": {"scene": "OceanSunset"}},
            {"id": "file.importDemoFootage", "params": {"scene": "Aurora"}},
            {
                "id": "file.newSequence",
                "params": {
                    "name": "Hands-in Cut",
                    "width": 1280,
                    "height": 720,
                    "fps": 24,
                    "fromItems": [1, 2],
                },
            },
        ]
        film_client = FilmCraftLiveClient() if focus else None
        if film_client and film_client.connect():
            for step in build:
                film_client.execute_command(step["id"], step.get("params", {}))
                time.sleep(0.35)

        (run_dir / "build.jsonl").write_text(
            "\n".join(json.dumps(step) for step in build) + "\n", encoding="utf-8"
        )
        do(["run", "build.jsonl", "--save-as", "cut.fcproj", "--compact"])

        inspected = cli_run(
            app.cli_path,
            ["--project", "cut.fcproj", "inspect", "sequence", "--compact"],
            run_dir,
        )
        clip_id = None
        text = (inspected.get("stdout") or "").strip()
        try:
            sequence = json.loads(text[text.find("{") :])
            for track in sequence.get("video", []):
                items = track.get("items") or []
                if len(items) >= 2:
                    clip_id = items[1].get("clip")
                    break
        except (ValueError, AttributeError):
            clip_id = None

        if clip_id is not None:
            if film_client:
                film_client.execute_command(
                    "sequence.applyVideoTransition",
                    {"clip": clip_id, "effect": "cross_dissolve", "frames": 12, "edge": "in"},
                )
                time.sleep(0.35)
            # Real exec step (not a note): --save persists the transition into
            # cut.fcproj so the export below renders the dissolve.
            do(
                [
                    "--project",
                    "cut.fcproj",
                    "--save",
                    "exec",
                    "sequence.applyVideoTransition",
                    f"clip={clip_id}",
                    "effect=cross_dissolve",
                    "frames=12",
                    "edge=in",
                    "--compact",
                ]
            )
        finish = [
            {
                "id": "file.exportMedia",
                "params": {
                    "path": "cut.mp4",
                    "format": "h264",
                    "width": 640,
                    "height": 360,
                    "quality": 70,
                    "range": "entire",
                    "wait": True,
                },
            }
        ]
        (run_dir / "finish.jsonl").write_text(
            "\n".join(json.dumps(step) for step in finish) + "\n", encoding="utf-8"
        )
        do(["--project", "cut.fcproj", "run", "finish.jsonl", "--compact"])
        do(
            [
                "--project",
                "cut.fcproj",
                "render",
                "--seconds",
                "1",
                "--out",
                "poster.png",
                "--scale",
                "0.5",
            ]
        )
        do(
            [
                "--project",
                "cut.fcproj",
                "render",
                "--seconds",
                "18",
                "--out",
                "transition.png",
                "--scale",
                "0.5",
            ]
        )
        if focus:
            open_file_in_gui(app.cli_path, run_dir / "cut.fcproj")
        if film_client:
            film_client.close()
    elif k == "film" and demo.id == "interchange-kit":
        if _film_build_cut(app, run_dir, do):
            for cmd, out in (
                ("file.exportEdl", "cut.edl"),
                ("file.exportFcp7Xml", "cut.xml"),
                ("file.exportFcpxml", "cut.fcpxml"),
            ):
                do(["--project", "cut.fcproj", "exec", cmd, f"path={out}", "--compact"])
    elif k == "film" and demo.id == "captions-roundtrip":
        (run_dir / "subs.srt").write_text(_DEMO_SRT, encoding="utf-8")
        script = [
            {"id": "captions.import", "params": {"path": "subs.srt"}},
            {"id": "captions.export", "params": {"path": "subs-out.srt"}},
            {"id": "captions.list", "params": {}},
        ]
        (run_dir / "captions.jsonl").write_text(
            "\n".join(json.dumps(step) for step in script) + "\n", encoding="utf-8"
        )
        # One process: the import has to live long enough for the export to see
        # the track. Separate exec calls start from the saved project each time.
        do(["--demo", "run", "captions.jsonl", "--compact"])
    elif k == "film" and demo.id == "poster-strip":
        if _film_build_cut(app, run_dir, do):
            for sec in (0, 3, 6):
                do(
                    [
                        "--project",
                        "cut.fcproj",
                        "render",
                        "--seconds",
                        str(sec),
                        "--out",
                        f"poster-{sec}s.png",
                        "--scale",
                        "0.5",
                    ]
                )
    elif k == "film":
        script = run_dir / "storyboard.jsonl"
        script.write_text(
            '{"id": "file.openDemoProject", "params": {}}\n'
            '{"id": "file.exportEdl", "params": {"path": "storyboard.edl"}}\n',
            encoding="utf-8",
        )
        do(["run", str(script)])
        # NOTE: inspect/project probes live in separate processes with no open
        # project, so the exported EDL above is the demo artifact, not the probe.
    elif k == "grid" and demo.id == "pivot-report":
        import json as _json

        table = [
            ["Region", "Product", "Sales", "Units"],
            ["North", "Alpha", "1200", "10"],
            ["North", "Beta", "800", "8"],
            ["South", "Alpha", "950", "9"],
            ["South", "Beta", "1500", "14"],
            ["East", "Alpha", "700", "6"],
            ["East", "Beta", "1100", "11"],
            ["West", "Alpha", "1300", "12"],
            ["West", "Beta", "600", "5"],
        ]
        seed = ["run"]
        for r, row in enumerate(table, start=1):
            for c, value in enumerate(row):
                cell = _json.dumps({"cell": f"{'ABCD'[c]}{r}", "input": value})
                seed += ["--cmd", f"cell.set={cell}"]
        do([*seed, "--out", "data.xlsx"])
        pivot = {
            "source": f"Sheet1!$A$1:$D${len(table)}",
            "rows": ["Region"],
            "columns": ["Product"],
            "values": [{"field": "Sales", "func": "sum"}],
            "name": "SalesPivot",
        }
        do(
            [
                "run",
                "--in",
                "data.xlsx",
                "--cmd",
                f"insert.pivotTable={_json.dumps(pivot)}",
                "--cmd",
                "pivot.calculatedField="
                + _json.dumps(
                    {"pivot": "SalesPivot", "name": "PerUnit", "formula": "=Sales/Units"}
                ),
                "--cmd",
                "insert.pivotChart="
                + _json.dumps(
                    {
                        "pivot": "SalesPivot",
                        "type": "column",
                        "title": "Sales by region",
                        "at": "H2",
                    }
                ),
                "--cmd",
                f"file.saveAs={_json.dumps({'path': 'pivot-report.pdf'})}",
                "--out",
                "pivot-report.xlsx",
            ]
        )
        do(["cat", "pivot-report.xlsx", "--csv"])
        if focus:
            open_file_in_gui(app.cli_path, run_dir / "pivot-report.xlsx")
    elif k == "grid":
        import json as _json

        data = _grid_data(ai, topic)
        headers: list[str] = data["headers"]
        rows: list[list[str]] = data["rows"]
        title: str = data["title"]
        ncols = min(len(headers), 8)
        headers = headers[:ncols]
        col_letters = "ABCDEFGH"[:ncols]

        live_client = GridCraftLiveClient() if focus else None
        if live_client and live_client.connect():
            # Hands-in: stream the cell entries live to the foreground GUI
            # at a human-observable speed so the user sees the sheet populated.
            import time as _time

            live_client.set_cell("A1", title)
            _time.sleep(0.4)
            for c, h in enumerate(headers):
                live_client.set_cell(f"{col_letters[c]}2", h)
                _time.sleep(0.2)
            for r, row in enumerate(rows):
                for c in range(min(ncols, len(row))):
                    live_client.set_cell(f"{col_letters[c]}{r + 3}", str(row[c]))
                    _time.sleep(0.25)

        argv = ["run", "--cmd", f"cell.set={_json.dumps({'cell': 'A1', 'input': title})}"]
        for c, h in enumerate(headers):
            argv += ["--cmd", f"cell.set={_json.dumps({'cell': f'{col_letters[c]}2', 'input': h})}"]
        for r, row in enumerate(rows):
            for c in range(min(ncols, len(row))):
                cell = f"{col_letters[c]}{r + 3}"
                argv += ["--cmd", f"cell.set={_json.dumps({'cell': cell, 'input': row[c]})}"]
        last_row = len(rows) + 2
        head_range = f"A2:{col_letters[-1]}2"
        argv += [
            "--cmd",
            f"home.fillColor={_json.dumps({'range': head_range, 'color': '#F59E0B'})}",
        ]
        do([*argv, "--out", "report.xlsx"])
        data_range = f"A2:{col_letters[-1]}{last_row}"
        rec = cli_run(
            app.cli_path,
            [
                "run",
                "--in",
                "report.xlsx",
                "--cmd",
                "insert.chartRecommendations=" + _json.dumps({"range": data_range}),
            ],
            run_dir,
        )
        steps.append(rec)
        chart_type, chart_sub = "column", ""
        try:
            first = _json.loads(rec.get("stdout", "") or "{}")
            cands = first if isinstance(first, list) else []
            if isinstance(first, dict):
                for key in ("result", "recommendations", "charts"):
                    if isinstance(first.get(key), list) and first[key]:
                        cands = first[key]
                        break
            if cands:
                chart_type = cands[0].get("type", "column")
                chart_sub = cands[0].get("subtype", "")
        except Exception:
            pass
        chart_at = f"A{last_row + 3}"
        chart_params = {
            "range": data_range,
            "type": chart_type,
            "subtype": chart_sub,
            "title": title,
            "at": chart_at,
        }
        do(
            [
                "run",
                "--in",
                "report.xlsx",
                "--cmd",
                f"insert.chart={_json.dumps(chart_params)}",
                "--cmd",
                f"file.saveAs={_json.dumps({'path': 'report.pdf'})}",
                "--out",
                "report-chart.xlsx",
            ]
        )
        num_col = _first_numeric_col(rows, ncols)
        if num_col >= 0 and ncols < 8:
            num_letter = col_letters[num_col]
            free_letter = "ABCDEFGH"[ncols]
            spark_params = {
                "range": f"{num_letter}3:{num_letter}{last_row}",
                "location": f"{free_letter}3",
                "type": "line",
            }
            do(
                [
                    "run",
                    "--in",
                    "report-chart.xlsx",
                    "--cmd",
                    f"insert.sparkline={_json.dumps(spark_params)}",
                    "--out",
                    "report-final.xlsx",
                ]
            )
            final = "report-final.xlsx"
        else:
            final = "report-chart.xlsx"
        do(["cat", final, "--csv"])
        if focus:
            open_file_in_gui(app.cli_path, run_dir / final)
        if live_client:
            live_client.close()
    elif k == "sound" and demo.id == "melody-vst3":
        from .midi_util import render_piano_roll, render_waveform, write_melody

        notes = write_melody(run_dir / "melody.mid")
        reverb = _find_vst3(app.cli_path, run_dir, "ValhallaSupermassive")

        # Hands-in live streaming into SoundCraft GUI
        sound_client = SoundCraftLiveClient() if focus else None
        if sound_client and sound_client.connect():
            sound_client.execute_command("event.tempo", {"bpm": 112})
            time.sleep(0.35)
            sound_client.execute_command(
                "file.import_midi", {"path": str((run_dir / "melody.mid").resolve()), "at": 0}
            )
            time.sleep(0.35)
            sound_client.execute_command(
                "mix.solo", {"tracks": ["MIDI 1"], "value": True, "exclusive": True}
            )
            time.sleep(0.35)
            sound_client.execute_command(
                "mix.insert", {"track": "MIDI 1", "plugin": reverb, "slot": "a"}
            )
            time.sleep(0.35)

        do(
            [
                "run",
                "--demo",
                "--cmd",
                'event.tempo={"bpm":112}',
                "--cmd",
                'file.import_midi={"path":"melody.mid","at":0}',
                "--save",
                "stage1.scraft",
            ]
        )
        do(
            [
                "run",
                "--in",
                "stage1.scraft",
                "--cmd",
                'mix.solo={"tracks":["MIDI 1"],"value":true,"exclusive":true}',
                "--bounce",
                "melody-dry.wav",
                "--start",
                "0",
                "--end",
                "9",
                "--save",
                "stage2.scraft",
            ]
        )
        do(
            [
                "run",
                "--in",
                "stage2.scraft",
                "--cmd",
                f'mix.insert={{"track":"MIDI 1","plugin":"{reverb}","slot":"a"}}',
                "--bounce",
                "melody-wet.wav",
                "--start",
                "0",
                "--end",
                "9",
                "--save",
                "stage3.scraft",
            ]
        )
        if (run_dir / "melody-dry.wav").is_file():
            render_waveform(run_dir / "melody-dry.wav", run_dir / "waveform.png")
            render_piano_roll(run_dir / "piano-roll.png")
            artifacts.extend([str(run_dir / "waveform.png"), str(run_dir / "piano-roll.png")])
        if reverb == "subtractive_synth":
            steps.append(
                {
                    "argv": ["vst3", "ValhallaSupermassive"],
                    "success": True,
                    "returncode": 0,
                    "ms": 0,
                    "note": f"Valhalla not found; {notes} notes bounced dry",
                }
            )
        if focus:
            open_file_in_gui(app.cli_path, run_dir / "stage3.scraft")
        if sound_client:
            sound_client.close()
    elif k == "sound":
        sound_client = SoundCraftLiveClient() if focus else None
        if sound_client and sound_client.connect():
            sound_client.execute_command("project.load_demo", {})
            time.sleep(0.4)
            sound_client.execute_command("project.inspect", {})
            time.sleep(0.35)
        do(["run", "--demo", "--inspect"])
        bounced = dict(
            cli_run(
                app.cli_path, ["run", "--demo", "--bounce", "ident.wav"], run_dir, timeout_s=300
            )
        )
        steps.append(bounced)
        if bounced.get("success") and (run_dir / "ident.wav").is_file():
            do(["info", "ident.wav"])
            if focus:
                open_file_in_gui(app.cli_path, run_dir / "ident.wav")
        else:
            steps[-1]["note"] = "bounce produced no file - inspect JSON is the demo"
        if sound_client:
            sound_client.close()
    elif k == "word" and demo.id == "scale-fonts":
        import json as _json

        (run_dir / "brief.md").write_text(
            "# Field notes\n\n"
            "## Findings\n\n"
            "Headless runs are fast, and every verb is reachable from the command line.\n\n"
            "## Next steps\n\n"
            "Probe each app for modals before a hands-in run, then scale the type for print.\n",
            encoding="utf-8",
        )
        do(["convert", "brief.md", "brief.docx"])
        do(["render", "brief.docx", "before.png", "--page", "1"])
        scaled = do(
            [
                "run",
                "--file",
                "brief.docx",
                "--cmd",
                "design.scaleFontSizes=" + _json.dumps({"percent": 25}),
                "--save",
                "scaled.docx",
            ]
        )
        if scaled.get("success") and (run_dir / "scaled.docx").is_file():
            do(["render", "scaled.docx", "after.png", "--page", "1"])
            do(["info", "scaled.docx"])
    elif k == "word":
        brief = run_dir / "brief.md"
        if ai.get("success") and ai.get("text"):
            brief.write_text(ai["text"], encoding="utf-8")
        else:
            brief.write_text(
                f"# {topic or 'democraft demo report'}\n\n- Headless demos execute.\n"
                "- Structured errors beat fake artifacts.\n"
                "- Declared gates beat silent mocks.\n",
                encoding="utf-8",
            )
        do(["convert", "brief.md", "brief.docx"])
        do(["convert", "brief.md", "brief.pdf"])
        do(["info", "brief.docx"])
        paras = [p.strip() for p in brief.read_text(encoding="utf-8").split("\n\n") if p.strip()]
        # Hands-in live streaming into WordCraft GUI
        word_client = WordCraftLiveClient() if focus else None
        if word_client and word_client.connect():
            import time as _time

            for para in paras[:6]:
                # Stream words of each paragraph with human-readable pacing
                words = para.split()
                for i in range(0, len(words), 3):
                    chunk = " ".join(words[i : i + 3]) + " "
                    word_client.insert_text(chunk)
                    _time.sleep(0.15)
                word_client.send_command(
                    "engine.execute", {"command": "text.newParagraph", "params": {}}
                )
                _time.sleep(0.3)

        if paras:
            import json as _json

            argv = ["run", "--template", "Report"]
            for para in paras[:12]:
                argv += ["--cmd", f"text.insert={_json.dumps({'text': para[:2000]})}"]
                argv += ["--cmd", "text.newParagraph={}"]
            styled = do([*argv, "--save", "report.docx"])
            if styled.get("success") and (run_dir / "report.docx").is_file():
                do(["convert", "report.docx", "report.pdf"])
                do(["info", "report.docx"])
            else:
                steps[-1].setdefault(
                    "note", "template styling failed - plain brief.* remain the demo"
                )
        target_doc = run_dir / (
            "report.docx" if (run_dir / "report.docx").is_file() else "brief.docx"
        )
        if focus:
            open_file_in_gui(app.cli_path, target_doc)
        if word_client:
            word_client.close()
    elif k == "pdf":
        src = run_dir / "brief.pdf"
        if not src.is_file():
            (run_dir / "seed.md").write_text(
                "# portfolio seed\n\nBuilt for the combine demo.\n", encoding="utf-8"
            )
            wc = PROGRAM_FILES / "WordCraft" / "wordcraft-cli.exe"
            if wc.is_file():
                steps.append(cli_run(wc, ["convert", "seed.md", "brief.pdf"], run_dir))
            else:
                return {
                    "success": False,
                    "message": "needs WordCraft seed PDF",
                    "error_type": "wrappee_missing",
                }
        do(["combine", "brief.pdf", "brief.pdf", "--out", "portfolio.pdf"])
        if (run_dir / "portfolio.pdf").is_file():
            do(["render", "portfolio.pdf", "--page", "1", "--out", "thumb.png"])
            do(["info", "portfolio.pdf"])
    elif k == "light":
        src = run_dir / "grade-in.png"
        if not src.is_file():
            return {
                "success": False,
                "message": "light demo needs an input PNG in the run dir",
                "error_type": "needs_input",
                "recovery": "Run the fig demo, copy landing.png here as grade-in.png, retry.",
            }
        cmds = cli_run(app.cli_path, ["commands", "--json"], run_dir)
        if not cmds.get("success"):
            cmds = cli_run(app.cli_path, ["commands"], run_dir)
        steps.append(cmds)
        do(["run", "--import", "grade-in.png", "develop.auto", "app.export", "path=grade-out.png"])
    elif k == "photo" and demo.id == "plate-grade":
        src = Path(__file__).resolve().parents[2] / "assets" / "photo" / "isle-of-the-dead.jpg"
        if not src.is_file():
            return {
                "success": False,
                "message": f"demo asset missing at {src}",
                "error_type": "asset_missing",
                "recovery": (
                    "Restore assets/photo/isle-of-the-dead.jpg (public domain, BÃ¶cklin 1880)."
                ),
            }
        if ai.get("success") and ai.get("text"):
            (run_dir / "brief.md").write_text(ai["text"][:2000], encoding="utf-8")
        shutil.copy2(src, run_dir / "source.jpg")
        inputs.append("source.jpg")
        # Hands-in live streaming into PhotoCraft GUI
        photo_client = PhotoCraftLiveClient() if focus else None
        if photo_client and photo_client.connect():
            import time as _time

            photo_client.send_command("file.open", {"path": str(Path(src).resolve())})
            _time.sleep(0.5)
            photo_client.execute_command(
                "layer.newAdjustmentLayer.blackWhite",
                {"reds": 45, "yellows": 70, "greens": 35, "cyans": 55, "blues": 10, "magentas": 60},
            )
            _time.sleep(0.4)
            photo_client.execute_command(
                "layer.newAdjustmentLayer.curves",
                {"points": [[0, 10], [64, 52], [128, 128], [192, 202], [255, 242]]},
            )
            _time.sleep(0.4)
            photo_client.execute_command(
                "layer.newAdjustmentLayer.gradientMap",
                {"stops": [[0, "#0b1020"], [0.5, "#8a7656"], [1, "#f4e8d0"]]},
            )
            _time.sleep(0.4)

        do(
            [
                "run",
                str(src),
                "--cmd",
                "layer.newAdjustmentLayer.blackWhite",
                "--params",
                '{"reds":45,"yellows":70,"greens":35,"cyans":55,"blues":10,"magentas":60}',
                "--cmd",
                "layer.newAdjustmentLayer.curves",
                "--params",
                '{"points":[[0,10],[64,52],[128,128],[192,202],[255,242]]}',
                "--cmd",
                "layer.newAdjustmentLayer.gradientMap",
                "--params",
                '{"stops":[[0,"#0b1020"],[0.5,"#8a7656"],[1,"#f4e8d0"]]}',
                "--out",
                "plate-grade.pcraft",
            ]
        )
        do(["convert", "plate-grade.pcraft", "plate-grade.png"])
        do(["convert", "plate-grade.pcraft", "plate-grade.jpg", "--quality", "88"])
        do(["info", "plate-grade.pcraft"])
        if focus:
            open_file_in_gui(app.cli_path, run_dir / "plate-grade.pcraft")
        if photo_client:
            photo_client.close()
    elif k == "photo" and demo.id == "lighthouse-live":
        from .strokes import LIGHTHOUSE_STAGES

        # Hands-in live streaming into PhotoCraft GUI
        photo_client = PhotoCraftLiveClient() if focus else None
        if photo_client and photo_client.connect():
            import time as _time

            photo_client.execute_command(
                "file.new", {"width": 1200, "height": 800, "name": "Lighthouse"}
            )
            _time.sleep(0.5)

        previous = ""
        for index, stage in enumerate(LIGHTHOUSE_STAGES, 1):
            if photo_client:
                import time as _time

                for stroke in stage["strokes"]:
                    photo_client.execute_command(
                        "paint.stroke",
                        {
                            "points": stroke,
                            "size": stage["size"],
                            "hardness": 0.85,
                            "opacity": stage["opacity"],
                            "color": stage["color"],
                        },
                    )
                    _time.sleep(0.1)

            out = f"stage-{index:02d}.pcraft"
            argv = ["run"]
            if not previous:
                argv += [
                    "--new",
                    json.dumps({"width": 1200, "height": 800, "background": "#0b1220"}),
                ]
            else:
                argv += [previous]
            for stroke in stage["strokes"]:
                params = {
                    "points": stroke,
                    "size": stage["size"],
                    "hardness": 0.85,
                    "opacity": stage["opacity"],
                    "color": stage["color"],
                }
                argv += ["--cmd", "paint.stroke", "--params", json.dumps(params)]
            argv += ["--out", out]
            do(argv)
            do(["convert", out, f"frame-{index:02d}.png"])
            previous = out
        do(["info", previous])
        if focus:
            open_file_in_gui(app.cli_path, run_dir / previous)
        if photo_client:
            photo_client.close()
    elif k == "photo" and demo.id == "batch-treatment":
        root = Path(__file__).resolve().parents[2]
        actions = root / "assets" / "photo" / "batch-actions.json"
        src_dir = root / "assets" / "ai-art"
        if not actions.is_file() or not src_dir.is_dir():
            return {
                "success": False,
                "message": "batch demo assets missing",
                "error_type": "asset_missing",
                "recovery": "Restore assets/photo/batch-actions.json and assets/ai-art/.",
            }
        do(
            [
                "batch",
                "--actions",
                str(actions),
                "--in",
                str(src_dir),
                "--out",
                "batch-out",
                "--format",
                "jpg",
                "--quality",
                "88",
            ]
        )
        do(["info", "batch-out/demon-christ.jpg"])
        if focus and (run_dir / "batch-out" / "demon-christ.jpg").is_file():
            open_file_in_gui(app.cli_path, run_dir / "batch-out" / "demon-christ.jpg")
    elif k in ("photo", "vector"):
        # Pelican benchmark: the SAME plain prompt on every contender model,
        # each rendered through the real engine pipeline. Quality deltas are
        # the models', not the prompt's - no scaffolding, no retries.
        bench_prompt = demo.topic_prompt.format(topic=topic) if topic else demo.ai_prompt
        rendered: list[str] = []
        seen: set[str] = set()

        live_client = None
        if focus:
            if k == "vector":
                live_client = VectorCraftLiveClient()
                if not live_client.connect():
                    live_client = None
            elif k == "photo":
                live_client = PhotoCraftLiveClient()
                if not live_client.connect():
                    live_client = None

        for m in (model, *BENCH_MODELS):
            if m in seen:
                continue
            seen.add(m)
            tag = _model_tag(m)
            step = ai if m == model else ai_step(bench_prompt, m, timeout=240)
            if m != model:
                ok = bool(step.get("success") and step.get("text"))
                steps.append(
                    {
                        "argv": ["ollama", m],
                        "returncode": 0 if ok else 1,
                        "stdout": f"benchmark contender ({step.get('ms', 0)}ms)",
                        "stderr": "" if ok else str(step.get("error", "")),
                        "ms": step.get("ms", 0),
                        "success": True,
                        "note": "contender call - a miss only skips this model",
                    }
                )
            if step.get("success") and step.get("text"):
                svg_path = run_dir / f"pelican-{tag}.svg"
                if _save_svg(step["text"], svg_path):
                    png = f"pelican-{tag}.png"
                    if k == "photo":
                        do(["convert", svg_path.name, png])
                    else:
                        do(["run", "--in", svg_path.name, "--export", png])
                    if (run_dir / png).is_file():
                        rendered.append(png)
                        if live_client:
                            if k == "vector":
                                live_client.execute_command(
                                    "app.open", {"path": str(svg_path.resolve())}
                                )
                            elif k == "photo":
                                live_client.send_command(
                                    "file.open", {"path": str((run_dir / png).resolve())}
                                )
                            time.sleep(0.35)
        if not rendered:
            (run_dir / "pelican-fallback.svg").write_text(_FALLBACK_SVG, encoding="utf-8")
            if k == "photo":
                do(["convert", "pelican-fallback.svg", "pelican-fallback.png"])
            else:
                do(["run", "--in", "pelican-fallback.svg", "--export", "pelican-fallback.png"])
            rendered = (
                ["pelican-fallback.png"] if (run_dir / "pelican-fallback.png").is_file() else []
            )
        if rendered:
            do(["info", rendered[0]])
            if focus:
                target_open = (
                    (run_dir / f"pelican-{tag}.svg")
                    if k == "vector" and (run_dir / f"pelican-{tag}.svg").is_file()
                    else run_dir / rendered[0]
                )
                open_file_in_gui(app.cli_path, target_open)
        if live_client:
            live_client.close()
    manifest = _write_manifest(
        run_dir, app_key, demo_id, topic, started_at, inputs, focus=focus_info
    )
    artifacts = sorted({str(f) for f in run_dir.rglob("*") if f.is_file()})
    ok_cli = all(s.get("success") for s in steps) if steps else False
    msg = f"{app.name}/{demo.id}: {len(steps)} CLI steps, {len(artifacts)} artifacts"
    if not ok_cli:
        msg += " (a CLI step reported an engine error - see steps, nothing faked)"
    return {
        "success": True,
        "message": msg,
        "app": app_key,
        "demo": demo_id,
        "ai_step": ai,
        "cli_steps": steps,
        "artifacts": artifacts,
        "all_cli_ok": ok_cli,
        "run_dir": str(run_dir),
        "focus": focus_info,
        "engine": manifest.get("engine"),
    }

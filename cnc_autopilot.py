#!/usr/bin/env python3
"""
cnc_autopilot.py - Machine shop automation in a single file
===========================================================
1. G-code generators (Fanuc): face milling, bolt circle drilling, outside contour
2. Checker: catches basic errors before code goes to the machine
3. Cycle time estimate calculated directly from the G-code
4. Job scheduler: assigns jobs to the machine that finishes them earliest
5. AI agent (Claude): drives everything above from plain-language requests
6. Intake: drawing in a folder -> image recognition -> programs -> queue -> schedule

Usage:
  python cnc_autopilot.py --demo           # generators + scheduling, no API key needed
  python cnc_autopilot.py --demo-intake    # automated pipeline with JSON input, no API key needed
  python cnc_autopilot.py --watch          # production: watches the incoming/ folder
  python cnc_autopilot.py --drawing p.pdf  # run one drawing through the pipeline
  python cnc_autopilot.py                  # agent chat (requires ANTHROPIC_API_KEY)

For the agent and image recognition:  pip install anthropic

NOTE: Generated code is a draft. Always simulate and verify it before running on a machine.
"""
import json, math, os, re, sys
from datetime import datetime

# ---------------------------------------------------------------------------
# SETTINGS - edit to match your machines
# ---------------------------------------------------------------------------
OUTPUT_DIR = "nc_programs"
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
RAPID_MM_MIN = 15000           # G0 feed used for time estimates
TOOL_CHANGE_S = 8              # seconds per M6

MACHINES = [
    # name, type, travels mm (X, Y, Z), max spindle rpm, available (min from now)
    {"name": "Fanuc-VMC-1",   "type": "mill",  "x": 760,  "y": 410, "z": 510, "max_rpm": 8100,  "available_min": 0},
    {"name": "Fanuc-VMC-2",   "type": "mill",  "x": 1020, "y": 510, "z": 635, "max_rpm": 10000, "available_min": 120},
    {"name": "Fanuc-Lathe-1", "type": "lathe", "x": 250,  "y": 0,   "z": 500, "max_rpm": 4000,  "available_min": 0},
]

JOBS = []      # filled by the agent, the intake pipeline and the demo


# ---------------------------------------------------------------------------
# 1. G-CODE GENERATORS
# ---------------------------------------------------------------------------
def _f(v):
    """Fanuc-style number: always with a decimal point."""
    v = 0.0 if abs(v) < 0.0005 else v
    return f"{v:.3f}".rstrip("0")


def _header(prog_no, name, tool, rpm, description):
    return [
        "%",
        f"O{prog_no:04d} ({name.upper()[:20]})",
        f"({description})",
        f"(GENERATED {datetime.now():%Y-%m-%d %H:%M} - VERIFY BEFORE RUNNING)",
        "G21 G17 G40 G49 G80 G90",
        f"T{tool} M6",
        "G54",
        f"S{int(rpm)} M3",
        f"G43 H{tool} Z50. M8",
    ]


def _footer():
    return ["G0 Z50. M9", "M5", "G91 G28 Z0.", "G90", "M30", "%"]


def face_mill(prog_no, name, length_x, width_y, depth, tool=1,
              cutter_dia=50.0, stepover_pct=70, rpm=2000, feed=800):
    """Zigzag face milling of the top surface (origin front-left corner, Z0 = top)."""
    step = cutter_dia * stepover_pct / 100
    r = cutter_dia / 2
    c = _header(prog_no, name, tool, rpm, f"FACE MILL {length_x}X{width_y} Z-{depth}")
    y = -r + step
    x_start, x_end = -r - 5, length_x + r + 5
    c.append(f"G0 X{_f(x_start)} Y{_f(y)}")
    c.append("Z5.")
    c.append(f"G1 Z{_f(-depth)} F{int(feed / 2)}")
    direction = 1
    while True:
        c.append(f"G1 X{_f(x_end if direction > 0 else x_start)} F{int(feed)}")
        if y >= width_y + r - step:
            break
        y = min(y + step, width_y + r - step)
        c.append(f"G1 Y{_f(y)}")
        direction *= -1
    return "\n".join(c + _footer())


def bolt_circle(prog_no, name, pcd, holes, depth, tool=2,
                center_x=0.0, center_y=0.0, start_angle=0.0, rpm=1500, feed=150):
    """Bolt circle drilled with the G81 canned cycle."""
    c = _header(prog_no, name, tool, rpm, f"BOLT CIRCLE {holes}X PCD{pcd} Z-{depth}")
    for i in range(holes):
        a = math.radians(start_angle + 360 / holes * i)
        x = center_x + pcd / 2 * math.cos(a)
        y = center_y + pcd / 2 * math.sin(a)
        if i == 0:
            c.append(f"G0 X{_f(x)} Y{_f(y)}")
            c.append(f"G98 G81 X{_f(x)} Y{_f(y)} Z{_f(-depth)} R2. F{int(feed)}")
        else:
            c.append(f"X{_f(x)} Y{_f(y)}")
    c.append("G80")
    return "\n".join(c + _footer())


def outside_contour(prog_no, name, length_x, width_y, depth, tool=3,
                    step_down=3.0, rpm=3000, feed=600):
    """Rectangular outside contour with cutter compensation (G41), in multiple passes."""
    c = _header(prog_no, name, tool, rpm, f"CONTOUR {length_x}X{width_y} Z-{depth}")
    passes = max(1, math.ceil(depth / step_down))
    c.append("G0 X-20. Y-20.")
    c.append("Z5.")
    for n in range(1, passes + 1):
        z = -min(depth, n * step_down)
        c += [
            f"G1 Z{_f(z)} F{int(feed / 3)}",
            f"G41 D{tool} X0. Y-10. F{int(feed)}",
            "Y0.",  # lead-in
            f"Y{_f(width_y)}",
            f"X{_f(length_x)}",
            "Y0.",
            "X0.",
            "G40 X-20. Y-20.",
        ]
    return "\n".join(c + _footer())


GENERATORS = {"face_mill": face_mill, "bolt_circle": bolt_circle, "outside_contour": outside_contour}


# ---------------------------------------------------------------------------
# 2. CHECKER
# ---------------------------------------------------------------------------
def check(code, machine=None):
    issues = []
    lines = [l.strip() for l in code.splitlines() if l.strip()]
    if not any("M30" in l for l in lines):
        issues.append("M30 (end of program) missing")
    tool_changed = False
    for i, l in enumerate(lines):
        if "M6" in l:
            tool_changed = True
            if "G43" not in " ".join(lines[i:i + 5]):
                issues.append(f"Line {i+1}: G43 length offset missing after tool change")
        if tool_changed and re.search(r"\bG0?1\b", l) and not any("M3" in x or "M4" in x for x in lines[:i]):
            issues.append(f"Line {i+1}: feed move before spindle start")
            break
    if machine:
        for l in lines:
            m = re.search(r"S(\d+)", l)
            if m and int(m.group(1)) > machine["max_rpm"]:
                issues.append(f"S{m.group(1)} exceeds max rpm of {machine['name']}")
            for axis in ("X", "Y"):
                m = re.search(rf"{axis}(-?\d+\.?\d*)", l)
                if m and abs(float(m.group(1))) > machine[axis.lower()]:
                    issues.append(f"{axis}{m.group(1)} is outside the travel of {machine['name']}")
    return sorted(set(issues))


# ---------------------------------------------------------------------------
# 3. CYCLE TIME ESTIMATE FROM G-CODE
# ---------------------------------------------------------------------------
def estimate_minutes(code):
    pos = {"X": 0.0, "Y": 0.0, "Z": 50.0}
    mode, feed, seconds = "G0", 100.0, 0.0
    cycle = None  # (Z, R) while G81 is active
    for l in code.splitlines():
        l = re.sub(r"\(.*?\)", "", l).upper()
        if "M6" in l:
            seconds += TOOL_CHANGE_S
        for g in re.findall(r"G(\d+)", l):
            g = int(g)
            if g in (0, 1, 2, 3):
                mode = f"G{g}"
            if g == 81:
                cycle = True
            if g == 80:
                cycle = None
        m = re.search(r"F(\d+\.?\d*)", l)
        if m:
            feed = float(m.group(1))
        new = dict(pos)
        for a in "XYZ":
            m = re.search(rf"{a}(-?\d+\.?\d*)", l)
            if m:
                new[a] = float(m.group(1))
        if cycle:
            zm, rm = re.search(r"Z(-?\d+\.?\d*)", l), re.search(r"R(-?\d+\.?\d*)", l)
            if zm and rm:
                cycle = (float(zm.group(1)), float(rm.group(1)))
            if isinstance(cycle, tuple) and (new["X"] != pos["X"] or new["Y"] != pos["Y"] or "G81" in l):
                z, r = cycle
                seconds += math.dist((pos["X"], pos["Y"]), (new["X"], new["Y"])) / RAPID_MM_MIN * 60
                seconds += (r - z) / feed * 60 + (r - z) / RAPID_MM_MIN * 60
            pos.update(X=new["X"], Y=new["Y"])
            continue
        dist = math.dist(tuple(pos.values()), tuple(new.values()))
        if dist:
            seconds += dist / (RAPID_MM_MIN if mode == "G0" else feed) * 60
        pos = new
    return round(seconds / 60, 2)


# ---------------------------------------------------------------------------
# 4. JOB SCHEDULER
# ---------------------------------------------------------------------------
def schedule_jobs(jobs=None, machines=None):
    """Longest job first -> machine where it finishes earliest and the part fits."""
    jobs = JOBS if jobs is None else jobs
    machines = MACHINES if machines is None else machines
    free_at = {m["name"]: m["available_min"] for m in machines}
    plan, no_fit = [], []
    def duration(j):
        return j["setup_min"] + j["qty"] * j["cycle_min"]
    for j in sorted(jobs, key=duration, reverse=True):
        fits = [m for m in machines if m["type"] == j["type"]
                and j["size_x"] <= m["x"] and j["size_y"] <= max(m["y"], 1)]
        if not fits:
            no_fit.append(j["name"])
            continue
        m = min(fits, key=lambda m: free_at[m["name"]] + duration(j))
        start = free_at[m["name"]]
        free_at[m["name"]] = start + duration(j)
        plan.append({"job": j["name"], "machine": m["name"], "qty": j["qty"],
                     "start_min": round(start), "end_min": round(free_at[m["name"]]),
                     "program": j.get("program", "")})
    plan.sort(key=lambda s: (s["machine"], s["start_min"]))
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    with open(os.path.join(OUTPUT_DIR, "schedule.csv"), "w", encoding="utf-8") as f:
        f.write("machine;job;qty;start_min;end_min;program\n")
        for s in plan:
            f.write(f"{s['machine']};{s['job']};{s['qty']};{s['start_min']};{s['end_min']};{s['program']}\n")
    return {"plan": plan, "no_suitable_machine": no_fit,
            "machines_free_at_min": {k: round(v) for k, v in free_at.items()}}


# ---------------------------------------------------------------------------
# AGENT TOOLS
# ---------------------------------------------------------------------------
_next_no = [1000]

def create_program(generator, name, params, machine=None):
    if generator not in GENERATORS:
        return {"error": f"Unknown generator. Options: {list(GENERATORS)}"}
    _next_no[0] += 1
    try:
        code = GENERATORS[generator](_next_no[0], name, **params)
    except TypeError as e:
        return {"error": f"Invalid parameters: {e}"}
    m = next((x for x in MACHINES if x["name"] == machine), None)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    path = os.path.join(OUTPUT_DIR, f"O{_next_no[0]}_{re.sub(r'[^A-Za-z0-9_-]', '_', name)}.nc")
    with open(path, "w", encoding="utf-8") as f:
        f.write(code)
    return {"file": path, "cycle_min": estimate_minutes(code),
            "check": check(code, m) or ["OK"], "lines": code.count("\n") + 1}


def add_job(name, qty, cycle_min, type="mill", setup_min=30, size_x=0, size_y=0, program=""):
    JOBS.append(dict(name=name, qty=int(qty), cycle_min=float(cycle_min), type=type,
                     setup_min=float(setup_min), size_x=float(size_x), size_y=float(size_y), program=program))
    return {"added": name, "jobs_in_queue": len(JOBS)}


def list_machines():
    return MACHINES


TOOLS = [
    {"name": "create_program",
     "description": "Creates a Fanuc G-code program with a generator, saves the .nc file, returns cycle time and check results. "
                    "Generators and params: "
                    "face_mill(length_x, width_y, depth, tool, cutter_dia, stepover_pct, rpm, feed); "
                    "bolt_circle(pcd, holes, depth, tool, center_x, center_y, start_angle, rpm, feed); "
                    "outside_contour(length_x, width_y, depth, tool, step_down, rpm, feed). Dimensions mm, feeds mm/min.",
     "input_schema": {"type": "object", "properties": {
         "generator": {"type": "string", "enum": list(GENERATORS)},
         "name": {"type": "string"},
         "params": {"type": "object"},
         "machine": {"type": "string", "description": "Machine name for limit checks (optional)"}},
         "required": ["generator", "name", "params"]}},
    {"name": "add_job",
     "description": "Adds a job to the queue. cycle_min = machining time per part (use the create_program result).",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"}, "qty": {"type": "integer"}, "cycle_min": {"type": "number"},
         "type": {"type": "string", "enum": ["mill", "lathe"]}, "setup_min": {"type": "number"},
         "size_x": {"type": "number"}, "size_y": {"type": "number"}, "program": {"type": "string"}},
         "required": ["name", "qty", "cycle_min"]}},
    {"name": "schedule_jobs", "description": "Assigns queued jobs to machines and saves schedule.csv.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "list_machines", "description": "Shows machines, travels and availability.",
     "input_schema": {"type": "object", "properties": {}}},
]
ACTIONS = {"create_program": create_program, "add_job": add_job,
           "schedule_jobs": lambda: schedule_jobs(), "list_machines": list_machines}

SYSTEM_PROMPT = (
    "You are a machine shop production agent. Turn requests into Fanuc programs and a machine job queue using the tools. "
    "Ask briefly for missing dimensions; do not guess them. Use sensible cutting data if none is given and say what you used. "
    "After creating a program, queue the job with its cycle time and schedule if the user gave a quantity. "
    "Always report check findings. Reply briefly, in the user's language."
)


# ---------------------------------------------------------------------------
# 5. AI AGENT
# ---------------------------------------------------------------------------
def agent():
    try:
        import anthropic
    except ImportError:
        sys.exit("Install first: pip install anthropic")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("Set ANTHROPIC_API_KEY (or run --demo).")
    client = anthropic.Anthropic()
    messages = []
    print("Agent ready. Example: 'Make 20 flanges: 8 holes PCD 120, depth 15, part 160x160'. 'q' quits.\n")
    while True:
        text = input("> ").strip()
        if text.lower() in ("q", "quit", "exit"):
            break
        messages.append({"role": "user", "content": text})
        while True:
            resp = client.messages.create(model=MODEL, max_tokens=2000, system=SYSTEM_PROMPT,
                                          tools=TOOLS, messages=messages)
            messages.append({"role": "assistant", "content": resp.content})
            for b in resp.content:
                if b.type == "text" and b.text.strip():
                    print(b.text)
            if resp.stop_reason != "tool_use":
                break
            results = []
            for b in resp.content:
                if b.type == "tool_use":
                    print(f"  [{b.name}]")
                    try:
                        out = ACTIONS[b.name](**b.input)
                    except Exception as e:
                        out = {"error": str(e)}
                    results.append({"type": "tool_result", "tool_use_id": b.id,
                                    "content": json.dumps(out, ensure_ascii=False)})
            messages.append({"role": "user", "content": results})


# ---------------------------------------------------------------------------
# 6. INTAKE: image recognition + folder watcher (fully automated)
# ---------------------------------------------------------------------------
# A drawing (PDF/image) or a ready JSON file is dropped into "incoming/".
#   -> Claude reads the drawing and returns structured part data
#   -> programs are generated and checked -> job queued -> schedule updated
# Uncertain or failing parts go to "needs_review/" for a human.
# With JSON input any other system (ERP, quoting tool, CAD export) can act as
# the intake: same structure as PART_SCHEMA.
INCOMING, PROCESSED, NEEDS_REVIEW = "incoming", "processed", "needs_review"
FILE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
              ".webp": "image/webp", ".pdf": "application/pdf", ".json": "json"}
WATCH_INTERVAL_S = 10

PART_SCHEMA = {"type": "object", "properties": {
    "name": {"type": "string", "description": "Part name or drawing number"},
    "qty": {"type": "integer", "description": "Quantity from the title block / order"},
    "material": {"type": "string"},
    "size_x": {"type": "number", "description": "Blank length mm"},
    "size_y": {"type": "number", "description": "Blank width mm"},
    "features": {"type": "array", "items": {"type": "object", "properties": {
        "generator": {"type": "string", "enum": list(GENERATORS)},
        "params": {"type": "object", "description": "Generator parameters, dimensions in mm"}},
        "required": ["generator", "params"]}},
    "uncertainties": {"type": "array", "items": {"type": "string"},
                      "description": "Unclear dimensions and features the generators don't support. Empty if all clear."}},
    "required": ["name", "qty", "size_x", "size_y", "features", "uncertainties"]}

RECOGNITION_PROMPT = (
    "Read this machining drawing. Return the part name, quantity, material, blank size and the machined "
    "features as generators: face_mill(length_x, width_y, depth), "
    "bolt_circle(pcd, holes, depth, center_x, center_y), outside_contour(length_x, width_y, depth). "
    "Origin is the front-left corner of the part, Z0 is the top surface. All dimensions in millimetres. "
    "Do not guess: list unclear dimensions, a missing quantity and features the generators can't make "
    "(threads, tolerances tighter than 0.02, 3D surfaces) under uncertainties."
)


def recognize_drawing(path):
    """Image or PDF -> part data (dict) using Claude vision."""
    import anthropic, base64
    media = FILE_TYPES[os.path.splitext(path)[1].lower()]
    with open(path, "rb") as f:
        data = base64.standard_b64encode(f.read()).decode()
    block = {"type": "document" if media == "application/pdf" else "image",
             "source": {"type": "base64", "media_type": media, "data": data}}
    resp = anthropic.Anthropic().messages.create(
        model=MODEL, max_tokens=2000,
        tools=[{"name": "part_data", "description": "Part data recognized from the drawing",
                "input_schema": PART_SCHEMA}],
        tool_choice={"type": "tool", "name": "part_data"},
        messages=[{"role": "user", "content": [block, {"type": "text", "text": RECOGNITION_PROMPT}]}])
    return next(b.input for b in resp.content if b.type == "tool_use")


def _move(path, target, part=None):
    os.makedirs(target, exist_ok=True)
    new = os.path.join(target, os.path.basename(path))
    os.replace(path, new)
    if part is not None and not path.endswith(".json"):
        with open(new + ".recognized.json", "w", encoding="utf-8") as f:
            json.dump(part, f, ensure_ascii=False, indent=2)
    return new


def process_drawing(path):
    """Runs one incoming file through the whole pipeline. Returns its status."""
    if path.endswith(".json"):
        with open(path, encoding="utf-8") as f:
            part = json.load(f)
    else:
        part = recognize_drawing(path)
    name = part.get("name", os.path.basename(path))
    issues = list(part.get("uncertainties") or [])
    if not part.get("features"):
        issues.append("No recognized features")
    programs, cycle = [], 0.0
    if not issues:
        for feat in part["features"]:
            r = create_program(feat["generator"], f"{name}_{feat['generator']}", feat["params"])
            if "error" in r:
                issues.append(r["error"])
                continue
            programs.append(r["file"])
            cycle += r["cycle_min"]
            issues += [h for h in r["check"] if h != "OK"]
    if issues:
        _move(path, NEEDS_REVIEW, part)
        return {"part": name, "status": "NEEDS_REVIEW", "issues": issues, "programs": programs}
    add_job(name, part["qty"], round(cycle, 2), "mill", 30 + 10 * (len(programs) - 1),
            part["size_x"], part["size_y"], ",".join(programs))
    _move(path, PROCESSED, part)
    return {"part": name, "status": "QUEUED", "qty": part["qty"], "cycle_min": round(cycle, 2), "programs": programs}


def watch(once=False):
    """Watches the incoming/ folder and processes new files automatically."""
    import time
    os.makedirs(INCOMING, exist_ok=True)
    print(f"Watching ./{INCOMING}/ (Ctrl+C to stop)")
    while True:
        new = [os.path.join(INCOMING, n) for n in sorted(os.listdir(INCOMING))
               if os.path.splitext(n)[1].lower() in FILE_TYPES]
        for path in new:
            try:
                r = process_drawing(path)
            except Exception as e:
                r = {"part": path, "status": "ERROR", "issues": [str(e)]}
                _move(path, NEEDS_REVIEW)
            print(f"[{datetime.now():%H:%M:%S}] {r['part']}: {r['status']}"
                  + (f" - {'; '.join(r['issues'])}" if r.get("issues") else f" ({r['qty']} pcs, {r['cycle_min']} min/pc)"))
        if new and JOBS:
            s = schedule_jobs()
            for p in s["plan"]:
                print(f"    {p['machine']:14} {p['job']:18} {p['qty']:3} pcs  {p['start_min']}-{p['end_min']} min")
        if once:
            break
        time.sleep(WATCH_INTERVAL_S)


TOOLS.append({"name": "process_drawing",
              "description": "Runs a drawing (PDF/image/JSON path) through the full pipeline: recognition, programs, queue.",
              "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}})
ACTIONS["process_drawing"] = process_drawing


# ---------------------------------------------------------------------------
# DEMOS (no API key needed)
# ---------------------------------------------------------------------------
def demo_intake():
    """Simulates the intake with two JSON inputs."""
    os.makedirs(INCOMING, exist_ok=True)
    samples = {
        "flange_DN100.json": {"name": "Flange_DN100", "qty": 25, "material": "S355", "size_x": 160, "size_y": 160,
                              "features": [{"generator": "face_mill", "params": {"length_x": 160, "width_y": 160, "depth": 1}},
                                           {"generator": "bolt_circle", "params": {"pcd": 120, "holes": 8, "depth": 15,
                                                                                   "center_x": 80, "center_y": 80}}],
                              "uncertainties": []},
        "bracket_K7.json": {"name": "Bracket_K7", "qty": 40, "material": "AW-6082", "size_x": 120, "size_y": 80,
                            "features": [{"generator": "outside_contour", "params": {"length_x": 120, "width_y": 80, "depth": 12}}],
                            "uncertainties": ["M8 thread (2 pcs) not supported by generators"]},
    }
    for fname, content in samples.items():
        with open(os.path.join(INCOMING, fname), "w", encoding="utf-8") as f:
            json.dump(content, f, ensure_ascii=False, indent=2)
    watch(once=True)


def demo():
    print("== Programs ==")
    parts = [
        ("Flange_holes", "bolt_circle", {"pcd": 120, "holes": 8, "depth": 15}, 25, 160, 160),
        ("Base_plate_face", "face_mill", {"length_x": 400, "width_y": 250, "depth": 1}, 10, 400, 250),
        ("Bracket_contour", "outside_contour", {"length_x": 120, "width_y": 80, "depth": 12}, 60, 120, 80),
        ("Large_frame_face", "face_mill", {"length_x": 900, "width_y": 450, "depth": 2}, 4, 900, 450),
    ]
    for name, gen, params, qty, x, y in parts:
        r = create_program(gen, name, params, machine="Fanuc-VMC-1")
        print(f"{name:18} {r['cycle_min']:6.2f} min  {r['file']}  check: {', '.join(r['check'])}")
        add_job(name, qty, r["cycle_min"], "mill", 30, x, y, r["file"])
    print("\n== Schedule ==")
    s = schedule_jobs()
    for p in s["plan"]:
        print(f"{p['machine']:14} {p['job']:18} {p['qty']:3} pcs  {p['start_min']:5}-{p['end_min']:5} min")
    print("Machines free at:", s["machines_free_at_min"], "| No suitable machine:", s["no_suitable_machine"] or "-")
    print(f"\nFiles in ./{OUTPUT_DIR}/")


if __name__ == "__main__":
    if "--demo" in sys.argv:
        demo()
    elif "--demo-intake" in sys.argv:
        demo_intake()
    elif "--watch" in sys.argv:
        watch()
    elif "--drawing" in sys.argv:
        print(json.dumps(process_drawing(sys.argv[sys.argv.index("--drawing") + 1]), ensure_ascii=False, indent=2))
    else:
        agent()

# cnc-autopilot

From drawing to scheduled Fanuc program in one Python file.

Drop a drawing (PDF or image) into a folder. Claude reads the dimensions and features, the script generates and checks Fanuc G-code, estimates cycle time and assigns the job to the machine that can finish it first. Anything unclear goes to a human for review.

```
incoming/ → image recognition → G-code generators → checker → cycle time → job queue → machines
                                      ↓ uncertain
                                 needs_review/
```

## What's inside

| Part | What it does |
|---|---|
| G-code generators | Face milling, bolt circle drilling (G81), outside contour with cutter compensation (G41) |
| Checker | Missing G43/M30, feed before spindle start, rpm and travel limits per machine |
| Cycle time | Estimated directly from the G-code (rapids, feeds, drilling cycles, tool changes) |
| Scheduler | Longest job first, to the capable machine that finishes earliest → `schedule.csv` |
| Agent | Claude with the above as tools, driven by plain-language requests |
| Intake | Watches `incoming/`, reads drawings with Claude vision, or takes JSON from any other system |

## Quick start

```bash
python cnc_autopilot.py --demo           # generators + scheduling, no API key
python cnc_autopilot.py --demo-intake    # automated pipeline with sample JSON, no API key

pip install anthropic
export ANTHROPIC_API_KEY=...
python cnc_autopilot.py --drawing part.pdf   # one drawing through the pipeline
python cnc_autopilot.py --watch              # watch incoming/ continuously
python cnc_autopilot.py                      # agent chat
```

Edit the `MACHINES` list at the top of the file to match your shop.

## JSON intake

Any system (ERP, quoting tool, CAD export) can feed the pipeline by dropping a JSON file into `incoming/`:

```json
{
  "name": "Flange_DN100", "qty": 25, "material": "S355", "size_x": 160, "size_y": 160,
  "features": [
    {"generator": "face_mill", "params": {"length_x": 160, "width_y": 160, "depth": 1}},
    {"generator": "bolt_circle", "params": {"pcd": 120, "holes": 8, "depth": 15, "center_x": 80, "center_y": 80}}
  ],
  "uncertainties": []
}
```

## ⚠️ Safety

Generated G-code is a draft. Always simulate and verify programs before running them on a machine. Validate the image recognition against your own drawings before enabling `--watch`.

## License

MIT

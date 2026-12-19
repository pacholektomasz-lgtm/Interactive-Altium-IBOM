# Interactive Altium IBOM

Generate a single-file **interactive HTML BOM** straight from an Altium Designer `.PcbDoc` – no Pick & Place export, no extra Python packages.

![Interactive BOM generated from an Altium project](docs/screenshot.png)

Hover or click a BOM line and every part with that value lights up on the board; click one designator and that exact part is marked in red. Click a part on the board and its BOM line is selected. Handy for hand assembly and for reviewing a layout.

## Features

- Reads the binary `.PcbDoc` directly: component positions, rotation, side, pads, silkscreen, copper tracks, board outline, Comment (value) and description
- Board view: top, bottom (mirrored) or both; zoom with the mouse wheel, pan by dragging
- **Grouped** BOM (one line per value + footprint) or **Individual** list (one line per part)
- Highlight all parts of the same value (orange) and the selected part (red); optional circles around small parts
- **Variants** from the `.PrjPcb` (`[ProjectVariantN]`): Not Fitted → DNP (crossed out), Alternate Part / changed Comment → new value
- Multi-channel designs: uses the real PCB designators (e.g. `C1_U_PS2`)
- **Placed** checkboxes (per part, saved in the browser), filter for placed / DNP parts, search
- **Export** of an English assembly report: printable HTML (Placed / Not placed / DNP with progress) and CSV
- UI in **English / Polish**, **light / dark** theme
- Keyboard: `↑`/`↓` previous/next line, `Space` toggle placed, `Esc` clear selection, `0` fit view

## Requirements

Python 3.7+ (standard library only). Binary `.PcbDoc` files (the default in Altium Designer).

## Usage

```
python altium_ibom.py path/to/Board.PcbDoc
```

| Option | Meaning |
| --- | --- |
| `pcbdoc` | `.PcbDoc` file; if omitted, the first `*.PcbDoc` next to the script is used |
| `-o, --output` | output HTML (default: `<pcb folder>/BOM/<project>_ibom.html`) |
| `-p, --prj` | `.PrjPcb` with variants (default: first `*.PrjPcb` next to the `.PcbDoc`) |
| `-t, --title` | page title (default: project name) |

Open the generated HTML file in any modern browser. It is fully self-contained and works offline.

## Notes

- BOM lines are grouped by Comment + footprint.
- The highlight shape is the part's pads and silkscreen bounding box.
- Placed status is stored in the browser's local storage for that HTML file, so export the report from the same browser you used.
- The `.PcbDoc` format is undocumented; the parser was built from public reverse-engineering work (e.g. the KiCad Altium importer). If a file does not parse, please open an issue.

## License

Copyright 2026 Tomasz Pacholek

Licensed under the [Apache License, Version 2.0](LICENSE). See [NOTICE](NOTICE).

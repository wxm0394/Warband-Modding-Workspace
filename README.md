# Warband Modding Workspace

A modular desktop workspace for *Mount & Blade: Warband* module development (Windows & Linux), combining a visual overworld map & party editor, troop equipment & upgrade tree visualizer, item stats editor, 2D/3D scene editor with `.sco`/BRF inspection, localization manager, and build/launch runner.

Compatible with Native and community modules (e.g., 1257 AD, 1815, Custom/Naval mods).

## Modules & Features

- **Project Launcher (`apps/mod_launcher`)**: Auto-detects Module System (`module_*.py`) vs. compiled TXT (`*.txt`) mode, Git status, and Warband paths.
- **Map & Party Editor (`apps/map_editor`)**:
  - Direct parsing and rendering of `map.txt` meshes across all 16 engine terrain types (`header_terrain_types.py`).
  - Interactive party positioning, bridge heading rotation, faction/icon editing (including 64-bit `scripts.txt` tag sync), terrain brush, topology flood fill, picker, mesh subdivision, undo/redo, and map/CSV export.
- **Troop Equipment & Troop Tree Workbench (`apps/troop_equipment_editor`)**:
  - AST-based in-place editing of `module_troops.py` equipment lists and `upgrade`/`upgrade2` paths (preserving formatting, UTF-8 names, and `(itm_*, imod_*)` modifiers) with diff preview and atomic transactional backups.
  - Interactive troop upgrade tree visualizer (`TroopTreeView`) with role inference and 5 structural validations (cycle detection, broken targets, level inversions, dead ends, faction mismatches).
  - Cross-reference validation for missing item references and weapon/ammo mismatches.
- **Item Stats Editor (`apps/item_stats_editor`)**:
  - Full Warband item bitmask & 8-bit damage codec (`thrust`/`swing` cut/pierce/blunt, weapon length, speed, weight, armor, difficulty, abundance, flags/capabilities).
  - Lossless AST write-back to `module_items.py` plus compiled `item_kinds1.txt` read support and anomaly/overflow validation.
- **Scene Editor 2D/3D (`apps/scene_editor` & `core/scene_editor`)**:
  - Native binary `.sco` (v0–v4) reader/writer preserving AI-Mesh and Ground Paint blocks losslessly with atomic backup & concurrency protection.
  - Read-only BRF indexer (`module.ini` -> `Resource/*.brf` + `Textures/*.dds`) with on-demand lazy geometry/collision loading (`manifold`, `face`, `sphere`, `capsule`) and `SceneValidator` (floating/sunk grounding, AI-Mesh coverage, missing BRF/collision checks).
  - 2D top-down editable canvas (drag/rotate/scale/ground-snap props & Entry Points) paired with a dual-backend 3D viewport: GPU `QOpenGLWidget` when `PyOpenGL` is available, and an automatic **zero-dependency pure-PyQt5 software 3D rasterizer** fallback (terrain, BRF gray models, collision wireframes, AI-Mesh, WASD/QE navigation) requiring no extra OpenGL packages.
- **Localization Center & Build Runner (`core/`)**:
  - Import/export Warband `languages/<lang>/*.csv` (`id|translation`) files.
  - One-click Module System compilation and game launch.

## Installation & Usage

### Standalone Executable (No Python Required)
Download the prebuilt single-file binary for Windows or Linux from the [Releases](https://github.com/wxm0394/Warband-Modding-Workspace/releases) page and run `WarbandModdingWorkspace`.

### One-Click Launch on Linux / macOS
```bash
./launch.sh
```
`launch.sh` automatically uses an existing `.venv` or system `PyQt5` (with built-in pure-PyQt5 3D software rendering — no `PyOpenGL` required), or initializes `.venv` from `requirements.txt` on first run.

### Running from Source
Requires Python 3.10+ and PyQt5 (`PyOpenGL` is optional for GPU 3D acceleration):

```bash
pip install -r requirements.txt
python3 workspace.py
```

### Running Tests & Building Locally

```bash
pip install pytest PyQt5 PyOpenGL pyinstaller
python3 -m pytest -v tests/regression/test_shared_core.py
QT_QPA_PLATFORM=offscreen python3 -m pytest -v tests/regression/test_map_party_icons.py tests/regression/test_workbenches_gui.py
pyinstaller workspace.spec
```

## Map Editor Shortcuts

| Action | Shortcut |
|---|---|
| Pan | Right-click drag |
| Zoom | Scroll wheel |
| Save (`map.txt` & `parties.txt`) | `Ctrl + S` |
| Undo | `Ctrl + Z` |
| Redo | `Ctrl + Y` |
| Export Image | `Ctrl + Shift + E` |
| Reset View | `Ctrl + 0` / Reset button |

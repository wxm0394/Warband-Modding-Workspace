# Warband Modding Workspace

A modular desktop workspace for *Mount & Blade: Warband* module development (Windows & Linux), combining a visual overworld map & party editor, troop equipment & upgrade tree visualizer, item stats editor, 2D/3D scene editor with `.sco`/BRF inspection & cross-Mod migration, localization manager, and build/launch runner.

Compatible with Native and community modules (e.g., 1257 AD, 1815, Custom/Naval mods).

## Modules & Features

- **Project Launcher (`apps/mod_launcher`)**: Auto-detects Module System (`module_*.py`) vs. compiled TXT (`*.txt`) mode, Git status, and Warband paths (Windows & Linux).
- **Map & Party Editor (`apps/map_editor` & `core/map_geometry`)**:
  - Direct parsing and rendering of `map.txt` meshes across all 16 engine terrain types (`header_terrain_types.py`).
  - Interactive party positioning, bridge heading rotation, faction/icon editing (including 64-bit `scripts.txt` tag sync), terrain brush, topology flood fill, picker, shoreline relaxation, red-green adaptive mesh subdivision (zero T-junctions), undo/redo, and map/CSV export.
- **Troop Equipment & Troop Tree Workbench (`apps/troop_equipment_editor`)**:
  - AST-based in-place editing of `module_troops.py` equipment lists and `upgrade`/`upgrade2` paths (preserving formatting, UTF-8/legacy encodings, and `(itm_*, imod_*)` modifiers) with diff preview and atomic transactional backups.
  - Interactive troop upgrade tree visualizer (`TroopTreeView`) with role inference and 5 structural validations (cycle detection, broken targets, level inversions, dead ends, faction mismatches).
  - Cross-reference validation for missing item references and weapon/ammo mismatches.
- **Item Stats Editor (`apps/item_stats_editor`)**:
  - Full Warband item bitmask & 8-bit damage codec (`thrust`/`swing` cut/pierce/blunt, weapon length, speed, weight, armor, difficulty, abundance, flags/capabilities).
  - Lossless AST write-back to `module_items.py` plus compiled `item_kinds1.txt` read support and anomaly/overflow validation.
- **Scene Editor 2D/3D (`apps/scene_editor` & `core/scene_editor`)**:
  - Native binary `.sco` (v0–v4) reader/writer preserving AI-Mesh and Ground Paint blocks losslessly with atomic backup, `fsync`, changelog logging & concurrency protection.
  - 192-bit Warband `terrain_code` parser/encoder + deterministic A+B terrain elevation preview, `.sco` health inspection/repair (`ScoHeal`), and cross-Mod scene asset reindexing & migration (`ScoReindex`).
  - Read-only BRF indexer (`module.ini` -> `Resource/*.brf` + `Textures/*.dds`) with on-demand lazy geometry/collision loading (`manifold`, `face`, `sphere`, `capsule`) and `SceneValidator` (floating/sunk grounding, AI-Mesh coverage, missing BRF/collision checks).
  - 2D top-down editable canvas (drag/rotate/scale/ground-snap props & Entry Points) paired with a dual-backend 3D viewport: GPU `QOpenGLWidget` when `PyOpenGL` is available, and an automatic **zero-dependency pure-PyQt5 software 3D rasterizer** fallback (terrain, BRF gray models, collision wireframes, AI-Mesh, WASD/QE navigation).
- **Localization Center & Build Runner (`core/`)**:
  - Import/export Warband `languages/<lang>/*.csv` (`id|translation`) files.
  - One-click Module System compilation and game launch.

## Installation & Usage

### One-Click Launch on Linux / macOS
```bash
./launch.sh
```
`launch.sh` automatically uses an existing `.venv` or system `PyQt5` (with built-in pure-PyQt5 3D software rendering — no `PyOpenGL` required), or initializes `.venv` from `requirements.txt` on first run.

### Running from Source (Windows / Linux / macOS)
Requires Python 3.10+ and `PyQt5` (`PyOpenGL` is optional for GPU 3D acceleration):

```bash
pip install -r requirements.txt
# Optional: enable GPU QOpenGLWidget acceleration
pip install PyOpenGL>=3.1.6

python3 workspace.py
```

> **Linux GPU driver fallback:** GPU hardware acceleration is enabled by default. If you experience OpenGL/DRM driver crashes on Linux (e.g. certain NVIDIA/Wayland setups), opt into software OpenGL via:
> ```bash
> WARBAND_FORCE_SOFTWARE_GL=1 python3 workspace.py
> # or: python3 workspace.py --software-gl
> ```

### Standalone Executable (Releases)
- Download the prebuilt single-file `WarbandModdingWorkspace` (Linux) or `WarbandModdingWorkspace.exe` (Windows) binary from the latest `v2.x` entry on the [Releases](https://github.com/wxm0394/Warband-Modding-Workspace/releases) page.
- Note: the legacy `v1.0.0` release contains the older standalone `WarbandMapEditor` binary prior to the multi-workbench workspace refactor.

### Running Tests & Building Locally

```bash
pip install -r requirements.txt PyOpenGL>=3.1.6 pytest pyinstaller
QT_QPA_PLATFORM=offscreen python3 -m pytest -v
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

## License

Licensed under the [MIT License](LICENSE).

# Warband Modding Workspace

A modular desktop workspace for *Mount & Blade: Warband* module development, combining a visual overworld map & party editor, a Module System / compiled TXT troop & equipment workbench, localization manager, and build/launch runner.

Compatible with Native and community modules (e.g., 1257 AD, 1815, Custom/Naval mods).

## Modules & Features

- **Project Launcher (`apps/mod_launcher`)**: Auto-detects Module System (`module_*.py`) vs. compiled TXT (`*.txt`) mode, Git status, and Warband paths.
- **Map & Party Editor (`apps/map_editor`)**:
  - Direct parsing and rendering of `map.txt` meshes across all 16 engine terrain types (`header_terrain_types.py`).
  - Interactive party positioning, bridge heading rotation, faction/icon editing (including 64-bit `scripts.txt` tag sync), terrain brush, topology flood fill, picker, mesh subdivision, undo/redo, and map/CSV export.
- **Troop & Equipment Workbench (`apps/troop_equipment_editor`)**:
  - AST-based in-place editing of `module_troops.py` equipment lists (preserving formatting, UTF-8 names, and `(itm_*, imod_*)` modifiers) with diff preview and atomic transactional backups.
  - Cross-reference validation for missing item references and weapon/ammo mismatches.
- **Localization Center & Build Runner (`core/`)**:
  - Import/export Warband `languages/<lang>/*.csv` (`id|translation`) files.
  - One-click Module System compilation and game launch.

## Installation & Usage

### Standalone Executable (No Python Required)
Download the prebuilt single-file binary for Windows or Linux from the [Releases](https://github.com/wxm0394/Warband-Modding-Workspace/releases) page and run `WarbandModdingWorkspace`.

### Running from Source
Requires Python 3.10+ and PyQt5:

```bash
pip install PyQt5
python3 workspace.py
```

### Running Tests & Building Locally

```bash
pip install pytest PyQt5 pyinstaller
pytest -v tests/regression/test_shared_core.py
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

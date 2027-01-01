# -*- mode: python ; coding: utf-8 -*-

try:
    from PyInstaller.utils.hooks import collect_submodules
    _opengl_hiddenimports = collect_submodules('OpenGL')
except Exception:
    _opengl_hiddenimports = [
        'OpenGL',
        'OpenGL.GL',
        'OpenGL.GLU',
        'OpenGL.platform',
        'OpenGL.platform.glx',
        'OpenGL.platform.egl',
        'OpenGL.platform.win32',
        'OpenGL.arrays',
        'OpenGL.arrays.ctypesarrays',
        'OpenGL.arrays.lists',
        'OpenGL.arrays.numbers',
        'OpenGL.arrays.strings',
        'OpenGL.arrays.nones',
        'OpenGL.raw.GL',
        'OpenGL.raw.GLU',
    ]

block_cipher = None

# Exclude unused heavy PyQt5 modules and standard libraries to minimize bundle size
excludes = [
    'PyQt5.QtWebEngine', 'PyQt5.QtWebEngineWidgets', 'PyQt5.QtWebEngineCore',
    'PyQt5.Qt3DCore', 'PyQt5.Qt3DRender', 'PyQt5.Qt3DInput',
    'PyQt5.QtQuick', 'PyQt5.QtQml', 'PyQt5.QtDesigner', 'PyQt5.QtSql',
    'PyQt5.QtNetwork', 'PyQt5.QtTest', 'PyQt5.QtSensors', 'PyQt5.QtSerialPort',
    'PyQt5.QtLocation', 'PyQt5.QtPositioning', 'PyQt5.QtMultimedia',
    'tkinter', 'unittest', 'pydoc',
]

hiddenimports = [
    'core',
    'core.context',
    'core.data_models.models',
    'core.backup_diff.transaction',
    'core.build_runner.runner',
    'core.compiled_txt_parser.txt_parser',
    'core.compiled_txt_parser.scripts_patcher',
    'core.localization.manager',
    'core.map_geometry',
    'core.map_geometry.shoreline',
    'core.map_geometry.subdivide',
    'core.module_source_parser.parser',
    'core.module_source_parser.item_codec',
    'core.module_source_parser.writer',
    'core.validation.cross_validator',
    'core.validation.troop_tree',
    'core.scene_editor.sco_parser',
    'core.scene_editor.brf_indexer',
    'core.scene_editor.brf_geometry',
    'core.scene_editor.scene_3d_data',
    'core.scene_editor.terrain_code',
    'core.scene_editor.sco_heal',
    'core.scene_editor.sco_reindex',
    'core.validation.scene_validator',
    'apps.mod_launcher.workspace_window',
    'apps.map_editor.map_editor',
    'apps.troop_equipment_editor.workbench',
    'apps.troop_equipment_editor.troop_tree_view',
    'apps.item_stats_editor.workbench',
    'apps.scene_editor.workbench',
    'apps.scene_editor.viewport_3d',
] + _opengl_hiddenimports

a = Analysis(
    ['workspace.py'],
    pathex=['.'],
    binaries=[],
    datas=[],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='WarbandModdingWorkspace',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

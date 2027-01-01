import struct
import sys
import tempfile
import unittest
from pathlib import Path

from PyQt5.QtWidgets import QApplication

from core.context import ProjectContext
from core.data_models.models import Troop, TroopUpgradeDecl
from core.scene_editor.sco_parser import (
    ScoFile,
    ScoMissionObject,
    serialize_sco_bytes,
)
from apps.troop_equipment_editor.troop_tree_view import TroopTreeView
from apps.item_stats_editor.workbench import ItemStatsWorkbench
from apps.scene_editor.workbench import SceneEditorWorkbench
from apps.scene_editor.viewport_3d import _SceneSoftwareCanvas

app = QApplication.instance() or QApplication(sys.argv)


def _pack_len_str(s: str) -> bytes:
    b = s.encode("ascii")
    return struct.pack("<I", len(b)) + b


def _make_minimal_brf(mesh_name: str, body_name: str) -> bytes:
    out = bytearray()
    out += _pack_len_str("rfver ")
    out += struct.pack("<i", 1)

    # mesh section
    out += _pack_len_str("mesh")
    out += struct.pack("<i", 1)
    out += _pack_len_str(mesh_name)
    out += struct.pack("<I", 0)
    out += _pack_len_str("mat_stone")
    out += struct.pack("<i", 4)
    for px, py, pz in [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 2.0, 0.0), (0.0, 0.0, 3.0)]:
        out += struct.pack("<3f", px, py, pz)
    out += struct.pack("<i", 0)  # num_skin
    out += struct.pack("<i", 0)  # num_frames
    out += struct.pack("<i", 4)  # num_verts (stride 28)
    for vi in range(4):
        out += struct.pack("<iI3f2f", vi, 0xFFFFFFFF, 0.0, 0.0, 1.0, 0.0, 0.0)
    out += struct.pack("<i", 2)  # num_faces
    out += struct.pack("<3i", 0, 1, 2)
    out += struct.pack("<3i", 0, 1, 3)

    # body section
    out += _pack_len_str("body")
    out += struct.pack("<i", 1)
    out += _pack_len_str(body_name)
    out += _pack_len_str("sphere")
    out += struct.pack("<4fi", 1.5, 0.0, 0.0, 1.0, 0)

    out += _pack_len_str("end")
    return bytes(out)


class TestWorkbenchesGui(unittest.TestCase):
    def test_troop_tree_view_renders_nodes(self):
        troops = [
            Troop(
                id="trp_recruit",
                name_singular="Swadian Recruit",
                name_plural="Swadian Recruits",
                equipment=[],
                faction_id="fac_kingdom_1",
                level=4,
                upgrade_troop_1="trp_militia",
            ),
            Troop(
                id="trp_militia",
                name_singular="Swadian Militia",
                name_plural="Swadian Militia",
                equipment=[],
                faction_id="fac_kingdom_1",
                level=9,
            ),
        ]
        decls = [TroopUpgradeDecl(base_id="trp_recruit", target1_id="trp_militia")]

        view = TroopTreeView()
        view.set_data(troops, upgrade_decls=decls)
        self.assertGreaterEqual(len(view.scene.items()), 2)
        pix = view.grab()
        self.assertFalse(pix.isNull())
        view.close()

    def test_item_stats_workbench_loads_and_displays_item(self):
        with tempfile.TemporaryDirectory() as td:
            mod_dir = Path(td) / "TestMod"
            src_dir = mod_dir / "Module_system"
            src_dir.mkdir(parents=True)
            (mod_dir / "module.ini").write_text("module_name = TestMod\n", encoding="utf-8")
            (src_dir / "module_troops.py").write_text("troops = []\n", encoding="utf-8")
            (src_dir / "module_items.py").write_text(
                'items = [\n'
                '  ["bastard_sword", "Bastard Sword", [("bastard_sword_a", 0)], '
                'itp_type_two_handed_wpn|itp_merchandise, itc_bastardsword, 520, '
                'weight(2.25)|difficulty(9)|spd_rtng(98)|weapon_length(101)|swing_damage(35, cut)|thrust_damage(26, pierce), '
                'imodbits_sword_high],\n'
                ']\n',
                encoding="utf-8",
            )

            ctx = ProjectContext.auto_detect(mod_dir, source_dir=src_dir)
            wb = ItemStatsWorkbench(ctx=ctx)
            self.assertEqual(wb.table.rowCount(), 1)
            wb.table.selectRow(0)
            self.assertIsNotNone(wb.current_item)
            self.assertEqual(wb.current_item.id, "itm_bastard_sword")
            self.assertEqual(wb.sp_swing_dmg.value(), 35)
            self.assertEqual(wb.sp_thrust_dmg.value(), 26)
            wb.close()

    def test_scene_editor_lazy_brf_loading_and_software_3d_render(self):
        with tempfile.TemporaryDirectory() as td:
            mod_dir = Path(td) / "SceneMod"
            (mod_dir / "Resource").mkdir(parents=True)
            (mod_dir / "SceneObj").mkdir(parents=True)

            (mod_dir / "module.ini").write_text(
                "load_mod_resource = used_props\n"
                "load_mod_resource = unused_heavy\n",
                encoding="utf-8",
            )
            (mod_dir / "Resource" / "used_props.brf").write_bytes(
                _make_minimal_brf("tower_mesh", "bo_tower")
            )
            (mod_dir / "Resource" / "unused_heavy.brf").write_bytes(
                _make_minimal_brf("distant_castle", "bo_distant_castle")
            )
            (mod_dir / "scenes.txt").write_text(
                "scenesfile version 1\n"
                " 1\n"
                "scn_test_arena test_arena 256 none none 0.000000 0.000000 100.000000 100.000000 -100.000000 0x00000000\n"
                "  0\n"
                "  0\n"
                " 0\n",
                encoding="utf-8",
            )
            (mod_dir / "scene_props.txt").write_text(
                "scene_propsfile version 1\n"
                " 1\n"
                "spr_tower 0 0 tower_mesh bo_tower 0\n",
                encoding="utf-8",
            )

            sco = ScoFile(
                version=4,
                has_magic=True,
                objects=[
                    ScoMissionObject(
                        meta_type=0,
                        sub_kind_no=0,
                        origin=(20.0, 25.0, 0.0),
                        id_str="spr_tower",
                    ),
                    ScoMissionObject(
                        meta_type=1,
                        sub_kind_no=0,
                        origin=(10.0, 10.0, 0.0),
                        id_str="",
                    ),
                ],
            )
            (mod_dir / "SceneObj" / "scn_test_arena.sco").write_bytes(serialize_sco_bytes(sco))

            ctx = ProjectContext.auto_detect(mod_dir)
            wb = SceneEditorWorkbench(ctx=ctx)

            # 1. Lazy BRF check: unused_heavy.brf must NOT be eagerly loaded
            self.assertNotIn("unused_heavy.brf", wb._loaded_brf_geom_files)
            self.assertNotIn("distant_castle", wb.brf_meshes)

            # 2. Trigger 3D viewport sync: only used_props.brf should be loaded on demand
            wb._sync_3d_viewport()
            self.assertIn("used_props.brf", wb._loaded_brf_geom_files)
            self.assertNotIn("unused_heavy.brf", wb._loaded_brf_geom_files)
            self.assertIn("tower_mesh", wb.brf_meshes)
            self.assertIn("bo_tower", wb.brf_bodies)

            # 3. Verify pure-PyQt5 software 3D canvas paints cleanly offscreen
            sw = _SceneSoftwareCanvas()
            sw.resize(360, 240)
            sw.set_snapshot(wb.viewport_3d.gl_canvas.snapshot, reset_cam=True)
            pix = sw.grab()
            self.assertFalse(pix.isNull())
            sw.close()
            wb.close()


if __name__ == "__main__":
    unittest.main()

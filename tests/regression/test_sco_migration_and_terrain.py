"""回归测试：Warband 192-bit 地形码、A+B 高程、无损局部写回、材质合并、SCO 体检修复、跨 Mod Reindex 迁移与 GUI 冒烟。"""

import math
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

from PyQt5.QtWidgets import QApplication

from apps.scene_editor.workbench import SceneEditorWorkbench
from core.backup_diff.transaction import ConcurrencyConflictError
from core.context import ProjectContext
from core.scene_editor import (
    ModCatalogIndex,
    SceneRecord,
    ScoAiMesh,
    ScoFile,
    ScoGroundElevation,
    ScoMissionObject,
    build_scene_3d_snapshot,
    compare_scene_similarity,
    compose_terrain_elevation,
    describe_terrain_code,
    encode_terrain_code,
    generate_base_terrain,
    heal_sco_document,
    heal_sco_file,
    inspect_sco_health,
    load_sco_file,
    merge_terrain_keep_material,
    migrate_scene_between_mods,
    most_common_garbage,
    parse_terrain_code,
    reindex_sco_for_target_mod,
    save_sco_keep_rest,
    serialize_sco_bytes,
)

app = QApplication.instance() or QApplication(sys.argv)


def _make_gp_bytes(
    size_x: int,
    size_y: int,
    elev_heights,
    material_layers=None,
) -> bytes:
    """构造真实战团格式的 Ground Paint 块（0xFF4AD1A6 + section_size + RLE 材质层与 -7793 高程层）。"""
    from core.scene_editor.sco_parser import GROUND_PAINT_ELEVATION_MAGIC, GROUND_PAINT_MAGIC

    layers = []
    if material_layers:
        for lyr_no, name, vals in material_layers:
            byte_vals = [max(0, min(255, int(round(v * 255)) if isinstance(v, float) and v <= 1.0 else int(v))) for v in vals]
            layers.append((lyr_no, name, "u8", byte_vals))
    layers.append((GROUND_PAINT_ELEVATION_MAGIC, "ground_elevation", "f32", list(elev_heights)))

    body_chunks = [struct.pack("<3I", len(layers), size_x, size_y)]
    for lyr_no, name, kind, vals in layers:
        nb = name.encode("ascii")
        body_chunks.append(struct.pack("<iI", lyr_no, len(nb)))
        body_chunks.append(nb)
        body_chunks.append(struct.pack("<I", 1))  # enabled=1
        body_chunks.append(struct.pack("<2I", 0, len(vals)))  # rle=0, elem_count=len(vals)
        if kind == "f32":
            body_chunks.append(struct.pack(f"<{len(vals)}f", *vals))
        else:
            body_chunks.append(struct.pack(f"<{len(vals)}B", *vals))
    body = b"".join(body_chunks)
    return struct.pack("<iI", GROUND_PAINT_MAGIC, len(body)) + body


def _make_ai_bytes(verts, faces) -> bytes:
    from core.scene_editor.sco_parser import serialize_ai_mesh_bytes
    return serialize_ai_mesh_bytes(ScoAiMesh(vertices=verts, faces=faces))


class TestTerrainCodeAndABElevation(unittest.TestCase):
    def test_native_terrain_code_roundtrip_and_description(self):
        native_code = "0x00000001300389800003a4ea000058340000637a0000399b"
        info = parse_terrain_code(native_code)
        self.assertFalse(info.is_empty)
        self.assertEqual(info.polygon_size, 3)
        self.assertEqual(info.disable_grass, 0)
        self.assertEqual(info.region_type, 3)
        self.assertEqual(info.region_name, "平原")
        self.assertEqual(info.size_x, 234)
        self.assertEqual(info.size_y, 233)
        self.assertEqual(info.terrain_seed, 0x5834)
        self.assertEqual(info.river_seed, 0x637A)
        self.assertEqual(info.flora_seed, 0x399B)
        self.assertFalse(info.has_river)
        self.assertFalse(info.deep_water)
        self.assertFalse(info.shade_occlude)

        re_encoded = encode_terrain_code(info)
        self.assertEqual(re_encoded, native_code)

        desc = describe_terrain_code(info)
        self.assertIn("平原", desc)
        self.assertIn("234x233", desc)
        self.assertIn("3m", desc)

    def test_indoor_empty_and_short_uppercase_codes(self):
        zero_code = "0x000000000000000000000000000000000000000000000000"
        empty_info = parse_terrain_code(zero_code)
        self.assertTrue(empty_info.is_empty)
        self.assertEqual(encode_terrain_code(empty_info), zero_code)
        self.assertIn("室内", describe_terrain_code(empty_info))

        blank_info = parse_terrain_code("")
        self.assertTrue(blank_info.is_empty)

        short_info = parse_terrain_code("0x399B")
        self.assertFalse(short_info.is_empty)
        self.assertEqual(short_info.flora_seed, 0x399B)
        self.assertEqual(short_info.polygon_size, 2)

    def test_generate_base_terrain_determinism_and_compose_ab(self):
        code = "0x000000023008898080014050000012348000567800000042"
        info = parse_terrain_code(code)
        self.assertTrue(info.has_river)
        self.assertTrue(info.deep_water)

        g1 = generate_base_terrain(info)
        g2 = generate_base_terrain(info)
        self.assertTrue(g1.is_valid())
        self.assertEqual(g1.cols, g2.cols)
        self.assertEqual(g1.rows, g2.rows)
        self.assertEqual(g1.heights, g2.heights)

        # 1. 同尺寸精确叠加
        sco_delta = [1.5] * (g1.cols * g1.rows)
        exact = compose_terrain_elevation(g1, sco_delta, g1.cols, g1.rows)
        self.assertTrue(exact.aligned_exact)
        self.assertEqual(exact.clamped_cells, 0)
        self.assertAlmostEqual(exact.heights[0], g1.heights[0] + 1.5, places=4)

        # 2. 异尺寸对齐与越界钳制
        bigger_cols = g1.cols + 2
        bigger_rows = g1.rows + 1
        sco_big = [2.0] * (bigger_cols * bigger_rows)
        mismatch = compose_terrain_elevation(g1, sco_big, bigger_cols, bigger_rows)
        self.assertFalse(mismatch.aligned_exact)
        self.assertGreater(mismatch.clamped_cells, 0)
        self.assertEqual(len(mismatch.heights), bigger_cols * bigger_rows)
        # 右下角钳制至 base_grid 最末格
        self.assertAlmostEqual(mismatch.heights[-1], g1.heights[-1] + 2.0, places=4)

        # 3. scene_3d_data 可选 terrain_code 集成（未传码与室内码保持原有行为）
        sco_no_elev = ScoFile(version=4, has_magic=True)
        snap_plain = build_scene_3d_snapshot(sco_no_elev)
        self.assertEqual(len(snap_plain.terrain.vertices), 0)

        snap_indoor = build_scene_3d_snapshot(sco_no_elev, terrain_code="0x0")
        self.assertEqual(len(snap_indoor.terrain.vertices), 0)

        snap_ab = build_scene_3d_snapshot(sco_no_elev, terrain_code=code, apply_base_terrain=True)
        self.assertGreater(len(snap_ab.terrain.vertices), 0)

        snap_disabled = build_scene_3d_snapshot(sco_no_elev, terrain_code=code, apply_base_terrain=False)
        self.assertEqual(len(snap_disabled.terrain.vertices), 0)


class TestScoIoAndMaterialMerge(unittest.TestCase):
    def test_save_sco_keep_rest_and_merge_terrain_keep_material(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bak_dir = root / "backups"
            target = root / "scn_keep.sco"

            gp_dst = _make_gp_bytes(
                2,
                2,
                [0.0, 0.0, 0.0, 0.0],
                material_layers=[(3, "turf_paint", [0.8, 0.2, 0.5, 0.9])],
            )
            gp_src = _make_gp_bytes(
                2,
                2,
                [1.0, 3.0, 5.0, 7.0],
                material_layers=[(7, "snow_paint", [1.0, 1.0, 1.0, 1.0])],
            )
            ai_orig = _make_ai_bytes(
                [(0.0, 0.0, 0.0), (5.0, 0.0, 0.0), (5.0, 5.0, 0.0)],
                [[0, 1, 2]],
            )
            ai_new = _make_ai_bytes(
                [(0.0, 0.0, 1.0), (8.0, 0.0, 1.0), (8.0, 8.0, 1.0), (0.0, 8.0, 1.0)],
                [[0, 1, 2, 3]],
            )
            tail = b"CUSTOM_TAIL_BYTES_1234"

            dst_doc = ScoFile(
                version=4,
                has_magic=True,
                objects=[ScoMissionObject(meta_type=0, sub_kind_no=1, id_str="spr_wall")],
                ai_mesh=ScoAiMesh(raw_bytes=ai_orig),
                raw_ground_paint_bytes=gp_dst,
                trailing_bytes=tail,
            )
            src_doc = ScoFile(
                version=4,
                has_magic=True,
                raw_ground_paint_bytes=gp_src,
            )

            # 1. merge_terrain_keep_material: 高程替换为 src，材质保留 dst
            merged, note = merge_terrain_keep_material(dst_doc, src_doc)
            self.assertIn("精确匹配", note)
            self.assertEqual(merged.elevation.heights, [1.0, 3.0, 5.0, 7.0])
            self.assertIn(b"turf_paint", merged.raw_ground_paint_bytes)
            self.assertNotIn(b"snow_paint", merged.raw_ground_paint_bytes)

            # 尺寸不一致默认报错，开启 allow_resample 后成功重采样
            gp_3x3 = _make_gp_bytes(3, 3, [float(i) for i in range(9)])
            src_3x3 = ScoFile(version=4, has_magic=True, raw_ground_paint_bytes=gp_3x3)
            with self.assertRaises(ValueError):
                merge_terrain_keep_material(dst_doc, src_3x3, allow_resample=False)
            merged_rs, note_rs = merge_terrain_keep_material(dst_doc, src_3x3, allow_resample=True)
            self.assertIn("双线性重采样", note_rs)
            self.assertEqual(merged_rs.elevation.size_x, 2)
            self.assertEqual(merged_rs.elevation.size_y, 2)

            # 2. save_sco_keep_rest 局部替换 AI 块 + 透传 trailing_bytes + 原子备份 + 并发冲突检测
            save_sco_keep_rest(merged, target, backup_dir=bak_dir)
            orig_mtime = target.stat().st_mtime

            bak = save_sco_keep_rest(
                merged,
                target,
                override_ai_blob=ai_new,
                backup_dir=bak_dir,
                original_mtime=orig_mtime,
            )
            self.assertIsNotNone(bak)
            self.assertTrue(bak.exists())

            reloaded = load_sco_file(target)
            self.assertEqual(len(reloaded.ai_mesh.vertices), 4)
            self.assertEqual(reloaded.trailing_bytes, tail)
            self.assertEqual(reloaded.elevation.heights, [1.0, 3.0, 5.0, 7.0])

            time.sleep(0.01)
            target.write_bytes(serialize_sco_bytes(reloaded))
            with self.assertRaises(ConcurrencyConflictError):
                save_sco_keep_rest(reloaded, target, backup_dir=bak_dir, original_mtime=orig_mtime)


class TestScoHeal(unittest.TestCase):
    def test_inspect_and_heal_objects_and_aimesh(self):
        # 构造包含全部异常类型的测试 ScoFile
        bad_nan = ScoMissionObject(
            meta_type=0,
            id_str="spr_nan",
            origin=(float("nan"), 1.0, float("inf")),
            scale=(1.0, 1.0, 1.0),
        )
        bad_scale = ScoMissionObject(
            meta_type=0,
            id_str="spr_zero_scale",
            origin=(2.0, 3.0, 0.0),
            scale=(0.0, 1e-6, 2.0),
        )
        bad_rot = ScoMissionObject(
            meta_type=0,
            id_str="spr_bad_rot",
            origin=(5.0, 5.0, 0.0),
            rot_s=(2.0, 0.0, 0.0),
            rot_f=(1.0, 3.0, 0.0),
            rot_u=(0.0, 0.0, 0.0),
        )

        # AI-Mesh: 顶点 0..5（其中顶点 5 为孤立顶点）
        # 面 0,1,2 共享边 (0,1) -> 非流形边
        # 面 3 含越界顶点 99 -> OOB
        # 面 4 为 [0, 0, 1] -> 自环 + 退化面
        verts = [
            (0.0, 0.0, 0.0),
            (4.0, 0.0, 0.0),
            (2.0, 3.0, 0.0),
            (2.0, -3.0, 0.0),
            (2.0, 0.0, 3.0),
            (99.0, 99.0, 0.0),  # orphan
        ]
        faces = [
            [0, 1, 2],
            [0, 1, 3],
            [0, 1, 4],  # 第 3 个共享 (0,1) 的非流形面
            [0, 1, 99],  # OOB
            [0, 0, 1],  # self-loop & degenerate
        ]
        sco = ScoFile(
            version=4,
            has_magic=True,
            objects=[bad_nan, bad_scale, bad_rot],
            ai_mesh=ScoAiMesh(vertices=verts, faces=faces, raw_bytes=_make_ai_bytes(verts, faces)),
        )

        health = inspect_sco_health(sco)
        self.assertFalse(health.is_healthy)
        obj_kinds = {i.kind for i in health.object_issues}
        ai_kinds = {i.kind for i in health.ai_issues}
        self.assertIn("nan_inf", obj_kinds)
        self.assertIn("zero_scale", obj_kinds)
        self.assertIn("bad_rotation", obj_kinds)
        self.assertIn("oob_vertex", ai_kinds)
        self.assertIn("degenerate_face", ai_kinds)
        self.assertIn("self_loop_edge", ai_kinds)
        self.assertIn("non_manifold_edge", ai_kinds)
        self.assertIn("orphan_vertex", ai_kinds)

        healed, report = heal_sco_document(sco)
        self.assertEqual(report.fixed_nan_objects, 1)
        self.assertEqual(report.fixed_scale_objects, 1)
        self.assertEqual(report.fixed_rotation_objects, 1)
        self.assertEqual(report.removed_oob_faces, 1)
        self.assertEqual(report.removed_degenerate_faces, 1)
        self.assertEqual(report.removed_non_manifold_faces, 1)
        self.assertGreaterEqual(report.removed_orphan_vertices, 1)
        self.assertEqual(report.remaining_issues, 0)

        # 修复后数值全部有限、缩放非零、旋转正交
        self.assertTrue(all(math.isfinite(c) for c in healed.objects[0].origin))
        self.assertEqual(healed.objects[1].scale, (1.0, 1.0, 2.0))
        self.assertTrue(inspect_sco_health(healed).is_healthy)

        # 文件级 heal_sco_file 验证 dry_run 与真实写回
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.sco"
            p.write_bytes(serialize_sco_bytes(sco))
            h_dry, r_dry, b_dry = heal_sco_file(p, dry_run=True)
            self.assertFalse(h_dry.is_healthy)
            self.assertIsNone(r_dry)
            self.assertIsNone(b_dry)

            h_real, r_real, b_real = heal_sco_file(p, dry_run=False, backup_dir=Path(td) / "bak")
            self.assertIsNotNone(r_real)
            self.assertIsNotNone(b_real)
            self.assertTrue(b_real.exists())
            reloaded = load_sco_file(p)
            self.assertTrue(inspect_sco_health(reloaded).is_healthy)


class TestScoReindexAndMigration(unittest.TestCase):
    def _create_mod_dir(self, mod_dir: Path, props, items, floras):
        (mod_dir / "Data").mkdir(parents=True, exist_ok=True)
        (mod_dir / "SceneObj").mkdir(parents=True, exist_ok=True)

        sp_lines = ["scene_propsfile version 1", f" {len(props)}"]
        for p in props:
            sp_lines.append(f"{p} 0 0 mesh_{p} bo_{p} 0")
        (mod_dir / "scene_props.txt").write_text("\n".join(sp_lines) + "\n", encoding="utf-8")

        itm_lines = ["itemsfile version 3", str(len(items))]
        for it in items:
            itm_lines.append(f" {it} {it} {it} 1 mesh_{it} 0 0 0 100 0 1.0 100 0 0 0 0 0 0 0 0 0 0 0")
        (mod_dir / "item_kinds1.txt").write_text("\n".join(itm_lines) + "\n", encoding="utf-8")

        fl_lines = [str(len(floras))]
        for fl in floras:
            fl_lines.append(f"{fl} 0 1")
            fl_lines.append(f"  mesh_{fl} 0")
        (mod_dir / "Data" / "flora_kinds.txt").write_text("\n".join(fl_lines) + "\n", encoding="utf-8")

    def test_reindex_v2_v1_prefix_case_similarity_and_migration(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_mod = root / "SrcMod"
            dst_mod = root / "DstMod"
            self._create_mod_dir(
                src_mod,
                props=["spr_old_gate", "spr_castle_keep", "spr_only_in_src"],
                items=["itm_iron_sword", "itm_oak_shield"],
                floras=["pine_tree", "oak_tree"],
            )
            self._create_mod_dir(
                dst_mod,
                props=["spr_dummy_0", "spr_dummy_1", "spr_castle_keep", "spr_old_gate"],
                items=["itm_filler", "itm_oak_shield", "itm_iron_sword"],
                floras=["birch_tree", "oak_tree", "pine_tree"],
            )

            src_cat = ModCatalogIndex.from_mod_dir(src_mod)
            dst_cat = ModCatalogIndex.from_mod_dir(dst_mod)

            objs = [
                # v2+ 大小写 + 去前缀容错 (CASTLE_KEEP -> spr_castle_keep idx=2)
                ScoMissionObject(meta_type=0, sub_kind_no=1, unused_flags=42, id_str="CASTLE_KEEP"),
                # v1 空名，依赖 source_catalog 反查 sub_kind_no=0 -> spr_old_gate -> dst idx=3
                ScoMissionObject(meta_type=0, sub_kind_no=0, unused_flags=42, id_str=""),
                # 缺失资产
                ScoMissionObject(meta_type=0, sub_kind_no=2, unused_flags=42, id_str="spr_only_in_src"),
                # item 重映射 (iron_sword -> itm_iron_sword idx=2)
                ScoMissionObject(meta_type=2, sub_kind_no=0, unused_flags=7, id_str="iron_sword"),
                # flora 重映射 (pine_tree -> idx=2)
                ScoMissionObject(meta_type=4, sub_kind_no=0, unused_flags=7, id_str="pine_tree"),
                # entry_point & passage 保持不动
                ScoMissionObject(meta_type=1, sub_kind_no=15, unused_flags=0, id_str=""),
                ScoMissionObject(meta_type=5, sub_kind_no=3, unused_flags=0, id_str=""),
            ]
            src_sco = ScoFile(
                version=4,
                has_magic=True,
                objects=objs,
                raw_ground_paint_bytes=_make_gp_bytes(2, 2, [2.0, 4.0, 6.0, 8.0]),
            )

            self.assertEqual(most_common_garbage(src_sco), (42, 3))

            reindexed, rep = reindex_sco_for_target_mod(src_sco, dst_cat, source_catalog=src_cat)
            self.assertEqual(rep.total_objects, 7)
            self.assertEqual(rep.remapped_count, 4)
            self.assertEqual(rep.preserved_count, 2)
            self.assertEqual(len(rep.unresolved), 1)
            self.assertEqual(rep.unresolved[0].lookup_name, "spr_only_in_src")

            self.assertEqual(reindexed.objects[0].sub_kind_no, 2)
            self.assertEqual(reindexed.objects[0].id_str, "spr_castle_keep")
            self.assertEqual(reindexed.objects[1].sub_kind_no, 3)
            self.assertEqual(reindexed.objects[1].id_str, "spr_old_gate")
            self.assertEqual(reindexed.objects[3].sub_kind_no, 2)
            self.assertEqual(reindexed.objects[4].sub_kind_no, 2)
            # EP 与 Passage 保持不变
            self.assertEqual(reindexed.objects[5].meta_type, 1)
            self.assertEqual(reindexed.objects[5].sub_kind_no, 15)
            self.assertEqual(reindexed.objects[6].meta_type, 5)
            self.assertEqual(reindexed.objects[6].sub_kind_no, 3)

            # 相似度指纹对比
            sim_same = compare_scene_similarity(src_sco, src_sco)
            self.assertEqual(sim_same.object_sim_percent, 100.0)
            self.assertEqual(sim_same.ai_sim_percent, 100.0)

            sim_diff = compare_scene_similarity(src_sco, reindexed)
            self.assertGreater(sim_diff.object_sim_percent, 50.0)

            # 端到端 migrate_scene_between_mods（含 keep_dst_materials + heal + 原子备份）
            src_path = src_mod / "SceneObj" / "scn_town.sco"
            dst_path = dst_mod / "SceneObj" / "scn_town.sco"
            src_sco.objects[0].scale = (0.0, 1.0, 1.0)  # 触发 heal 修复零缩放
            src_path.write_bytes(serialize_sco_bytes(src_sco))

            dst_existing = ScoFile(
                version=4,
                has_magic=True,
                raw_ground_paint_bytes=_make_gp_bytes(
                    2,
                    2,
                    [0.0, 0.0, 0.0, 0.0],
                    material_layers=[(5, "dst_cobble", [1.0, 0.5, 0.5, 1.0])],
                ),
            )
            dst_path.write_bytes(serialize_sco_bytes(dst_existing))

            dry_rep = migrate_scene_between_mods(
                src_path,
                dst_path,
                dst_mod,
                source_mod_dir=src_mod,
                keep_dst_materials=True,
                heal=True,
                dry_run=True,
            )
            self.assertFalse(dry_rep.wrote_file)
            self.assertEqual(dry_rep.reindex_report.remapped_count, 4)

            real_rep = migrate_scene_between_mods(
                src_path,
                dst_path,
                dst_mod,
                source_mod_dir=src_mod,
                keep_dst_materials=True,
                heal=True,
                dry_run=False,
                backup_dir=root / "backups",
            )
            self.assertTrue(real_rep.wrote_file)
            self.assertIsNotNone(real_rep.backup_path)
            self.assertTrue(real_rep.backup_path.exists())
            self.assertIsNotNone(real_rep.heal_report)
            self.assertEqual(real_rep.heal_report.fixed_scale_objects, 1)

            final_doc = load_sco_file(dst_path)
            self.assertEqual(final_doc.objects[0].scale, (1.0, 1.0, 1.0))
            self.assertEqual(final_doc.elevation.heights, [2.0, 4.0, 6.0, 8.0])
            self.assertIn(b"dst_cobble", final_doc.raw_ground_paint_bytes)


class TestSceneEditorGuiNewControls(unittest.TestCase):
    def test_workbench_initializes_terrain_heal_and_migration_controls(self):
        with tempfile.TemporaryDirectory() as td:
            mod_dir = Path(td) / "GuiMod"
            (mod_dir / "SceneObj").mkdir(parents=True)
            (mod_dir / "module.ini").write_text("module_name = GuiMod\n", encoding="utf-8")
            (mod_dir / "scenes.txt").write_text(
                "scenesfile version 1\n"
                " 1\n"
                "scn_plain plain 256 none none 0.0 0.0 100.0 100.0 -100.0 "
                "0x00000001300389800003a4ea000058340000637a0000399b\n"
                "  0\n  0\n 0\n",
                encoding="utf-8",
            )
            (mod_dir / "SceneObj" / "scn_plain.sco").write_bytes(
                serialize_sco_bytes(ScoFile(version=4, has_magic=True))
            )

            ctx = ProjectContext.auto_detect(mod_dir)
            wb = SceneEditorWorkbench(ctx=ctx)
            self.assertIsNotNone(wb.btn_heal_sco)
            self.assertIsNotNone(wb.btn_migrate_sco)
            self.assertIsNotNone(wb.cb_apply_base_terrain)
            self.assertIn("平原", wb.lbl_terrain_summary.text())
            self.assertGreater(len(wb.viewport_3d.gl_canvas.snapshot.terrain.vertices), 0)

            wb.cb_apply_base_terrain.setChecked(False)
            self.assertEqual(len(wb.viewport_3d.gl_canvas.snapshot.terrain.vertices), 0)
            wb.close()


if __name__ == "__main__":
    unittest.main()

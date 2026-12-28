import ast
import unittest
import tempfile
import threading
import time
from pathlib import Path
from core import (
    ProjectContext,
    Transaction,
    ConcurrencyConflictError,
    LocalizationManager,
    CrossReferenceValidator,
    BuildRunner,
)
from core.module_source_parser.writer import patch_troop_equipment, save_troops_transaction
from core.module_source_parser.parser import parse_items, parse_troops
from core.compiled_txt_parser.txt_parser import CompiledTxtParser
from core.compiled_txt_parser.scripts_patcher import (
    TAG_FACTION_BASE,
    TAG_PARTY_BASE,
    TAG_SCRIPT_BASE,
    decode_faction_operand,
    encode_faction_operand,
    parse_scripts_center_factions,
)

# 真实 Warband 14 字段 module_troops.py 样本（含中文名称、多行装备列表、物品修饰符元组、+= 追加）
REALISTIC_TROOPS_CODE = """from header_troops import *

troops = [
  ["player", "Player", "Player", tf_hero|tf_unmoveable_in_party_window, no_scene, reserved, fac_player_faction,
   [],
   def_attrib|level(1), wp(20), knows_common, 0x0000000180000001, 0],
  ["french_fusilier", "法军线列步兵", "法军线列步兵", tf_guarantee_all, 0, 0, fac_kingdom_1,
   [itm_french_musket, (itm_bayonet, imod_balanced), itm_cartridges],
   def_attrib|level(15), wp(100), knows_common, 0x0000000180000001, 0],
  ["prussian_jaeger", "Prussian Jäger", "Prussian Jägers", tf_guarantee_all, 0, 0, fac_kingdom_2, [itm_rifle, itm_cartridges], def_attrib|level(18), wp(120), knows_common, 0, 0],
]

troops += [
  ["guard_grenadier", "近卫掷弹兵", "近卫掷弹兵", tf_guarantee_all, 0, 0, fac_kingdom_1, [itm_french_musket, itm_cartridges], def_attrib|level(25), wp(140), knows_common, 0, 0],
]
"""

# 真实 Warband list 格式 module_items.py 样本（含 += 追加）
REALISTIC_ITEMS_CODE = """items = [
  ["no_item", "INVALID ITEM", [("invalid_item", 0)], itp_type_one_handed_wpn, 0, 1, weight(1.5), 0, 0],
  ["french_musket", "Charleville Musket", [("musket", 0)], itp_type_musket, 0, 450, weight(4.2), 0, 0],
  ("cartridges", "Paper Cartridges", [("cartridge", 0)], itp_type_bullets, 0, 50, weight(1.0), 0, 0),
]

items += [
  ["bayonet", "Socket Bayonet", [("bayonet", 0)], itp_type_polearm, 0, 80, weight(0.5), 0, 0],
]
"""


class TestSharedCore(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.backup_dir = self.root / ".workspace/backups"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_parse_items_list_tuple_and_augassign(self):
        items = parse_items(REALISTIC_ITEMS_CODE)
        ids = [i.id for i in items]
        self.assertEqual(ids, ["itm_no_item", "itm_french_musket", "itm_cartridges", "itm_bayonet"])
        self.assertEqual(items[1].display_name, "Charleville Musket")
        self.assertEqual(items[1].numeric_id, 1)

    def test_parse_troops_real_warband_index7_and_modifiers(self):
        troops = parse_troops(REALISTIC_TROOPS_CODE)
        self.assertEqual(len(troops), 4)

        fusilier = next(t for t in troops if t.id == "trp_french_fusilier")
        self.assertEqual(fusilier.name_singular, "法军线列步兵")
        self.assertEqual(fusilier.faction_id, "fac_kingdom_1")
        self.assertEqual(
            fusilier.equipment,
            ["itm_french_musket", "(itm_bayonet, imod_balanced)", "itm_cartridges"],
        )
        self.assertIsNotNone(fusilier.equipment_ast_coords)

        grenadier = next(t for t in troops if t.id == "trp_guard_grenadier")
        self.assertEqual(grenadier.equipment, ["itm_french_musket", "itm_cartridges"])

    def test_patch_troop_equipment_utf8_and_consecutive_saves(self):
        """验证中文/重音同行 UTF-8 字节偏移替换，以及连续两次保存后 AST 坐标刷新不损坏源码"""
        target_file = self.root / "module_troops.py"
        target_file.write_text(REALISTIC_TROOPS_CODE, encoding="utf-8")

        # 第 1 次保存：修改含中文名和德语重音字符的单行/多行兵种装备
        troops1 = parse_troops(target_file.read_text(encoding="utf-8"))
        jaeger = next(t for t in troops1 if t.id == "trp_prussian_jaeger")
        jaeger.equipment.append("itm_bayonet")
        grenadier = next(t for t in troops1 if t.id == "trp_guard_grenadier")
        grenadier.equipment = ["itm_french_musket", "(itm_bayonet, imod_balanced)", "itm_cartridges_heavy"]

        tx1 = save_troops_transaction(
            file_path=target_file,
            modified_troops=[jaeger, grenadier],
            backup_dir=self.backup_dir,
            original_mtime=target_file.stat().st_mtime,
        )
        tx1.commit()

        after_first = target_file.read_text(encoding="utf-8")
        ast.parse(after_first)
        self.assertIn('"Prussian Jäger"', after_first)
        self.assertIn('"近卫掷弹兵"', after_first)
        self.assertIn("[itm_rifle, itm_cartridges, itm_bayonet]", after_first)

        # 第 2 次保存（模拟保存后重新解析刷新 AST 坐标，连续修改且同秒提交）
        troops2 = parse_troops(after_first)
        fusilier = next(t for t in troops2 if t.id == "trp_french_fusilier")
        fusilier.equipment = ["itm_french_musket", "itm_cartridges_heavy"]

        tx2 = save_troops_transaction(
            file_path=target_file,
            modified_troops=[fusilier],
            backup_dir=self.backup_dir,
            original_mtime=target_file.stat().st_mtime,
        )
        tx2.commit()

        after_second = target_file.read_text(encoding="utf-8")
        ast.parse(after_second)
        troops3 = parse_troops(after_second)
        self.assertEqual(
            next(t for t in troops3 if t.id == "trp_french_fusilier").equipment,
            ["itm_french_musket", "itm_cartridges_heavy"],
        )
        self.assertEqual(
            next(t for t in troops3 if t.id == "trp_guard_grenadier").equipment,
            ["itm_french_musket", "(itm_bayonet, imod_balanced)", "itm_cartridges_heavy"],
        )

        # 验证同秒内两次提交生成 2 个不互相覆盖的独立备份文件
        backups = list(self.backup_dir.glob("*.bak"))
        self.assertEqual(len(backups), 2)

    def test_transaction_diff_newlines_and_raw_byte_backup_rollback(self):
        target_file = self.root / "legacy.txt"
        raw_gbk = "战团测试行1\n战团测试行2\n".encode("gbk")
        target_file.write_bytes(raw_gbk)

        tx = Transaction(
            target_file=target_file,
            new_content="updated line 1\nupdated line 2\n",
            description="测试 diff 换行与原始字节备份",
            backup_dir=self.backup_dir,
            original_mtime=target_file.stat().st_mtime,
        )
        diff = tx.get_diff()
        # 验证 unified_diff 头部正确换行，不会粘连成 "--- a/legacy.txt+++ b/legacy.txt"
        diff_lines = diff.splitlines()
        self.assertTrue(diff_lines[0].startswith("--- a/legacy.txt"))
        self.assertTrue(diff_lines[1].startswith("+++ b/legacy.txt"))
        self.assertTrue(diff_lines[2].startswith("@@ "))

        tx.commit()
        self.assertIsNotNone(tx.backup_created)
        # 备份保留了原始 GBK 字节，未被 errors="replace" 损坏
        self.assertEqual(tx.backup_created.read_bytes(), raw_gbk)

        # 原子回滚恢复原始字节
        Transaction.rollback_file(tx.backup_created, target_file)
        self.assertEqual(target_file.read_bytes(), raw_gbk)

    def test_transaction_concurrency_protection(self):
        """测试防止跨工具覆盖：若外部修改导致 mtime 变动，应拒绝保存"""
        target_file = self.root / "parties.txt"
        target_file.write_text("initial content", encoding="utf-8")
        original_mtime = target_file.stat().st_mtime

        time.sleep(0.01)
        target_file.write_text("content modified by map editor", encoding="utf-8")

        tx = Transaction(
            target_file=target_file,
            new_content="content from troop editor using stale cache",
            description="旧缓存写入",
            backup_dir=self.backup_dir,
            original_mtime=original_mtime,
        )

        with self.assertRaises(ConcurrencyConflictError):
            tx.commit()

    def test_scripts_64bit_tag_codec_and_game_start_parsing(self):
        """验证战团 64 位 tag_faction 精确加减与 game_start 据点阵营解析"""
        # 边界值: fac_id = 0, 15, 384 (防止旧代码字符串 replace("432345564227567", "") 错算为 616/631)
        for fid in (0, 1, 15, 25, 384):
            encoded = encode_faction_operand(fid)
            self.assertEqual(int(encoded), TAG_FACTION_BASE + fid)
            self.assertEqual(decode_faction_operand(encoded), fid)

        # 构造 scripts.txt（game_start 不在首位，且包含干扰的 3 参数 call_script）
        give_center_script_idx = 2
        other_script_idx = 3
        p_town_1_idx = 18
        p_castle_1_idx = 42

        game_start_ops = [
            "3",
            # 干扰项：调用非 give_center_to_faction 的 3 参数脚本
            "1", "3", str(TAG_SCRIPT_BASE + other_script_idx), str(TAG_PARTY_BASE + p_town_1_idx), encode_faction_operand(9),
            # 目标 1: give_center_to_faction(p_town_1, fac_15)
            "1", "3", str(TAG_SCRIPT_BASE + give_center_script_idx), str(TAG_PARTY_BASE + p_town_1_idx), encode_faction_operand(15),
            # 目标 2: give_center_to_faction(p_castle_1, fac_0)
            "1", "3", str(TAG_SCRIPT_BASE + give_center_script_idx), str(TAG_PARTY_BASE + p_castle_1_idx), encode_faction_operand(0),
        ]
        scripts_lines = [
            "scriptsfile version 1\n",
            "4\n",
            "dummy_first_script -1\n",
            " 0 \n",
            "game_start -1\n",
            " " + " ".join(game_start_ops) + " \n",
            "give_center_to_faction -1\n",
            " 0 \n",
            "unrelated_script -1\n",
            " 0 \n",
        ]

        ops_line_idx, ops, mapping = parse_scripts_center_factions(scripts_lines)
        self.assertEqual(ops_line_idx, 5)
        self.assertIn(p_town_1_idx, mapping)
        self.assertIn(p_castle_1_idx, mapping)
        self.assertEqual(decode_faction_operand(ops[mapping[p_town_1_idx]]), 15)
        self.assertEqual(decode_faction_operand(ops[mapping[p_castle_1_idx]]), 0)

        # 修改 p_town_1 阵营为 20 并验证长度和数值严格正确
        ops[mapping[p_town_1_idx]] = encode_faction_operand(20)
        self.assertEqual(ops[mapping[p_town_1_idx]], str(TAG_FACTION_BASE + 20))
        self.assertEqual(decode_faction_operand(ops[mapping[p_town_1_idx]]), 20)

    def test_localization_manager(self):
        loc = LocalizationManager()
        loc.register("trp_french_line_infantry", "French Line Infantry", "法军线列步兵")
        loc.register("p_town_1", "Lille", "里尔")

        display_both = loc.get_display_name("trp_french_line_infantry", "French Line Infantry", mode="both")
        self.assertEqual(display_both, "French Line Infantry (法军线列步兵)")

        display_zh = loc.get_display_name("trp_french_line_infantry", "French Line Infantry", mode="zh")
        self.assertEqual(display_zh, "法军线列步兵")

        display_en = loc.get_display_name("trp_french_line_infantry", "French Line Infantry", mode="en")
        self.assertEqual(display_en, "French Line Infantry")

        csv_file = self.root / "languages/cns/troops.csv"
        loc.export_warband_csv("trp_", csv_file, lang="zh_CN")
        self.assertTrue(csv_file.exists())
        content = csv_file.read_text(encoding="utf-8")
        self.assertIn("trp_french_line_infantry|法军线列步兵", content)

    def test_cross_reference_validator(self):
        validator = CrossReferenceValidator(
            known_items={"itm_french_musket", "itm_cartridges", "itm_bayonet"},
            known_factions={"fac_kingdom_1"},
            known_parties={"p_town_1"},
        )

        # 1. 枪兵缺弹药警告 + 带修饰符元组正常通过
        issues = validator.validate_troop("trp_french_fusilier", ["itm_french_musket", "(itm_bayonet, imod_balanced)"])
        self.assertTrue(any(i.category == "EQUIPMENT_LOGIC" for i in issues))
        self.assertFalse(any(i.category == "ITEM_REF" for i in issues))

        # 2. 装备不存在错误
        issues = validator.validate_troop("trp_invalid", ["itm_plasma_rifle"])
        self.assertTrue(any(i.category == "ITEM_REF" and i.severity == "ERROR" for i in issues))

        # 3. 坐标 (175, 175) 虚空与重合检查
        coord_issues = validator.validate_party_coordinates("p_test", 175.0, 175.0, {})
        self.assertTrue(any(i.category == "COORDINATE" and "175" in i.message for i in coord_issues))

        overlap_issues = validator.validate_party_coordinates("p_test2", 10.0, 20.0, {"p_town_1": (10.0, 20.0)})
        self.assertTrue(any(i.category == "COORDINATE" and i.severity == "ERROR" for i in overlap_issues))

    def test_project_context_detection(self):
        mod_dir = self.root / "MockMod"
        mod_dir.mkdir()
        (mod_dir / "troops.txt").write_text("troopsfile version 1", encoding="utf-8")
        (mod_dir / "parties.txt").write_text("partiesfile version 1", encoding="utf-8")
        (mod_dir / "item_kinds1.txt").write_text("itemsfile version 1", encoding="utf-8")
        (mod_dir / "module.ini").write_text("module_name = MockMod", encoding="utf-8")

        ctx = ProjectContext.auto_detect(mod_dir)
        self.assertTrue(ctx.report.is_txt_ready)
        self.assertFalse(ctx.report.is_source_ready)
        self.assertEqual(ctx.config.project_name, "MockMod")


    def test_project_context_no_false_git_and_forward_compat_load(self):
        """非 Git 目录不应误报工具自身的 Git 仓库；.workspace_config.json 含多余字段时应安全加载"""
        mod_dir = self.root / "PlainMod"
        mod_dir.mkdir()
        ctx = ProjectContext.auto_detect(mod_dir)
        self.assertFalse(ctx.report.is_git)

        cfg_path = mod_dir / ".workspace_config.json"
        cfg_path.write_text(
            '{"project_name": "PlainMod", "module_dir": "' + str(mod_dir) + '", "deprecated_field": 123}',
            encoding="utf-8",
        )
        loaded = ProjectContext.load(cfg_path)
        self.assertEqual(loaded.config.project_name, "PlainMod")
        self.assertFalse(loaded.report.is_git)

    def test_compiled_txt_parser_meshes_utf8_and_parties(self):
        """验证 item_kinds1.txt 变长 mesh 解析与 parties.txt 整数阵营/2D 坐标解析"""
        items_txt = self.root / "item_kinds1.txt"
        items_txt.write_text(
            "itemsfile version 3\n"
            "2\n"
            " itm_musket 法国火枪 法国火枪 1 musket_mesh 0 65544 100 450 0 4.250000 100 0 0 0 0 0 0 0 0 0 0\n"
            " itm_sword 军刀 军刀 2 sword_mesh 0 sword_scabbard 1152921504606846976 12582914 9223372036854775807 620 0 1.750000 100 0 0 0 0 0 0 0 0 0\n",
            encoding="utf-8",
        )
        items = CompiledTxtParser.parse_item_kinds1(items_txt)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].numeric_id, 0)
        self.assertEqual(items[0].display_name, "法国火枪")
        self.assertEqual(items[0].mesh_name, "musket_mesh")
        self.assertEqual(items[0].price, 450)
        self.assertAlmostEqual(items[0].weight, 4.25, places=2)

        self.assertEqual(items[1].numeric_id, 1)
        self.assertEqual(items[1].display_name, "军刀")
        self.assertEqual(items[1].mesh_name, "sword_mesh")
        self.assertEqual(items[1].price, 620)
        self.assertAlmostEqual(items[1].weight, 1.75, places=2)

        parties_txt = self.root / "parties.txt"
        parties_txt.write_text(
            "partiesfile version 1\n"
            "2 2\n"
            " 1 1 1 p_town_1 Paris 4219918 0 0 14 0 0 0 0 0 12.500000 -8.250000 12.500000 -8.250000 12.500000 -8.250000 0.0 0 \n"
            "0.000000\n"
            " 1 2 2 p_bridge_1 {!}1 541739 0 0 3 0 0 0 0 0 5.000000 6.000000 5.000000 6.000000 5.000000 6.000000 0.0 0 \n"
            "1.570796\n",
            encoding="utf-8",
        )
        parties = CompiledTxtParser.parse_parties_txt(parties_txt)
        self.assertEqual(len(parties), 2)
        self.assertEqual(parties[0].faction_id, "14")
        self.assertEqual(parties[0].party_type, "town")
        self.assertAlmostEqual(parties[0].x, 12.5)
        self.assertAlmostEqual(parties[0].y, -8.25)
        self.assertEqual(parties[0].z, 0.0)
        self.assertEqual(parties[1].party_type, "bridge")

    def test_localization_clear_and_transactional_csv_export(self):
        loc = LocalizationManager()
        loc.register("p_town_1", "Paris", "巴黎")
        self.assertEqual(loc.get("p_town_1", lang="zh_CN"), "巴黎")

        # 清空中文翻译应生效
        loc.register("p_town_1", "Paris", "")
        self.assertEqual(loc.get("p_town_1", default="", lang="zh_CN"), "")

        loc.register("p_town_2", "Lille", "里尔")
        csv_file = self.root / "languages/cns/parties.csv"
        csv_file.parent.mkdir(parents=True, exist_ok=True)
        csv_file.write_text("p_old|旧数据\n", encoding="utf-8")

        loc.export_warband_csv("p_", csv_file, lang="zh_CN", backup_dir=self.backup_dir)
        self.assertIn("p_town_2|里尔", csv_file.read_text(encoding="utf-8"))
        self.assertEqual(len(list(self.backup_dir.glob("parties.csv.*.bak"))), 1)

    def test_build_runner_custom_cmd_silent_traceback_and_cancel(self):
        """验证自定义 build_command、无 set -e 脚本退出码 0 仍捕获异常，以及异步取消"""
        mod_dir = self.root / "BuildMod"
        mod_dir.mkdir()
        (mod_dir / "build_module.sh").write_text(
            "#!/usr/bin/env bash\n"
            'python3 -c "raise NameError(\'itm_missing is not defined\')"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        ctx = ProjectContext.auto_detect(mod_dir)
        # 默认配置遇到仅有 build_module.sh 时应自动选 bash build_module.sh
        self.assertEqual(BuildRunner.resolve_build_command(ctx), ["bash", str(mod_dir.resolve() / "build_module.sh")])

        # 即使脚本 exit 0，只要输出含 Traceback + NameError 仍必须判失败并提取 message
        ok, output, errors = BuildRunner.run_build(ctx)
        self.assertFalse(ok)
        self.assertTrue(len(errors) >= 1)
        self.assertTrue(any("NameError" in e.get("message", "") for e in errors))

        # 用户自定义 build_command 必须优先于自动探测
        ctx.config.build_command = 'python3 -c "print(\'custom ok\')"'
        self.assertEqual(BuildRunner.resolve_build_command(ctx)[0], "python3")
        ok2, output2, errors2 = BuildRunner.run_build(ctx)
        self.assertTrue(ok2)
        self.assertIn("custom ok", output2)
        self.assertEqual(errors2, [])

        # 验证 cancel_event 中止长耗时构建
        ctx.config.build_command = 'python3 -c "import time; print(\'tick\', flush=True); time.sleep(10)"'
        cancel_evt = threading.Event()
        def _trigger_cancel(line: str):
            if "tick" in line:
                cancel_evt.set()
        ok3, output3, _ = BuildRunner.run_build(ctx, output_callback=_trigger_cancel, cancel_event=cancel_evt)
        self.assertFalse(ok3)
        self.assertIn("已取消编译进程", output3)

if __name__ == "__main__":
    unittest.main()

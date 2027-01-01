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
    TroopTreeBuilder,
    ItemStats,
    validate_item_stats,
)
from core.module_source_parser.writer import (
    apply_ast_replacements,
    format_upgrade_call,
    patch_troop_equipment,
    patch_troops_source,
    save_troops_transaction,
    patch_items_source,
    save_items_transaction,
)
from core.module_source_parser.item_codec import (
    decode_damage_int,
    encode_damage_int,
    extract_item_type_from_int,
    format_stats_expr,
    toggle_flag_token,
)
from core.module_source_parser.parser import parse_items, parse_troops, parse_troop_upgrades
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

# 含 upgrade / upgrade2 升级链的 module_troops.py 样本
TROOP_TREE_CODE = """from header_troops import *

troops = [
  ["recruit", "法军新兵", "法军新兵", tf_guarantee_boots, 0, 0, fac_kingdom_1, [itm_club], def_attrib|level(4), wp(40), 0, 0, 0],
  ["fusilier", "法军线列步兵", "法军线列步兵", tf_guarantee_all, 0, 0, fac_kingdom_1, [itm_french_musket, itm_cartridges], def_attrib|level(14), wp(100), 0, 0, 0],
  ["voltigeur", "法军轻步兵", "法军轻步兵", tf_guarantee_all, 0, 0, fac_kingdom_1, [itm_rifle, itm_cartridges], def_attrib|level(16), wp(110), 0, 0, 0],
  ["hussar", "骠骑兵", "骠骑兵", tf_mounted|tf_guarantee_horse, 0, 0, fac_kingdom_1, [itm_saber, itm_courser], def_attrib|level(20), wp(130), 0, 0, 0],
  ["militia_lone", "孤立民兵", "孤立民兵", tf_guarantee_boots, 0, 0, fac_kingdom_1, [itm_pitchfork], def_attrib|level(5), wp(30), 0, 0, 0],
  ["hero_marshal", "元帅", "元帅", tf_hero, 0, 0, fac_kingdom_1, [itm_saber], def_attrib|level(30), wp(200), 0, 0, 0],
  ["prussian_line", "普鲁士线列", "普鲁士线列", tf_guarantee_all, 0, 0, fac_kingdom_2, [itm_french_musket], def_attrib|level(12), wp(95), 0, 0, 0],
]

upgrade(troops, "recruit", "fusilier")
upgrade2(troops, "trp_fusilier", "voltigeur", "trp_hussar")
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
        self.assertEqual(fusilier.level, 15)
        self.assertEqual(
            fusilier.equipment,
            ["itm_french_musket", "(itm_bayonet, imod_balanced)", "itm_cartridges"],
        )
        self.assertIsNotNone(fusilier.equipment_ast_coords)

        grenadier = next(t for t in troops if t.id == "trp_guard_grenadier")
        self.assertEqual(grenadier.equipment, ["itm_french_musket", "itm_cartridges"])
        self.assertEqual(grenadier.level, 25)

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

    # ---------------- Iteration 1: 兵种树解析、通用 AST 替换与校验 ----------------

    def test_parse_troop_upgrades_and_levels(self):
        """验证 parse_troop_upgrades、trp_ 前缀归一化、level(N) 提取及 AST 坐标回填"""
        decls = parse_troop_upgrades(TROOP_TREE_CODE)
        self.assertEqual(len(decls), 2)
        self.assertEqual(decls[0].base_id, "trp_recruit")
        self.assertEqual(decls[0].target1_id, "trp_fusilier")
        self.assertIsNone(decls[0].target2_id)
        self.assertEqual(decls[0].func_name, "upgrade")
        self.assertIsNotNone(decls[0].ast_coords)

        self.assertEqual(decls[1].base_id, "trp_fusilier")
        self.assertEqual(decls[1].target1_id, "trp_voltigeur")
        self.assertEqual(decls[1].target2_id, "trp_hussar")
        self.assertEqual(decls[1].func_name, "upgrade2")

        troops = parse_troops(TROOP_TREE_CODE)
        by_id = {t.id: t for t in troops}
        self.assertEqual(by_id["trp_recruit"].level, 4)
        self.assertEqual(by_id["trp_recruit"].upgrade_troop_1, "trp_fusilier")
        self.assertIsNone(by_id["trp_recruit"].upgrade_troop_2)
        self.assertIsNotNone(by_id["trp_recruit"].upgrade_ast_coords)

        self.assertEqual(by_id["trp_fusilier"].level, 14)
        self.assertEqual(by_id["trp_fusilier"].upgrade_troop_1, "trp_voltigeur")
        self.assertEqual(by_id["trp_fusilier"].upgrade_troop_2, "trp_hussar")

    def test_patch_troops_source_combined_equipment_and_upgrades(self):
        """验证通用 AST 替换引擎同步写回装备 + upgrade->upgrade2 更新 + 清空为 pass + 末尾追加新声明"""
        target_file = self.root / "module_troops.py"
        target_file.write_text(TROOP_TREE_CODE, encoding="utf-8")

        troops = parse_troops(TROOP_TREE_CODE)
        by_id = {t.id: t for t in troops}

        # 1. recruit: 改装备 + 从 upgrade 扩展为 upgrade2
        recruit = by_id["trp_recruit"]
        recruit.equipment = ["itm_club", "itm_hat"]
        recruit.upgrade_troop_1 = "trp_fusilier"
        recruit.upgrade_troop_2 = "trp_militia_lone"

        # 2. fusilier: 清空两条升级路径（原位替换为 pass）
        fusilier = by_id["trp_fusilier"]
        fusilier.upgrade_troop_1 = None
        fusilier.upgrade_troop_2 = None

        # 3. voltigeur: 原本无 upgrade_ast_coords，新增 upgrade 声明（应追加至文件末尾）
        voltigeur = by_id["trp_voltigeur"]
        voltigeur.upgrade_troop_1 = "trp_hussar"

        tx = save_troops_transaction(
            file_path=target_file,
            modified_troops=[recruit, fusilier, voltigeur],
            backup_dir=self.backup_dir,
            original_mtime=target_file.stat().st_mtime,
        )
        tx.commit()

        patched = target_file.read_text(encoding="utf-8")
        ast.parse(patched)
        self.assertIn('"法军新兵"', patched)
        self.assertIn('upgrade2(troops, "recruit", "fusilier", "militia_lone")', patched)
        self.assertIn("\npass\n", patched)
        self.assertIn('upgrade(troops, "voltigeur", "hussar")', patched)

        # 重新解析验证闭环一致
        reparsed = {t.id: t for t in parse_troops(patched)}
        self.assertEqual(reparsed["trp_recruit"].equipment, ["itm_club", "itm_hat"])
        self.assertEqual(reparsed["trp_recruit"].upgrade_troop_1, "trp_fusilier")
        self.assertEqual(reparsed["trp_recruit"].upgrade_troop_2, "trp_militia_lone")
        self.assertIsNone(reparsed["trp_fusilier"].upgrade_troop_1)
        self.assertIsNone(reparsed["trp_fusilier"].upgrade_troop_2)
        self.assertEqual(reparsed["trp_voltigeur"].upgrade_troop_1, "trp_hussar")

        # 边界检查：仅设 target2 时应自动归一化为单分支 upgrade
        self.assertEqual(format_upgrade_call("trp_a", None, "trp_b"), 'upgrade(troops, "a", "b")')
        self.assertIsNone(format_upgrade_call("trp_a", None, None))
        # 空替换列表应原样返回
        self.assertEqual(apply_ast_replacements("x = 1\n", []), "x = 1\n")

    def test_compiled_txt_parser_troops_upgrade_indices(self):
        """验证 troops.txt 整数 upgrade1/upgrade2 索引正确反查为 trp_id（0 表示无升级）"""
        troops_txt = self.root / "troops.txt"
        troops_txt.write_text(
            "troopsfile version 2\n"
            "3\n"
            "trp_recruit Recruit Recruits 0 0 0 0 1 1 2\n"
            " -1 0 -1 0\n"
            " 1 1 1 1 1\n"
            " 0 0 0 0 0 0 0\n"
            " 0 0 0 0 0 0\n"
            " 0 0 0 0 0 0 0 0\n"
            "trp_fusilier Fusilier Fusiliers 0 0 0 0 1 2 0\n"
            " -1 0 -1 0\n"
            " 1 1 1 1 1\n"
            " 0 0 0 0 0 0 0\n"
            " 0 0 0 0 0 0\n"
            " 0 0 0 0 0 0 0 0\n"
            "trp_hussar Hussar Hussars 0 0 0 0 1 0 0\n"
            " -1 0 -1 0\n"
            " 1 1 1 1 1\n"
            " 0 0 0 0 0 0 0\n"
            " 0 0 0 0 0 0\n"
            " 0 0 0 0 0 0 0 0\n",
            encoding="utf-8",
        )
        troops = CompiledTxtParser.parse_troops_txt(troops_txt)
        self.assertEqual(len(troops), 3)
        self.assertEqual(troops[0].upgrade_troop_1, "trp_fusilier")
        self.assertEqual(troops[0].upgrade_troop_2, "trp_hussar")
        self.assertEqual(troops[1].upgrade_troop_1, "trp_hussar")
        self.assertIsNone(troops[1].upgrade_troop_2)
        self.assertIsNone(troops[2].upgrade_troop_1)
        self.assertIsNone(troops[2].upgrade_troop_2)

    def test_troop_tree_builder_layout_roles_and_five_validations(self):
        """验证 TroopTreeBuilder 阵营分层布局、角色推断及 5 项结构校验（悬空/环路/重复/跨阵营/等级倒挂）"""
        troops = parse_troops(TROOP_TREE_CODE)
        layouts = TroopTreeBuilder.build_faction_layouts(troops)
        self.assertIn("fac_kingdom_1", layouts)

        fac1 = layouts["fac_kingdom_1"]
        self.assertEqual(fac1.roots, ["trp_recruit"])
        # 非英雄孤立兵种计入 isolated，tf_hero 不计入
        self.assertEqual(fac1.isolated, ["trp_militia_lone"])
        self.assertEqual(fac1.nodes["trp_recruit"].tier, 0)
        self.assertEqual(fac1.nodes["trp_fusilier"].tier, 1)
        self.assertEqual(fac1.nodes["trp_voltigeur"].tier, 2)
        self.assertEqual(fac1.nodes["trp_hussar"].tier, 2)

        by_id = {t.id: t for t in troops}
        self.assertEqual(TroopTreeBuilder.infer_role_tag(by_id["trp_recruit"]), "步兵")
        self.assertEqual(TroopTreeBuilder.infer_role_tag(by_id["trp_fusilier"]), "火枪")
        self.assertEqual(TroopTreeBuilder.infer_role_tag(by_id["trp_hussar"]), "骑兵")

        # 构造包含全部 5 类缺陷的兵种树代码
        buggy_code = (
            TROOP_TREE_CODE
            + 'upgrade(troops, "recruit", "fusilier")\n'          # 1. 重复声明 (WARNING)
            + 'upgrade(troops, "voltigeur", "nonexistent_trp")\n' # 2. 悬空目标 (ERROR)
            + 'upgrade(troops, "hussar", "recruit")\n'            # 3. 环路 (ERROR) + 等级倒挂 (20 -> 4, WARNING)
            + 'upgrade(troops, "militia_lone", "prussian_line")\n'  # 4. 跨阵营 (fac_kingdom_1 -> fac_kingdom_2, WARNING)
        )
        buggy_troops = parse_troops(buggy_code)
        buggy_decls = parse_troop_upgrades(buggy_code)

        # 含环路时布局计算仍应安全终止
        buggy_layouts = TroopTreeBuilder.build_faction_layouts(buggy_troops)
        self.assertIn("fac_kingdom_1", buggy_layouts)

        issues = TroopTreeBuilder.validate(buggy_troops, buggy_decls)
        messages = [i.message for i in issues]
        self.assertTrue(any(i.severity == "ERROR" and "不存在" in i.message for i in issues), messages)
        self.assertTrue(any(i.severity == "ERROR" and "死循环" in i.message for i in issues), messages)
        self.assertTrue(any(i.severity == "WARNING" and "重复声明" in i.message for i in issues), messages)
        self.assertTrue(any(i.severity == "WARNING" and "跨阵营" in i.message for i in issues), messages)
        self.assertTrue(any(i.severity == "WARNING" and "等级倒挂" in i.message for i in issues), messages)


    # ---------------- Iteration 2: 物品数值编辑器、位掩码解码与 AST 无损写回 ----------------

    def test_item_codec_damage_bitmask_and_flag_toggles(self):
        """验证伤害 8-bit 编解码、低字节物品类型解码及 flags 无损开关"""
        for val, dtype in ((0, "cut"), (35, "cut"), (42, "pierce"), (28, "blunt"), (255, "pierce")):
            raw = encode_damage_int(val, dtype)
            dec_val, dec_type = decode_damage_int(raw)
            self.assertEqual((dec_val, dec_type), (val, dtype))

        # 0x00010011 -> 低字节 0x11 = itp_type_musket
        self.assertEqual(extract_item_type_from_int(0x00010011), "itp_type_musket")
        self.assertEqual(extract_item_type_from_int(0x00000002), "itp_type_one_handed_wpn")

        flags = "itp_type_one_handed_wpn|itp_primary|itp_custom_mod_flag"
        flags2 = toggle_flag_token(flags, "itp_merchandise", True)
        self.assertIn("itp_merchandise", flags2)
        self.assertIn("itp_custom_mod_flag", flags2)
        flags3 = toggle_flag_token(flags2, "itp_primary", False)
        self.assertNotIn("itp_primary", flags3)
        self.assertIn("itp_custom_mod_flag", flags3)

    def test_parse_items_full_stats_and_patch_utf8_lossless(self):
        """验证 module_items.py 全量数值解析、自定义宏保留、UTF-8 原位替换与事务回读闭环"""
        items_code = """from header_items import *

items = [
  ["charleville_musket", "夏尔维尔火枪", [("musket_mesh", 0)], itp_type_musket|itp_merchandise|itp_primary, itcf_carry_spear, 450, weight(4.25)|abundance(80)|difficulty(0)|spd_rtng(42)|shoot_speed(155)|thrust_damage(78, pierce)|max_ammo(1)|accuracy(75)|custom_mod_macro(9), imodbits_none],
  ["cuirass_heavy", "重型胸甲", [("cuirass_mesh", 0)], itp_type_body_armor|itp_merchandise, 0, 1200, weight(16.0)|head_armor(0)|body_armor(54)|leg_armor(14)|difficulty(9), imodbits_armor],
]
"""
        target = self.root / "module_items.py"
        target.write_text(items_code, encoding="utf-8")

        items = parse_items(items_code)
        self.assertEqual(len(items), 2)

        musket = items[0]
        self.assertEqual(musket.id, "itm_charleville_musket")
        self.assertEqual(musket.item_type, "itp_type_musket")
        self.assertEqual(musket.mesh_name, "musket_mesh")
        self.assertEqual(musket.price, 450)
        self.assertAlmostEqual(musket.stats.weight, 4.25)
        self.assertEqual(musket.stats.abundance, 80)
        self.assertEqual(musket.stats.spd_rtng, 42)
        self.assertEqual(musket.stats.shoot_speed, 155)
        self.assertEqual(musket.stats.thrust_damage, 78)
        self.assertEqual(musket.stats.thrust_damage_type, "pierce")
        self.assertEqual(musket.stats.max_ammo, 1)
        self.assertEqual(musket.stats.accuracy, 75)
        self.assertEqual(musket.stats.extra_tokens, ["custom_mod_macro(9)"])
        self.assertIsNotNone(musket.price_ast_coords)
        self.assertIsNotNone(musket.stats_ast_coords)
        self.assertIsNotNone(musket.flags_ast_coords)

        # 修改火枪价格、伤害类型、增加标签并修改胸甲护甲
        musket.price = 680
        musket.stats.thrust_damage = 92
        musket.stats.thrust_damage_type = "blunt"
        musket.stats.weight = 3.8
        musket.flags = toggle_flag_token(musket.flags, "itp_unique", True)

        cuirass = items[1]
        cuirass.price = 1500
        cuirass.stats.body_armor = 62

        tx = save_items_transaction(
            file_path=target,
            modified_items=[musket, cuirass],
            backup_dir=self.backup_dir,
            original_mtime=target.stat().st_mtime,
        )
        tx.commit()

        patched = target.read_text(encoding="utf-8")
        ast.parse(patched)
        self.assertIn('"夏尔维尔火枪"', patched)
        self.assertIn('"重型胸甲"', patched)
        self.assertIn("custom_mod_macro(9)", patched)
        self.assertIn("itp_unique", patched)
        self.assertIn("thrust_damage(92, blunt)", patched)

        reparsed = {i.id: i for i in parse_items(patched)}
        self.assertEqual(reparsed["itm_charleville_musket"].price, 680)
        self.assertEqual(reparsed["itm_charleville_musket"].stats.thrust_damage, 92)
        self.assertEqual(reparsed["itm_charleville_musket"].stats.thrust_damage_type, "blunt")
        self.assertEqual(reparsed["itm_charleville_musket"].stats.extra_tokens, ["custom_mod_macro(9)"])
        self.assertEqual(reparsed["itm_cuirass_heavy"].stats.body_armor, 62)

    def test_compiled_txt_parser_item_kinds1_full_stats_and_damage_decode(self):
        """验证 item_kinds1.txt 解码类型低字节、护甲、攻速、射速、长度及双伤害位掩码"""
        # flags = 0x10002 (itp_type_one_handed_wpn=2), thrust = 38 pierce (294), swing = 45 blunt (557)
        thrust_raw = encode_damage_int(38, "pierce")
        swing_raw = encode_damage_int(45, "blunt")
        items_txt = self.root / "item_kinds1_full.txt"
        items_txt.write_text(
            "itemsfile version 3\n"
            "1\n"
            f" itm_saber_elite 精锐军刀 精锐军刀 1 saber_mesh 0 {0x10002} 999 750 0 1.800000 90 5 10 2 8 120 105 0 98 0 {thrust_raw} {swing_raw}\n",
            encoding="utf-8",
        )
        items = CompiledTxtParser.parse_item_kinds1(items_txt)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it.item_type, "itp_type_one_handed_wpn")
        self.assertEqual(it.price, 750)
        self.assertAlmostEqual(it.stats.weight, 1.8)
        self.assertEqual(it.stats.abundance, 90)
        self.assertEqual(it.stats.head_armor, 5)
        self.assertEqual(it.stats.body_armor, 10)
        self.assertEqual(it.stats.leg_armor, 2)
        self.assertEqual(it.stats.difficulty, 8)
        self.assertEqual(it.stats.hit_points, 120)
        self.assertEqual(it.stats.spd_rtng, 105)
        self.assertEqual(it.stats.weapon_length, 98)
        self.assertEqual((it.stats.thrust_damage, it.stats.thrust_damage_type), (38, "pierce"))
        self.assertEqual((it.stats.swing_damage, it.stats.swing_damage_type), (45, "blunt"))

    def test_validate_item_stats_overflow_and_anomalies(self):
        """验证物品数值校验：伤害 8 位溢出 ERROR、负价/负重、远程零射速、武器零伤害 WARNING"""
        from core.data_models.models import ItemRef

        bad_items = [
            ItemRef(
                id="itm_overpowered",
                display_name="OP Sword",
                item_type="itp_type_one_handed_wpn",
                price=-10,
                stats=ItemStats(weight=-1.0, swing_damage=300, thrust_damage=260),
            ),
            ItemRef(
                id="itm_broken_musket",
                display_name="Broken Musket",
                item_type="itp_type_musket",
                price=100,
                stats=ItemStats(shoot_speed=0, swing_damage=0, thrust_damage=0),
            ),
        ]
        issues = validate_item_stats(bad_items)
        self.assertTrue(any(i.severity == "ERROR" and "挥砍伤害" in i.message for i in issues))
        self.assertTrue(any(i.severity == "ERROR" and "刺击伤害" in i.message for i in issues))
        self.assertTrue(any(i.severity == "WARNING" and "价格为负数" in i.message for i in issues))
        self.assertTrue(any(i.severity == "WARNING" and "重量为负数" in i.message for i in issues))
        self.assertTrue(any(i.severity == "WARNING" and "shoot_speed" in i.message for i in issues))
        self.assertTrue(any(i.severity == "WARNING" and "伤害均为 0" in i.message for i in issues))

    # ---------------- Phase A: .sco 二进制读写、BRF 只读索引与场景建模体检 ----------------

    def test_sco_binary_roundtrip_elevation_aimesh_and_atomic_save(self):
        """验证 .sco v4 二进制编解码、AI-Mesh 顶点/面解析、地面高度双线性插值、贴地/吸附与并发保护"""
        import struct
        from core.scene_editor.sco_parser import (
            ScoFile,
            ScoMissionObject,
            ScoAiMesh,
            basis_from_yaw,
            load_sco_file,
            parse_sco_bytes,
            save_sco_file,
            serialize_sco_bytes,
        )

        from core.scene_editor.sco_parser import (
            GROUND_PAINT_ELEVATION_MAGIC,
            GROUND_PAINT_MAGIC,
            SCO_MAGIC,
            serialize_ai_mesh_bytes,
        )

        # 构造真实战团格式的 4 顶点 1 四边形面 AI-Mesh 二进制载荷（含半边表与 has_more）
        verts = [(0.0, 0.0, 1.0), (10.0, 0.0, 1.0), (10.0, 10.0, 2.0), (0.0, 10.0, 2.0)]
        ai_raw = serialize_ai_mesh_bytes(ScoAiMesh(vertices=verts, faces=[[0, 1, 2, 3]]))

        # 构造真实战团格式 2x2 ground_elevation 高度图 (z: (0,0)=0, (1,0)=2, (0,1)=4, (1,1)=6) -> 中心(5,5) 高度应为 3.0
        layer_name = b"ground_elevation"
        gp_body = (
            struct.pack("<3I", 1, 2, 2)
            + struct.pack("<iI", GROUND_PAINT_ELEVATION_MAGIC, len(layer_name))
            + layer_name
            + struct.pack("<I", 1)  # enabled=1
            + struct.pack("<2I", 0, 4)  # rle=0, elem_count=4
            + struct.pack("<4f", 0.0, 2.0, 4.0, 6.0)
        )
        gp_raw = struct.pack("<iI", GROUND_PAINT_MAGIC, len(gp_body)) + gp_body

        prop = ScoMissionObject(
            meta_type=0,
            sub_kind_no=12,
            origin=(5.0, 5.0, 12.0),
            id_str="spr_castle_tower",
            variation_id=1,
            variation_id_2=3,
            scale=(1.2, 1.2, 1.5),
        )
        prop.set_yaw_deg(90.0)
        ep = ScoMissionObject(meta_type=1, sub_kind_no=0, origin=(25.0, 25.0, -4.0), id_str="")

        sco = ScoFile(
            version=4,
            has_magic=True,
            objects=[prop, ep],
            ai_mesh=ScoAiMesh(raw_bytes=ai_raw),
            raw_ground_paint_bytes=gp_raw,
        )

        raw = serialize_sco_bytes(sco)
        self.assertEqual(struct.unpack_from("<i", raw, 0)[0], SCO_MAGIC)
        self.assertEqual(SCO_MAGIC, -717)
        parsed = parse_sco_bytes(raw)
        self.assertEqual(serialize_sco_bytes(parsed), raw)
        self.assertEqual(parsed.version, 4)
        self.assertEqual(len(parsed.objects), 2)
        self.assertEqual(parsed.objects[0].id_str, "spr_castle_tower")
        self.assertAlmostEqual(parsed.objects[0].yaw_deg, 90.0, places=3)
        self.assertAlmostEqual(parsed.objects[0].scale[2], 1.5, places=4)
        self.assertEqual(parsed.objects[0].variation_id_2, 3)

        # 验证 AI-Mesh 与地面高度双线性插值
        self.assertEqual(len(parsed.ai_mesh.vertices), 4)
        self.assertEqual(parsed.ai_mesh.faces, [[0, 1, 2, 3]])
        self.assertEqual(parsed.ai_mesh.raw_bytes, ai_raw)
        self.assertEqual(parsed.raw_ground_paint_bytes, gp_raw)

        gz = parsed.get_ground_z(5.0, 5.0, bounds=(0.0, 0.0, 10.0, 10.0))
        self.assertAlmostEqual(gz, 3.0, places=4)

        # 验证一键贴地与吸附 AI-Mesh
        self.assertTrue(parsed.snap_object_to_ground(parsed.objects[0], bounds=(0.0, 0.0, 10.0, 10.0)))
        self.assertAlmostEqual(parsed.objects[0].z, 3.0, places=4)
        self.assertTrue(parsed.snap_object_to_ai_mesh(parsed.objects[1]))
        self.assertAlmostEqual(parsed.objects[1].x, 10.0, places=4)
        self.assertAlmostEqual(parsed.objects[1].y, 10.0, places=4)
        self.assertAlmostEqual(parsed.objects[1].z, 2.0, places=4)

        # 验证原子保存、自动备份与 mtime 并发冲突保护
        sco_path = self.root / "scn_test.sco"
        save_sco_file(sco_path, parsed, backup_dir=self.backup_dir)
        reloaded = load_sco_file(sco_path)
        self.assertEqual(len(reloaded.objects), 2)
        orig_mtime = sco_path.stat().st_mtime

        # 第二次正常保存生成备份
        bak = save_sco_file(sco_path, reloaded, backup_dir=self.backup_dir, original_mtime=orig_mtime)
        self.assertIsNotNone(bak)
        self.assertTrue(bak.exists())

        # 外部修改导致 mtime 变化时应抛出 ConcurrencyConflictError
        time.sleep(0.01)
        sco_path.write_bytes(serialize_sco_bytes(reloaded))
        with self.assertRaises(ConcurrencyConflictError):
            save_sco_file(sco_path, reloaded, backup_dir=self.backup_dir, original_mtime=orig_mtime)

    def test_brf_indexer_and_scene_validator_comprehensive(self):
        """验证只读 BRF 索引（缺失/损坏头/mesh/body/texture）、scenes.txt/scene_props.txt 解析与全量场景体检"""
        import struct
        from core.scene_editor.brf_indexer import index_mod_brfs, parse_scene_props_txt, parse_scenes_txt
        from core.scene_editor.sco_parser import ScoAiMesh, ScoFile, ScoGroundElevation, ScoMissionObject
        from core.validation.scene_validator import SceneValidator

        def _pstr(s: str) -> bytes:
            b = s.encode("ascii")
            return struct.pack("<I", len(b)) + b

        mod_dir = self.root / "SceneMod"
        (mod_dir / "Resource").mkdir(parents=True)
        (mod_dir / "Textures").mkdir(parents=True)
        (mod_dir / "Textures" / "castle_wall.dds").write_bytes(b"DDS ")

        (mod_dir / "module.ini").write_text(
            "load_mod_resource = valid_pack\n"
            "load_mod_resource = broken_pack\n"
            "load_mod_resource = missing_pack\n",
            encoding="utf-8",
        )

        # 构造合法 Warband BRF（含 rfver 头、texture、mesh、body、end）
        valid_brf = (
            _pstr("rfver ") + struct.pack("<i", 1)
            + _pstr("texture") + struct.pack("<i", 2) + _pstr("castle_wall.dds") + struct.pack("<i", 0) + _pstr("missing_tex.dds") + struct.pack("<i", 0)
            + _pstr("mesh") + struct.pack("<i", 1) + _pstr("castle_wall_a") + struct.pack("<4i", 0, 0, 0, 0)
            + _pstr("body") + struct.pack("<i", 1) + _pstr("bo_castle_wall_a") + struct.pack("<2i", 0, 0)
            + _pstr("end")
        )
        (mod_dir / "Resource" / "Valid_Pack.brf").write_bytes(valid_brf)  # 顺便测试 Linux 大小写不敏感匹配
        (mod_dir / "Resource" / "broken_pack.brf").write_bytes(b"NOT_A_VALID_BRF_HEADER_123456")

        brf_idx = index_mod_brfs(mod_dir)
        self.assertEqual(brf_idx.loaded_brf_files, ["Valid_Pack.brf"])
        self.assertEqual(brf_idx.missing_brf_files, ["missing_pack.brf"])
        self.assertIn("broken_pack.brf", brf_idx.invalid_brf_files)
        self.assertIn("castle_wall_a", brf_idx.meshes)
        self.assertIn("bo_castle_wall_a", brf_idx.bodies)

        # 构造 scenes.txt 与 scene_props.txt
        scenes_txt = mod_dir / "scenes.txt"
        scenes_txt.write_text(
            "scenesfile version 1\n"
            "1\n"
            "scn_castle_1 Castle_1 256 none none 0.000000 0.000000 100.000000 100.000000 -100.000000 0x00000000\n"
            "  0\n"
            "  0\n"
            " outer_terrain_plain\n",
            encoding="utf-8",
        )
        props_txt = mod_dir / "scene_props.txt"
        props_txt.write_text(
            "scene_propsfile version 1\n"
            "2\n"
            "spr_castle_wall 0 0 castle_wall_a bo_castle_wall_a 0\n"
            "spr_no_collision 0 0 castle_wall_a bo_missing_body 0\n",
            encoding="utf-8",
        )

        scenes = parse_scenes_txt(scenes_txt)
        props = parse_scene_props_txt(props_txt)
        self.assertEqual(len(scenes), 1)
        self.assertEqual(scenes[0].bounds, (0.0, 0.0, 100.0, 100.0))
        self.assertIn("spr_castle_wall", props)

        res_issues = SceneValidator.validate_mod_resources(brf_idx, props)
        self.assertTrue(any(i.severity == "ERROR" and "missing_pack.brf" in i.message for i in res_issues))
        self.assertTrue(any(i.severity == "ERROR" and "rfver" in i.message for i in res_issues))

        # 构造包含全部 6 类布置问题的 ScoFile
        sco = ScoFile(
            objects=[
                # 1. 悬空未定义 prop + 异常缩小 (0.02x) + 深度埋地
                ScoMissionObject(meta_type=0, id_str="spr_undefined_prop", origin=(20.0, 20.0, -8.0), scale=(0.02, 0.02, 0.02)),
                # 2. 缺失碰撞体引用 + 越界坐标
                ScoMissionObject(meta_type=0, id_str="spr_no_collision", origin=(250.0, 250.0, 0.0), scale=(1.0, 1.0, 1.0)),
                # 3. 重复重叠 EP 0 + 浮空 + 脱离 AI-Mesh
                ScoMissionObject(meta_type=1, sub_kind_no=0, origin=(50.0, 50.0, 8.0)),
                ScoMissionObject(meta_type=1, sub_kind_no=0, origin=(50.1, 50.1, 0.0)),
            ],
            ai_mesh=ScoAiMesh(vertices=[(10.0, 10.0, 0.0), (15.0, 10.0, 0.0), (15.0, 15.0, 0.0)], faces=[[0, 1, 2]]),
            elevation=ScoGroundElevation(size_x=2, size_y=2, heights=[0.0, 0.0, 0.0, 0.0]),
        )
        scn_issues = SceneValidator.validate_scene(
            sco,
            scene_id="scn_castle_1",
            scene_record=scenes[0],
            scene_props=props,
            brf_index=brf_idx,
        )
        cats = {(i.severity, i.category) for i in scn_issues}
        self.assertIn(("ERROR", "SCENE_PROP_REF"), cats)
        self.assertIn(("ERROR", "SCENE_EP"), cats)
        self.assertIn(("WARNING", "SCENE_SCALE"), cats)
        self.assertIn(("WARNING", "SCENE_BOUNDS"), cats)
        self.assertIn(("WARNING", "SCENE_ELEVATION"), cats)
        self.assertIn(("WARNING", "SCENE_AIMESH"), cats)
        self.assertIn(("WARNING", "BRF_BODY_REF"), cats)

    # ---------------- Phase B: BRF 灰模/碰撞体几何提取与 3D 场景快照/相机数学 ----------------

    def test_brf_geometry_mesh_and_collision_body_extraction(self):
        """验证从 Warband BRF 提取静态灰模 (mesh) 与碰撞体 (manifold + sphere) 几何及包围盒"""
        import struct
        from core.scene_editor.brf_geometry import load_brf_geometries

        def _pstr(s: str) -> bytes:
            b = s.encode("ascii")
            return struct.pack("<I", len(b)) + b

        # 构造含 1 个三角形静态灰模（3 positions, 0 skin, 0 frames, 3 verts @ 4-byte pos_idx stride, 1 face）
        # 以及 2 个碰撞体：bo_wall_manifold (manifold quad -> 2 tris) 和 bo_boulder (sphere -> 8 tris)
        mesh_payload = (
            struct.pack("<i", 1)
            + _pstr("tower_gray")
            + struct.pack("<I", 0)
            + _pstr("stone_mat")
            + struct.pack("<i", 3)
            + struct.pack("<3f", 0.0, 0.0, 0.0)
            + struct.pack("<3f", 2.0, 0.0, 0.0)
            + struct.pack("<3f", 0.0, 0.0, 4.0)
            + struct.pack("<i", 0)  # num_skin
            + struct.pack("<i", 0)  # num_frames
            + struct.pack("<i", 3)  # num_verts
            + struct.pack("<3i", 0, 1, 2)
            + struct.pack("<i", 1)  # num_faces
            + struct.pack("<3i", 0, 1, 2)
        )

        body_payload = (
            struct.pack("<i", 2)
            + _pstr("bo_wall_manifold")
            + _pstr("manifold")
            + struct.pack("<i", 4)
            + struct.pack("<3f", 0.0, 0.0, 0.0)
            + struct.pack("<3f", 3.0, 0.0, 0.0)
            + struct.pack("<3f", 3.0, 0.0, 5.0)
            + struct.pack("<3f", 0.0, 0.0, 5.0)
            + struct.pack("<i", 1)  # 1 quad face
            + struct.pack("<3i", 0, 0, 4)
            + struct.pack("<4i", 0, 1, 2, 3)
            + _pstr("bo_boulder")
            + _pstr("sphere")
            + struct.pack("<4fi", 1.5, 0.0, 0.0, 1.5, 0)
        )

        brf_bytes = (
            _pstr("rfver ") + struct.pack("<i", 1)
            + _pstr("mesh") + mesh_payload
            + _pstr("body") + body_payload
            + _pstr("end")
        )
        brf_file = self.root / "geom_test.brf"
        brf_file.write_bytes(brf_bytes)

        meshes, bodies = load_brf_geometries(brf_file)
        self.assertIn("tower_gray", meshes)
        self.assertEqual(len(meshes["tower_gray"].vertices), 3)
        self.assertEqual(meshes["tower_gray"].triangles, [(0, 1, 2)])
        self.assertEqual(meshes["tower_gray"].bbox_max, (2.0, 0.0, 4.0))

        self.assertIn("bo_wall_manifold", bodies)
        self.assertEqual(len(bodies["bo_wall_manifold"].triangles), 2)
        self.assertIn("bo_boulder", bodies)
        self.assertEqual(len(bodies["bo_boulder"].triangles), 8)

    def test_scene_3d_snapshot_transform_terrain_and_camera(self):
        """验证 3D 变换、地形网格降采样、OrbitFlyCamera 漫游/聚焦及 Scene3DSnapshot 组装"""
        from core.scene_editor.brf_geometry import make_unit_box_geometry
        from core.scene_editor.brf_indexer import ScenePropRecord, SceneRecord
        from core.scene_editor.sco_parser import ScoAiMesh, ScoFile, ScoGroundElevation, ScoMissionObject
        from core.scene_editor.scene_3d_data import (
            OrbitFlyCamera,
            build_scene_3d_snapshot,
            build_terrain_triangles,
            transform_point,
        )

        # 1. 验证缩放 + 90度偏航 + 平移变换: (1, 0, 0) * scale(2,1,1) rot +90° -> (0, 2, 0) + (10, 5, 1) = (10, 7, 1)
        obj = ScoMissionObject(meta_type=0, id_str="spr_tower", origin=(10.0, 5.0, 1.0), scale=(2.0, 1.0, 1.0))
        obj.set_yaw_deg(90.0)
        wx, wy, wz = transform_point(obj, (1.0, 0.0, 0.0))
        self.assertAlmostEqual(wx, 10.0, places=4)
        self.assertAlmostEqual(wy, 7.0, places=4)
        self.assertAlmostEqual(wz, 1.0, places=4)

        # 2. 验证地形三角化与大网格自动降采样上限 (max_grid=8 -> 7*7*2 = 98 tris)
        elev = ScoGroundElevation(size_x=20, size_y=20, heights=[1.5] * 400)
        terr = build_terrain_triangles(elev, bounds=(0.0, 0.0, 100.0, 100.0), max_grid=8)
        self.assertEqual(len(terr.vertices), 64)
        self.assertEqual(len(terr.triangles), 98)

        # 3. 验证 OrbitFlyCamera 聚焦与 WASD 移动
        cam = OrbitFlyCamera()
        cam.focus_on(10.0, 20.0, 5.0, distance=10.0)
        tx, ty, tz = cam.view_target(10.0)
        self.assertAlmostEqual(tx, 10.0, places=3)
        self.assertAlmostEqual(ty, 20.0, places=3)
        self.assertAlmostEqual(tz, 5.0, places=3)
        cam.rotate(45.0, -100.0)  # pitch 应被钳制在 -89°
        self.assertEqual(cam.pitch_deg, -89.0)

        # 4. 验证 Scene3DSnapshot 命中真实 BRF 灰模、碰撞体与回退盒体
        sco = ScoFile(
            objects=[
                obj,
                ScoMissionObject(meta_type=0, id_str="spr_unknown_box", origin=(20.0, 20.0, 0.0)),
                ScoMissionObject(meta_type=1, sub_kind_no=0, origin=(12.0, 12.0, 1.5)),
            ],
            ai_mesh=ScoAiMesh(vertices=[(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0)], faces=[[0, 1, 2, 3]]),
            elevation=elev,
        )
        props = {"spr_tower": ScenePropRecord(id="spr_tower", mesh_name="tower_mesh", collision_body="bo_tower")}
        snap = build_scene_3d_snapshot(
            sco,
            scene_record=SceneRecord(id="scn_test", display_name="Test", min_x=0, min_y=0, max_x=100, max_y=100),
            scene_props=props,
            brf_meshes={"tower_mesh": make_unit_box_geometry("tower_mesh")},
            brf_bodies={"bo_tower": make_unit_box_geometry("bo_tower", kind="body")},
            flagged_indices={2: "WARNING"},
        )
        self.assertEqual(len(snap.props), 2)
        self.assertTrue(snap.props[0].is_real_brf_mesh)
        self.assertIsNotNone(snap.props[0].collision_geom)
        self.assertFalse(snap.props[1].is_real_brf_mesh)
        self.assertEqual(len(snap.aimesh_triangles), 2)
        self.assertEqual(len(snap.entry_points), 1)
        self.assertEqual(snap.entry_points[0][2], "WARNING")

    def test_software_3d_projection_and_render_list(self):
        """验证零依赖纯 Python 3D 透视投影、近平面裁剪、画家算法深度排序与图层开关"""
        from core.scene_editor.brf_geometry import make_unit_box_geometry
        from core.scene_editor.brf_indexer import ScenePropRecord, SceneRecord
        from core.scene_editor.sco_parser import ScoAiMesh, ScoFile, ScoGroundElevation, ScoMissionObject
        from core.scene_editor.scene_3d_data import (
            OrbitFlyCamera,
            build_scene_3d_snapshot,
            build_software_render_list,
            project_point_perspective,
        )

        # 相机位于 (0, -20, 0)，平视 +Y 方向 (yaw=90, pitch=0)
        cam = OrbitFlyCamera(x=0.0, y=-20.0, z=0.0, yaw_deg=90.0, pitch_deg=0.0)
        # 正前方点应投影到屏幕中心 (400, 300)
        p_center = project_point_perspective(cam, (0.0, 0.0, 0.0), 800, 600)
        self.assertIsNotNone(p_center)
        self.assertAlmostEqual(p_center[0], 400.0, places=3)
        self.assertAlmostEqual(p_center[1], 300.0, places=3)
        self.assertAlmostEqual(p_center[2], 20.0, places=3)

        # 相机背后点应被近平面裁剪返回 None
        self.assertIsNone(project_point_perspective(cam, (0.0, -25.0, 0.0), 800, 600))

        # 构造含近/远两个物件、AI-Mesh、地形与 EP 的场景快照
        near_obj = ScoMissionObject(meta_type=0, id_str="spr_near", origin=(0.0, -5.0, 0.0))
        far_obj = ScoMissionObject(meta_type=0, id_str="spr_far", origin=(0.0, 20.0, 0.0))
        ep_obj = ScoMissionObject(meta_type=1, sub_kind_no=0, origin=(2.0, 0.0, 0.0))
        sco = ScoFile(
            objects=[near_obj, far_obj, ep_obj],
            ai_mesh=ScoAiMesh(vertices=[(-5, -5, 0), (5, -5, 0), (5, 5, 0), (-5, 5, 0)], faces=[[0, 1, 2, 3]]),
            elevation=ScoGroundElevation(size_x=2, size_y=2, heights=[0.0, 0.0, 0.0, 0.0]),
        )
        props = {
            "spr_near": ScenePropRecord(id="spr_near", mesh_name="box_m", collision_body="bo_box"),
            "spr_far": ScenePropRecord(id="spr_far", mesh_name="box_m", collision_body="0"),
        }
        snap = build_scene_3d_snapshot(
            sco,
            scene_record=SceneRecord(id="scn_sw", display_name="SW", min_x=-10, min_y=-10, max_x=30, max_y=30),
            scene_props=props,
            brf_meshes={"box_m": make_unit_box_geometry("box_m")},
            brf_bodies={"bo_box": make_unit_box_geometry("bo_box", kind="body")},
        )

        tris, segs = build_software_render_list(snap, cam, 800, 600, selected_index=0)
        self.assertGreater(len(tris), 20)
        self.assertGreater(len(segs), 10)
        # 验证画家算法按 depth 降序排列（远面先画，近面后画）
        depths = [t.depth for t in tris]
        self.assertEqual(depths, sorted(depths, reverse=True))

        # 关闭所有面图层时应返回 0 个三角形
        tris_off, _ = build_software_render_list(
            snap, cam, 800, 600,
            show_terrain=False, show_gray_models=False, show_aimesh=False,
        )
        self.assertEqual(len(tris_off), 0)


    def test_brf_geometry_skips_rigged_mesh_and_supports_extended_strides(self):
        import struct
        from core.scene_editor.brf_geometry import load_brf_geometries

        def _s(text: str) -> bytes:
            raw = text.encode("ascii")
            return struct.pack("<I", len(raw)) + raw

        with tempfile.TemporaryDirectory() as td:
            brf_path = Path(td) / "mixed_props.brf"
            buf = bytearray()
            buf += _s("rfver ") + struct.pack("<i", 1)
            buf += _s("mesh") + struct.pack("<i", 3)

            # Mesh 1: rigged armor (flat 12-byte rigging table, 16-byte compact vertex stride)
            buf += _s("armor_rigged_flat")
            buf += struct.pack("<I", 0)
            buf += _s("mat_armor")
            buf += struct.pack("<i", 3)
            for pt in [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)]:
                buf += struct.pack("<3f", *pt)
            buf += struct.pack("<i", 2)  # num_skin = 2 (flat: pos_idx, bone_idx, weight)
            buf += struct.pack("<iif", 0, 1, 1.0)
            buf += struct.pack("<iif", 1, 2, 0.5)
            buf += struct.pack("<i", 0)  # num_frames
            buf += struct.pack("<i", 3)  # num_verts (stride 16)
            for vi in range(3):
                buf += struct.pack("<iI2f", vi, 0xFFFFFFFF, 0.0, 0.0)
            buf += struct.pack("<i", 1)
            buf += struct.pack("<3i", 0, 1, 2)

            # Mesh 2: rigged armor (per-bone grouped rigging table)
            buf += _s("armor_rigged_bone")
            buf += struct.pack("<I", 0)
            buf += _s("mat_armor")
            buf += struct.pack("<i", 3)
            for pt in [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0)]:
                buf += struct.pack("<3f", *pt)
            buf += struct.pack("<i", 1)  # 1 bone group
            buf += struct.pack("<2i", 0, 2)  # bone 0, 2 weights
            buf += struct.pack("<if", 0, 1.0)
            buf += struct.pack("<if", 1, 1.0)
            buf += struct.pack("<i", 0)  # num_frames
            buf += struct.pack("<i", 3)  # num_verts (stride 44)
            for vi in range(3):
                buf += struct.pack("<i", vi) + (b"\x00" * 40)
            buf += struct.pack("<i", 1)
            buf += struct.pack("<3i", 0, 1, 2)

            # Mesh 3: static scene prop after rigged meshes (must NOT be dropped)
            buf += _s("castle_gate_static")
            buf += struct.pack("<I", 0)
            buf += _s("mat_stone")
            buf += struct.pack("<i", 3)
            for pt in [(0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (2.0, 0.0, 5.0)]:
                buf += struct.pack("<3f", *pt)
            buf += struct.pack("<i", 0)  # num_skin
            buf += struct.pack("<i", 0)  # num_frames
            buf += struct.pack("<i", 3)  # num_verts (stride 44)
            for vi in range(3):
                buf += struct.pack("<i", vi) + (b"\x00" * 40)
            buf += struct.pack("<i", 1)
            buf += struct.pack("<3i", 0, 1, 2)

            buf += _s("end")
            brf_path.write_bytes(bytes(buf))

            meshes, _ = load_brf_geometries(brf_path)
            self.assertIn("armor_rigged_flat", meshes)
            self.assertIn("armor_rigged_bone", meshes)
            self.assertIn("castle_gate_static", meshes)
            self.assertEqual(len(meshes["castle_gate_static"].triangles), 1)

    def test_collect_required_brf_files_lazy_resolution(self):
        from core.scene_editor.brf_geometry import collect_required_brf_files
        from core.scene_editor.brf_indexer import BrfIndex, ScenePropRecord
        from core.scene_editor.sco_parser import ScoFile, ScoMissionObject

        sco = ScoFile(
            objects=[
                ScoMissionObject(meta_type=0, id_str="spr_keep"),
                ScoMissionObject(meta_type=1, sub_kind_no=0, id_str=""),
                ScoMissionObject(meta_type=4, id_str="oak_tree_a"),
            ]
        )
        props = {
            "spr_keep": ScenePropRecord(id="spr_keep", mesh_name="keep_mesh", collision_body="bo_keep"),
        }
        idx = BrfIndex(
            mesh_to_brf={
                "keep_mesh": "castle_props.brf",
                "oak_tree_a": "flora.brf",
                "unused_mesh": "huge_unused.brf",
            },
            body_to_brf={
                "bo_keep": "castle_bodies.brf",
                "bo_unused": "huge_unused.brf",
            },
        )
        needed = collect_required_brf_files(sco, props, idx)
        self.assertEqual(needed, {"castle_props.brf", "castle_bodies.brf", "flora.brf"})
        self.assertNotIn("huge_unused.brf", needed)

if __name__ == "__main__":
    unittest.main()

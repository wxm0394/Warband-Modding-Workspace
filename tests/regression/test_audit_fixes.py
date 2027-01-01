"""回归测试：代码审核高/中/低优先级修复项全覆盖。"""
import json
import math
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import workspace
from core.context import ProjectContext, get_common_warband_paths
from core.data_models.models import AstCoordinates, Troop
from core.module_source_parser.writer import (
    apply_ast_replacements,
    patch_troops_source,
    read_source_with_encoding,
    save_troops_transaction,
)
from core.scene_editor.brf_geometry import load_brf_geometries
from core.scene_editor.sco_parser import (
    SCO_MAGIC,
    ScoFile,
    ScoMissionObject,
    parse_sco_bytes,
    save_sco_file,
)


def _len_str(s: str) -> bytes:
    b = s.encode("ascii")
    return struct.pack("<i", len(b)) + b


def _make_mesh_record(name: str, positions, tris) -> bytes:
    chunks = [
        _len_str(name),
        struct.pack("<I", 0),
        _len_str("mat_default"),
        struct.pack("<i", len(positions)),
    ]
    for p in positions:
        chunks.append(struct.pack("<3f", *p))
    chunks.append(struct.pack("<i", 0))  # num_skin
    chunks.append(struct.pack("<i", 0))  # num_frames
    chunks.append(struct.pack("<i", len(positions)))  # num_verts
    for vi in range(len(positions)):
        # 28-byte compact vertex (pos_idx + 24 padding bytes)
        chunks.append(struct.pack("<i", vi) + b"\x00" * 24)
    chunks.append(struct.pack("<i", len(tris)))
    for t in tris:
        chunks.append(struct.pack("<3i", *t))
    return b"".join(chunks)


class TestAuditFixes(unittest.TestCase):
    def test_gpu_software_env_is_opt_in_only(self):
        env = {}
        self.assertFalse(workspace.configure_qt_opengl_env(argv=["workspace.py"], environ=env))
        self.assertNotIn("LIBGL_ALWAYS_SOFTWARE", env)
        self.assertNotIn("QT_XCB_FORCE_SOFTWARE_OPENGL", env)
        self.assertNotIn("QT_QUICK_BACKEND", env)

        # 显式开启 WARBAND_FORCE_SOFTWARE_GL=1 时通过 setdefault 写入，不覆盖用户自定义值
        env_sw = {"WARBAND_FORCE_SOFTWARE_GL": "1", "QT_QUICK_BACKEND": "custom"}
        self.assertTrue(workspace.configure_qt_opengl_env(argv=["workspace.py"], environ=env_sw))
        self.assertEqual(env_sw["LIBGL_ALWAYS_SOFTWARE"], "1")
        self.assertEqual(env_sw["QT_XCB_FORCE_SOFTWARE_OPENGL"], "1")
        self.assertEqual(env_sw["QT_QUICK_BACKEND"], "custom")

        # --software-gl 参数同样触发
        env_flag = {}
        self.assertTrue(workspace.configure_qt_opengl_env(argv=["workspace.py", "--software-gl"], environ=env_flag))
        self.assertEqual(env_flag["LIBGL_ALWAYS_SOFTWARE"], "1")

    def test_sco_version_upper_bound_and_atomic_save_changelog(self):
        bad_ver_bytes = struct.pack("<3i", SCO_MAGIC, 999, 0)
        with self.assertRaises(ValueError):
            parse_sco_bytes(bad_ver_bytes)

        neg_ver_bytes = struct.pack("<3i", SCO_MAGIC, -1, 0)
        with self.assertRaises(ValueError):
            parse_sco_bytes(neg_ver_bytes)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sco_path = root / "scn_audit.sco"
            bak_dir = root / "backups"
            sco = ScoFile(
                version=4,
                has_magic=True,
                objects=[ScoMissionObject(meta_type=1, sub_kind_no=0, origin=(1.0, 2.0, 3.0))],
            )
            # 连续两次保存验证 backup + changelog.jsonl 写入且无残留 .tmp 文件
            save_sco_file(sco_path, sco, backup_dir=bak_dir)
            bak = save_sco_file(sco_path, sco, backup_dir=bak_dir)
            self.assertIsNotNone(bak)
            self.assertTrue(bak.exists())
            self.assertEqual(list(root.glob("*.tmp")), [])

            log_path = bak_dir / "changelog.jsonl"
            self.assertTrue(log_path.exists())
            entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[-1]["file"], str(sco_path.resolve()))
            self.assertEqual(entries[-1]["backup"], str(bak))

    def test_context_windows_vs_linux_paths_and_launch_command(self):
        win_paths = get_common_warband_paths("win32")
        self.assertTrue(any("Program Files" in str(p) for p in win_paths[:4]))

        with tempfile.TemporaryDirectory() as td:
            wb_root = Path(td) / "Warband"
            mod_dir = wb_root / "Modules" / "Native"
            mod_dir.mkdir(parents=True)
            (wb_root / "mb_warband.exe").write_bytes(b"MZ")

            with mock.patch("core.context.sys.platform", "win32"):
                ctx_win = ProjectContext.auto_detect(mod_dir)
            self.assertNotIn("wine ", ctx_win.config.launch_command)
            self.assertIn("mb_warband.exe", ctx_win.config.launch_command)
            self.assertIn('-module "Native"', ctx_win.config.launch_command)

            with mock.patch("core.context.sys.platform", "linux"):
                ctx_lin = ProjectContext.auto_detect(mod_dir)
            self.assertTrue(ctx_lin.config.launch_command.startswith("wine "))

    def test_writer_non_utf8_encoding_overlap_guard_and_upgrade_insertion(self):
        # 1. 重叠区间抛 ValueError
        src = "troops = [\n  ['a', 'b'],\n]\n"
        c1 = AstCoordinates(lineno=2, col_offset=2, end_lineno=2, end_col_offset=10)
        c2 = AstCoordinates(lineno=2, col_offset=5, end_lineno=2, end_col_offset=12)
        with self.assertRaises(ValueError):
            apply_ast_replacements(src, [(c1, "X"), (c2, "Y")])

        # 2. 非 UTF-8 (GB18030) 源码读取与事务写回保留编码
        gbk_src = '# -*- coding: gb18030 -*-\n# 骑砍中文注释\ntroops = [\n  ["swadian_recruit", "斯瓦迪亚新兵", "斯瓦迪亚新兵", 0, 0, 0, 1, [itm_sword], 0, 0, 0, 0],\n]\n\nif __name__ == "__main__":\n    print("ok")\n'
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "module_troops.py"
            p.write_bytes(gbk_src.encode("gb18030"))
            text, enc = read_source_with_encoding(p)
            self.assertEqual(enc, "gb18030")
            self.assertIn("斯瓦迪亚新兵", text)

            # patch_troops_source 应把新 upgrade 插在 if __name__ == "__main__" 之前
            t = Troop(
                id="trp_swadian_recruit",
                name_singular="斯瓦迪亚新兵",
                name_plural="斯瓦迪亚新兵",
                equipment=["itm_sword"],
                upgrade_troop_1="trp_swadian_militia",
            )
            tx = save_troops_transaction(p, [t], backup_dir=Path(td) / "bak")
            tx.commit()
            raw_after = p.read_bytes()
            decoded_after = raw_after.decode("gb18030")
            self.assertIn('upgrade(troops, "swadian_recruit", "swadian_militia")', decoded_after)
            self.assertLess(
                decoded_after.index('upgrade(troops, "swadian_recruit", "swadian_militia")'),
                decoded_after.index('if __name__ == "__main__":'),
            )

    def test_brf_geometry_filters_nan_and_recovers_after_bad_mesh(self):
        # 构造包含 NaN 顶点与紧随坏网格之后的合法网格的 BRF 文件
        mesh_with_nan = _make_mesh_record(
            "mesh_nan_mix",
            [
                (0.0, 0.0, 0.0),
                (1.0, 0.0, 0.0),
                (0.0, 1.0, 0.0),
                (float("nan"), 0.0, 0.0),
            ],
            [(0, 1, 2), (0, 1, 3)],
        )
        # 故意构造无法匹配步长的损坏网格
        bad_mesh = (
            _len_str("mesh_broken")
            + struct.pack("<I", 0)
            + _len_str("mat_bad")
            + struct.pack("<i", 1)
            + struct.pack("<3f", 0.0, 0.0, 0.0)
            + struct.pack("<3i", 0, 0, 2)  # skin=0, frames=0, num_verts=2
            + b"\xff" * 18  # 损坏步长数据
        )
        mesh_after = _make_mesh_record(
            "mesh_after_bad",
            [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (0.0, 2.0, 0.0)],
            [(0, 1, 2)],
        )

        mesh_payload = struct.pack("<i", 3) + mesh_with_nan + bad_mesh + mesh_after
        brf_bytes = (
            _len_str("rfver ")
            + struct.pack("<i", 1)
            + _len_str("mesh")
            + mesh_payload
            + _len_str("end")
        )

        with tempfile.TemporaryDirectory() as td:
            bp = Path(td) / "test_audit.brf"
            bp.write_bytes(brf_bytes)
            meshes, _bodies = load_brf_geometries(bp)

            self.assertIn("mesh_nan_mix", meshes)
            g = meshes["mesh_nan_mix"]
            self.assertEqual(len(g.vertices), 3)
            self.assertEqual(len(g.triangles), 1)
            self.assertTrue(all(math.isfinite(c) for v in g.vertices for c in v))

            # 单个损坏网格后仍能恢复解析后续合法网格
            self.assertIn("mesh_after_bad", meshes)
            self.assertEqual(len(meshes["mesh_after_bad"].triangles), 1)

    def test_repo_hygiene_license_and_gitignore(self):
        repo_root = Path(__file__).resolve().parents[2]
        self.assertTrue((repo_root / "LICENSE").exists())
        gi = (repo_root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".venv/", gi)
        self.assertNotIn("lexile_ruby_mvp/", gi)
        self.assertEqual(gi.splitlines().count("__pycache__/"), 1)


if __name__ == "__main__":
    unittest.main()

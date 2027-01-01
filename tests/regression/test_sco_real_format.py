"""回归测试：真实 Mount & Blade: Warband .sco 二进制格式（-717 / -11873882 / RLE Ground Paint / AI-Mesh / ScoHeal）。"""

import struct
import tempfile
import unittest
from pathlib import Path

from core.scene_editor.sco_heal import heal_sco_document, heal_sco_file, inspect_sco_health
from core.scene_editor.sco_parser import (
    AI_MESH_NO_FACE,
    GROUND_PAINT_ELEVATION_MAGIC,
    GROUND_PAINT_LEVELING_MAGIC,
    GROUND_PAINT_MAGIC,
    SCO_MAGIC,
    ScoAiMesh,
    ScoFile,
    ScoMissionObject,
    load_sco_file,
    merge_terrain_keep_material,
    parse_sco_bytes,
    serialize_ai_mesh_bytes,
    serialize_sco_bytes,
)


def _pack_rgltag(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def _build_real_warband_gp_block(
    size_x: int,
    size_y: int,
    *,
    include_disabled: bool = True,
    turf_rle: bytes = b"",
    leveling_rle: bytes = b"",
    elevation_rle: bytes = b"",
) -> bytes:
    """构造严格符合战团引擎 0xFF4AD1A6 规范的 Ground Paint 二进制块（含稀疏 RLE 层与关闭层）。"""
    layers = []
    if include_disabled:
        layers.append((0, "gray_stone", 0, b""))
    if turf_rle:
        layers.append((2, "turf", 1, turf_rle))
    if leveling_rle:
        layers.append((GROUND_PAINT_LEVELING_MAGIC, "ground_leveling", 1, leveling_rle))
    if elevation_rle:
        layers.append((GROUND_PAINT_ELEVATION_MAGIC, "ground_elevation", 1, elevation_rle))

    body = [struct.pack("<3I", len(layers), size_x, size_y)]
    for lyr_no, name, enabled, rle_data in layers:
        body.append(struct.pack("<i", lyr_no))
        body.append(_pack_rgltag(name))
        body.append(struct.pack("<I", enabled))
        if enabled:
            body.append(rle_data)
    body_bytes = b"".join(body)
    return struct.pack("<iI", GROUND_PAINT_MAGIC, len(body_bytes)) + body_bytes


def _build_real_warband_ai_mesh_with_has_more() -> bytes:
    """构造含 2 个共享边三角形、真实半边表、以及 has_more=1 + ai_mesh_id 字段的战团 AI-Mesh 载荷。"""
    verts = [
        (0.0, 0.0, 1.0),
        (10.0, 0.0, 1.0),
        (10.0, 10.0, 2.0),
        (0.0, 10.0, 2.0),
    ]
    # 5 条边：
    # e0: (0,1) boundary [f0, -10000]
    # e1: (1,2) boundary [f0, -10000]
    # e2: (2,0) shared   [f0, f1]
    # e3: (2,3) boundary [f1, -10000]
    # e4: (3,0) boundary [f1, -10000]
    edges = [
        (1, 0, 1, 0, AI_MESH_NO_FACE),
        (1, 1, 2, 0, AI_MESH_NO_FACE),
        (2, 2, 0, 0, 1),
        (1, 2, 3, 1, AI_MESH_NO_FACE),
        (1, 3, 0, 1, AI_MESH_NO_FACE),
    ]
    chunks = [struct.pack("<I", len(verts))]
    for v in verts:
        chunks.append(struct.pack("<3f", *v))
    chunks.append(struct.pack("<I", len(edges)))
    for e in edges:
        chunks.append(struct.pack("<5i", *e))
    chunks.append(struct.pack("<I", 2))
    # face 0: verts [0,1,2], edges [0,1,2], has_more=1, ai_mesh_id=7
    chunks.append(struct.pack("<I3I3III", 3, 0, 1, 2, 0, 1, 2, 1, 7))
    # face 1: verts [0,2,3], edges [2,3,4], has_more=0
    chunks.append(struct.pack("<I3I3II", 3, 0, 2, 3, 2, 3, 4, 0))
    return b"".join(chunks)


class TestRealWarbandScoFormat(unittest.TestCase):
    def test_magic_constants_match_warband_engine(self):
        self.assertEqual(SCO_MAGIC, -717)
        self.assertEqual(struct.pack("<i", SCO_MAGIC), b"\x33\xfd\xff\xff")
        self.assertEqual(GROUND_PAINT_MAGIC, -11873882)
        self.assertEqual(struct.pack("<i", GROUND_PAINT_MAGIC), b"\xa6\xd1\x4a\xff")
        self.assertEqual(GROUND_PAINT_ELEVATION_MAGIC, -7793)
        self.assertEqual(GROUND_PAINT_LEVELING_MAGIC, -12565)
        self.assertEqual(AI_MESH_NO_FACE, -10000)

    def test_real_v4_sco_lossless_roundtrip_with_rle_ground_paint_and_aimesh(self):
        """验证真实战团 v4 .sco（-717 头 + AI-Mesh edges/has_more + 稀疏 RLE Ground Paint）100% 字节无损往返。"""
        # 3x2 网格（6 个单元）
        # turf (uint8 RLE): 跳过 2 个 0 -> 写 2 个值 [128, 255] -> 跳过尾部 2 个 0
        turf_rle = struct.pack("<2I2BI", 2, 2, 128, 255, 2)
        # ground_leveling (uint32 RLE): 跳过 1 个白 -> 写 1 个 RGB -> 跳过尾部 4 个白
        leveling_rle = struct.pack("<2III", 1, 1, 0xFF804000, 4)
        # ground_elevation (float32 多段稀疏 RLE):
        # 跳过 1 个 0.0 -> 写 2 个 [2.5, 5.0] -> 跳过 1 个 0.0 -> 写 2 个 [-1.5, 4.0]
        elev_rle = (
            struct.pack("<2I2f", 1, 2, 2.5, 5.0)
            + struct.pack("<2I2f", 1, 2, -1.5, 4.0)
        )
        gp_block = _build_real_warband_gp_block(
            3,
            2,
            include_disabled=True,
            turf_rle=turf_rle,
            leveling_rle=leveling_rle,
            elevation_rle=elev_rle,
        )
        ai_payload = _build_real_warband_ai_mesh_with_has_more()

        # 手工按真实战团二进制布局拼装整份 .sco
        obj_bytes = (
            struct.pack("<3i", 0, 12, 0x094AEF80)
            + struct.pack("<12f", 1, 0, 0, 0, 1, 0, 0, 0, 1, 12.5, 24.0, 3.0)
            + _pack_rgltag("spr_castle_gate")
            + struct.pack("<2i", 0, 0)
            + struct.pack("<3f", 1.0, 1.0, 1.0)
        )
        raw_sco = (
            struct.pack("<3i", SCO_MAGIC, 4, 1)
            + obj_bytes
            + struct.pack("<i", len(ai_payload))
            + ai_payload
            + gp_block
        )

        parsed = parse_sco_bytes(raw_sco)
        self.assertTrue(parsed.has_magic)
        self.assertEqual(parsed.version, 4)
        self.assertEqual(len(parsed.objects), 1)
        self.assertEqual(parsed.objects[0].id_str, "spr_castle_gate")
        self.assertTrue(parsed.has_ai_mesh_section)
        self.assertEqual(len(parsed.ai_mesh.vertices), 4)
        self.assertEqual(parsed.ai_mesh.faces, [[0, 1, 2], [0, 2, 3]])
        self.assertEqual(parsed.ai_mesh.raw_bytes, ai_payload)
        self.assertEqual(parsed.raw_ground_paint_bytes, gp_block)
        self.assertEqual(parsed.trailing_bytes, b"")

        # 核对稀疏 RLE 解码后的 3x2 高程数组
        self.assertTrue(parsed.elevation.is_valid())
        self.assertEqual((parsed.elevation.size_x, parsed.elevation.size_y), (3, 2))
        self.assertEqual(parsed.elevation.heights, [0.0, 2.5, 5.0, 0.0, -1.5, 4.0])

        # 100% 字节级无损往返
        re_serialized = serialize_sco_bytes(parsed)
        self.assertEqual(re_serialized, raw_sco)

    def test_real_v4_interior_and_v3_without_aimesh_roundtrip(self):
        """验证室内场景（无 Ground Paint）与 v3 无 AI-Mesh 场景均 100% 字节级无损往返。"""
        # 1. v4 室内场景：有 AI-Mesh，无 Ground Paint（文件直接结束，不得追加多余 0 字节）
        ai_payload = serialize_ai_mesh_bytes(
            ScoAiMesh(
                vertices=[(0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (4.0, 4.0, 0.0)],
                faces=[[0, 1, 2]],
            )
        )
        raw_interior = (
            struct.pack("<3i", SCO_MAGIC, 4, 0)
            + struct.pack("<i", len(ai_payload))
            + ai_payload
        )
        parsed_int = parse_sco_bytes(raw_interior)
        self.assertEqual(parsed_int.raw_ground_paint_bytes, b"")
        self.assertEqual(parsed_int.trailing_bytes, b"")
        self.assertEqual(serialize_sco_bytes(parsed_int), raw_interior)

        # 2. v3 场景：无 AI-Mesh 段，物件后直接接 GROUND_PAINT_MAGIC
        elev_rle = struct.pack("<2I4f", 0, 4, 1.0, 2.0, 3.0, 4.0)
        gp_block = _build_real_warband_gp_block(2, 2, include_disabled=False, elevation_rle=elev_rle)
        raw_v3 = struct.pack("<3i", SCO_MAGIC, 3, 0) + gp_block
        parsed_v3 = parse_sco_bytes(raw_v3)
        self.assertEqual(parsed_v3.version, 3)
        self.assertFalse(parsed_v3.has_ai_mesh_section)
        self.assertEqual(parsed_v3.elevation.heights, [1.0, 2.0, 3.0, 4.0])
        self.assertEqual(serialize_sco_bytes(parsed_v3), raw_v3)

    def test_serialize_ai_mesh_bytes_emits_valid_warband_edges_and_faces(self):
        """验证 serialize_ai_mesh_bytes() 输出真实战团边表（共享边 face_count=2，边界边补 -10000）及面结构。"""
        verts = [(0.0, 0.0, 0.0), (5.0, 0.0, 0.0), (5.0, 5.0, 0.0), (0.0, 5.0, 0.0)]
        faces = [[0, 1, 2], [0, 2, 3]]
        payload = serialize_ai_mesh_bytes(ScoAiMesh(vertices=verts, faces=faces))

        off = 0
        (v_cnt,) = struct.unpack_from("<I", payload, off)
        off += 4
        self.assertEqual(v_cnt, 4)
        off += v_cnt * 12

        (e_cnt,) = struct.unpack_from("<I", payload, off)
        off += 4
        self.assertEqual(e_cnt, 5)
        edges = [struct.unpack_from("<5i", payload, off + i * 20) for i in range(e_cnt)]
        off += e_cnt * 20

        shared_edges = [e for e in edges if e[0] == 2]
        boundary_edges = [e for e in edges if e[0] == 1]
        self.assertEqual(len(shared_edges), 1)
        self.assertEqual(len(boundary_edges), 4)
        for be in boundary_edges:
            self.assertEqual(be[4], AI_MESH_NO_FACE)

        (f_cnt,) = struct.unpack_from("<I", payload, off)
        off += 4
        self.assertEqual(f_cnt, 2)
        for fi in range(f_cnt):
            (vc,) = struct.unpack_from("<I", payload, off)
            off += 4
            self.assertEqual(vc, 3)
            f_verts = list(struct.unpack_from(f"<{vc}I", payload, off))
            off += vc * 4
            f_edges = list(struct.unpack_from(f"<{vc}I", payload, off))
            off += vc * 4
            (has_more,) = struct.unpack_from("<I", payload, off)
            off += 4
            self.assertEqual(f_verts, faces[fi])
            self.assertTrue(all(0 <= ei < e_cnt for ei in f_edges))
            self.assertEqual(has_more, 0)
        self.assertEqual(off, len(payload))

    def test_sco_heal_preserves_ground_paint_and_writes_real_warband_aimesh(self):
        """验证 sco_heal 修复坏 AI-Mesh 后写出真实战团格式，且 Ground Paint 字节 100% 保持原样。"""
        turf_rle = struct.pack("<2I2BI", 1, 2, 200, 100, 1)
        elev_rle = struct.pack("<2I4f", 0, 4, 0.5, 1.0, 1.5, 2.0)
        gp_block = _build_real_warband_gp_block(2, 2, turf_rle=turf_rle, elevation_rle=elev_rle)

        verts = [
            (0.0, 0.0, 0.0),
            (4.0, 0.0, 0.0),
            (2.0, 3.0, 0.0),
            (2.0, -3.0, 0.0),
            (2.0, 0.0, 3.0),
            (50.0, 50.0, 0.0),  # orphan
        ]
        # 构造含非流形边、越界顶点、退化面的坏 AI-Mesh
        bad_faces = [
            [0, 1, 2],
            [0, 1, 3],
            [0, 1, 4],   # 非流形
            [0, 1, 99],  # 越界
            [0, 0, 1],   # 自环退化
        ]
        bad_sco = ScoFile(
            version=4,
            has_magic=True,
            objects=[ScoMissionObject(meta_type=0, sub_kind_no=1, id_str="spr_box", scale=(0.0, 1.0, 1.0))],
            ai_mesh=ScoAiMesh(vertices=verts, faces=bad_faces, raw_bytes=serialize_ai_mesh_bytes(ScoAiMesh(verts, bad_faces))),
            raw_ground_paint_bytes=gp_block,
            has_ai_mesh_section=True,
        )

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "scn_real_bad.sco"
            p.write_bytes(serialize_sco_bytes(bad_sco))

            before_h, heal_rep, bak = heal_sco_file(p, dry_run=False, backup_dir=Path(td) / "bak")
            self.assertFalse(before_h.is_healthy)
            self.assertIsNotNone(heal_rep)
            self.assertEqual(heal_rep.remaining_issues, 0)
            self.assertIsNotNone(bak)

            reloaded_bytes = p.read_bytes()
            self.assertEqual(struct.unpack_from("<i", reloaded_bytes, 0)[0], SCO_MAGIC)
            reloaded = load_sco_file(p)
            self.assertTrue(inspect_sco_health(reloaded).is_healthy)
            self.assertEqual(reloaded.raw_ground_paint_bytes, gp_block)
            self.assertEqual(reloaded.elevation.heights, [0.5, 1.0, 1.5, 2.0])
            self.assertEqual(serialize_sco_bytes(reloaded), reloaded_bytes)

    def test_merge_terrain_keep_material_preserves_rle_layers_losslessly(self):
        """验证 merge_terrain_keep_material 替换 -7793 高程层同时无损保留 uint8 材质层与 -12565 顶点色层。"""
        turf_rle = struct.pack("<2I2BI", 1, 2, 180, 90, 1)
        leveling_rle = struct.pack("<2III", 2, 1, 0xFFE0C080, 1)
        dst_elev_rle = struct.pack("<I", 4)  # 全 0 稀疏跳过
        dst_gp = _build_real_warband_gp_block(
            2,
            2,
            include_disabled=True,
            turf_rle=turf_rle,
            leveling_rle=leveling_rle,
            elevation_rle=dst_elev_rle,
        )

        src_elev_rle = struct.pack("<2I4f", 0, 4, 3.0, 6.0, 9.0, 12.0)
        src_gp = _build_real_warband_gp_block(2, 2, include_disabled=False, elevation_rle=src_elev_rle)

        dst_doc = parse_sco_bytes(struct.pack("<3i", SCO_MAGIC, 4, 0) + struct.pack("<i", 0) + dst_gp)
        src_doc = parse_sco_bytes(struct.pack("<3i", SCO_MAGIC, 4, 0) + struct.pack("<i", 0) + src_gp)

        merged, note = merge_terrain_keep_material(dst_doc, src_doc)
        self.assertIn("精确匹配", note)
        self.assertEqual(merged.elevation.heights, [3.0, 6.0, 9.0, 12.0])
        # 验证头魔数与 section_size 严格对齐
        gp_magic, gp_sec_size = struct.unpack_from("<iI", merged.raw_ground_paint_bytes, 0)
        self.assertEqual(gp_magic, GROUND_PAINT_MAGIC)
        self.assertEqual(gp_sec_size, len(merged.raw_ground_paint_bytes) - 8)
        # 验证材质层与顶点色层原始 RLE 字节完整保留
        self.assertIn(b"turf", merged.raw_ground_paint_bytes)
        self.assertIn(turf_rle, merged.raw_ground_paint_bytes)
        self.assertIn(b"ground_leveling", merged.raw_ground_paint_bytes)
        self.assertIn(leveling_rle, merged.raw_ground_paint_bytes)

        # 验证整个合并后文档可无损序列化与重解析
        merged_raw = serialize_sco_bytes(merged)
        reparsed = parse_sco_bytes(merged_raw)
        self.assertEqual(reparsed.elevation.heights, [3.0, 6.0, 9.0, 12.0])
        self.assertEqual(serialize_sco_bytes(reparsed), merged_raw)


if __name__ == "__main__":
    unittest.main()

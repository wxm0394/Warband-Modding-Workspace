"""跨 Mod 场景迁移资产重映射与场景指纹查重（基于 ScoReindex / ScoSceneSimilarity 逆向设计）。"""
import copy
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.scene_editor.sco_heal import ScoHealReport, heal_sco_document
from core.scene_editor.sco_parser import (
    META_TYPE_NAMES,
    ScoFile,
    ScoMissionObject,
    load_sco_file,
    merge_terrain_keep_material,
    save_sco_keep_rest,
)


def _norm_key(name: str, prefixes: Tuple[str, ...]) -> str:
    low = name.strip().lower()
    for p in prefixes:
        if low.startswith(p):
            return low[len(p) :]
    return low


def _parse_ordered_scene_props(file_path: Path) -> List[str]:
    names: List[str] = []
    if not file_path.exists():
        return names
    lines = [l.strip() for l in file_path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    if not lines or not lines[0].startswith("scene_propsfile version"):
        return names
    for line in lines[2:]:
        if line.startswith("spr_"):
            names.append(line.split()[0])
    return names


def _parse_ordered_items(file_path: Path) -> List[str]:
    names: List[str] = []
    if not file_path.exists():
        return names
    lines = [l.strip() for l in file_path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    if not lines or not lines[0].startswith("itemsfile version"):
        return names
    for line in lines[2:]:
        if line.startswith("itm_"):
            names.append(line.split()[0])
    return names


def _parse_ordered_flora_kinds(file_path: Path) -> List[str]:
    names: List[str] = []
    if not file_path.exists():
        return names
    lines = [l.strip() for l in file_path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    if not lines:
        return names
    idx = 0
    try:
        expected = int(lines[0].split()[0])
        idx = 1
    except ValueError:
        expected = -1

    while idx < len(lines):
        parts = lines[idx].split()
        if len(parts) >= 3 and parts[1].lstrip("-").isdigit() and parts[2].lstrip("-").isdigit():
            name = parts[0]
            mesh_count = int(parts[2])
            names.append(name)
            idx += 1 + max(0, mesh_count)
            while idx < len(lines):
                nxt = lines[idx].split()
                if (
                    len(nxt) >= 3
                    and nxt[1].lstrip("-").isdigit()
                    and nxt[2].lstrip("-").isdigit()
                    and not nxt[0].lstrip("-").isdigit()
                ):
                    break
                idx += 1
            if expected > 0 and len(names) >= expected:
                break
        else:
            idx += 1
    return names


@dataclass
class _CategoryIndex:
    prefixes: Tuple[str, ...]
    names: List[str] = field(default_factory=list)
    exact: Dict[str, int] = field(default_factory=dict)
    lower: Dict[str, int] = field(default_factory=dict)
    stripped: Dict[str, int] = field(default_factory=dict)

    def build(self, ordered_names: List[str]):
        self.names = list(ordered_names)
        self.exact.clear()
        self.lower.clear()
        self.stripped.clear()
        for idx, name in enumerate(self.names):
            self.exact.setdefault(name, idx)
            self.lower.setdefault(name.lower(), idx)
            self.stripped.setdefault(_norm_key(name, self.prefixes), idx)

    def name_for(self, index: int) -> Optional[str]:
        if 0 <= index < len(self.names):
            return self.names[index]
        return None

    def resolve(self, raw_name: str) -> Optional[Tuple[int, str]]:
        s = raw_name.strip()
        if not s:
            return None
        if s in self.exact:
            i = self.exact[s]
            return i, self.names[i]
        low = s.lower()
        if low in self.lower:
            i = self.lower[low]
            return i, self.names[i]
        nk = _norm_key(s, self.prefixes)
        if nk in self.stripped:
            i = self.stripped[nk]
            return i, self.names[i]
        return None


@dataclass
class ModCatalogIndex:
    """单个 Mod 的 scene_props / items / flora_kinds 有序索引表（支持跨 Mod ID↔Name 重映射）。"""
    scene_props: _CategoryIndex = field(default_factory=lambda: _CategoryIndex(("spr_",)))
    items: _CategoryIndex = field(default_factory=lambda: _CategoryIndex(("itm_",)))
    flora_kinds: _CategoryIndex = field(default_factory=lambda: _CategoryIndex(("flora_",)))

    @classmethod
    def from_lists(
        cls,
        scene_props: Optional[List[str]] = None,
        items: Optional[List[str]] = None,
        flora_kinds: Optional[List[str]] = None,
    ) -> "ModCatalogIndex":
        cat = cls()
        if scene_props:
            cat.scene_props.build(scene_props)
        if items:
            cat.items.build(items)
        if flora_kinds:
            cat.flora_kinds.build(flora_kinds)
        return cat

    @classmethod
    def from_mod_dir(cls, mod_dir: Path, game_root: Optional[Path] = None) -> "ModCatalogIndex":
        mod_dir = Path(mod_dir)
        props = _parse_ordered_scene_props(mod_dir / "scene_props.txt")
        items = _parse_ordered_items(mod_dir / "item_kinds1.txt")

        flora_path = mod_dir / "Data" / "flora_kinds.txt"
        if not flora_path.exists():
            root = Path(game_root) if game_root is not None else mod_dir.parent.parent
            cand = root / "Data" / "flora_kinds.txt"
            if cand.exists():
                flora_path = cand
        flora = _parse_ordered_flora_kinds(flora_path)
        return cls.from_lists(scene_props=props, items=items, flora_kinds=flora)

    def category_for_meta(self, meta_type: int) -> Optional[_CategoryIndex]:
        if meta_type in (0, 3):
            return self.scene_props
        if meta_type == 2:
            return self.items
        if meta_type == 4:
            return self.flora_kinds
        return None


@dataclass
class UnresolvedAsset:
    obj_index: int
    meta_type: int
    type_name: str
    old_sub_kind_no: int
    lookup_name: str
    reason: str


@dataclass
class ScoReindexReport:
    total_objects: int = 0
    remapped_count: int = 0
    unchanged_count: int = 0
    preserved_count: int = 0   # entry_point / passage 等透传对象
    dropped_count: int = 0
    unresolved: List[UnresolvedAsset] = field(default_factory=list)
    by_type_remapped: Dict[str, int] = field(default_factory=dict)

    def summary(self) -> str:
        lines = [
            f"总物件: {self.total_objects} | 已重映射: {self.remapped_count} | "
            f"未变: {self.unchanged_count} | 透传(EP/传送门): {self.preserved_count} | "
            f"未解析: {len(self.unresolved)} | 丢弃: {self.dropped_count}"
        ]
        if self.by_type_remapped:
            detail = ", ".join(f"{k}={v}" for k, v in sorted(self.by_type_remapped.items()))
            lines.append(f"分类型重映射: {detail}")
        return "\n".join(lines)


def most_common_garbage(sco: ScoFile) -> Tuple[int, int]:
    """统计 .sco 物件中出现频率最高的 unused_flags，返回 (modal_value, count)。"""
    if not sco.objects:
        return 0, 0
    counter = Counter(obj.unused_flags for obj in sco.objects)
    val, cnt = counter.most_common(1)[0]
    return int(val), int(cnt)


def reindex_sco_for_target_mod(
    sco: ScoFile,
    target_catalog: ModCatalogIndex,
    source_catalog: Optional[ModCatalogIndex] = None,
    *,
    drop_unresolved: bool = False,
) -> Tuple[ScoFile, ScoReindexReport]:
    """
    将 .sco 场景中的 scene_prop / item / flora 按名称重映射至目标 Mod 索引。
    - v2+ 优先使用对象自带 id_str；
    - v1 空名且提供 source_catalog 时按旧 sub_kind_no 反查源名；
    - entry_point (1) 与 passage (5) 原样保留。
    """
    out = copy.deepcopy(sco)
    report = ScoReindexReport(total_objects=len(sco.objects))

    kept_objects: List[ScoMissionObject] = []
    for idx, obj in enumerate(out.objects):
        target_cat = target_catalog.category_for_meta(obj.meta_type)
        if target_cat is None:
            report.preserved_count += 1
            kept_objects.append(obj)
            continue

        lookup_name = obj.id_str.strip()
        if not lookup_name and source_catalog is not None:
            src_cat = source_catalog.category_for_meta(obj.meta_type)
            if src_cat is not None:
                found = src_cat.name_for(obj.sub_kind_no)
                if found:
                    lookup_name = found

        if not lookup_name:
            report.unresolved.append(
                UnresolvedAsset(
                    obj_index=idx,
                    meta_type=obj.meta_type,
                    type_name=META_TYPE_NAMES.get(obj.meta_type, f"type_{obj.meta_type}"),
                    old_sub_kind_no=obj.sub_kind_no,
                    lookup_name="",
                    reason="物件缺少名称且未提供源 Mod 目录反查",
                )
            )
            if drop_unresolved:
                report.dropped_count += 1
            else:
                kept_objects.append(obj)
            continue

        resolved = target_cat.resolve(lookup_name)
        if resolved is None:
            report.unresolved.append(
                UnresolvedAsset(
                    obj_index=idx,
                    meta_type=obj.meta_type,
                    type_name=META_TYPE_NAMES.get(obj.meta_type, f"type_{obj.meta_type}"),
                    old_sub_kind_no=obj.sub_kind_no,
                    lookup_name=lookup_name,
                    reason="目标 Mod 中不存在对应资产",
                )
            )
            if drop_unresolved:
                report.dropped_count += 1
            else:
                kept_objects.append(obj)
            continue

        new_id, canonical_name = resolved
        if new_id != obj.sub_kind_no or obj.id_str != canonical_name:
            obj.sub_kind_no = new_id
            obj.id_str = canonical_name
            report.remapped_count += 1
            tname = META_TYPE_NAMES.get(obj.meta_type, f"type_{obj.meta_type}")
            report.by_type_remapped[tname] = report.by_type_remapped.get(tname, 0) + 1
        else:
            report.unchanged_count += 1
        kept_objects.append(obj)

    out.objects = kept_objects
    return out, report


@dataclass
class SceneFingerprint:
    object_counts: Counter
    total_objects: int
    ai_verts: int
    ai_faces: int


@dataclass
class SceneSimilarityResult:
    object_sim_percent: float
    ai_sim_percent: float
    shared_object_instances: int


def compute_scene_fingerprint(sco: ScoFile) -> SceneFingerprint:
    """提取场景物件多重集与 AI-Mesh 规模指纹。"""
    counts: Counter = Counter()
    for obj in sco.objects:
        if obj.meta_type == 1:
            key = f"ep:{obj.sub_kind_no}"
        elif obj.id_str:
            key = f"{obj.meta_type}:{_norm_key(obj.id_str, ('spr_', 'itm_', 'flora_'))}"
        else:
            key = f"{obj.meta_type}:#{obj.sub_kind_no}"
        counts[key] += 1
    return SceneFingerprint(
        object_counts=counts,
        total_objects=len(sco.objects),
        ai_verts=len(sco.ai_mesh.vertices),
        ai_faces=len(sco.ai_mesh.faces),
    )


def compare_scene_similarity(doc_a: ScoFile, doc_b: ScoFile) -> SceneSimilarityResult:
    """计算两场景的物件多重集 Dice 相似度与 AI-Mesh 规模相似度（0~100）。"""
    fp_a = compute_scene_fingerprint(doc_a)
    fp_b = compute_scene_fingerprint(doc_b)

    inter = sum((fp_a.object_counts & fp_b.object_counts).values())
    total = fp_a.total_objects + fp_b.total_objects
    obj_sim = 100.0 if total == 0 else (2.0 * inter / total) * 100.0

    max_v = max(fp_a.ai_verts, fp_b.ai_verts)
    max_f = max(fp_a.ai_faces, fp_b.ai_faces)
    if max_v == 0 and max_f == 0:
        ai_sim = 100.0
    else:
        v_sim = (min(fp_a.ai_verts, fp_b.ai_verts) / max_v) if max_v > 0 else 1.0
        f_sim = (min(fp_a.ai_faces, fp_b.ai_faces) / max_f) if max_f > 0 else 1.0
        ai_sim = 0.5 * (v_sim + f_sim) * 100.0

    return SceneSimilarityResult(
        object_sim_percent=round(obj_sim, 2),
        ai_sim_percent=round(ai_sim, 2),
        shared_object_instances=inter,
    )


@dataclass
class MigrationReport:
    src_path: Path
    dst_path: Path
    reindex_report: ScoReindexReport
    heal_report: Optional[ScoHealReport] = None
    kept_dst_materials: bool = False
    wrote_file: bool = False
    backup_path: Optional[Path] = None
    notes: List[str] = field(default_factory=list)

    def summary(self) -> str:
        mode = "已写入磁盘" if self.wrote_file else "仅预演 (Dry-Run)"
        lines = [
            f"跨 Mod 场景迁移 [{mode}]: {self.src_path.name} -> {self.dst_path.name}",
            self.reindex_report.summary(),
        ]
        if self.heal_report is not None:
            lines.append(self.heal_report.summary())
        if self.backup_path is not None:
            lines.append(f"原文件备份: {self.backup_path}")
        lines.extend(self.notes)
        return "\n".join(lines)


def migrate_scene_between_mods(
    src_sco_path: Path,
    dst_sco_path: Path,
    target_mod_dir: Path,
    source_mod_dir: Optional[Path] = None,
    *,
    keep_dst_materials: bool = False,
    heal: bool = True,
    drop_unresolved: bool = False,
    dry_run: bool = False,
    backup_dir: Optional[Path] = None,
    target_game_root: Optional[Path] = None,
    source_game_root: Optional[Path] = None,
) -> MigrationReport:
    """
    一站式跨 Mod 场景迁移：
    加载源 .sco -> 跨 Mod Reindex -> 可选保留目标地形材质层 -> 可选健康修复 -> 原子写回 + 备份。
    """
    src_sco_path = Path(src_sco_path)
    dst_sco_path = Path(dst_sco_path)
    src_doc = load_sco_file(src_sco_path)

    target_cat = ModCatalogIndex.from_mod_dir(target_mod_dir, game_root=target_game_root)
    source_cat = (
        ModCatalogIndex.from_mod_dir(source_mod_dir, game_root=source_game_root)
        if source_mod_dir is not None
        else None
    )

    migrated, reindex_report = reindex_sco_for_target_mod(
        src_doc,
        target_cat,
        source_catalog=source_cat,
        drop_unresolved=drop_unresolved,
    )

    notes: List[str] = []
    kept_mat = False
    if keep_dst_materials and dst_sco_path.exists():
        dst_existing = load_sco_file(dst_sco_path)
        if dst_existing.raw_ground_paint_bytes and migrated.elevation.is_valid():
            merged_doc, merge_note = merge_terrain_keep_material(dst_existing, migrated, allow_resample=True)
            migrated.raw_ground_paint_bytes = merged_doc.raw_ground_paint_bytes
            migrated.elevation = merged_doc.elevation
            kept_mat = True
            notes.append(merge_note)
        else:
            notes.append("目标无原有材质层或源无高程层，沿用源场景地形段")

    heal_report: Optional[ScoHealReport] = None
    if heal:
        migrated, heal_report = heal_sco_document(migrated)

    wrote = False
    bak: Optional[Path] = None
    if not dry_run:
        bdir = Path(backup_dir) if backup_dir is not None else (dst_sco_path.parent / "backup")
        bak = save_sco_keep_rest(migrated, dst_sco_path, backup_dir=bdir)
        wrote = True

    return MigrationReport(
        src_path=src_sco_path,
        dst_path=dst_sco_path,
        reindex_report=reindex_report,
        heal_report=heal_report,
        kept_dst_materials=kept_mat,
        wrote_file=wrote,
        backup_path=bak,
        notes=notes,
    )

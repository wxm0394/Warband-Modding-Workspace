from pathlib import Path
from typing import List, Dict, Optional
from core.data_models.models import ItemRef, Troop, Party
from core.module_source_parser.item_codec import (
    ItemStats,
    decode_damage_int,
    extract_item_type_from_int,
)


def _read_text_auto(file_path: Path) -> str:
    """按 UTF-8 -> GB18030 -> Latin-1 顺序解码战团文本文件，避免中文乱码。"""
    raw = file_path.read_bytes()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin1", errors="replace")


def _classify_party_type(party_id: str) -> str:
    pid = party_id.lower()
    if "bridge" in pid:
        return "bridge"
    if "spawn_point" in pid or "_sp_" in pid:
        return "spawn_point"
    if "training_ground" in pid:
        return "training_camp"
    if "town" in pid or "city" in pid:
        return "town"
    if "castle" in pid:
        return "castle"
    if "village" in pid:
        return "village"
    return "other"


def _safe_int(parts: List[str], idx: int, default: int = 0) -> int:
    if idx >= len(parts):
        return default
    try:
        return int(parts[idx])
    except ValueError:
        return default


def _safe_float(parts: List[str], idx: int, default: float = 0.0) -> float:
    if idx >= len(parts):
        return default
    try:
        return float(parts[idx])
    except ValueError:
        return default


class CompiledTxtParser:
    """Warband 编译后 TXT 文件解析器"""

    @staticmethod
    def parse_item_kinds1(file_path: Path) -> List[ItemRef]:
        """解析 item_kinds1.txt，按 num_meshes 动态定位全量数值、类型低字节与伤害位掩码"""
        items: List[ItemRef] = []
        if not file_path.exists():
            return items

        lines = [l.strip() for l in _read_text_auto(file_path).splitlines() if l.strip()]
        if not lines or not lines[0].startswith("itemsfile version"):
            return items

        idx = 2
        numeric_id = 0
        while idx < len(lines):
            line = lines[idx]
            if line.startswith("itm_"):
                parts = line.split()
                item_id = parts[0]
                display_name = parts[1].replace("_", " ") if len(parts) > 1 else item_id
                mesh_name: Optional[str] = None
                item_type: Optional[str] = None
                flags_str: Optional[str] = None
                capabilities_str: Optional[str] = None
                modifiers_str: Optional[str] = None
                price = 0
                stats = ItemStats()

                # 格式: itm_id Name Plural num_meshes (mesh_name mesh_bits)*N
                # base+0: item_flags, base+1: capabilities, base+2: price, base+3: modifier_bits,
                # base+4: weight, base+5: abundance, base+6: head_armor, base+7: body_armor,
                # base+8: leg_armor, base+9: difficulty, base+10: hit_points, base+11: spd_rtng,
                # base+12: shoot_speed, base+13: weapon_length, base+14: max_ammo,
                # base+15: thrust_damage (encoded), base+16: swing_damage (encoded)
                if len(parts) >= 4:
                    num_meshes = _safe_int(parts, 3, 0)
                    if num_meshes > 0 and len(parts) > 4:
                        mesh_name = parts[4]
                    base = 4 + 2 * num_meshes

                    if len(parts) > base:
                        flags_str = parts[base]
                        flags_int = _safe_int(parts, base, 0)
                        item_type = extract_item_type_from_int(flags_int)
                    if len(parts) > base + 1:
                        capabilities_str = parts[base + 1]
                    price = _safe_int(parts, base + 2, 0)
                    if len(parts) > base + 3:
                        modifiers_str = parts[base + 3]

                    stats.weight = _safe_float(parts, base + 4, 0.0)
                    stats.abundance = _safe_int(parts, base + 5, 0)
                    stats.head_armor = _safe_int(parts, base + 6, 0)
                    stats.body_armor = _safe_int(parts, base + 7, 0)
                    stats.leg_armor = _safe_int(parts, base + 8, 0)
                    stats.difficulty = _safe_int(parts, base + 9, 0)
                    stats.hit_points = _safe_int(parts, base + 10, 0)
                    stats.spd_rtng = _safe_int(parts, base + 11, 0)
                    stats.shoot_speed = _safe_int(parts, base + 12, 0)
                    stats.weapon_length = _safe_int(parts, base + 13, 0)
                    stats.max_ammo = _safe_int(parts, base + 14, 0)

                    if len(parts) > base + 15:
                        tdmg, ttype = decode_damage_int(_safe_int(parts, base + 15, 0))
                        stats.thrust_damage = tdmg
                        stats.thrust_damage_type = ttype
                    if len(parts) > base + 16:
                        sdmg, stype = decode_damage_int(_safe_int(parts, base + 16, 0))
                        stats.swing_damage = sdmg
                        stats.swing_damage_type = stype

                items.append(
                    ItemRef(
                        id=item_id,
                        display_name=display_name,
                        numeric_id=numeric_id,
                        item_type=item_type,
                        mesh_name=mesh_name,
                        price=price,
                        weight=stats.weight,
                        flags=flags_str,
                        capabilities=capabilities_str,
                        modifiers=modifiers_str,
                        stats=stats,
                        source_kind="compiled_txt",
                    )
                )
                numeric_id += 1
            idx += 1
        return items

    @staticmethod
    def parse_troops_txt(file_path: Path, items_lookup: Optional[Dict[int, str]] = None) -> List[Troop]:
        """解析 troops.txt"""
        troops: List[Troop] = []
        if not file_path.exists():
            return troops

        lines = [l.strip() for l in _read_text_auto(file_path).splitlines() if l.strip()]
        if not lines or not lines[0].startswith("troopsfile version"):
            return troops

        idx = 2
        raw_upgrades: List[tuple] = []
        while idx < len(lines):
            line = lines[idx]
            if line.startswith("trp_"):
                parts = line.split()
                troop_id = parts[0]
                name_sing = parts[1].replace("_", " ") if len(parts) > 1 else troop_id
                name_plur = parts[2].replace("_", " ") if len(parts) > 2 else name_sing
                flags = parts[4] if len(parts) > 4 else None
                faction_id = parts[7] if len(parts) > 7 else None
                up1_idx = _safe_int(parts, 8, 0)
                up2_idx = _safe_int(parts, 9, 0)
                raw_upgrades.append((up1_idx, up2_idx))

                equipment: List[str] = []
                if idx + 1 < len(lines):
                    eq_parts = lines[idx + 1].split()
                    for i in range(0, len(eq_parts) - 1, 2):
                        try:
                            item_num = int(eq_parts[i])
                            if item_num == -1:
                                break
                            item_name = (
                                items_lookup.get(item_num, f"itm_{item_num}")
                                if items_lookup
                                else f"itm_{item_num}"
                            )
                            equipment.append(item_name)
                        except ValueError:
                            pass

                troops.append(
                    Troop(
                        id=troop_id,
                        name_singular=name_sing,
                        name_plural=name_plur,
                        equipment=equipment,
                        flags=flags,
                        faction_id=faction_id,
                        source_kind="compiled_txt",
                    )
                )
            idx += 1

        # 二遍映射：将 troops.txt 中的非零整数升级索引还原为 trp_id
        for trp, (u1, u2) in zip(troops, raw_upgrades):
            if 0 < u1 < len(troops):
                trp.upgrade_troop_1 = troops[u1].id
            if 0 < u2 < len(troops):
                trp.upgrade_troop_2 = troops[u2].id

        return troops

    @staticmethod
    def parse_parties_txt(file_path: Path) -> List[Party]:
        """解析 parties.txt（兼容整数阵营索引与 2D 坐标）"""
        parties: List[Party] = []
        if not file_path.exists():
            return parties

        lines = [l.strip() for l in _read_text_auto(file_path).splitlines() if l.strip()]
        if not lines or not lines[0].startswith("partiesfile version"):
            return parties

        idx = 2
        while idx < len(lines):
            parts = lines[idx].split()
            # 标准格式: 1 id id p_id Name flags menu template faction personality ai_beh ai_target ai_target2 x y tx ty cx cy ...
            if len(parts) >= 16 and parts[3].startswith("p_"):
                party_id = parts[3]
                name = parts[4].replace("_", " ")
                menu_id = parts[6]
                party_template = parts[7]
                faction_id = parts[8]
                x = _safe_float(parts, 14, 0.0)
                y = _safe_float(parts, 15, 0.0)

                parties.append(
                    Party(
                        id=party_id,
                        name=name,
                        faction_id=faction_id,
                        party_type=_classify_party_type(party_id),
                        x=x,
                        y=y,
                        z=0.0,
                        menu_id=menu_id,
                        party_template=party_template,
                    )
                )
            idx += 1
        return parties

from pathlib import Path
from typing import List, Dict, Optional
from core.data_models.models import ItemRef, Troop, Party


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


class CompiledTxtParser:
    """Warband 编译后 TXT 文件解析器"""

    @staticmethod
    def parse_item_kinds1(file_path: Path) -> List[ItemRef]:
        """解析 item_kinds1.txt，按 num_meshes 动态定位价格与重量并填充 numeric_id"""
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
                price = 0
                weight = 0.0

                # 格式: itm_id Name Plural num_meshes (mesh_name mesh_bits)*N item_flags capabilities price modifier_bits weight ...
                if len(parts) >= 4:
                    try:
                        num_meshes = int(parts[3])
                    except ValueError:
                        num_meshes = 0
                    if num_meshes > 0 and len(parts) > 4:
                        mesh_name = parts[4]
                    base = 4 + 2 * num_meshes
                    if len(parts) > base + 2:
                        try:
                            price = int(parts[base + 2])
                        except ValueError:
                            pass
                    if len(parts) > base + 4:
                        try:
                            weight = float(parts[base + 4])
                        except ValueError:
                            pass

                items.append(
                    ItemRef(
                        id=item_id,
                        display_name=display_name,
                        numeric_id=numeric_id,
                        mesh_name=mesh_name,
                        price=price,
                        weight=weight,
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
                try:
                    up1_idx = int(parts[8]) if len(parts) > 8 else 0
                except ValueError:
                    up1_idx = 0
                try:
                    up2_idx = int(parts[9]) if len(parts) > 9 else 0
                except ValueError:
                    up2_idx = 0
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
                try:
                    x = float(parts[14])
                    y = float(parts[15])
                except ValueError:
                    x, y = 0.0, 0.0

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

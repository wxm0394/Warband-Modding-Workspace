import ast
import dataclasses
from typing import Dict, List, Optional, Tuple
from core.validation.cross_validator import ValidationIssue

# Warband header_items.py 伤害类型编码（占高 2 位: damage_type << 8 | damage_val）
DAMAGE_TYPES = ("cut", "pierce", "blunt")
DAMAGE_TYPE_TO_INT: Dict[str, int] = {"cut": 0, "pierce": 1, "blunt": 2}
INT_TO_DAMAGE_TYPE: Dict[int, str] = {0: "cut", 1: "pierce", 2: "blunt"}

# Warband header_items.py 物品类型低字节枚举 (flags & 0xFF)
ITEM_TYPE_INT_TO_NAME: Dict[int, str] = {
    0x00: "itp_type_zero",
    0x01: "itp_type_horse",
    0x02: "itp_type_one_handed_wpn",
    0x03: "itp_type_two_handed_wpn",
    0x04: "itp_type_polearm",
    0x05: "itp_type_arrows",
    0x06: "itp_type_bolts",
    0x07: "itp_type_shield",
    0x08: "itp_type_bow",
    0x09: "itp_type_crossbow",
    0x0A: "itp_type_thrown",
    0x0B: "itp_type_goods",
    0x0C: "itp_type_head_armor",
    0x0D: "itp_type_body_armor",
    0x0E: "itp_type_foot_armor",
    0x0F: "itp_type_hand_armor",
    0x10: "itp_type_pistol",
    0x11: "itp_type_musket",
    0x12: "itp_type_bullets",
    0x13: "itp_type_animal",
    0x14: "itp_type_book",
}

ITEM_TYPE_LABELS: Dict[str, str] = {
    "itp_type_horse": "坐骑",
    "itp_type_one_handed_wpn": "单手武器",
    "itp_type_two_handed_wpn": "双手武器",
    "itp_type_polearm": "长杆武器",
    "itp_type_arrows": "箭矢",
    "itp_type_bolts": "弩矢",
    "itp_type_shield": "盾牌",
    "itp_type_bow": "弓",
    "itp_type_crossbow": "弩",
    "itp_type_thrown": "投掷",
    "itp_type_goods": "商品/食物",
    "itp_type_head_armor": "头盔",
    "itp_type_body_armor": "胸甲",
    "itp_type_foot_armor": "靴子",
    "itp_type_hand_armor": "手套",
    "itp_type_pistol": "手枪",
    "itp_type_musket": "火枪/步枪",
    "itp_type_bullets": "弹药",
    "itp_type_animal": "动物",
    "itp_type_book": "书籍",
}

COMMON_ITEM_FLAGS: List[Tuple[str, str]] = [
    ("itp_merchandise", "商店可刷出 (merchandise)"),
    ("itp_two_handed", "双手持握 (two_handed)"),
    ("itp_primary", "主武器 (primary)"),
    ("itp_secondary", "副武器 (secondary)"),
    ("itp_bonus_against_shield", "破盾加成 (bonus_against_shield)"),
    ("itp_couchable", "可骑枪冲刺 (couchable)"),
    ("itp_cant_use_on_horseback", "不可马上使用 (cant_use_on_horseback)"),
    ("itp_crush_through", "破防重击 (crush_through)"),
    ("itp_unique", "唯一物品 (unique)"),
    ("itp_civilian", "平民可穿戴 (civilian)"),
    ("itp_covers_head", "遮盖头部 (covers_head)"),
    ("itp_covers_legs", "遮盖腿部 (covers_legs)"),
]

RANGED_ITEM_TYPES = {
    "itp_type_bow",
    "itp_type_crossbow",
    "itp_type_thrown",
    "itp_type_pistol",
    "itp_type_musket",
}

MELEE_ITEM_TYPES = {
    "itp_type_one_handed_wpn",
    "itp_type_two_handed_wpn",
    "itp_type_polearm",
}


@dataclasses.dataclass
class ItemStats:
    """Warband 物品第 6 字段位掩码/宏聚合数值模型（保留未知宏以便无损写回）。"""
    weight: float = 0.0
    abundance: int = 0
    head_armor: int = 0
    body_armor: int = 0
    leg_armor: int = 0
    difficulty: int = 0
    hit_points: int = 0
    spd_rtng: int = 0
    shoot_speed: int = 0
    weapon_length: int = 0
    max_ammo: int = 0
    thrust_damage: int = 0
    thrust_damage_type: str = "pierce"
    swing_damage: int = 0
    swing_damage_type: str = "cut"
    horse_speed: int = 0
    horse_maneuver: int = 0
    horse_charge: int = 0
    horse_scale: int = 0
    accuracy: int = 0
    food_quality: int = 0
    # 保留源码中未能识别的自定义宏或常量（例如自定义 imodbits / 扩展宏），写回时原样拼接
    extra_tokens: List[str] = dataclasses.field(default_factory=list)
    # 记录源码中原本显式出现的字段名，避免把默认 0 意外写进原本未声明的字段
    present_fields: List[str] = dataclasses.field(default_factory=list)


def decode_damage_int(raw: int) -> Tuple[int, str]:
    """将 item_kinds1.txt 压缩整数解码为 (伤害值 0..255, 伤害类型 cut/pierce/blunt)。"""
    val = int(raw) & 0xFF
    dtype = INT_TO_DAMAGE_TYPE.get((int(raw) >> 8) & 0x3, "cut")
    return val, dtype


def encode_damage_int(val: int, dmg_type: str) -> int:
    """将 (伤害值 0..255, 伤害类型) 编码为 Warband item_kinds1.txt 整数格式。"""
    clamped = max(0, min(255, int(val)))
    t_code = DAMAGE_TYPE_TO_INT.get(dmg_type.strip().lower(), 0)
    return (t_code << 8) | clamped


def extract_item_type_from_flags(flags_str: Optional[str]) -> Optional[str]:
    """从 module_items.py 的 flags 表达式中提取 itp_type_* 常量名。"""
    if not flags_str:
        return None
    for token in flags_str.replace("(", " ").replace(")", " ").split("|"):
        tok = token.strip()
        if tok.startswith("itp_type_"):
            return tok
    return None


def extract_item_type_from_int(flags_int: int) -> str:
    """从 item_kinds1.txt 的整数 item_flags 低 8 位解码物品类型名。"""
    return ITEM_TYPE_INT_TO_NAME.get(int(flags_int) & 0xFF, "itp_type_zero")


def _split_bitor_nodes(node: ast.AST) -> List[ast.AST]:
    """将 `a | b | c` 的左结合 AST BitOr 树按原始顺序展平为节点列表。"""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _split_bitor_nodes(node.left) + _split_bitor_nodes(node.right)
    return [node]


def _extract_number(node: ast.AST) -> Optional[float]:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _extract_number(node.operand)
        return -inner if inner is not None else None
    return None


def _extract_dmg_type(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Name) and node.id in DAMAGE_TYPE_TO_INT:
        return node.id
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return INT_TO_DAMAGE_TYPE.get(node.value, "cut")
    return None


_SINGLE_INT_MACROS = {
    "abundance": "abundance",
    "head_armor": "head_armor",
    "body_armor": "body_armor",
    "leg_armor": "leg_armor",
    "difficulty": "difficulty",
    "hit_points": "hit_points",
    "spd_rtng": "spd_rtng",
    "shoot_speed": "shoot_speed",
    "weapon_length": "weapon_length",
    "max_ammo": "max_ammo",
    "horse_speed": "horse_speed",
    "horse_maneuver": "horse_maneuver",
    "horse_charge": "horse_charge",
    "horse_scale": "horse_scale",
    "accuracy": "accuracy",
    "food_quality": "food_quality",
}


def parse_stats_expr(node: ast.AST, source_code: str) -> ItemStats:
    """
    解析 module_items.py 中索引 6 的属性位掩码表达式：
    如 `weight(1.5)|difficulty(8)|spd_rtng(99)|swing_damage(32, cut)|thrust_damage(24, pierce)`。
    """
    stats = ItemStats()
    parts = _split_bitor_nodes(node)

    for part in parts:
        # 单独的 0 占位符直接忽略
        if isinstance(part, ast.Constant) and part.value == 0:
            continue

        if isinstance(part, ast.Call) and isinstance(part.func, ast.Name):
            fname = part.func.id
            if fname == "weight" and len(part.args) == 1:
                num = _extract_number(part.args[0])
                if num is not None:
                    stats.weight = num
                    if "weight" not in stats.present_fields:
                        stats.present_fields.append("weight")
                    continue

            if fname in _SINGLE_INT_MACROS and len(part.args) == 1:
                num = _extract_number(part.args[0])
                if num is not None:
                    field_name = _SINGLE_INT_MACROS[fname]
                    setattr(stats, field_name, int(num))
                    if field_name not in stats.present_fields:
                        stats.present_fields.append(field_name)
                    continue

            if fname in ("swing_damage", "thrust_damage") and len(part.args) == 2:
                val = _extract_number(part.args[0])
                dtype = _extract_dmg_type(part.args[1])
                if val is not None and dtype is not None:
                    if fname == "swing_damage":
                        stats.swing_damage = int(val)
                        stats.swing_damage_type = dtype
                    else:
                        stats.thrust_damage = int(val)
                        stats.thrust_damage_type = dtype
                    if fname not in stats.present_fields:
                        stats.present_fields.append(fname)
                    continue

        seg = ast.get_source_segment(source_code, part)
        token_str = seg.strip() if seg is not None else ast.unparse(part)
        if token_str and token_str != "0":
            stats.extra_tokens.append(token_str)

    return stats


def _format_weight(val: float) -> str:
    if float(val).is_integer():
        return f"{val:.1f}"
    return f"{val:g}"


def format_stats_expr(stats: ItemStats) -> str:
    """
    将 ItemStats 序列化回标准 Warband `|` 宏表达式。
    仅输出非零字段或原本在源码中显式存在的字段，并原样保留 extra_tokens。
    """
    tokens: List[str] = []
    present = set(stats.present_fields)

    if stats.weight != 0.0 or "weight" in present:
        tokens.append(f"weight({_format_weight(stats.weight)})")

    ordered_int_fields = [
        "abundance",
        "head_armor",
        "body_armor",
        "leg_armor",
        "difficulty",
        "hit_points",
        "spd_rtng",
        "shoot_speed",
        "weapon_length",
        "max_ammo",
        "horse_speed",
        "horse_maneuver",
        "horse_charge",
        "horse_scale",
        "accuracy",
        "food_quality",
    ]
    for fname in ordered_int_fields:
        val = getattr(stats, fname)
        if val != 0 or fname in present:
            tokens.append(f"{fname}({int(val)})")

    if stats.thrust_damage != 0 or "thrust_damage" in present:
        tokens.append(f"thrust_damage({int(stats.thrust_damage)}, {stats.thrust_damage_type})")

    if stats.swing_damage != 0 or "swing_damage" in present:
        tokens.append(f"swing_damage({int(stats.swing_damage)}, {stats.swing_damage_type})")

    for extra in stats.extra_tokens:
        if extra.strip():
            tokens.append(extra.strip())

    return "|".join(tokens) if tokens else "0"


def toggle_flag_token(flags_str: Optional[str], flag_name: str, enabled: bool) -> str:
    """在 `|` 分隔的 Warband flags 表达式中无损增删单个标签，保留其他所有自定义标签。"""
    tokens = [t.strip() for t in (flags_str or "").split("|") if t.strip() and t.strip() != "0"]
    if enabled:
        if flag_name not in tokens:
            tokens.append(flag_name)
    else:
        tokens = [t for t in tokens if t != flag_name]
    return "|".join(tokens) if tokens else "0"


def validate_item_stats(items: list) -> List[ValidationIssue]:
    """
    检查 Warband 物品数值常见引擎陷阱与平衡异常：
    1. 伤害超过 255 导致 8 位截断溢出 (ERROR)
    2. 价格或重量为负数 (WARNING)
    3. 远程武器射速为 0 (WARNING)
    4. 武器双伤害均为 0 (WARNING)
    """
    issues: List[ValidationIssue] = []
    for item in items:
        st: ItemStats = item.stats
        itype = item.item_type or ""

        if st.swing_damage > 255 or st.swing_damage < 0:
            issues.append(
                ValidationIssue(
                    severity="ERROR",
                    category="ITEM_STATS",
                    target_id=item.id,
                    message=f"挥砍伤害 ({st.swing_damage}) 超出战团 8 位无符号范围 [0, 255]，编译时将溢出截断",
                    suggestion="将 swing_damage 调整到 0~255 之间",
                )
            )
        if st.thrust_damage > 255 or st.thrust_damage < 0:
            issues.append(
                ValidationIssue(
                    severity="ERROR",
                    category="ITEM_STATS",
                    target_id=item.id,
                    message=f"刺击伤害 ({st.thrust_damage}) 超出战团 8 位无符号范围 [0, 255]，编译时将溢出截断",
                    suggestion="将 thrust_damage 调整到 0~255 之间",
                )
            )
        if item.price < 0:
            issues.append(
                ValidationIssue(
                    severity="WARNING",
                    category="ITEM_STATS",
                    target_id=item.id,
                    message=f"物品价格为负数 ({item.price})",
                    suggestion="将 price 设为 >= 0 的整数",
                )
            )
        if st.weight < 0:
            issues.append(
                ValidationIssue(
                    severity="WARNING",
                    category="ITEM_STATS",
                    target_id=item.id,
                    message=f"物品重量为负数 ({st.weight})",
                    suggestion="将 weight 设为 >= 0",
                )
            )
        if itype in RANGED_ITEM_TYPES and st.shoot_speed <= 0:
            issues.append(
                ValidationIssue(
                    severity="WARNING",
                    category="ITEM_STATS",
                    target_id=item.id,
                    message=f"远程武器 ({itype}) 的射速 shoot_speed 为 {st.shoot_speed}",
                    suggestion="设置合理的 shoot_speed（如弓 40~65，火枪 120~180）",
                )
            )
        if itype in (MELEE_ITEM_TYPES | RANGED_ITEM_TYPES) and st.swing_damage == 0 and st.thrust_damage == 0:
            issues.append(
                ValidationIssue(
                    severity="WARNING",
                    category="ITEM_STATS",
                    target_id=item.id,
                    message=f"武器 ({itype}) 的挥砍与刺击伤害均为 0",
                    suggestion="检查是否漏配 swing_damage 或 thrust_damage",
                )
            )
    return issues

import ast
from typing import List, Optional
from core.data_models.models import ItemRef, Troop, TroopUpgradeDecl, AstCoordinates
from core.module_source_parser.item_codec import (
    ItemStats,
    extract_item_type_from_flags,
    parse_stats_expr,
)


def _normalize_trp_id(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    return s if s.startswith("trp_") else f"trp_{s}"


def _iter_list_elements(tree: ast.AST, target_name: str) -> List[ast.AST]:
    """
    收集顶层/模块中对 target_name 的列表定义与追加元素：
    支持 `name = [...]`、`name += [...]`、`name.extend([...])`。
    """
    elements: List[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == target_name:
                    if isinstance(node.value, ast.List):
                        elements.extend(node.value.elts)
        elif isinstance(node, ast.AugAssign):
            if (
                isinstance(node.target, ast.Name)
                and node.target.id == target_name
                and isinstance(node.op, ast.Add)
                and isinstance(node.value, ast.List)
            ):
                elements.extend(node.value.elts)
        elif isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "extend"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == target_name
                and node.args
                and isinstance(node.args[0], ast.List)
            ):
                elements.extend(node.args[0].elts)
    return elements


def _expr_to_str(source_code: str, node: ast.AST) -> str:
    """尽量保留源码原始表达式（如 (itm_sword, imod_balanced)），回退至 ast.unparse。"""
    seg = ast.get_source_segment(source_code, node)
    if seg is not None:
        return seg.strip()
    return ast.unparse(node)


def _extract_level(node: ast.AST) -> Optional[int]:
    """从兵种属性表达式（如 def_attrib|level(15)）中提取 level(N)。"""
    for sub in ast.walk(node):
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Name)
            and sub.func.id == "level"
            and sub.args
            and isinstance(sub.args[0], ast.Constant)
            and isinstance(sub.args[0].value, int)
        ):
            return int(sub.args[0].value)
    return None


def _node_coords(node: ast.AST) -> AstCoordinates:
    return AstCoordinates(
        lineno=node.lineno,
        col_offset=node.col_offset,
        end_lineno=getattr(node, "end_lineno", node.lineno),
        end_col_offset=getattr(node, "end_col_offset", node.col_offset),
    )


def _extract_first_mesh_name(node: ast.AST) -> Optional[str]:
    """从 module_items.py 索引 2 的网格列表 `[("musket", 0), ...]` 中提取首个 mesh 名称。"""
    if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
        first = node.elts[0]
        if isinstance(first, (ast.Tuple, ast.List)) and first.elts:
            mnode = first.elts[0]
            if isinstance(mnode, ast.Constant) and isinstance(mnode.value, str):
                return mnode.value
    return None


def _extract_int_literal(node: ast.AST) -> Optional[int]:
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return int(node.value)
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, int)
    ):
        return -int(node.operand.value)
    return None


def parse_items(source_code: str) -> List[ItemRef]:
    """
    解析 module_items.py，提取物品 ID、名称、首网格、类型、标签、价格、全量数值及 AST 坐标。
    标准 Warband item 条目格式:
      [id, name, meshes, flags, capabilities, price, stats_expr, modifiers, (triggers), (factions)]
    同时兼容列表条目 `[...]` 与元组条目 `(...)`，以及 `items += [...]`。
    """
    tree = ast.parse(source_code)
    parsed_items: List[ItemRef] = []

    for idx, el in enumerate(_iter_list_elements(tree, "items")):
        if isinstance(el, (ast.List, ast.Tuple)) and len(el.elts) >= 2:
            item_id_node = el.elts[0]
            item_name_node = el.elts[1]

            if not (
                isinstance(item_id_node, ast.Constant)
                and isinstance(item_id_node.value, str)
                and isinstance(item_name_node, ast.Constant)
                and isinstance(item_name_node.value, str)
            ):
                continue

            item_id = item_id_node.value
            if not item_id.startswith("itm_"):
                item_id = f"itm_{item_id}"

            mesh_name = _extract_first_mesh_name(el.elts[2]) if len(el.elts) >= 3 else None

            flags_str: Optional[str] = None
            flags_coords: Optional[AstCoordinates] = None
            item_type: Optional[str] = None
            if len(el.elts) >= 4:
                flags_str = _expr_to_str(source_code, el.elts[3])
                flags_coords = _node_coords(el.elts[3])
                item_type = extract_item_type_from_flags(flags_str)

            capabilities_str = _expr_to_str(source_code, el.elts[4]) if len(el.elts) >= 5 else None

            price_val = 0
            price_coords: Optional[AstCoordinates] = None
            if len(el.elts) >= 6:
                parsed_price = _extract_int_literal(el.elts[5])
                if parsed_price is not None:
                    price_val = parsed_price
                    price_coords = _node_coords(el.elts[5])

            stats = ItemStats()
            stats_coords: Optional[AstCoordinates] = None
            if len(el.elts) >= 7:
                stats = parse_stats_expr(el.elts[6], source_code)
                stats_coords = _node_coords(el.elts[6])

            modifiers_str = _expr_to_str(source_code, el.elts[7]) if len(el.elts) >= 8 else None

            parsed_items.append(
                ItemRef(
                    id=item_id,
                    display_name=item_name_node.value,
                    numeric_id=idx,
                    item_type=item_type,
                    mesh_name=mesh_name,
                    price=price_val,
                    weight=stats.weight,
                    flags=flags_str,
                    capabilities=capabilities_str,
                    modifiers=modifiers_str,
                    stats=stats,
                    flags_ast_coords=flags_coords,
                    price_ast_coords=price_coords,
                    stats_ast_coords=stats_coords,
                    source_kind="module_source",
                )
            )
    return parsed_items


def parse_troop_upgrades(source_code: str) -> List[TroopUpgradeDecl]:
    """
    解析 module_troops.py 中全部 `upgrade(troops, base, t1)` 与 `upgrade2(troops, base, t1, t2)` 调用。
    按源码行号排序返回，保留重复声明供校验引擎检测。
    """
    tree = ast.parse(source_code)
    decls: List[TroopUpgradeDecl] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name) or node.func.id not in ("upgrade", "upgrade2"):
            continue
        func_name = node.func.id
        min_args = 3 if func_name == "upgrade" else 4
        if len(node.args) < min_args:
            continue

        base_node = node.args[1]
        t1_node = node.args[2]
        t2_node = node.args[3] if func_name == "upgrade2" else None

        if not (
            isinstance(base_node, ast.Constant)
            and isinstance(base_node.value, str)
            and isinstance(t1_node, ast.Constant)
            and isinstance(t1_node.value, str)
        ):
            continue

        target2_id: Optional[str] = None
        if t2_node is not None:
            if isinstance(t2_node, ast.Constant) and isinstance(t2_node.value, str):
                target2_id = _normalize_trp_id(t2_node.value) or None
            else:
                continue

        base_id = _normalize_trp_id(base_node.value)
        target1_id = _normalize_trp_id(t1_node.value)
        if not base_id or not target1_id:
            continue

        decls.append(
            TroopUpgradeDecl(
                base_id=base_id,
                target1_id=target1_id,
                target2_id=target2_id,
                func_name=func_name,
                ast_coords=_node_coords(node),
            )
        )

    decls.sort(key=lambda d: (d.ast_coords.lineno, d.ast_coords.col_offset) if d.ast_coords else (0, 0))
    return decls


def parse_troops(source_code: str) -> List[Troop]:
    """
    解析 module_troops.py，提取兵种、等级、装备及 upgrade/upgrade2 升级关系与精确 AST 坐标。
    标准 Warband troop 条目格式:
      [id, name, plural, flags, scene, reserved, faction, inventory_list, def_attrib|level(N), ...]
    装备列表位于索引 7。
    """
    tree = ast.parse(source_code)
    parsed_troops: List[Troop] = []

    for el in _iter_list_elements(tree, "troops"):
        if isinstance(el, (ast.Tuple, ast.List)) and len(el.elts) >= 8:
            troop_id_node = el.elts[0]
            name_node = el.elts[1]
            plural_name_node = el.elts[2]
            flags_node = el.elts[3]
            faction_node = el.elts[6]
            equipment_node = el.elts[7]

            troop_id = (
                troop_id_node.value
                if isinstance(troop_id_node, ast.Constant) and isinstance(troop_id_node.value, str)
                else ""
            )
            name = (
                name_node.value
                if isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)
                else ""
            )
            plural_name = (
                plural_name_node.value
                if isinstance(plural_name_node, ast.Constant) and isinstance(plural_name_node.value, str)
                else ""
            )

            if troop_id:
                troop_id = _normalize_trp_id(troop_id)

            flags_str: Optional[str] = _expr_to_str(source_code, flags_node)
            faction_str: Optional[str] = _expr_to_str(source_code, faction_node)
            level_val: Optional[int] = _extract_level(el.elts[8]) if len(el.elts) >= 9 else None

            equipment: List[str] = []
            coords: Optional[AstCoordinates] = None

            if isinstance(equipment_node, ast.List):
                coords = _node_coords(equipment_node)
                for item_node in equipment_node.elts:
                    if isinstance(item_node, ast.Name):
                        equipment.append(item_node.id)
                    elif isinstance(item_node, ast.Constant) and isinstance(item_node.value, str):
                        equipment.append(item_node.value)
                    else:
                        equipment.append(_expr_to_str(source_code, item_node))

            parsed_troops.append(
                Troop(
                    id=troop_id,
                    name_singular=name,
                    name_plural=plural_name,
                    equipment=equipment,
                    equipment_ast_coords=coords,
                    flags=flags_str,
                    faction_id=faction_str,
                    level=level_val,
                )
            )

    # 回填 upgrade / upgrade2 声明（若存在重复声明，按战团运行顺序后者覆盖前者）
    troop_by_id = {t.id: t for t in parsed_troops}
    for decl in parse_troop_upgrades(source_code):
        trp = troop_by_id.get(decl.base_id)
        if trp is not None:
            trp.upgrade_troop_1 = decl.target1_id
            trp.upgrade_troop_2 = decl.target2_id
            trp.upgrade_ast_coords = decl.ast_coords

    return parsed_troops

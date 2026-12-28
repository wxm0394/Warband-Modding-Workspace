import ast
from typing import List, Optional
from core.data_models.models import ItemRef, Troop, AstCoordinates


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


def parse_items(source_code: str) -> List[ItemRef]:
    """
    解析 module_items.py，提取物品列表。
    同时兼容标准 Warband 列表条目 `[...]` 与元组条目 `(...)`，以及 `items += [...]`。
    """
    tree = ast.parse(source_code)
    parsed_items: List[ItemRef] = []

    for idx, el in enumerate(_iter_list_elements(tree, "items")):
        if isinstance(el, (ast.List, ast.Tuple)) and len(el.elts) >= 2:
            item_id_node = el.elts[0]
            item_name_node = el.elts[1]

            if (
                isinstance(item_id_node, ast.Constant)
                and isinstance(item_id_node.value, str)
                and isinstance(item_name_node, ast.Constant)
                and isinstance(item_name_node.value, str)
            ):
                item_id = item_id_node.value
                if not item_id.startswith("itm_"):
                    item_id = f"itm_{item_id}"

                parsed_items.append(
                    ItemRef(
                        id=item_id,
                        display_name=item_name_node.value,
                        numeric_id=idx,
                    )
                )
    return parsed_items


def parse_troops(source_code: str) -> List[Troop]:
    """
    解析 module_troops.py，提取兵种及精确 AST 坐标。
    标准 Warband troop 条目格式:
      [id, name, plural, flags, scene, reserved, faction, inventory_list, ...]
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

            if troop_id and not troop_id.startswith("trp_"):
                troop_id = f"trp_{troop_id}"

            flags_str: Optional[str] = _expr_to_str(source_code, flags_node)
            faction_str: Optional[str] = _expr_to_str(source_code, faction_node)

            equipment: List[str] = []
            coords: Optional[AstCoordinates] = None

            if isinstance(equipment_node, ast.List):
                coords = AstCoordinates(
                    lineno=equipment_node.lineno,
                    col_offset=equipment_node.col_offset,
                    end_lineno=getattr(equipment_node, "end_lineno", equipment_node.lineno),
                    end_col_offset=getattr(equipment_node, "end_col_offset", equipment_node.col_offset),
                )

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
                )
            )
    return parsed_troops

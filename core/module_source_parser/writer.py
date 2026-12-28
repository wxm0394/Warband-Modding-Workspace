import ast
from pathlib import Path
from typing import List, Optional, Tuple
from core.data_models.models import AstCoordinates, ItemRef, Troop
from core.module_source_parser.item_codec import format_stats_expr
from core.backup_diff.transaction import Transaction


def _slice_utf8_prefix(line: str, byte_offset: int) -> str:
    """按 Python AST 的 UTF-8 字节偏移安全切取行前缀，避免中文/多字节字符错位。"""
    return line.encode("utf-8")[:byte_offset].decode("utf-8")


def _slice_utf8_suffix(line: str, byte_offset: int) -> str:
    """按 Python AST 的 UTF-8 字节偏移安全切取行后缀，避免中文/多字节字符错位。"""
    return line.encode("utf-8")[byte_offset:].decode("utf-8")


def _strip_trp_prefix(trp_id: str) -> str:
    s = trp_id.strip()
    return s[4:] if s.startswith("trp_") else s


def apply_ast_replacements(
    source_code: str,
    replacements: List[Tuple[AstCoordinates, str]],
) -> str:
    """
    通用 UTF-8 字节级 AST 原位替换引擎。
    所有替换按 (lineno, col_offset) 从后往前执行，防止上层替换使后续坐标失效。
    """
    if not replacements:
        return source_code

    ordered = sorted(
        replacements,
        key=lambda pair: (pair[0].lineno, pair[0].col_offset),
        reverse=True,
    )

    lines = source_code.splitlines(keepends=True)

    for coords, new_text in ordered:
        start_line_idx = coords.lineno - 1
        end_line_idx = coords.end_lineno - 1
        start_col = coords.col_offset
        end_col = coords.end_col_offset

        if start_line_idx == end_line_idx:
            original_line = lines[start_line_idx]
            prefix = _slice_utf8_prefix(original_line, start_col)
            suffix = _slice_utf8_suffix(original_line, end_col)
            lines[start_line_idx] = prefix + new_text + suffix
        else:
            first_line_prefix = _slice_utf8_prefix(lines[start_line_idx], start_col)
            last_line_suffix = _slice_utf8_suffix(lines[end_line_idx], end_col)
            lines[start_line_idx] = first_line_prefix + new_text + last_line_suffix
            for i in range(start_line_idx + 1, end_line_idx + 1):
                lines[i] = ""

    return "".join(lines)


def format_upgrade_call(base_id: str, target1: Optional[str], target2: Optional[str]) -> Optional[str]:
    """根据目标兵种生成标准 Warband upgrade / upgrade2 语句；均为空时返回 None。"""
    t1 = _strip_trp_prefix(target1) if target1 else ""
    t2 = _strip_trp_prefix(target2) if target2 else ""
    base = _strip_trp_prefix(base_id)
    if not t1 and t2:
        t1, t2 = t2, ""
    if t1 and t2:
        return f'upgrade2(troops, "{base}", "{t1}", "{t2}")'
    if t1:
        return f'upgrade(troops, "{base}", "{t1}")'
    return None


def patch_troop_equipment(source_code: str, modified_troops: List[Troop]) -> str:
    """通过通用 AST 替换引擎原位替换兵种装备列表。"""
    replacements: List[Tuple[AstCoordinates, str]] = []
    for troop in modified_troops:
        if troop.equipment_ast_coords is not None:
            new_equipment_str = "[" + ", ".join(troop.equipment) + "]"
            replacements.append((troop.equipment_ast_coords, new_equipment_str))
    return apply_ast_replacements(source_code, replacements)


def patch_troops_source(source_code: str, modified_troops: List[Troop]) -> str:
    """
    在单次原子替换中同步写回兵种装备列表与 upgrade/upgrade2 升级声明。
    - 已有 upgrade_ast_coords 的兵种：原位更新或移除升级语句；
    - 原本无升级声明但新设了 upgrade_troop_1/2 的兵种：在文件末尾追加标准调用。
    """
    replacements: List[Tuple[AstCoordinates, str]] = []
    new_upgrade_lines: List[str] = []

    for troop in modified_troops:
        if troop.equipment_ast_coords is not None:
            new_equipment_str = "[" + ", ".join(troop.equipment) + "]"
            replacements.append((troop.equipment_ast_coords, new_equipment_str))

        call_expr = format_upgrade_call(troop.id, troop.upgrade_troop_1, troop.upgrade_troop_2)
        if troop.upgrade_ast_coords is not None:
            # 原位更新；若清空升级则用空操作占位 pass，避免缩进/语法异常
            replacements.append((troop.upgrade_ast_coords, call_expr if call_expr else "pass"))
        elif call_expr is not None:
            new_upgrade_lines.append(call_expr + "\n")

    patched = apply_ast_replacements(source_code, replacements)
    if new_upgrade_lines:
        if patched and not patched.endswith("\n"):
            patched += "\n"
        patched += "".join(new_upgrade_lines)
    return patched


def patch_items_source(source_code: str, modified_items: List[ItemRef]) -> str:
    """
    通过通用 AST 替换引擎原位写回 module_items.py 中的物品 flags、price 与 stats 表达式。
    完全保留原有注释、缩进、mesh 列表、triggers 与未修改字段。
    """
    replacements: List[Tuple[AstCoordinates, str]] = []
    for item in modified_items:
        if item.flags_ast_coords is not None and item.flags is not None:
            replacements.append((item.flags_ast_coords, item.flags.strip() or "0"))
        if item.price_ast_coords is not None:
            replacements.append((item.price_ast_coords, str(int(item.price))))
        if item.stats_ast_coords is not None:
            replacements.append((item.stats_ast_coords, format_stats_expr(item.stats)))
    return apply_ast_replacements(source_code, replacements)


def save_troops_transaction(
    file_path: Path,
    modified_troops: List[Troop],
    backup_dir: Path,
    description: str = "更新兵种装备与升级路线",
    original_mtime: Optional[float] = None,
) -> Transaction:
    """生成一个兵种写回事务，可供调用者进行 diff 预览或直接 commit。"""
    with open(file_path, "r", encoding="utf-8") as f:
        original = f.read()

    patched = patch_troops_source(original, modified_troops)

    def ast_verifier(content: str) -> bool:
        ast.parse(content)
        return True

    tx = Transaction(
        target_file=file_path,
        new_content=patched,
        description=description,
        backup_dir=backup_dir,
        original_mtime=original_mtime,
    )
    tx.verify(ast_verifier)
    return tx


def save_items_transaction(
    file_path: Path,
    modified_items: List[ItemRef],
    backup_dir: Path,
    description: str = "更新物品数值与标签",
    original_mtime: Optional[float] = None,
) -> Transaction:
    """生成一个物品数值写回事务，带 AST 语法校验、diff 预览与原子备份。"""
    with open(file_path, "r", encoding="utf-8") as f:
        original = f.read()

    patched = patch_items_source(original, modified_items)

    def ast_verifier(content: str) -> bool:
        ast.parse(content)
        return True

    tx = Transaction(
        target_file=file_path,
        new_content=patched,
        description=description,
        backup_dir=backup_dir,
        original_mtime=original_mtime,
    )
    tx.verify(ast_verifier)
    return tx

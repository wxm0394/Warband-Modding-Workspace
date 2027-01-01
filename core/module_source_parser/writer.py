import ast
import codecs
import re
from pathlib import Path
from typing import List, Optional, Tuple
from core.data_models.models import AstCoordinates, ItemRef, Troop
from core.module_source_parser.item_codec import format_stats_expr
from core.backup_diff.transaction import Transaction

_SOURCE_ENCODING_CANDIDATES = ("utf-8", "gb18030", "cp1252", "latin-1")


def read_source_with_encoding(file_path: Path) -> Tuple[str, str]:
    """
    自动探测并读取 module_*.py 源码文本（兼容 UTF-8/UTF-8-BOM、GB18030/GBK 中文老 Mod 与 CP1252 欧语 Mod）。
    仅当原文件确实带 UTF-8 BOM 时才返回 utf-8-sig，避免给普通 UTF-8 文件意外写入 BOM。
    返回 (decoded_text, detected_encoding)。
    """
    raw = Path(file_path).read_bytes()
    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    for enc in _SOURCE_ENCODING_CANDIDATES:
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1"), "latin-1"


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
    先严格校验所有替换区间边界合法且互不重叠，再按 (lineno, col_offset) 从后往前执行。
    """
    if not replacements:
        return source_code

    lines = source_code.splitlines(keepends=True)
    num_lines = len(lines)

    # 先按升序校验每个区间边界及任意相邻区间是否重叠
    ascending = sorted(
        replacements,
        key=lambda pair: (pair[0].lineno, pair[0].col_offset, pair[0].end_lineno, pair[0].end_col_offset),
    )
    prev_end: Optional[Tuple[int, int]] = None
    prev_coords: Optional[AstCoordinates] = None
    for coords, _new_text in ascending:
        start_pos = (coords.lineno, coords.col_offset)
        end_pos = (coords.end_lineno, coords.end_col_offset)
        if coords.lineno < 1 or coords.end_lineno < 1 or coords.lineno > num_lines or coords.end_lineno > num_lines:
            raise ValueError(f"AST 替换行号越界: {coords} (文件共 {num_lines} 行)")
        if end_pos < start_pos:
            raise ValueError(f"AST 替换区间非法（终点早于起点）: {coords}")
        if prev_end is not None and start_pos < prev_end:
            raise ValueError(f"AST 替换区间存在重叠: {prev_coords} 与 {coords}")
        prev_end = end_pos
        prev_coords = coords

    for coords, new_text in reversed(ascending):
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


def _insert_new_upgrade_statements(source_code: str, new_upgrade_lines: List[str]) -> str:
    """
    智能插入新增的 upgrade/upgrade2 语句：
    1) 若存在现有顶层 upgrade/upgrade2 语句，插在最后一条 upgrade* 语句之后；
    2) 否则若存在顶层 `if __name__ == ...` 入口块，插在其之前；
    3) 否则若存在顶层 `troops = [...]` 定义，插在其定义块之后；
    4) 兜底追加到文件末尾（确保前导换行）。
    """
    if not new_upgrade_lines:
        return source_code

    block = "".join(new_upgrade_lines)
    insert_after_line: Optional[int] = None
    insert_before_line: Optional[int] = None

    try:
        # Python ast.parse(str) 拒绝 PEP 263 coding cookie，解析前仅在临时副本中屏蔽首两行编码声明
        src_lines = source_code.splitlines(keepends=True)
        for i in range(min(2, len(src_lines))):
            if re.search(r"coding[:=]\s*[-\w.]+", src_lines[i]):
                src_lines[i] = "\n" if src_lines[i].endswith("\n") else ""
        tree = ast.parse("".join(src_lines))
        last_upgrade_end: Optional[int] = None
        troops_assign_end: Optional[int] = None
        main_guard_start: Optional[int] = None

        for node in tree.body:
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                fn = node.value.func
                if isinstance(fn, ast.Name) and fn.id in ("upgrade", "upgrade2"):
                    if node.end_lineno is not None:
                        last_upgrade_end = node.end_lineno
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == "troops" and node.end_lineno is not None:
                        troops_assign_end = node.end_lineno
            elif isinstance(node, ast.If) and main_guard_start is None:
                test = node.test
                if (
                    isinstance(test, ast.Compare)
                    and isinstance(test.left, ast.Name)
                    and test.left.id == "__name__"
                ):
                    main_guard_start = node.lineno

        if last_upgrade_end is not None:
            insert_after_line = last_upgrade_end
        elif main_guard_start is not None:
            insert_before_line = main_guard_start
        elif troops_assign_end is not None:
            insert_after_line = troops_assign_end
    except SyntaxError:
        pass

    lines = source_code.splitlines(keepends=True)
    if insert_after_line is not None and 1 <= insert_after_line <= len(lines):
        if not lines[insert_after_line - 1].endswith("\n"):
            lines[insert_after_line - 1] += "\n"
        lines.insert(insert_after_line, block)
        return "".join(lines)

    if insert_before_line is not None and 1 <= insert_before_line <= len(lines):
        prefix_nl = "\n" if insert_before_line > 1 and not lines[insert_before_line - 2].endswith("\n") else ""
        lines.insert(insert_before_line - 1, prefix_nl + block)
        return "".join(lines)

    if source_code and not source_code.endswith("\n"):
        source_code += "\n"
    return source_code + block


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
    - 原本无升级声明但新设了 upgrade_troop_1/2 的兵种：智能插在已有 upgrade 块 / troops 定义之后。
    """
    replacements: List[Tuple[AstCoordinates, str]] = []
    new_upgrade_lines: List[str] = []

    for troop in modified_troops:
        if troop.equipment_ast_coords is not None:
            new_equipment_str = "[" + ", ".join(troop.equipment) + "]"
            replacements.append((troop.equipment_ast_coords, new_equipment_str))

        call_expr = format_upgrade_call(troop.id, troop.upgrade_troop_1, troop.upgrade_troop_2)
        if troop.upgrade_ast_coords is not None:
            replacements.append((troop.upgrade_ast_coords, call_expr if call_expr else "pass"))
        elif call_expr is not None:
            new_upgrade_lines.append(call_expr + "\n")

    patched = apply_ast_replacements(source_code, replacements)
    if new_upgrade_lines:
        patched = _insert_new_upgrade_statements(patched, new_upgrade_lines)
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
    """生成一个兵种写回事务，自动兼容非 UTF-8 编码并保留原编码写回。"""
    original, detected_encoding = read_source_with_encoding(file_path)
    patched = patch_troops_source(original, modified_troops)

    def ast_verifier(content: str) -> bool:
        ast.parse(content.encode(detected_encoding))
        return True

    tx = Transaction(
        target_file=file_path,
        new_content=patched,
        description=description,
        backup_dir=backup_dir,
        original_mtime=original_mtime,
        encoding=detected_encoding,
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
    """生成一个物品数值写回事务，带编码自动探测、AST 语法校验、diff 预览与原子备份。"""
    original, detected_encoding = read_source_with_encoding(file_path)
    patched = patch_items_source(original, modified_items)

    def ast_verifier(content: str) -> bool:
        ast.parse(content.encode(detected_encoding))
        return True

    tx = Transaction(
        target_file=file_path,
        new_content=patched,
        description=description,
        backup_dir=backup_dir,
        original_mtime=original_mtime,
        encoding=detected_encoding,
    )
    tx.verify(ast_verifier)
    return tx

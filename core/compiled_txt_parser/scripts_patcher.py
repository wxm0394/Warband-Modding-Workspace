"""
Warband compiled scripts.txt 64-bit operand tag utilities.
用于精确解析与写回 game_start 中的据点初始阵营分配 (give_center_to_faction)。
"""
from typing import Dict, List, Optional, Set, Tuple

TAG_BITS = 56
TAG_MASK = (1 << TAG_BITS) - 1

TAG_FACTION = 6
TAG_PARTY = 9
TAG_SCRIPT = 13

TAG_FACTION_BASE = TAG_FACTION << TAG_BITS  # 432345564227567616
TAG_PARTY_BASE = TAG_PARTY << TAG_BITS      # 648518346341351424
TAG_SCRIPT_BASE = TAG_SCRIPT << TAG_BITS    # 936748722493063168

OPCODE_CALL_SCRIPT = 1
TARGET_CENTER_FACTION_SCRIPTS: Set[str] = {
    "give_center_to_faction",
    "give_center_to_faction_aux",
}


def decode_tagged_operand(token: str) -> Optional[Tuple[int, int]]:
    """解码战团 64 位带 Tag 操作数，返回 (tag, index)；非整数返回 None。"""
    try:
        val = int(token)
    except (ValueError, TypeError):
        return None
    if val < 0:
        return None
    return (val >> TAG_BITS, val & TAG_MASK)


def encode_faction_operand(faction_id: int) -> str:
    """将整数阵营索引编码为战团 64 位 tag_faction 操作数字符串。"""
    return str(TAG_FACTION_BASE + int(faction_id))


def decode_faction_operand(token: str) -> Optional[int]:
    """若 token 为合法 tag_faction 操作数，返回整数阵营索引，否则返回 None。"""
    decoded = decode_tagged_operand(token)
    if decoded is None:
        return None
    tag, idx = decoded
    return idx if tag == TAG_FACTION else None


def parse_scripts_center_factions(
    scripts_lines: List[str],
) -> Tuple[Optional[int], List[str], Dict[int, int]]:
    """
    解析 scripts.txt 中的 game_start 脚本，返回:
      (game_start_ops_line_idx, script_ops_tokens, {party_idx: faction_token_pos_in_ops})
    仅匹配明确调用 give_center_to_faction / give_center_to_faction_aux 的 3 参数 call_script。
    """
    if len(scripts_lines) < 4:
        return None, [], {}

    # 1. 遍历所有脚本头行，建立 script_name -> script_idx，同时定位 game_start 的 ops 行
    script_name_to_idx: Dict[str, int] = {}
    game_start_ops_line_idx: Optional[int] = None

    script_idx = 0
    line_i = 2
    while line_i + 1 < len(scripts_lines):
        header = scripts_lines[line_i].strip()
        if not header:
            line_i += 1
            continue
        header_parts = header.split()
        script_name = header_parts[0]
        script_name_to_idx[script_name] = script_idx
        if script_name == "game_start":
            game_start_ops_line_idx = line_i + 1
        script_idx += 1
        line_i += 2

    if game_start_ops_line_idx is None or game_start_ops_line_idx >= len(scripts_lines):
        return None, [], {}

    target_script_ids = {
        script_name_to_idx[name]
        for name in TARGET_CENTER_FACTION_SCRIPTS
        if name in script_name_to_idx
    }
    if not target_script_ids:
        return game_start_ops_line_idx, scripts_lines[game_start_ops_line_idx].strip().split(), {}

    ops = scripts_lines[game_start_ops_line_idx].strip().split()
    party_faction_indices: Dict[int, int] = {}

    # 2. 按操作流步进扫描 (ops[0] 为 num_ops，每条指令格式: opcode num_args arg1 ... argN)
    if not ops:
        return game_start_ops_line_idx, ops, party_faction_indices

    k = 1
    n = len(ops)
    while k + 1 < n:
        try:
            opcode = int(ops[k])
            num_args = int(ops[k + 1])
        except ValueError:
            break
        if num_args < 0 or k + 2 + num_args > n:
            break

        if opcode == OPCODE_CALL_SCRIPT and num_args == 3:
            script_dec = decode_tagged_operand(ops[k + 2])
            party_dec = decode_tagged_operand(ops[k + 3])
            fac_dec = decode_tagged_operand(ops[k + 4])
            if (
                script_dec is not None
                and script_dec[0] == TAG_SCRIPT
                and script_dec[1] in target_script_ids
                and party_dec is not None
                and party_dec[0] == TAG_PARTY
                and fac_dec is not None
                and fac_dec[0] == TAG_FACTION
            ):
                party_faction_indices[party_dec[1]] = k + 4

        k += 2 + num_args

    return game_start_ops_line_idx, ops, party_faction_indices

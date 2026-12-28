from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple
from core.data_models.models import Troop, TroopUpgradeDecl
from core.validation.cross_validator import ValidationIssue


@dataclass
class TroopTreeNode:
    troop: Troop
    tier: int = 0
    row: int = 0
    children: List[str] = field(default_factory=list)
    parents: List[str] = field(default_factory=list)


@dataclass
class FactionTreeLayout:
    faction_id: str
    nodes: Dict[str, TroopTreeNode] = field(default_factory=dict)
    roots: List[str] = field(default_factory=list)
    isolated: List[str] = field(default_factory=list)
    edges: List[Tuple[str, str]] = field(default_factory=list)


class TroopTreeBuilder:
    """构建按阵营分组的兵种升级有向图、计算分层布局坐标并执行 5 项结构校验。"""

    @staticmethod
    def infer_role_tag(troop: Troop) -> str:
        """根据装备粗略推断兵种定位图标（步/骑/弓/枪）。"""
        eq_low = " ".join(troop.equipment).lower()
        flags_low = (troop.flags or "").lower()
        is_mounted = (
            "tf_mounted" in flags_low
            or "tf_guarantee_horse" in flags_low
            or any(k in eq_low for k in ("horse", "courser", "charger", "steed", "pony"))
        )
        has_gun = any(k in eq_low for k in ("musket", "rifle", "pistol", "arquebus", "carbine"))
        has_bow = any(k in eq_low for k in ("bow", "crossbow", "javelin", "throwing"))

        if is_mounted and has_gun:
            return "骑枪"
        if is_mounted and has_bow:
            return "骑射"
        if is_mounted:
            return "骑兵"
        if has_gun:
            return "火枪"
        if has_bow:
            return "远程"
        return "步兵"

    @classmethod
    def build_faction_layouts(cls, troops: List[Troop]) -> Dict[str, FactionTreeLayout]:
        """按 faction_id 构建每个阵营的兵种树分层布局（抗环路，保证 BFS 终止）。"""
        troop_map: Dict[str, Troop] = {t.id: t for t in troops}
        global_children: Dict[str, List[str]] = {t.id: [] for t in troops}
        global_parents: Dict[str, List[str]] = {t.id: [] for t in troops}

        for t in troops:
            for target in (t.upgrade_troop_1, t.upgrade_troop_2):
                if target and target in troop_map:
                    if target not in global_children[t.id]:
                        global_children[t.id].append(target)
                    if t.id not in global_parents[target]:
                        global_parents[target].append(t.id)

        factions: Dict[str, List[Troop]] = {}
        for t in troops:
            fid = t.faction_id or "fac_unknown"
            factions.setdefault(fid, []).append(t)

        layouts: Dict[str, FactionTreeLayout] = {}
        for fid, fac_troops in factions.items():
            fac_ids = {t.id for t in fac_troops}
            layout = FactionTreeLayout(faction_id=fid)

            for t in fac_troops:
                ch = [c for c in global_children[t.id] if c in fac_ids]
                pa = [p for p in global_parents[t.id] if p in fac_ids]
                layout.nodes[t.id] = TroopTreeNode(troop=t, children=ch, parents=pa)
                for c in ch:
                    layout.edges.append((t.id, c))

            # 识别根节点与非英雄孤立节点
            for t in fac_troops:
                node = layout.nodes[t.id]
                is_hero = "tf_hero" in (t.flags or "")
                if not node.parents and node.children:
                    layout.roots.append(t.id)
                elif not node.parents and not node.children and not is_hero:
                    layout.isolated.append(t.id)

            # 若阵营存在纯环路分量（无入度为 0 的节点），选首节点作为虚拟根
            visited: Set[str] = set()
            bfs_seeds = list(layout.roots)
            for t in fac_troops:
                if t.id not in visited and (layout.nodes[t.id].children or layout.nodes[t.id].parents):
                    if t.id not in bfs_seeds and not layout.nodes[t.id].parents:
                        bfs_seeds.append(t.id)

            # BFS 计算 Tier 深度
            q: deque[Tuple[str, int]] = deque()
            for r in bfs_seeds:
                if r not in visited:
                    visited.add(r)
                    layout.nodes[r].tier = 0
                    q.append((r, 0))

            while q:
                curr_id, depth = q.popleft()
                for child_id in layout.nodes[curr_id].children:
                    if child_id not in visited:
                        visited.add(child_id)
                        layout.nodes[child_id].tier = depth + 1
                        q.append((child_id, depth + 1))

            # 补齐纯环路分量中未访问到的节点
            for t in fac_troops:
                if t.id not in visited and (layout.nodes[t.id].children or layout.nodes[t.id].parents):
                    visited.add(t.id)
                    layout.nodes[t.id].tier = 0
                    q.append((t.id, 0))
                    while q:
                        curr_id, depth = q.popleft()
                        for child_id in layout.nodes[curr_id].children:
                            if child_id not in visited:
                                visited.add(child_id)
                                layout.nodes[child_id].tier = depth + 1
                                q.append((child_id, depth + 1))

            # 同层按顺序分配 row 坐标
            tier_buckets: Dict[int, List[str]] = {}
            for tid in visited:
                tier_buckets.setdefault(layout.nodes[tid].tier, []).append(tid)
            for tier_idx, tids in tier_buckets.items():
                for row_idx, tid in enumerate(tids):
                    layout.nodes[tid].row = row_idx

            layouts[fid] = layout

        return layouts

    @classmethod
    def validate(
        cls,
        troops: List[Troop],
        upgrade_decls: Optional[List[TroopUpgradeDecl]] = None,
    ) -> List[ValidationIssue]:
        """
        执行兵种树 5 项结构校验：
        1. 悬空升级目标 (ERROR)
        2. 升级环路 (ERROR)
        3. 重复 upgrade/upgrade2 声明 (WARNING)
        4. 跨阵营升级 (WARNING)
        5. 等级倒挂 (WARNING)
        """
        issues: List[ValidationIssue] = []
        troop_map: Dict[str, Troop] = {t.id: t for t in troops}

        # 1. 重复声明检查
        if upgrade_decls:
            seen_bases: Dict[str, int] = {}
            for decl in upgrade_decls:
                seen_bases[decl.base_id] = seen_bases.get(decl.base_id, 0) + 1
            for base_id, count in seen_bases.items():
                if count > 1:
                    issues.append(
                        ValidationIssue(
                            severity="WARNING",
                            category="TROOP_TREE",
                            target_id=base_id,
                            message=f"兵种 '{base_id}' 被重复声明了 {count} 次 upgrade/upgrade2，后一条将覆盖前一条",
                            suggestion="合并为单条 upgrade2(...) 或删除多余声明",
                        )
                    )

        # 2. 悬空目标 / 跨阵营 / 等级倒挂
        adj: Dict[str, List[str]] = {t.id: [] for t in troops}
        for t in troops:
            for slot_idx, target in enumerate((t.upgrade_troop_1, t.upgrade_troop_2), start=1):
                if not target:
                    continue
                if target not in troop_map:
                    issues.append(
                        ValidationIssue(
                            severity="ERROR",
                            category="TROOP_TREE",
                            target_id=t.id,
                            message=f"升级槽 {slot_idx} 指向不存在的兵种 '{target}'",
                            suggestion=f"检查拼写或在 module_troops.py 中定义 '{target}'",
                        )
                    )
                    continue

                adj[t.id].append(target)
                child = troop_map[target]

                if t.faction_id and child.faction_id and t.faction_id != child.faction_id:
                    issues.append(
                        ValidationIssue(
                            severity="WARNING",
                            category="TROOP_TREE",
                            target_id=t.id,
                            message=f"跨阵营升级: '{t.id}' ({t.faction_id}) -> '{child.id}' ({child.faction_id})",
                            suggestion="确认是否刻意设计跨势力转职，否则请统一阵营字段",
                        )
                    )

                if t.level is not None and child.level is not None and child.level < t.level:
                    issues.append(
                        ValidationIssue(
                            severity="WARNING",
                            category="TROOP_TREE",
                            target_id=t.id,
                            message=f"等级倒挂: '{t.id}' (Lv.{t.level}) 升级为更低级的 '{child.id}' (Lv.{child.level})",
                            suggestion="提高子兵种 level() 或调整升级顺序",
                        )
                    )

        # 3. 三色 DFS 环路检测 (0=未访问, 1=递归栈中, 2=已完成)
        color: Dict[str, int] = {tid: 0 for tid in adj}
        reported_cycle_nodes: Set[str] = set()

        def dfs(u: str, path: List[str]):
            color[u] = 1
            for v in adj.get(u, []):
                if color[v] == 1:
                    if v not in reported_cycle_nodes:
                        reported_cycle_nodes.add(v)
                        cycle_start = path.index(v) if v in path else 0
                        cycle_str = " -> ".join(path[cycle_start:] + [v])
                        issues.append(
                            ValidationIssue(
                                severity="ERROR",
                                category="TROOP_TREE",
                                target_id=u,
                                message=f"检测到兵种升级死循环: {cycle_str}",
                                suggestion="断开环路中的一条 upgrade 边，确保升级树为有向无环图 (DAG)",
                            )
                        )
                elif color[v] == 0:
                    dfs(v, path + [v])
            color[u] = 2

        for tid in adj:
            if color[tid] == 0:
                dfs(tid, [tid])

        return issues

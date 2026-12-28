import math
from typing import Dict, List, Optional, Tuple
from core.scene_editor.sco_parser import ScoFile
from core.scene_editor.brf_indexer import BrfIndex, ScenePropRecord, SceneRecord
from core.validation.cross_validator import ValidationIssue


class SceneValidator:
    """
    战团场景与建模静态体检引擎：
    - BRF 资源链校验（缺失 BRF、损坏 rfver 头、mesh/collision body 缺失）
    - .sco 场景布置校验（悬空 prop 引用、EP 重复/重叠、EP/物件埋地或浮空、EP 脱离 AI-Mesh、异常缩放、越界坐标）
    """

    @staticmethod
    def validate_mod_resources(
        brf_index: BrfIndex,
        scene_props: Optional[Dict[str, ScenePropRecord]] = None,
    ) -> List[ValidationIssue]:
        issues: List[ValidationIssue] = []

        for missing in brf_index.missing_brf_files:
            issues.append(
                ValidationIssue(
                    severity="ERROR",
                    category="BRF_RESOURCE",
                    target_id=missing,
                    message=f"module.ini 声明了 load_mod_resource，但 Resource/ 中未找到 '{missing}'",
                    suggestion="检查文件名大小写（Linux 区分大小写）或补齐缺失的 BRF 文件",
                )
            )

        for bad_brf, reason in brf_index.invalid_brf_files.items():
            issues.append(
                ValidationIssue(
                    severity="ERROR",
                    category="BRF_RESOURCE",
                    target_id=bad_brf,
                    message=f"BRF 文件头校验失败: {reason}",
                    suggestion="在 OpenBRF 中重新导出为 Warband 格式（带 rfver 头）",
                )
            )

        # 检查自定义 BRF 引用的贴图是否在 Mod Textures/ 中存在（仅当同时有 mod textures 与 dds 时提示）
        if brf_index.textures and brf_index.available_dds:
            for tex in sorted(brf_index.textures):
                stem = tex.rsplit(".", 1)[0].lower()
                if stem not in brf_index.available_dds:
                    issues.append(
                        ValidationIssue(
                            severity="INFO",
                            category="BRF_TEXTURE",
                            target_id=tex,
                            message=f"BRF 贴图 '{tex}' 未在 Mod Textures/ 中找到（若为原版 CommonRes 贴图可忽略）",
                            suggestion="确认是否漏拷贝对应的 .dds 贴图文件",
                        )
                    )

        # 检查 scene_props 是否有无碰撞体物件
        if scene_props:
            for spr_id, rec in scene_props.items():
                if rec.mesh_name not in ("0", "none", "") and rec.collision_body in ("0", "none", ""):
                    issues.append(
                        ValidationIssue(
                            severity="INFO",
                            category="SCENE_PROP_COLLISION",
                            target_id=spr_id,
                            message=f"场景物件 '{spr_id}' (mesh={rec.mesh_name}) 未配置碰撞体 (collision_body=0)",
                            suggestion="若为建筑/障碍物，请为其分配 bo_* 碰撞体以防角色穿墙",
                        )
                    )

        return issues

    @staticmethod
    def validate_scene(
        sco: ScoFile,
        scene_id: str = "scene",
        scene_record: Optional[SceneRecord] = None,
        scene_props: Optional[Dict[str, ScenePropRecord]] = None,
        brf_index: Optional[BrfIndex] = None,
    ) -> List[ValidationIssue]:
        issues: List[ValidationIssue] = []
        bounds = scene_record.bounds if scene_record else None

        seen_eps: Dict[int, List[Tuple[float, float, float]]] = {}
        has_ai_mesh = bool(sco.ai_mesh.vertices)

        for idx, obj in enumerate(sco.objects):
            label = f"{scene_id}#{idx}:{obj.id_str or f'EP_{obj.sub_kind_no}'}"

            # 1. 缩放异常检查（捕捉 Blender 导出 0.01x 过小或 100x 巨型模型）
            sx, sy, sz = obj.scale
            if min(sx, sy, sz) <= 0.05 or max(sx, sy, sz) >= 20.0:
                issues.append(
                    ValidationIssue(
                        severity="WARNING",
                        category="SCENE_SCALE",
                        target_id=label,
                        message=f"物件缩放异常 ({sx:.2f}, {sy:.2f}, {sz:.2f})",
                        suggestion="检查建模导出单位（米/厘米）或重置缩放至合理范围 (0.1~10.0)",
                    )
                )

            # 2. 坐标越界检查
            if bounds is not None:
                min_x, min_y, max_x, max_y = bounds
                if max_x > min_x and max_y > min_y:
                    margin = 50.0
                    if (
                        obj.x < min_x - margin
                        or obj.x > max_x + margin
                        or obj.y < min_y - margin
                        or obj.y > max_y + margin
                    ):
                        issues.append(
                            ValidationIssue(
                                severity="WARNING",
                                category="SCENE_BOUNDS",
                                target_id=label,
                                message=f"坐标 ({obj.x:.1f}, {obj.y:.1f}) 超出场景边界 [{min_x:.0f}..{max_x:.0f}, {min_y:.0f}..{max_y:.0f}]",
                                suggestion="检查物件是否被误拖出地图边界",
                            )
                        )
            elif abs(obj.x) > 2000.0 or abs(obj.y) > 2000.0:
                issues.append(
                    ValidationIssue(
                        severity="WARNING",
                        category="SCENE_BOUNDS",
                        target_id=label,
                        message=f"坐标 ({obj.x:.1f}, {obj.y:.1f}) 远超常规场景范围",
                        suggestion="检查物件坐标是否损坏",
                    )
                )

            # 3. 地形高度检查（埋地 / 浮空）
            gz = sco.get_ground_z(obj.x, obj.y, bounds=bounds)
            if gz is not None:
                dz = obj.z - gz
                if obj.meta_type == 1:  # entry_point
                    if abs(dz) > 3.0:
                        state = "埋入地下" if dz < 0 else "高空悬空"
                        issues.append(
                            ValidationIssue(
                                severity="WARNING",
                                category="SCENE_ELEVATION",
                                target_id=label,
                                message=f"出生点 EP {obj.sub_kind_no} {state} (z={obj.z:.2f}, 地面={gz:.2f}, 差值={dz:+.2f}m)",
                                suggestion="使用「一键贴地」或「吸附 AI-Mesh」校正出生点高度",
                            )
                        )
                elif obj.meta_type == 0:  # scene_prop
                    if dz < -5.0 or dz > 15.0:
                        state = "深度埋地" if dz < 0 else "高空悬空"
                        issues.append(
                            ValidationIssue(
                                severity="WARNING",
                                category="SCENE_ELEVATION",
                                target_id=label,
                                message=f"物件 '{obj.id_str}' {state} (z={obj.z:.2f}, 地面={gz:.2f}, 差值={dz:+.2f}m)",
                                suggestion="确认是否为刻意下沉地基，否则建议调整 Z 轴高度",
                            )
                        )

            # 4. Entry Point 专项检查（重复重叠 + 脱离 AI-Mesh）
            if obj.meta_type == 1:
                prev_positions = seen_eps.setdefault(obj.sub_kind_no, [])
                for px, py, pz in prev_positions:
                    if math.hypot(obj.x - px, obj.y - py) < 0.5:
                        issues.append(
                            ValidationIssue(
                                severity="ERROR",
                                category="SCENE_EP",
                                target_id=label,
                                message=f"出生点 EP {obj.sub_kind_no} 存在重复重叠坐标 ({obj.x:.2f}, {obj.y:.2f})",
                                suggestion="删除多余的重复 EP 或错开位置",
                            )
                        )
                prev_positions.append(obj.origin)

                if has_ai_mesh:
                    nearest = sco.ai_mesh.nearest_point_2d(obj.x, obj.y)
                    if nearest is not None and nearest[3] > 3.0:
                        issues.append(
                            ValidationIssue(
                                severity="WARNING",
                                category="SCENE_AIMESH",
                                target_id=label,
                                message=f"出生点 EP {obj.sub_kind_no} 距离最近 AI-Mesh 达 {nearest[3]:.2f}m，可能导致 AI 卡死不寻路",
                                suggestion="点击「吸附 AI-Mesh」将出生点移入可行走网格",
                            )
                        )

            # 5. Scene Prop 引用与 BRF 模型/碰撞体检查
            if obj.meta_type == 0 and obj.id_str and scene_props is not None:
                spr_key = obj.id_str if obj.id_str.startswith("spr_") else f"spr_{obj.id_str}"
                rec = scene_props.get(spr_key) or scene_props.get(obj.id_str)
                if rec is None:
                    issues.append(
                        ValidationIssue(
                            severity="ERROR",
                            category="SCENE_PROP_REF",
                            target_id=label,
                            message=f"场景引用的物件 '{obj.id_str}' 在 scene_props.txt 中未定义",
                            suggestion="检查拼写或在 module_scene_props.py 中补齐该物件",
                        )
                    )
                elif brf_index is not None and brf_index.loaded_brf_files:
                    # 仅对带 mod 自定义前缀或明确缺失且本地有 BRF 的资源做告警提示
                    if rec.mesh_name not in ("0", "none", "") and rec.mesh_name not in brf_index.meshes:
                        issues.append(
                            ValidationIssue(
                                severity="INFO",
                                category="BRF_MESH_REF",
                                target_id=label,
                                message=f"物件 '{spr_key}' 引用的模型 '{rec.mesh_name}' 不在 Mod Resource BRF 中（若来自 CommonRes 可忽略）",
                                suggestion="若为 Mod 自定义模型，请检查 BRF 是否已在 module.ini 中加载",
                            )
                        )
                    if (
                        rec.collision_body not in ("0", "none", "")
                        and rec.collision_body not in brf_index.bodies
                    ):
                        issues.append(
                            ValidationIssue(
                                severity="WARNING",
                                category="BRF_BODY_REF",
                                target_id=label,
                                message=f"物件 '{spr_key}' 引用的碰撞体 '{rec.collision_body}' 未在 Mod Resource BRF 中找到",
                                suggestion="确认碰撞体 bo_* 已打包进 BRF（若为原版 CommonRes 碰撞体可忽略）",
                            )
                        )

        return issues

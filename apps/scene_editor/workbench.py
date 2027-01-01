import math
from pathlib import Path
from typing import Dict, List, Optional, Set
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGraphicsItem,
    QGraphicsPolygonItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from PyQt5.QtCore import Qt, QPointF, QRectF, pyqtSignal
from PyQt5.QtGui import QBrush, QColor, QFont, QPainter, QPen, QPolygonF

from core.context import ProjectContext
from core.localization.manager import LocalizationManager
from core.scene_editor.sco_parser import (
    META_TYPE_NAMES,
    ScoFile,
    ScoMissionObject,
    load_sco_file,
    save_sco_file,
)
from core.scene_editor.brf_indexer import (
    BrfIndex,
    ScenePropRecord,
    SceneRecord,
    index_mod_brfs,
    parse_scene_props_txt,
    parse_scenes_txt,
)
from core.validation.scene_validator import SceneValidator
from core.scene_editor.brf_geometry import BrfGeometry, collect_required_brf_files, load_brf_geometries
from core.scene_editor.scene_3d_data import build_scene_3d_snapshot
from core.scene_editor.terrain_code import describe_terrain_code, parse_terrain_code
from core.scene_editor.sco_heal import heal_sco_document, inspect_sco_health
from core.scene_editor.sco_reindex import migrate_scene_between_mods
from apps.scene_editor.viewport_3d import create_scene_3d_viewport
from core.backup_diff.transaction import ConcurrencyConflictError

SCENE_PX_PER_METER = 5.0


class SceneObjectGraphicsItem(QGraphicsItem):
    """2D 俯视场景画布上的可拖拽物件 / EP 节点"""

    def __init__(
        self,
        obj_index: int,
        obj: ScoMissionObject,
        severity: Optional[str] = None,
        show_label: bool = True,
        on_moved=None,
    ):
        super().__init__()
        self.obj_index = obj_index
        self.obj = obj
        self.severity = severity
        self.show_label = show_label
        self.on_moved = on_moved

        self.setFlags(
            QGraphicsItem.ItemIsSelectable
            | QGraphicsItem.ItemIsMovable
            | QGraphicsItem.ItemSendsGeometryChanges
        )
        self.setPos(obj.x * SCENE_PX_PER_METER, -obj.y * SCENE_PX_PER_METER)
        self.setToolTip(
            f"{obj.type_name}: {obj.id_str or f'EP {obj.sub_kind_no}'}\n"
            f"Pos: ({obj.x:.2f}, {obj.y:.2f}, {obj.z:.2f}) | Yaw: {obj.yaw_deg:.1f}°\n"
            f"Scale: ({obj.scale[0]:.2f}, {obj.scale[1]:.2f}, {obj.scale[2]:.2f})"
        )

    def boundingRect(self) -> QRectF:
        return QRectF(-28, -28, 120, 56)

    def paint(self, painter: QPainter, option, widget=None):
        painter.setRenderHint(QPainter.Antialiasing, True)

        if self.severity == "ERROR":
            fill = QColor("#ef4444")
        elif self.severity == "WARNING":
            fill = QColor("#f59e0b")
        elif self.obj.meta_type == 1:
            fill = QColor("#22c55e")
        elif self.obj.meta_type == 0:
            fill = QColor("#3b82f6")
        elif self.obj.meta_type == 4:
            fill = QColor("#10b981")
        elif self.obj.meta_type == 5:
            fill = QColor("#a855f7")
        else:
            fill = QColor("#64748b")

        border = QPen(QColor("#facc15") if self.isSelected() else QColor("#0f172a"), 2.2 if self.isSelected() else 1.2)
        painter.setPen(border)
        painter.setBrush(QBrush(fill))

        if self.obj.meta_type == 1:
            # 菱形 Entry Point 标记
            poly = QPolygonF([QPointF(0, -10), QPointF(10, 0), QPointF(0, 10), QPointF(-10, 0)])
            painter.drawPolygon(poly)
            painter.setPen(QColor("#ffffff"))
            painter.setFont(QFont("Sans Serif", 7, QFont.Bold))
            painter.drawText(QRectF(-12, -8, 24, 16), Qt.AlignCenter, str(self.obj.sub_kind_no))
        else:
            # 物件矩形 + 朝向箭头
            painter.save()
            painter.rotate(-self.obj.yaw_deg)
            w = max(8.0, min(26.0, 10.0 * abs(self.obj.scale[0])))
            h = max(8.0, min(26.0, 10.0 * abs(self.obj.scale[1])))
            painter.drawRect(QRectF(-w / 2, -h / 2, w, h))
            painter.setPen(QPen(QColor("#fef08a"), 1.6))
            painter.drawLine(QPointF(0, 0), QPointF(w * 0.75, 0))
            painter.restore()

            if self.show_label and self.obj.id_str:
                painter.setPen(QColor("#e2e8f0"))
                painter.setFont(QFont("Sans Serif", 7))
                short_name = self.obj.id_str.replace("spr_", "")[:16]
                painter.drawText(QPointF(10, 4), short_name)

    def itemChange(self, change, value):
        if change == QGraphicsItem.ItemPositionHasChanged and self.on_moved is not None:
            pos: QPointF = value
            wx = pos.x() / SCENE_PX_PER_METER
            wy = -pos.y() / SCENE_PX_PER_METER
            self.on_moved(self.obj_index, wx, wy)
        return super().itemChange(change, value)


class SceneCanvasView(QGraphicsView):
    """支持滚轮缩放与右键拖拽平移的 2D 俯视场景视口"""

    def __init__(self, scene: QGraphicsScene, parent=None):
        super().__init__(scene, parent)
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setBackgroundBrush(QBrush(QColor("#0f172a")))

    def wheelEvent(self, event):
        factor = 1.18 if event.angleDelta().y() > 0 else 1.0 / 1.18
        self.scale(factor, factor)


class SceneEditorWorkbench(QWidget):
    """Linux 友好的 2D 俯视场景编辑器 + BRF/AI-Mesh/EP 建模与场景体检工作台"""

    def __init__(self, ctx: Optional[ProjectContext] = None, loc: Optional[LocalizationManager] = None, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.loc = loc or LocalizationManager()

        self.scene_records: Dict[str, SceneRecord] = {}
        self.scene_props: Dict[str, ScenePropRecord] = {}
        self.brf_index: BrfIndex = BrfIndex()
        self.brf_meshes: Dict[str, BrfGeometry] = {}
        self.brf_bodies: Dict[str, BrfGeometry] = {}
        self._loaded_brf_geom_files: Set[str] = set()
        self.sco_files: Dict[str, Path] = {}

        self.current_scene_id: Optional[str] = None
        self.current_sco_path: Optional[Path] = None
        self.current_sco_mtime: Optional[float] = None
        self.current_sco: Optional[ScoFile] = None
        self.current_obj_index: Optional[int] = None
        self.dirty = False
        self._loading_inspector = False
        self.flagged_indices: Dict[int, str] = {}
        self.canvas_items: Dict[int, SceneObjectGraphicsItem] = {}

        self.init_ui()
        if self.ctx:
            self.load_from_context(self.ctx)

    def init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)

        # 顶部工具栏
        top = QHBoxLayout()
        self.lbl_status = QLabel("未载入 Mod 场景目录")
        self.lbl_status.setStyleSheet("font-weight: bold; color: #334155;")
        top.addWidget(self.lbl_status)
        top.addStretch()

        self.cb_show_aimesh = QCheckBox("显示 AI-Mesh")
        self.cb_show_aimesh.setChecked(True)
        self.cb_show_aimesh.stateChanged.connect(self.redraw_canvas)
        top.addWidget(self.cb_show_aimesh)

        self.cb_show_labels = QCheckBox("显示物件名")
        self.cb_show_labels.setChecked(True)
        self.cb_show_labels.stateChanged.connect(self.redraw_canvas)
        top.addWidget(self.cb_show_labels)

        self.btn_fit = QPushButton("🎯 适应视野")
        self.btn_fit.clicked.connect(self.fit_canvas_view)
        top.addWidget(self.btn_fit)

        self.btn_audit = QPushButton("🔍 场景与建模体检")
        self.btn_audit.clicked.connect(self.run_scene_audit)
        top.addWidget(self.btn_audit)

        self.btn_heal_sco = QPushButton("🩺 SCO 体检/修复")
        self.btn_heal_sco.clicked.connect(self.run_sco_heal_dialog)
        top.addWidget(self.btn_heal_sco)

        self.btn_migrate_sco = QPushButton("🔀 跨 Mod 迁移")
        self.btn_migrate_sco.clicked.connect(self.open_migration_dialog)
        top.addWidget(self.btn_migrate_sco)

        self.btn_save = QPushButton("💾 事务保存 .sco")
        self.btn_save.setStyleSheet("background-color: #2e7d32; color: white; font-weight: bold; padding: 6px 14px;")
        self.btn_save.clicked.connect(self.save_current_sco)
        top.addWidget(self.btn_save)
        root.addLayout(top)

        # 三栏布局：左侧场景/物件列表 | 中央 2D 俯视画布 | 右侧属性检查器
        splitter = QSplitter(Qt.Horizontal)

        # 左侧面板
        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)

        left_lay.addWidget(QLabel("选择场景 (.sco):"))
        self.cb_scene = QComboBox()
        self.cb_scene.currentIndexChanged.connect(self.on_scene_selected)
        left_lay.addWidget(self.cb_scene)

        filter_row = QHBoxLayout()
        self.cb_obj_type = QComboBox()
        self.cb_obj_type.addItems(["全部类型", "scene_prop", "entry_point", "item", "plant", "passage"])
        self.cb_obj_type.currentIndexChanged.connect(self.refresh_object_list)
        filter_row.addWidget(self.cb_obj_type, 1)

        self.txt_obj_search = QLineEdit()
        self.txt_obj_search.setPlaceholderText("过滤物件 ID / EP#...")
        self.txt_obj_search.textChanged.connect(self.refresh_object_list)
        filter_row.addWidget(self.txt_obj_search, 1)
        left_lay.addLayout(filter_row)

        self.list_objects = QListWidget()
        self.list_objects.currentRowChanged.connect(self.on_list_row_changed)
        left_lay.addWidget(self.list_objects)

        add_row = QHBoxLayout()
        btn_add_ep = QPushButton("➕ 新增 EP")
        btn_add_ep.clicked.connect(lambda: self.add_new_object(meta_type=1))
        add_row.addWidget(btn_add_ep)

        btn_add_prop = QPushButton("➕ 新增物件")
        btn_add_prop.clicked.connect(lambda: self.add_new_object(meta_type=0))
        add_row.addWidget(btn_add_prop)
        left_lay.addLayout(add_row)

        splitter.addWidget(left)

        # 中央视图标签页：2D 俯视编辑 + 可降级 3D OpenGL 视口
        self.view_tabs = QTabWidget()
        self.gfx_scene = QGraphicsScene(self)
        self.gfx_scene.selectionChanged.connect(self.on_canvas_selection_changed)
        self.canvas = SceneCanvasView(self.gfx_scene, self)
        self.view_tabs.addTab(self.canvas, "🗺️ 2D 俯视编辑")

        self.viewport_3d = create_scene_3d_viewport(self)
        self.view_tabs.addTab(self.viewport_3d, "🧊 3D 视口预览 (灰模/碰撞体/AI-Mesh)")
        splitter.addWidget(self.view_tabs)

        # 右侧检查器
        right = QWidget()
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(4, 0, 0, 0)

        grp_insp = QGroupBox("物件属性与坐标")
        form = QFormLayout(grp_insp)

        self.lbl_obj_type = QLabel("-")
        self.txt_id_str = QLineEdit()
        self.txt_id_str.editingFinished.connect(self.on_inspector_edited)
        self.sp_sub_kind = QSpinBox()
        self.sp_sub_kind.setRange(0, 100000)
        self.sp_sub_kind.valueChanged.connect(self.on_inspector_edited)

        self.sp_x = self._make_coord_spin()
        self.sp_y = self._make_coord_spin()
        self.sp_z = self._make_coord_spin()
        self.sp_yaw = QDoubleSpinBox()
        self.sp_yaw.setRange(-360.0, 360.0)
        self.sp_yaw.setDecimals(1)
        self.sp_yaw.setSuffix(" °")
        self.sp_yaw.valueChanged.connect(self.on_inspector_edited)

        self.sp_sx = self._make_scale_spin()
        self.sp_sy = self._make_scale_spin()
        self.sp_sz = self._make_scale_spin()

        self.sp_var1 = QSpinBox()
        self.sp_var1.setRange(-1000, 100000)
        self.sp_var1.valueChanged.connect(self.on_inspector_edited)
        self.sp_var2 = QSpinBox()
        self.sp_var2.setRange(-1000, 100000)
        self.sp_var2.valueChanged.connect(self.on_inspector_edited)

        self.lbl_ground_z = QLabel("地面高度: -")

        form.addRow("类型:", self.lbl_obj_type)
        form.addRow("物件 ID:", self.txt_id_str)
        form.addRow("编号 / EP#:", self.sp_sub_kind)
        form.addRow("X (米):", self.sp_x)
        form.addRow("Y (米):", self.sp_y)
        form.addRow("Z (高度):", self.sp_z)
        form.addRow("朝向 Yaw:", self.sp_yaw)
        form.addRow("缩放 X:", self.sp_sx)
        form.addRow("缩放 Y:", self.sp_sy)
        form.addRow("缩放 Z:", self.sp_sz)
        form.addRow("Variation 1:", self.sp_var1)
        form.addRow("Variation 2:", self.sp_var2)
        form.addRow("地形参考:", self.lbl_ground_z)
        right_lay.addWidget(grp_insp)

        # 快捷校正按钮
        grp_ops = QGroupBox("快捷校正")
        ops_lay = QVBoxLayout(grp_ops)

        btn_snap_ground = QPushButton("⬇️ 一键贴地 (Snap Ground)")
        btn_snap_ground.clicked.connect(self.snap_selected_to_ground)
        ops_lay.addWidget(btn_snap_ground)

        btn_snap_ai = QPushButton("🧭 吸附到最近 AI-Mesh")
        btn_snap_ai.clicked.connect(self.snap_selected_to_aimesh)
        ops_lay.addWidget(btn_snap_ai)

        btn_focus_3d = QPushButton("🎥 3D 视口聚焦选中")
        btn_focus_3d.clicked.connect(self.focus_selected_in_3d)
        ops_lay.addWidget(btn_focus_3d)

        btn_delete = QPushButton("🗑️ 删除当前选中物件")
        btn_delete.setStyleSheet("color: #b91c1c;")
        btn_delete.clicked.connect(self.delete_selected_object)
        ops_lay.addWidget(btn_delete)
        right_lay.addWidget(grp_ops)

        # 地形码解析与 A+B 叠加开关
        grp_terrain = QGroupBox("地形码解析与 A+B 叠加")
        terrain_lay = QVBoxLayout(grp_terrain)
        self.lbl_terrain_summary = QLabel("未载入地形码")
        self.lbl_terrain_summary.setWordWrap(True)
        terrain_lay.addWidget(self.lbl_terrain_summary)
        self.cb_apply_base_terrain = QCheckBox("3D 视口叠加地形码基础层 (A+B)")
        self.cb_apply_base_terrain.setChecked(True)
        self.cb_apply_base_terrain.stateChanged.connect(self._sync_3d_viewport)
        terrain_lay.addWidget(self.cb_apply_base_terrain)
        right_lay.addWidget(grp_terrain)

        # BRF 资源摘要
        grp_brf = QGroupBox("Mod BRF 资源索引摘要")
        brf_lay = QVBoxLayout(grp_brf)
        self.lbl_brf_summary = QLabel("未索引")
        self.lbl_brf_summary.setWordWrap(True)
        brf_lay.addWidget(self.lbl_brf_summary)
        right_lay.addWidget(grp_brf)

        right_lay.addStretch()
        splitter.addWidget(right)
        splitter.setSizes([270, 680, 310])

        root.addWidget(splitter)

    def _make_coord_spin(self) -> QDoubleSpinBox:
        sp = QDoubleSpinBox()
        sp.setRange(-10000.0, 10000.0)
        sp.setDecimals(2)
        sp.setSingleStep(0.5)
        sp.valueChanged.connect(self.on_inspector_edited)
        return sp

    def _make_scale_spin(self) -> QDoubleSpinBox:
        sp = QDoubleSpinBox()
        sp.setRange(0.01, 100.0)
        sp.setDecimals(2)
        sp.setSingleStep(0.1)
        sp.setValue(1.0)
        sp.valueChanged.connect(self.on_inspector_edited)
        return sp

    def load_from_context(self, ctx: ProjectContext):
        self.ctx = ctx
        self.scene_records = {}
        self.scene_props = {}
        self.sco_files = {}
        self.current_sco = None
        self.current_scene_id = None
        self.dirty = False

        scenes_txt = ctx.module_path / "scenes.txt"
        if scenes_txt.exists():
            for rec in parse_scenes_txt(scenes_txt):
                self.scene_records[rec.id] = rec

        props_txt = ctx.module_path / "scene_props.txt"
        if props_txt.exists():
            self.scene_props = parse_scene_props_txt(props_txt)

        self.brf_index = index_mod_brfs(ctx.module_path)
        self.brf_meshes.clear()
        self.brf_bodies.clear()
        self._loaded_brf_geom_files.clear()
        self.lbl_brf_summary.setText(
            f"已加载 BRF: {len(self.brf_index.loaded_brf_files)} | "
            f"缺失: {len(self.brf_index.missing_brf_files)} | "
            f"异常头: {len(self.brf_index.invalid_brf_files)}\n"
            f"索引网格: {len(self.brf_index.meshes)} | 碰撞体: {len(self.brf_index.bodies)} | "
            f"SceneProps: {len(self.scene_props)}"
        )

        scene_obj_dir = ctx.module_path / "SceneObj"
        if scene_obj_dir.exists():
            for f in sorted(scene_obj_dir.glob("*.sco")):
                self.sco_files[f.stem] = f

        self.cb_scene.blockSignals(True)
        self.cb_scene.clear()
        for scn_id in sorted(self.sco_files.keys()):
            rec = self.scene_records.get(scn_id)
            label = f"{scn_id} ({rec.display_name})" if rec and rec.display_name != scn_id else scn_id
            self.cb_scene.addItem(label, scn_id)
        self.cb_scene.blockSignals(False)

        if self.cb_scene.count() > 0:
            self.on_scene_selected(0)
        else:
            self.lbl_status.setText("SceneObj/ 目录下未找到任何 .sco 场景文件")
            self.gfx_scene.clear()

    def on_scene_selected(self, idx: int):
        scn_id = self.cb_scene.itemData(idx)
        if not scn_id or scn_id not in self.sco_files:
            return

        sco_path = self.sco_files[scn_id]
        try:
            sco = load_sco_file(sco_path)
        except Exception as e:
            QMessageBox.critical(self, "解析 .sco 失败", f"{sco_path.name}: {e}")
            return

        self.current_scene_id = scn_id
        self.current_sco_path = sco_path
        self.current_sco_mtime = sco_path.stat().st_mtime
        self.current_sco = sco
        self.current_obj_index = None
        self.dirty = False
        self.flagged_indices.clear()

        self._update_status_label()
        self._update_terrain_code_summary()
        self.refresh_object_list()
        self.redraw_canvas()
        self.fit_canvas_view()

    def _update_terrain_code_summary(self):
        rec = self.scene_records.get(self.current_scene_id or "")
        code = rec.terrain_code if rec else ""
        try:
            info = parse_terrain_code(code)
            self.lbl_terrain_summary.setText(describe_terrain_code(info))
        except ValueError as exc:
            self.lbl_terrain_summary.setText(f"地形码解析失败: {exc}")

    def _update_status_label(self):
        if not self.current_sco or not self.current_scene_id:
            return
        mark = " *" if self.dirty else ""
        self.lbl_status.setText(
            f"场景: {self.current_scene_id}{mark} | v{self.current_sco.version} | "
            f"物件: {len(self.current_sco.objects)} | "
            f"AI-Mesh: {len(self.current_sco.ai_mesh.vertices)} 顶点 / {len(self.current_sco.ai_mesh.faces)} 面"
        )

    def refresh_object_list(self):
        self.list_objects.blockSignals(True)
        self.list_objects.clear()
        if not self.current_sco:
            self.list_objects.blockSignals(False)
            return

        type_filter = self.cb_obj_type.currentText()
        kw = self.txt_obj_search.text().strip().lower()

        for i, obj in enumerate(self.current_sco.objects):
            if type_filter != "全部类型" and obj.type_name != type_filter:
                continue
            title = f"[{i}] {obj.type_name}: {obj.id_str or f'EP #{obj.sub_kind_no}'}"
            if kw and kw not in title.lower():
                continue
            flag = self.flagged_indices.get(i)
            prefix = "🔴 " if flag == "ERROR" else ("🟠 " if flag == "WARNING" else "")
            item = QListWidgetItem(prefix + title)
            item.setData(Qt.UserRole, i)
            self.list_objects.addItem(item)
        self.list_objects.blockSignals(False)

    def redraw_canvas(self):
        self.gfx_scene.clear()
        self.canvas_items.clear()
        if not self.current_sco:
            return

        # 1. 绘制场景边界参考框
        rec = self.scene_records.get(self.current_scene_id or "")
        if rec and rec.max_x > rec.min_x and rec.max_y > rec.min_y:
            rect = QRectF(
                rec.min_x * SCENE_PX_PER_METER,
                -rec.max_y * SCENE_PX_PER_METER,
                (rec.max_x - rec.min_x) * SCENE_PX_PER_METER,
                (rec.max_y - rec.min_y) * SCENE_PX_PER_METER,
            )
            border_item = QGraphicsRectItem(rect)
            border_item.setPen(QPen(QColor("#334155"), 1.5, Qt.DashLine))
            border_item.setZValue(-10)
            self.gfx_scene.addItem(border_item)

        # 2. 绘制 AI-Mesh 线框叠加层
        if self.cb_show_aimesh.isChecked() and self.current_sco.ai_mesh.vertices:
            verts = self.current_sco.ai_mesh.vertices
            pen_ai = QPen(QColor(56, 189, 248, 130), 1.0)
            brush_ai = QBrush(QColor(56, 189, 248, 30))
            for face in self.current_sco.ai_mesh.faces:
                pts = [
                    QPointF(verts[vi][0] * SCENE_PX_PER_METER, -verts[vi][1] * SCENE_PX_PER_METER)
                    for vi in face
                    if 0 <= vi < len(verts)
                ]
                if len(pts) >= 3:
                    poly_item = QGraphicsPolygonItem(QPolygonF(pts))
                    poly_item.setPen(pen_ai)
                    poly_item.setBrush(brush_ai)
                    poly_item.setZValue(-5)
                    self.gfx_scene.addItem(poly_item)

        # 3. 绘制所有场景物件与 EP
        show_lbl = self.cb_show_labels.isChecked()
        for idx, obj in enumerate(self.current_sco.objects):
            gitem = SceneObjectGraphicsItem(
                obj_index=idx,
                obj=obj,
                severity=self.flagged_indices.get(idx),
                show_label=show_lbl,
                on_moved=self.on_canvas_item_moved,
            )
            gitem.setZValue(10 if obj.meta_type == 1 else 5)
            self.gfx_scene.addItem(gitem)
            self.canvas_items[idx] = gitem
        self._sync_3d_viewport()

    def fit_canvas_view(self):
        rect = self.gfx_scene.itemsBoundingRect()
        if not rect.isEmpty():
            self.canvas.fitInView(rect.adjusted(-40, -40, 40, 40), Qt.KeepAspectRatio)

    def on_list_row_changed(self, row: int):
        item = self.list_objects.item(row)
        if not item:
            return
        idx = item.data(Qt.UserRole)
        self.select_object(idx, center_canvas=True)

    def on_canvas_selection_changed(self):
        selected = self.gfx_scene.selectedItems()
        for gi in selected:
            if isinstance(gi, SceneObjectGraphicsItem):
                self.select_object(gi.obj_index, center_canvas=False)
                break

    def select_object(self, idx: int, center_canvas: bool = False):
        if not self.current_sco or not (0 <= idx < len(self.current_sco.objects)):
            return
        self.current_obj_index = idx
        obj = self.current_sco.objects[idx]

        self._loading_inspector = True
        self.lbl_obj_type.setText(f"{obj.type_name} (meta={obj.meta_type})")
        self.txt_id_str.setText(obj.id_str)
        self.sp_sub_kind.setValue(obj.sub_kind_no)
        self.sp_x.setValue(obj.x)
        self.sp_y.setValue(obj.y)
        self.sp_z.setValue(obj.z)
        self.sp_yaw.setValue(obj.yaw_deg)
        self.sp_sx.setValue(obj.scale[0])
        self.sp_sy.setValue(obj.scale[1])
        self.sp_sz.setValue(obj.scale[2])
        self.sp_var1.setValue(obj.variation_id)
        self.sp_var2.setValue(obj.variation_id_2)

        rec = self.scene_records.get(self.current_scene_id or "")
        gz = self.current_sco.get_ground_z(obj.x, obj.y, bounds=rec.bounds if rec else None)
        self.lbl_ground_z.setText(f"地面高度: {gz:.2f}m (ΔZ={obj.z - gz:+.2f}m)" if gz is not None else "地面高度: 无高度图")
        self._loading_inspector = False

        gi = self.canvas_items.get(idx)
        if gi is not None:
            if not gi.isSelected():
                self.gfx_scene.blockSignals(True)
                self.gfx_scene.clearSelection()
                gi.setSelected(True)
                self.gfx_scene.blockSignals(False)
            if center_canvas:
                self.canvas.centerOn(gi)
        self.viewport_3d.set_selected_index(idx)

    def on_canvas_item_moved(self, idx: int, wx: float, wy: float):
        if not self.current_sco or not (0 <= idx < len(self.current_sco.objects)):
            return
        obj = self.current_sco.objects[idx]
        obj.set_position(wx, wy)
        self.dirty = True
        self._update_status_label()
        if self.current_obj_index == idx:
            self._loading_inspector = True
            self.sp_x.setValue(wx)
            self.sp_y.setValue(wy)
            self._loading_inspector = False

    def on_inspector_edited(self):
        if self._loading_inspector or self.current_sco is None or self.current_obj_index is None:
            return
        obj = self.current_sco.objects[self.current_obj_index]
        obj.id_str = self.txt_id_str.text().strip()
        obj.sub_kind_no = self.sp_sub_kind.value()
        obj.set_position(self.sp_x.value(), self.sp_y.value(), self.sp_z.value())
        obj.set_yaw_deg(self.sp_yaw.value())
        obj.scale = (self.sp_sx.value(), self.sp_sy.value(), self.sp_sz.value())
        obj.variation_id = self.sp_var1.value()
        obj.variation_id_2 = self.sp_var2.value()
        self.dirty = True
        self._update_status_label()
        self.redraw_canvas()
        self.select_object(self.current_obj_index, center_canvas=False)

    def snap_selected_to_ground(self):
        if self.current_sco is None or self.current_obj_index is None:
            return
        obj = self.current_sco.objects[self.current_obj_index]
        rec = self.scene_records.get(self.current_scene_id or "")
        if not self.current_sco.snap_object_to_ground(obj, bounds=rec.bounds if rec else None):
            QMessageBox.information(self, "无法贴地", "当前 .sco 未包含地面高度图 (ground_elevation)。")
            return
        self.dirty = True
        self._update_status_label()
        self.select_object(self.current_obj_index)

    def snap_selected_to_aimesh(self):
        if self.current_sco is None or self.current_obj_index is None:
            return
        obj = self.current_sco.objects[self.current_obj_index]
        if not self.current_sco.snap_object_to_ai_mesh(obj):
            QMessageBox.information(self, "无法吸附", "当前 .sco 未包含 AI-Mesh 顶点数据。")
            return
        self.dirty = True
        self._update_status_label()
        self.redraw_canvas()
        self.select_object(self.current_obj_index, center_canvas=True)

    def add_new_object(self, meta_type: int):
        if self.current_sco is None:
            return
        if meta_type == 1:
            used_eps = {o.sub_kind_no for o in self.current_sco.objects if o.meta_type == 1}
            next_ep = 0
            while next_ep in used_eps:
                next_ep += 1
            new_obj = ScoMissionObject(meta_type=1, sub_kind_no=next_ep, origin=(0.0, 0.0, 0.0))
        else:
            new_obj = ScoMissionObject(meta_type=0, sub_kind_no=0, id_str="spr_empty", origin=(0.0, 0.0, 0.0))
        self.current_sco.objects.append(new_obj)
        new_idx = len(self.current_sco.objects) - 1
        self.dirty = True
        self._update_status_label()
        self.refresh_object_list()
        self.redraw_canvas()
        self.select_object(new_idx, center_canvas=True)

    def delete_selected_object(self):
        if self.current_sco is None or self.current_obj_index is None:
            return
        del self.current_sco.objects[self.current_obj_index]
        self.current_obj_index = None
        self.dirty = True
        self._update_status_label()
        self.refresh_object_list()
        self.redraw_canvas()

    def run_scene_audit(self):
        if not self.ctx:
            return
        issues = SceneValidator.validate_mod_resources(self.brf_index, self.scene_props)
        self.flagged_indices.clear()

        if self.current_sco and self.current_scene_id:
            rec = self.scene_records.get(self.current_scene_id)
            scn_issues = SceneValidator.validate_scene(
                self.current_sco,
                scene_id=self.current_scene_id,
                scene_record=rec,
                scene_props=self.scene_props or None,
                brf_index=self.brf_index,
            )
            issues.extend(scn_issues)
            for iss in scn_issues:
                # target_id 格式: scene_id#idx:...
                if "#" in iss.target_id:
                    try:
                        idx_part = iss.target_id.split("#", 1)[1].split(":", 1)[0]
                        idx_num = int(idx_part)
                        if self.flagged_indices.get(idx_num) != "ERROR":
                            self.flagged_indices[idx_num] = iss.severity
                    except ValueError:
                        pass

        self.refresh_object_list()
        self.redraw_canvas()

        if not issues:
            QMessageBox.information(self, "体检通过", "未发现 BRF 资源缺失、EP 冲突或场景布置异常！")
            return

        lines = [f"[{i.severity}] ({i.category}) {i.target_id}: {i.message}\n    建议: {i.suggestion}" for i in issues[:80]]
        if len(issues) > 80:
            lines.append(f"\n... 共 {len(issues)} 条问题，仅展示前 80 条")
        dlg = QDialog(self)
        dlg.setWindowTitle(f"场景与建模体检报告 ({len(issues)} 条)")
        dlg.resize(820, 520)
        lay = QVBoxLayout(dlg)
        txt = QTextEdit()
        txt.setReadOnly(True)
        txt.setPlainText("\n".join(lines))
        lay.addWidget(txt)
        btn = QPushButton("关闭")
        btn.clicked.connect(dlg.accept)
        lay.addWidget(btn)
        dlg.exec_()

    def save_current_sco(self):
        if not self.ctx or not self.current_sco or not self.current_sco_path:
            return
        try:
            bak = save_sco_file(
                self.current_sco_path,
                self.current_sco,
                backup_dir=self.ctx.backup_dir,
                original_mtime=self.current_sco_mtime,
            )
        except ConcurrencyConflictError as e:
            QMessageBox.critical(self, "并发冲突保护", str(e))
            return
        except Exception as e:
            QMessageBox.critical(self, "保存失败", str(e))
            return

        self.current_sco_mtime = self.current_sco_path.stat().st_mtime
        self.dirty = False
        self._update_status_label()
        bak_msg = f"\n已自动备份原始文件: {bak.name}" if bak else ""
        QMessageBox.information(self, "保存成功", f"已原子写回 {self.current_sco_path.name}。{bak_msg}")

    def _ensure_scene_brf_geometries(self):
        """按当前场景引用到的 scene_props 懒加载对应 BRF 几何体并缓存，避免大型 Mod 启动阻塞主线程。"""
        if not self.ctx or not self.current_sco:
            return
        res_dir = self.ctx.module_path / "Resource"
        if not res_dir.exists():
            return
        needed = collect_required_brf_files(self.current_sco, self.scene_props, self.brf_index)
        for brf_name in sorted(needed):
            if brf_name in self._loaded_brf_geom_files:
                continue
            bp = res_dir / brf_name
            if bp.exists():
                m_map, b_map = load_brf_geometries(bp)
                self.brf_meshes.update(m_map)
                self.brf_bodies.update(b_map)
            self._loaded_brf_geom_files.add(brf_name)

    def _sync_3d_viewport(self):
        if not self.current_sco:
            self.viewport_3d.set_snapshot(None)
            return
        self._ensure_scene_brf_geometries()
        rec = self.scene_records.get(self.current_scene_id or "")
        snap = build_scene_3d_snapshot(
            self.current_sco,
            scene_record=rec,
            scene_props=self.scene_props or None,
            brf_meshes=self.brf_meshes,
            brf_bodies=self.brf_bodies,
            flagged_indices=self.flagged_indices,
            terrain_code=rec.terrain_code if rec else None,
            apply_base_terrain=self.cb_apply_base_terrain.isChecked(),
        )
        self.viewport_3d.set_snapshot(snap)
        self.viewport_3d.set_selected_index(self.current_obj_index)

    def run_sco_heal_dialog(self):
        """扫描当前 .sco 对象与 AI-Mesh 拓扑异常，支持一键修复并标记脏状态。"""
        if not self.current_sco:
            QMessageBox.information(self, "提示", "请先选择一个 .sco 场景文件。")
            return

        health = inspect_sco_health(self.current_sco)
        dlg = QDialog(self)
        dlg.setWindowTitle("SCO 体检与一键修复 (Heal)")
        dlg.resize(760, 480)
        lay = QVBoxLayout(dlg)

        lbl = QLabel(health.summary())
        lbl.setWordWrap(True)
        lay.addWidget(lbl)

        txt = QTextEdit()
        txt.setReadOnly(True)
        lines = [f"[物件/{i.kind}] {i.message}" for i in health.object_issues]
        lines += [f"[AI-Mesh/{i.kind}] {i.message}" for i in health.ai_issues]
        txt.setPlainText("\n".join(lines) if lines else "当前场景未检测到任何数值或拓扑异常。")
        lay.addWidget(txt)

        btn_row = QHBoxLayout()
        btn_heal = QPushButton("🛠️ 一键修复")
        btn_heal.setEnabled(not health.is_healthy)

        def _do_heal():
            if not self.current_sco:
                return
            healed_doc, heal_report = heal_sco_document(self.current_sco)
            self.current_sco = healed_doc
            self.dirty = True
            self._update_status_label()
            self.refresh_object_list()
            self.redraw_canvas()
            lbl.setText(heal_report.summary())
            txt.append(f"\n---\n{heal_report.summary()}")
            btn_heal.setEnabled(False)

        btn_heal.clicked.connect(_do_heal)
        btn_row.addWidget(btn_heal)

        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(dlg.accept)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)
        dlg.exec_()

    def open_migration_dialog(self):
        """跨 Mod 场景迁移 / Reindex 向导：支持先 dry-run 预演，确认后再执行迁移。"""
        if not self.ctx or not self.current_sco_path:
            QMessageBox.information(self, "提示", "请先载入目标 Mod 并选择一个目标 .sco 场景。")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle(f"跨 Mod 场景迁移 / Reindex -> {self.current_sco_path.name}")
        dlg.resize(780, 540)
        lay = QVBoxLayout(dlg)

        form = QFormLayout()
        src_sco_row = QHBoxLayout()
        txt_src_sco = QLineEdit()
        txt_src_sco.setPlaceholderText("选择外部源 .sco 文件路径...")
        btn_browse_sco = QPushButton("浏览...")

        def _pick_sco():
            path, _ = QFileDialog.getOpenFileName(dlg, "选择源 .sco 场景", str(self.ctx.module_path), "SCO Files (*.sco)")
            if path:
                txt_src_sco.setText(path)

        btn_browse_sco.clicked.connect(_pick_sco)
        src_sco_row.addWidget(txt_src_sco, 1)
        src_sco_row.addWidget(btn_browse_sco)
        form.addRow("源 .sco 文件:", src_sco_row)

        src_mod_row = QHBoxLayout()
        txt_src_mod = QLineEdit()
        txt_src_mod.setPlaceholderText("可选：源 Mod 目录（v1 .sco 按旧 ID 反查名称时使用）")
        btn_browse_mod = QPushButton("浏览...")

        def _pick_mod():
            path = QFileDialog.getExistingDirectory(dlg, "选择源 Mod 目录", str(self.ctx.module_path.parent))
            if path:
                txt_src_mod.setText(path)

        btn_browse_mod.clicked.connect(_pick_mod)
        src_mod_row.addWidget(txt_src_mod, 1)
        src_mod_row.addWidget(btn_browse_mod)
        form.addRow("源 Mod 目录:", src_mod_row)
        lay.addLayout(form)

        cb_keep_mat = QCheckBox("保留当前场景地形材质涂抹层 (merge_terrain_keep_material)")
        cb_keep_mat.setChecked(False)
        lay.addWidget(cb_keep_mat)

        cb_heal = QCheckBox("迁移后自动体检修复 (Heal)")
        cb_heal.setChecked(True)
        lay.addWidget(cb_heal)

        cb_drop_unres = QCheckBox("丢弃目标 Mod 中不存在的未解析资产")
        cb_drop_unres.setChecked(False)
        lay.addWidget(cb_drop_unres)

        txt_report = QTextEdit()
        txt_report.setReadOnly(True)
        txt_report.setPlaceholderText("点击「预演 (Dry-Run)」查看重映射统计与未解析资产清单...")
        lay.addWidget(txt_report)

        btn_row = QHBoxLayout()
        btn_dry = QPushButton("🔍 预演 (Dry-Run)")
        btn_exec = QPushButton("✅ 确认执行迁移")
        btn_close = QPushButton("关闭")

        def _run_migration(dry_run: bool):
            src_str = txt_src_sco.text().strip()
            if not src_str or not Path(src_str).exists():
                QMessageBox.warning(dlg, "路径无效", "请先选择有效的外部源 .sco 文件。")
                return
            src_mod_str = txt_src_mod.text().strip()
            src_mod_path = Path(src_mod_str) if src_mod_str else None
            try:
                rep = migrate_scene_between_mods(
                    Path(src_str),
                    self.current_sco_path,
                    self.ctx.module_path,
                    source_mod_dir=src_mod_path,
                    keep_dst_materials=cb_keep_mat.isChecked(),
                    heal=cb_heal.isChecked(),
                    dry_run=dry_run,
                    backup_dir=self.ctx.backup_dir,
                    drop_unresolved=cb_drop_unres.isChecked(),
                )
            except Exception as exc:
                QMessageBox.critical(dlg, "迁移失败", str(exc))
                return

            lines = [rep.summary()]
            if rep.reindex_report.unresolved:
                lines.append("\n未解析资产清单:")
                for u in rep.reindex_report.unresolved[:50]:
                    lines.append(f"  - #{u.obj_index} [{u.type_name}] id={u.old_sub_kind_no} name={u.lookup_name!r}: {u.reason}")
                if len(rep.reindex_report.unresolved) > 50:
                    lines.append(f"  ... 共 {len(rep.reindex_report.unresolved)} 条")
            txt_report.setPlainText("\n".join(lines))

            if not dry_run:
                self.on_scene_selected(self.cb_scene.currentIndex())
                QMessageBox.information(dlg, "迁移完成", f"已完成跨 Mod 场景迁移并重载 {self.current_sco_path.name}。")

        btn_dry.clicked.connect(lambda: _run_migration(True))
        btn_exec.clicked.connect(lambda: _run_migration(False))
        btn_close.clicked.connect(dlg.accept)
        btn_row.addWidget(btn_dry)
        btn_row.addWidget(btn_exec)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)
        dlg.exec_()

    def focus_selected_in_3d(self):
        if self.current_sco is None or self.current_obj_index is None:
            return
        obj = self.current_sco.objects[self.current_obj_index]
        self.view_tabs.setCurrentWidget(self.viewport_3d)
        self.viewport_3d.set_selected_index(self.current_obj_index)
        self.viewport_3d.focus_on_object(obj)

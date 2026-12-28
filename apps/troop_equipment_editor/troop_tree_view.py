import math
from typing import Dict, List, Optional
from PyQt5.QtWidgets import *
from PyQt5.QtCore import *
from PyQt5.QtGui import *

from core.data_models.models import Troop, TroopUpgradeDecl
from core.localization.manager import LocalizationManager
from core.validation.troop_tree import TroopTreeBuilder, FactionTreeLayout, TroopTreeNode
from core.validation.cross_validator import ValidationIssue


CARD_W = 196
CARD_H = 68
COL_GAP = 86
ROW_GAP = 28


class TroopNodeItem(QGraphicsItem):
    """兵种树中的单个兵种卡片图元"""

    def __init__(
        self,
        node: TroopTreeNode,
        display_name: str,
        role_tag: str,
        severity: Optional[str] = None,
        on_select=None,
    ):
        super().__init__()
        self.node = node
        self.display_name = display_name
        self.role_tag = role_tag
        self.severity = severity  # "ERROR", "WARNING", or None
        self._on_select = on_select
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setCursor(Qt.PointingHandCursor)

        lv_str = f"Lv.{node.troop.level}" if node.troop.level is not None else "Lv.?"
        self.setToolTip(
            f"{display_name}\n"
            f"ID: {node.troop.id}\n"
            f"阵营: {node.troop.faction_id or '未知'} | {lv_str} | {role_tag}\n"
            f"装备数: {len(node.troop.equipment)}"
        )

    def boundingRect(self) -> QRectF:
        return QRectF(-2, -2, CARD_W + 4, CARD_H + 4)

    def paint(self, painter: QPainter, option, widget=None):
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(0, 0, CARD_W, CARD_H)

        bg = QColor("#24273a") if not self.isSelected() else QColor("#363a4f")
        border = QColor("#89b4fa") if self.isSelected() else QColor("#494d64")
        if self.severity == "ERROR":
            border = QColor("#f38ba8")
        elif self.severity == "WARNING":
            border = QColor("#f9e2af")

        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(border, 2.0 if self.isSelected() or self.severity else 1.2))
        painter.drawRoundedRect(rect, 8, 8)

        # 顶行：等级 + 定位徽章
        lv_text = f"Lv.{self.node.troop.level}" if self.node.troop.level is not None else "Lv.?"
        painter.setFont(QFont("Sans Serif", 8, QFont.Bold))
        painter.setPen(QColor("#a6e3a1"))
        painter.drawText(QRectF(10, 6, 54, 16), Qt.AlignLeft | Qt.AlignVCenter, lv_text)

        painter.setPen(QColor("#89dceb"))
        painter.drawText(QRectF(64, 6, 60, 16), Qt.AlignLeft | Qt.AlignVCenter, f"[{self.role_tag}]")

        if self.severity == "ERROR":
            painter.setPen(QColor("#f38ba8"))
            painter.drawText(QRectF(CARD_W - 28, 6, 20, 16), Qt.AlignRight | Qt.AlignVCenter, "❌")
        elif self.severity == "WARNING":
            painter.setPen(QColor("#f9e2af"))
            painter.drawText(QRectF(CARD_W - 28, 6, 20, 16), Qt.AlignRight | Qt.AlignVCenter, "⚠️")

        # 中行：中英文名称
        painter.setFont(QFont("Sans Serif", 9, QFont.Bold))
        painter.setPen(QColor("#cdd6f4"))
        elided_name = painter.fontMetrics().elidedText(self.display_name, Qt.ElideRight, CARD_W - 20)
        painter.drawText(QRectF(10, 24, CARD_W - 20, 20), Qt.AlignLeft | Qt.AlignVCenter, elided_name)

        # 底行：ID
        painter.setFont(QFont("Monospace", 8))
        painter.setPen(QColor("#9399b2"))
        elided_id = painter.fontMetrics().elidedText(self.node.troop.id, Qt.ElideRight, CARD_W - 20)
        painter.drawText(QRectF(10, 46, CARD_W - 20, 16), Qt.AlignLeft | Qt.AlignVCenter, elided_id)

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if event.button() == Qt.LeftButton and self._on_select:
            self._on_select(self.node.troop.id)


class TroopTreeGraphicsView(QGraphicsView):
    """支持滚轮缩放与右键拖拽的兵种树画布"""

    def __init__(self, scene: QGraphicsScene, parent=None):
        super().__init__(scene, parent)
        self.setRenderHint(QPainter.Antialiasing)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setBackgroundBrush(QBrush(QColor("#181825")))
        self._panning = False
        self._pan_start = QPoint()

    def wheelEvent(self, event):
        factor = 1.15 if event.angleDelta().y() > 0 else 1.0 / 1.15
        self.scale(factor, factor)

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton:
            self._panning = True
            self._pan_start = event.pos()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._panning:
            delta = event.pos() - self._pan_start
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())
            self._pan_start = event.pos()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.RightButton and self._panning:
            self._panning = False
            self.setCursor(Qt.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class TroopTreeView(QWidget):
    """交互式兵种树可视化组件：按阵营分层绘制 upgrade/upgrade2 有向图"""

    troop_selected = pyqtSignal(str)

    def __init__(self, loc: Optional[LocalizationManager] = None, parent=None):
        super().__init__(parent)
        self.loc = loc or LocalizationManager()
        self.troops: List[Troop] = []
        self.upgrade_decls: List[TroopUpgradeDecl] = []
        self.layouts: Dict[str, FactionTreeLayout] = {}
        self.issue_by_troop: Dict[str, str] = {}
        self.issues: List[ValidationIssue] = []

        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("🏴 阵营筛选:"))
        self.combo_faction = QComboBox()
        self.combo_faction.setMinimumWidth(220)
        self.combo_faction.currentIndexChanged.connect(self.render_current_faction)
        bar.addWidget(self.combo_faction)

        self.lbl_stats = QLabel("未加载兵种树")
        self.lbl_stats.setStyleSheet("color: #64748b; padding-left: 8px;")
        bar.addWidget(self.lbl_stats)
        bar.addStretch()

        self.btn_validate = QPushButton("🔍 树结构校验")
        self.btn_validate.clicked.connect(self.show_validation_report)
        bar.addWidget(self.btn_validate)

        self.btn_export_png = QPushButton("🖼️ 导出 PNG")
        self.btn_export_png.clicked.connect(self.export_png)
        bar.addWidget(self.btn_export_png)

        self.btn_reset = QPushButton("🔄 重置视图")
        self.btn_reset.clicked.connect(self.reset_view)
        bar.addWidget(self.btn_reset)
        layout.addLayout(bar)

        self.scene = QGraphicsScene(self)
        self.view = TroopTreeGraphicsView(self.scene, self)
        layout.addWidget(self.view)

    def set_data(
        self,
        troops: List[Troop],
        loc: Optional[LocalizationManager] = None,
        upgrade_decls: Optional[List[TroopUpgradeDecl]] = None,
    ):
        self.troops = troops
        if loc is not None:
            self.loc = loc
        self.upgrade_decls = upgrade_decls or []
        self.layouts = TroopTreeBuilder.build_faction_layouts(troops)
        self.issues = TroopTreeBuilder.validate(troops, self.upgrade_decls)

        self.issue_by_troop.clear()
        for issue in self.issues:
            prev = self.issue_by_troop.get(issue.target_id)
            if prev != "ERROR":
                self.issue_by_troop[issue.target_id] = issue.severity

        self.combo_faction.blockSignals(True)
        prev_fac = self.combo_faction.currentData()
        self.combo_faction.clear()
        for fid in sorted(self.layouts.keys()):
            fac_layout = self.layouts[fid]
            edge_cnt = len(fac_layout.edges)
            if edge_cnt > 0:
                self.combo_faction.addItem(f"{fid} ({edge_cnt} 条升级线)", fid)
        for fid in sorted(self.layouts.keys()):
            if len(self.layouts[fid].edges) == 0:
                self.combo_faction.addItem(f"{fid} (无升级线, {len(self.layouts[fid].nodes)} 人)", fid)

        if prev_fac:
            idx = self.combo_faction.findData(prev_fac)
            if idx >= 0:
                self.combo_faction.setCurrentIndex(idx)
        self.combo_faction.blockSignals(False)
        self.render_current_faction()

    def render_current_faction(self):
        self.scene.clear()
        fid = self.combo_faction.currentData()
        if not fid or fid not in self.layouts:
            self.lbl_stats.setText("无兵种树数据")
            return

        fac_layout = self.layouts[fid]
        node_positions: Dict[str, QPointF] = {}

        # 计算所有有升级关系的节点坐标
        connected_ids = [
            tid for tid, n in fac_layout.nodes.items() if n.children or n.parents
        ]
        for tid in connected_ids:
            node = fac_layout.nodes[tid]
            x = node.tier * (CARD_W + COL_GAP) + 40
            y = node.row * (CARD_H + ROW_GAP) + 40
            node_positions[tid] = QPointF(x, y)

        # 绘制贝塞尔升级连线与箭头
        edge_pen = QPen(QColor("#89b4fa"), 2.0)
        arrow_brush = QBrush(QColor("#89b4fa"))
        for src_id, dst_id in fac_layout.edges:
            if src_id not in node_positions or dst_id not in node_positions:
                continue
            p1 = node_positions[src_id] + QPointF(CARD_W, CARD_H / 2.0)
            p2 = node_positions[dst_id] + QPointF(0, CARD_H / 2.0)
            ctrl_dx = max(35.0, abs(p2.x() - p1.x()) * 0.45)

            path = QPainterPath(p1)
            path.cubicTo(p1 + QPointF(ctrl_dx, 0), p2 - QPointF(ctrl_dx, 0), p2)
            path_item = self.scene.addPath(path, edge_pen)
            path_item.setZValue(0)

            # 箭头三角形
            arrow = QPolygonF([
                p2,
                p2 + QPointF(-8, -4.5),
                p2 + QPointF(-8, 4.5),
            ])
            arrow_item = self.scene.addPolygon(arrow, edge_pen, arrow_brush)
            arrow_item.setZValue(1)

        # 绘制兵种卡片
        for tid, pos in node_positions.items():
            node = fac_layout.nodes[tid]
            display = self.loc.get_display_name(node.troop.id, node.troop.name_singular, mode="both")
            role = TroopTreeBuilder.infer_role_tag(node.troop)
            sev = self.issue_by_troop.get(tid)
            card = TroopNodeItem(
                node=node,
                display_name=display,
                role_tag=role,
                severity=sev,
                on_select=self.troop_selected.emit,
            )
            card.setPos(pos)
            card.setZValue(2)
            self.scene.addItem(card)

        self.lbl_stats.setText(
            f"树节点: {len(connected_ids)} | 升级线: {len(fac_layout.edges)} | "
            f"孤立兵种: {len(fac_layout.isolated)} | 全局异常: {len(self.issues)}"
        )
        self.reset_view()

    def reset_view(self):
        self.view.resetTransform()
        rect = self.scene.itemsBoundingRect()
        if not rect.isNull():
            self.view.fitInView(rect.adjusted(-40, -40, 40, 40), Qt.KeepAspectRatio)

    def show_validation_report(self):
        if not self.issues:
            QMessageBox.information(self, "兵种树校验通过", "所有兵种升级路线均合法（无悬空目标、死循环、重复声明或等级倒挂）！")
            return
        lines = [f"[{i.severity}] {i.target_id}: {i.message}" for i in self.issues[:30]]
        if len(self.issues) > 30:
            lines.append(f"...及其他 {len(self.issues) - 30} 项异常")
        QMessageBox.warning(self, f"发现 {len(self.issues)} 项兵种树异常", "\n".join(lines))

    def export_png(self):
        rect = self.scene.itemsBoundingRect()
        if rect.isNull():
            QMessageBox.warning(self, "提示", "当前阵营没有可导出的兵种树节点。")
            return
        filepath, _ = QFileDialog.getSaveFileName(self, "导出兵种树图片", "troop_tree.png", "PNG 图片 (*.png)")
        if not filepath:
            return
        padded = rect.adjusted(-40, -40, 40, 40)
        img = QImage(int(math.ceil(padded.width())), int(math.ceil(padded.height())), QImage.Format_ARGB32)
        img.fill(QColor("#181825"))
        painter = QPainter(img)
        painter.setRenderHint(QPainter.Antialiasing)
        self.scene.render(painter, QRectF(img.rect()), padded)
        painter.end()
        img.save(filepath)
        QMessageBox.information(self, "导出成功", f"兵种树图片已保存至:\n{filepath}")

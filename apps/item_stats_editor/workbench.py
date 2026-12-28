from pathlib import Path
from typing import Dict, List, Optional, Set
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from PyQt5.QtCore import Qt

from core.context import ProjectContext
from core.data_models.models import ItemRef
from core.localization.manager import LocalizationManager
from core.module_source_parser.item_codec import (
    COMMON_ITEM_FLAGS,
    DAMAGE_TYPES,
    ITEM_TYPE_LABELS,
    format_stats_expr,
    toggle_flag_token,
    validate_item_stats,
)
from core.module_source_parser.parser import parse_items
from core.module_source_parser.writer import save_items_transaction
from core.compiled_txt_parser.txt_parser import CompiledTxtParser
from core.backup_diff.transaction import ConcurrencyConflictError


CATEGORY_GROUPS: List[tuple] = [
    ("全部类型", None),
    ("单手武器", {"itp_type_one_handed_wpn"}),
    ("双手武器", {"itp_type_two_handed_wpn"}),
    ("长杆武器", {"itp_type_polearm"}),
    ("弓 / 弩 / 投掷", {"itp_type_bow", "itp_type_crossbow", "itp_type_thrown"}),
    ("火枪 / 手枪", {"itp_type_musket", "itp_type_pistol"}),
    ("弹药 (箭/弩矢/子弹)", {"itp_type_arrows", "itp_type_bolts", "itp_type_bullets"}),
    ("防具 (头/胸/腿/手)", {"itp_type_head_armor", "itp_type_body_armor", "itp_type_foot_armor", "itp_type_hand_armor"}),
    ("盾牌", {"itp_type_shield"}),
    ("坐骑", {"itp_type_horse"}),
    ("商品 / 书籍 / 其他", {"itp_type_goods", "itp_type_book", "itp_type_animal", "itp_type_zero"}),
]


class BatchScaleDialog(QDialog):
    """对当前筛选物品按倍率批量调整数值的对话框"""

    def __init__(self, item_count: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle("批量调参 (当前筛选列表)")
        self.resize(360, 200)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"将对当前筛选出的 <b>{item_count}</b> 件物品应用倍率缩放："))

        form = QFormLayout()
        self.cb_field = QComboBox()
        self.cb_field.addItems([
            "价格 (price)",
            "挥砍伤害 (swing_damage)",
            "刺击伤害 (thrust_damage)",
            "全部护甲 (head/body/leg_armor)",
            "重量 (weight)",
        ])
        self.spin_mult = QDoubleSpinBox()
        self.spin_mult.setRange(0.10, 10.00)
        self.spin_mult.setSingleStep(0.05)
        self.spin_mult.setValue(1.10)
        self.spin_mult.setSuffix(" x")

        form.addRow("目标数值:", self.cb_field)
        form.addRow("缩放倍率:", self.spin_mult)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class ItemStatsWorkbench(QWidget):
    """战团物品数值编辑器（支持位掩码/伤害解码、批量调参、校验与通用 AST 无损写回）"""

    def __init__(self, ctx: Optional[ProjectContext] = None, loc: Optional[LocalizationManager] = None, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.loc = loc or LocalizationManager()
        self.items: List[ItemRef] = []
        self.item_by_id: Dict[str, ItemRef] = {}
        self.filtered_items: List[ItemRef] = []
        self.current_item: Optional[ItemRef] = None
        self.modified_item_ids: Set[str] = set()
        self.items_file_path: Optional[Path] = None
        self.source_mtime: Optional[float] = None
        self._loading_form = False

        self.init_ui()
        if self.ctx:
            self.load_from_context(self.ctx)

    def init_ui(self):
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(10, 10, 10, 10)

        # 顶部工具栏
        top_bar = QHBoxLayout()
        self.lbl_mode = QLabel("未载入物品数据")
        self.lbl_mode.setStyleSheet("font-weight: bold; color: #555;")
        top_bar.addWidget(self.lbl_mode)
        top_bar.addStretch()

        self.btn_batch_scale = QPushButton("⚡ 批量调参")
        self.btn_batch_scale.clicked.connect(self.open_batch_scale)
        top_bar.addWidget(self.btn_batch_scale)

        self.btn_validate = QPushButton("🔍 数值校验")
        self.btn_validate.clicked.connect(self.run_validation)
        top_bar.addWidget(self.btn_validate)

        self.btn_save = QPushButton("💾 预览 Diff 并保存")
        self.btn_save.setStyleSheet("background-color: #2e7d32; color: white; font-weight: bold; padding: 6px 14px;")
        self.btn_save.clicked.connect(self.save_changes)
        top_bar.addWidget(self.btn_save)
        root_layout.addLayout(top_bar)

        # 左右分栏
        splitter = QSplitter(Qt.Horizontal)

        # 左侧：筛选与物品表格
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)

        filter_row = QHBoxLayout()
        self.cb_category = QComboBox()
        for label, _ in CATEGORY_GROUPS:
            self.cb_category.addItem(label)
        self.cb_category.currentIndexChanged.connect(self.refresh_table)
        filter_row.addWidget(self.cb_category, 1)

        self.txt_search = QLineEdit()
        self.txt_search.setPlaceholderText("搜索物品 ID / 名称 / 网格...")
        self.txt_search.textChanged.connect(self.refresh_table)
        filter_row.addWidget(self.txt_search, 2)
        left_layout.addLayout(filter_row)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["ID", "名称", "类型", "价格", "重量", "挥砍/刺击", "护甲(头/身/腿)"])
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self.on_table_selection_changed)
        left_layout.addWidget(self.table)

        splitter.addWidget(left_widget)

        # 右侧：滚动属性编辑表单
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        form_container = QWidget()
        form_root = QVBoxLayout(form_container)

        self.lbl_selected = QLabel("请在左侧选择一件物品进行编辑")
        self.lbl_selected.setStyleSheet("font-size: 14px; font-weight: bold; color: #1e3a8a;")
        form_root.addWidget(self.lbl_selected)

        # 1. 基础属性
        grp_basic = QGroupBox("基础属性")
        basic_grid = QGridLayout(grp_basic)

        self.sp_price = self._make_int_spin(0, 10_000_000)
        self.sp_weight = self._make_double_spin(0.0, 500.0, 0.25)
        self.sp_abundance = self._make_int_spin(0, 255)
        self.sp_difficulty = self._make_int_spin(0, 100)
        self.sp_hit_points = self._make_int_spin(0, 10000)
        self.sp_accuracy = self._make_int_spin(0, 255)

        basic_grid.addWidget(QLabel("价格 (price):"), 0, 0)
        basic_grid.addWidget(self.sp_price, 0, 1)
        basic_grid.addWidget(QLabel("重量 (weight):"), 0, 2)
        basic_grid.addWidget(self.sp_weight, 0, 3)
        basic_grid.addWidget(QLabel("出现率 (abundance):"), 1, 0)
        basic_grid.addWidget(self.sp_abundance, 1, 1)
        basic_grid.addWidget(QLabel("难度 (difficulty):"), 1, 2)
        basic_grid.addWidget(self.sp_difficulty, 1, 3)
        basic_grid.addWidget(QLabel("耐久/生命 (hit_points):"), 2, 0)
        basic_grid.addWidget(self.sp_hit_points, 2, 1)
        basic_grid.addWidget(QLabel("精准度 (accuracy):"), 2, 2)
        basic_grid.addWidget(self.sp_accuracy, 2, 3)
        form_root.addWidget(grp_basic)

        # 2. 武器与弹道
        grp_weapon = QGroupBox("武器与弹道属性")
        wpn_grid = QGridLayout(grp_weapon)

        self.sp_swing_dmg = self._make_int_spin(0, 255)
        self.cb_swing_type = QComboBox()
        self.cb_swing_type.addItems(list(DAMAGE_TYPES))
        self.cb_swing_type.currentIndexChanged.connect(self.on_form_edited)

        self.sp_thrust_dmg = self._make_int_spin(0, 255)
        self.cb_thrust_type = QComboBox()
        self.cb_thrust_type.addItems(list(DAMAGE_TYPES))
        self.cb_thrust_type.currentIndexChanged.connect(self.on_form_edited)

        self.sp_weapon_len = self._make_int_spin(0, 500)
        self.sp_spd_rtng = self._make_int_spin(0, 255)
        self.sp_shoot_speed = self._make_int_spin(0, 500)
        self.sp_max_ammo = self._make_int_spin(0, 255)

        wpn_grid.addWidget(QLabel("挥砍伤害:"), 0, 0)
        wpn_grid.addWidget(self.sp_swing_dmg, 0, 1)
        wpn_grid.addWidget(QLabel("类型:"), 0, 2)
        wpn_grid.addWidget(self.cb_swing_type, 0, 3)

        wpn_grid.addWidget(QLabel("刺击伤害:"), 1, 0)
        wpn_grid.addWidget(self.sp_thrust_dmg, 1, 1)
        wpn_grid.addWidget(QLabel("类型:"), 1, 2)
        wpn_grid.addWidget(self.cb_thrust_type, 1, 3)

        wpn_grid.addWidget(QLabel("武器长度 (weapon_length):"), 2, 0)
        wpn_grid.addWidget(self.sp_weapon_len, 2, 1)
        wpn_grid.addWidget(QLabel("攻速/马速 (spd_rtng):"), 2, 2)
        wpn_grid.addWidget(self.sp_spd_rtng, 2, 3)

        wpn_grid.addWidget(QLabel("射速 (shoot_speed):"), 3, 0)
        wpn_grid.addWidget(self.sp_shoot_speed, 3, 1)
        wpn_grid.addWidget(QLabel("弹药容量 (max_ammo):"), 3, 2)
        wpn_grid.addWidget(self.sp_max_ammo, 3, 3)
        form_root.addWidget(grp_weapon)

        # 3. 防具与坐骑
        grp_armor = QGroupBox("防具与坐骑属性")
        arm_grid = QGridLayout(grp_armor)

        self.sp_head_armor = self._make_int_spin(0, 255)
        self.sp_body_armor = self._make_int_spin(0, 255)
        self.sp_leg_armor = self._make_int_spin(0, 255)
        self.sp_horse_speed = self._make_int_spin(0, 255)
        self.sp_horse_maneuver = self._make_int_spin(0, 255)
        self.sp_horse_charge = self._make_int_spin(0, 255)
        self.sp_horse_scale = self._make_int_spin(0, 255)

        arm_grid.addWidget(QLabel("头甲 (head_armor):"), 0, 0)
        arm_grid.addWidget(self.sp_head_armor, 0, 1)
        arm_grid.addWidget(QLabel("身甲 (body_armor):"), 0, 2)
        arm_grid.addWidget(self.sp_body_armor, 0, 3)
        arm_grid.addWidget(QLabel("腿甲 (leg_armor):"), 1, 0)
        arm_grid.addWidget(self.sp_leg_armor, 1, 1)
        arm_grid.addWidget(QLabel("马速 (horse_speed):"), 1, 2)
        arm_grid.addWidget(self.sp_horse_speed, 1, 3)
        arm_grid.addWidget(QLabel("操控 (horse_maneuver):"), 2, 0)
        arm_grid.addWidget(self.sp_horse_maneuver, 2, 1)
        arm_grid.addWidget(QLabel("冲锋 (horse_charge):"), 2, 2)
        arm_grid.addWidget(self.sp_horse_charge, 2, 3)
        arm_grid.addWidget(QLabel("体型 (horse_scale):"), 3, 0)
        arm_grid.addWidget(self.sp_horse_scale, 3, 1)
        form_root.addWidget(grp_armor)

        # 4. 常用标签 + 表达式预览
        grp_flags = QGroupBox("常用物品标签 (保留其他自定义标签)")
        flags_grid = QGridLayout(grp_flags)
        self.flag_checkboxes: Dict[str, QCheckBox] = {}
        for idx, (flag_name, label) in enumerate(COMMON_ITEM_FLAGS):
            cb = QCheckBox(label)
            cb.stateChanged.connect(lambda _s, fn=flag_name: self.on_flag_toggled(fn))
            flags_grid.addWidget(cb, idx // 2, idx % 2)
            self.flag_checkboxes[flag_name] = cb
        form_root.addWidget(grp_flags)

        grp_preview = QGroupBox("源码 stats 表达式实时预览")
        prev_layout = QVBoxLayout(grp_preview)
        self.txt_stats_preview = QLineEdit()
        self.txt_stats_preview.setReadOnly(True)
        self.txt_stats_preview.setStyleSheet("font-family: Consolas, monospace; background: #f5f5f5;")
        prev_layout.addWidget(self.txt_stats_preview)
        form_root.addWidget(grp_preview)

        form_root.addStretch()
        scroll.setWidget(form_container)
        splitter.addWidget(scroll)
        splitter.setSizes([640, 560])

        root_layout.addWidget(splitter)

    def _make_int_spin(self, low: int, high: int) -> QSpinBox:
        sp = QSpinBox()
        sp.setRange(low, high)
        sp.valueChanged.connect(self.on_form_edited)
        return sp

    def _make_double_spin(self, low: float, high: float, step: float) -> QDoubleSpinBox:
        sp = QDoubleSpinBox()
        sp.setRange(low, high)
        sp.setSingleStep(step)
        sp.setDecimals(2)
        sp.valueChanged.connect(self.on_form_edited)
        return sp

    def load_from_context(self, ctx: ProjectContext):
        self.ctx = ctx
        self.items = []
        self.item_by_id = {}
        self.current_item = None
        self.modified_item_ids.clear()
        self.items_file_path = None
        self.source_mtime = None

        src_items = ctx.source_path / "module_items.py" if ctx.source_path else None
        txt_items = ctx.module_path / "item_kinds1.txt"

        if ctx.report.is_source_ready and src_items and src_items.exists():
            self.items_file_path = src_items
            self.source_mtime = src_items.stat().st_mtime
            self.items = parse_items(src_items.read_text(encoding="utf-8", errors="replace"))
            self.lbl_mode.setText(f"源码模式: {src_items.name} ({len(self.items)} 件物品，支持 AST 无损写回)")
            self.btn_save.setEnabled(True)
        elif txt_items.exists():
            self.items_file_path = txt_items
            self.items = CompiledTxtParser.parse_item_kinds1(txt_items)
            self.lbl_mode.setText(f"TXT 只读兼容模式: {txt_items.name} ({len(self.items)} 件物品)")
            self.btn_save.setEnabled(False)
        else:
            self.lbl_mode.setText("未找到 module_items.py 或 item_kinds1.txt")
            self.btn_save.setEnabled(False)

        self.item_by_id = {it.id: it for it in self.items}
        self.refresh_table()

    def refresh_table(self):
        cat_idx = self.cb_category.currentIndex()
        allowed_types = CATEGORY_GROUPS[cat_idx][1] if 0 <= cat_idx < len(CATEGORY_GROUPS) else None
        kw = self.txt_search.text().strip().lower()

        self.filtered_items = []
        for it in self.items:
            if allowed_types is not None and (it.item_type or "itp_type_zero") not in allowed_types:
                continue
            disp = self.loc.get_display_name(it.id, it.display_name, mode="both")
            if kw:
                hay = f"{it.id} {disp} {it.mesh_name or ''}".lower()
                if kw not in hay:
                    continue
            self.filtered_items.append(it)

        self.table.blockSignals(True)
        self.table.setRowCount(len(self.filtered_items))
        for row, it in enumerate(self.filtered_items):
            prefix = "* " if it.id in self.modified_item_ids else ""
            disp = self.loc.get_display_name(it.id, it.display_name, mode="both")
            type_label = ITEM_TYPE_LABELS.get(it.item_type or "", it.item_type or "-")
            st = it.stats
            dmg_str = f"{st.swing_damage}{st.swing_damage_type[0].upper()} / {st.thrust_damage}{st.thrust_damage_type[0].upper()}"
            armor_str = f"{st.head_armor}/{st.body_armor}/{st.leg_armor}"

            values = [
                prefix + it.id,
                disp,
                type_label,
                str(it.price),
                f"{st.weight:.2f}",
                dmg_str,
                armor_str,
            ]
            for col, val in enumerate(values):
                cell = QTableWidgetItem(val)
                if col == 0:
                    cell.setData(Qt.UserRole, it.id)
                self.table.setItem(row, col, cell)
        self.table.blockSignals(False)

    def on_table_selection_changed(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        id_cell = self.table.item(row, 0)
        if not id_cell:
            return
        item_id = id_cell.data(Qt.UserRole)
        item = self.item_by_id.get(item_id)
        if item:
            self.load_item_into_form(item)

    def load_item_into_form(self, item: ItemRef):
        self._loading_form = True
        self.current_item = item
        st = item.stats
        disp = self.loc.get_display_name(item.id, item.display_name, mode="both")
        self.lbl_selected.setText(f"{disp}  [{item.id}]  (Mesh: {item.mesh_name or '-'})")

        self.sp_price.setValue(int(item.price))
        self.sp_weight.setValue(float(st.weight))
        self.sp_abundance.setValue(int(st.abundance))
        self.sp_difficulty.setValue(int(st.difficulty))
        self.sp_hit_points.setValue(int(st.hit_points))
        self.sp_accuracy.setValue(int(st.accuracy))

        self.sp_swing_dmg.setValue(int(st.swing_damage))
        self.cb_swing_type.setCurrentText(st.swing_damage_type if st.swing_damage_type in DAMAGE_TYPES else "cut")
        self.sp_thrust_dmg.setValue(int(st.thrust_damage))
        self.cb_thrust_type.setCurrentText(st.thrust_damage_type if st.thrust_damage_type in DAMAGE_TYPES else "pierce")
        self.sp_weapon_len.setValue(int(st.weapon_length))
        self.sp_spd_rtng.setValue(int(st.spd_rtng))
        self.sp_shoot_speed.setValue(int(st.shoot_speed))
        self.sp_max_ammo.setValue(int(st.max_ammo))

        self.sp_head_armor.setValue(int(st.head_armor))
        self.sp_body_armor.setValue(int(st.body_armor))
        self.sp_leg_armor.setValue(int(st.leg_armor))
        self.sp_horse_speed.setValue(int(st.horse_speed))
        self.sp_horse_maneuver.setValue(int(st.horse_maneuver))
        self.sp_horse_charge.setValue(int(st.horse_charge))
        self.sp_horse_scale.setValue(int(st.horse_scale))

        flag_tokens = {t.strip() for t in (item.flags or "").split("|") if t.strip()}
        for fn, cb in self.flag_checkboxes.items():
            cb.setChecked(fn in flag_tokens)

        self.txt_stats_preview.setText(format_stats_expr(st))
        self._loading_form = False

    def on_form_edited(self):
        if self._loading_form or not self.current_item:
            return
        it = self.current_item
        st = it.stats

        it.price = self.sp_price.value()
        st.weight = round(self.sp_weight.value(), 2)
        it.weight = st.weight
        st.abundance = self.sp_abundance.value()
        st.difficulty = self.sp_difficulty.value()
        st.hit_points = self.sp_hit_points.value()
        st.accuracy = self.sp_accuracy.value()

        st.swing_damage = self.sp_swing_dmg.value()
        st.swing_damage_type = self.cb_swing_type.currentText()
        st.thrust_damage = self.sp_thrust_dmg.value()
        st.thrust_damage_type = self.cb_thrust_type.currentText()
        st.weapon_length = self.sp_weapon_len.value()
        st.spd_rtng = self.sp_spd_rtng.value()
        st.shoot_speed = self.sp_shoot_speed.value()
        st.max_ammo = self.sp_max_ammo.value()

        st.head_armor = self.sp_head_armor.value()
        st.body_armor = self.sp_body_armor.value()
        st.leg_armor = self.sp_leg_armor.value()
        st.horse_speed = self.sp_horse_speed.value()
        st.horse_maneuver = self.sp_horse_maneuver.value()
        st.horse_charge = self.sp_horse_charge.value()
        st.horse_scale = self.sp_horse_scale.value()

        self.modified_item_ids.add(it.id)
        self.txt_stats_preview.setText(format_stats_expr(st))
        self._refresh_current_row_display()

    def on_flag_toggled(self, flag_name: str):
        if self._loading_form or not self.current_item:
            return
        cb = self.flag_checkboxes[flag_name]
        self.current_item.flags = toggle_flag_token(self.current_item.flags, flag_name, cb.isChecked())
        self.modified_item_ids.add(self.current_item.id)
        self._refresh_current_row_display()

    def _refresh_current_row_display(self):
        if not self.current_item:
            return
        for row, it in enumerate(self.filtered_items):
            if it.id == self.current_item.id:
                st = it.stats
                self.table.item(row, 0).setText("* " + it.id)
                self.table.item(row, 3).setText(str(it.price))
                self.table.item(row, 4).setText(f"{st.weight:.2f}")
                self.table.item(row, 5).setText(
                    f"{st.swing_damage}{st.swing_damage_type[0].upper()} / {st.thrust_damage}{st.thrust_damage_type[0].upper()}"
                )
                self.table.item(row, 6).setText(f"{st.head_armor}/{st.body_armor}/{st.leg_armor}")
                break

    def open_batch_scale(self):
        if not self.filtered_items:
            QMessageBox.information(self, "提示", "当前筛选列表为空。")
            return
        dlg = BatchScaleDialog(len(self.filtered_items), self)
        if dlg.exec_() != QDialog.Accepted:
            return

        mult = dlg.spin_mult.value()
        field_idx = dlg.cb_field.currentIndex()
        for it in self.filtered_items:
            st = it.stats
            if field_idx == 0:
                it.price = max(0, int(round(it.price * mult)))
            elif field_idx == 1 and st.swing_damage > 0:
                st.swing_damage = min(255, max(1, int(round(st.swing_damage * mult))))
            elif field_idx == 2 and st.thrust_damage > 0:
                st.thrust_damage = min(255, max(1, int(round(st.thrust_damage * mult))))
            elif field_idx == 3:
                if st.head_armor > 0:
                    st.head_armor = min(255, max(1, int(round(st.head_armor * mult))))
                if st.body_armor > 0:
                    st.body_armor = min(255, max(1, int(round(st.body_armor * mult))))
                if st.leg_armor > 0:
                    st.leg_armor = min(255, max(1, int(round(st.leg_armor * mult))))
            elif field_idx == 4 and st.weight > 0:
                st.weight = round(st.weight * mult, 2)
                it.weight = st.weight
            self.modified_item_ids.add(it.id)

        self.refresh_table()
        if self.current_item:
            self.load_item_into_form(self.current_item)

    def run_validation(self):
        if not self.items:
            QMessageBox.information(self, "数值校验", "当前未载入任何物品。")
            return
        issues = validate_item_stats(self.items)
        if not issues:
            QMessageBox.information(self, "数值校验通过", f"已校验 {len(self.items)} 件物品，未发现溢出或异常。")
            return

        lines = [f"[{i.severity}] {i.target_id}: {i.message} (建议: {i.suggestion})" for i in issues[:50]]
        if len(issues) > 50:
            lines.append(f"... 共 {len(issues)} 条问题，仅显示前 50 条")
        dlg = QDialog(self)
        dlg.setWindowTitle(f"物品数值校验报告 ({len(issues)} 条问题)")
        dlg.resize(760, 460)
        lay = QVBoxLayout(dlg)
        txt = QTextEdit()
        txt.setReadOnly(True)
        txt.setPlainText("\n".join(lines))
        lay.addWidget(txt)
        btn_ok = QPushButton("关闭")
        btn_ok.clicked.connect(dlg.accept)
        lay.addWidget(btn_ok)
        dlg.exec_()

    def save_changes(self):
        if not self.ctx or not self.items_file_path or not self.ctx.report.is_source_ready:
            QMessageBox.warning(self, "无法保存", "当前处于 TXT 兼容模式，暂仅支持 Module System 源码模式下的 AST 无损写回。")
            return
        if not self.modified_item_ids:
            QMessageBox.information(self, "提示", "当前没有未保存的物品数值改动。")
            return

        modified = [self.item_by_id[iid] for iid in self.modified_item_ids if iid in self.item_by_id]
        try:
            tx = save_items_transaction(
                file_path=self.items_file_path,
                modified_items=modified,
                backup_dir=self.ctx.backup_dir,
                description=f"更新 {len(modified)} 件物品的数值与标签",
                original_mtime=self.source_mtime,
            )
        except Exception as e:
            QMessageBox.critical(self, "生成写回事务失败", str(e))
            return

        diff_text = tx.get_diff()
        dlg = QDialog(self)
        dlg.setWindowTitle(f"确认保存 {len(modified)} 件物品改动 (Diff 预览)")
        dlg.resize(820, 520)
        lay = QVBoxLayout(dlg)
        txt = QTextEdit()
        txt.setReadOnly(True)
        txt.setStyleSheet("font-family: Consolas, monospace;")
        txt.setPlainText(diff_text or "(无实质文本变更)")
        lay.addWidget(txt)

        btns = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        lay.addWidget(btns)

        if dlg.exec_() != QDialog.Accepted:
            return

        try:
            tx.commit()
        except ConcurrencyConflictError as e:
            QMessageBox.critical(self, "并发冲突保护", str(e))
            return
        except Exception as e:
            QMessageBox.critical(self, "保存失败", str(e))
            return

        selected_id = self.current_item.id if self.current_item else None
        self.load_from_context(self.ctx)
        if selected_id and selected_id in self.item_by_id:
            self.load_item_into_form(self.item_by_id[selected_id])
        QMessageBox.information(self, "保存成功", f"已通过 AST 事务写回 {self.items_file_path.name}，并自动备份旧文件。")

"""Qt dialogs for the user-defined proper-noun and translation glossary."""

from __future__ import annotations

import csv
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QAbstractItemModel, QLocale, QModelIndex, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .constants import APP_DISPLAY_NAME
from .glossary import (
    GlossaryApplication,
    pinyin_suggestion,
    validate_glossary_terms,
)
from .models import GLOSSARY_CATEGORIES, GlossaryTerm

_VARIANT_SEPARATORS = ("、", "；", ";", "，", ",")
_GLOSSARY_FONT_PX = 15
_GLOSSARY_HEADER_FONT_PX = 14
_GLOSSARY_ROW_HEIGHT = 48
_GLOSSARY_COMBO_MIN_HEIGHT = 34


def _split_variants(value: str) -> list[str]:
    cleaned = value.strip()
    if not cleaned:
        return []
    for separator in _VARIANT_SEPARATORS[1:]:
        cleaned = cleaned.replace(separator, _VARIANT_SEPARATORS[0])
    return [part.strip() for part in cleaned.split(_VARIANT_SEPARATORS[0]) if part.strip()]


def _join_variants(variants: list[str]) -> str:
    return "、".join(item.strip() for item in variants if item.strip())


def _make_table(headers: list[str], widths: list[int], *, category_column: int = 2) -> QTableWidget:
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().setVisible(False)
    # The application stylesheet uses a compact 13px font and 7px cell padding
    # for dense workbench tables.  The glossary dialogs are data-entry forms,
    # so they need a larger font and enough row height for editors and combo
    # boxes to remain readable.
    table_font = QFont(table.font())
    table_font.setPixelSize(_GLOSSARY_FONT_PX)
    table.setFont(table_font)
    header_font = QFont(table.horizontalHeader().font())
    header_font.setPixelSize(_GLOSSARY_HEADER_FONT_PX)
    table.horizontalHeader().setFont(header_font)
    table.horizontalHeader().setMinimumHeight(40)
    table.verticalHeader().setDefaultSectionSize(_GLOSSARY_ROW_HEIGHT)
    table.verticalHeader().setMinimumSectionSize(_GLOSSARY_ROW_HEIGHT)
    table.setStyleSheet(
        f"""
        QTableWidget {{ font-size: {_GLOSSARY_FONT_PX}px; }}
        QTableWidget::item {{ padding: 4px 6px; }}
        QHeaderView::section {{ font-size: {_GLOSSARY_HEADER_FONT_PX}px; padding: 6px; }}
        QComboBox {{ font-size: {_GLOSSARY_FONT_PX}px; padding: 2px 6px; }}
        QComboBox QAbstractItemView {{ font-size: {_GLOSSARY_FONT_PX}px; padding: 4px 6px; }}
        """
    )
    table.setAlternatingRowColors(True)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setEditTriggers(
        QAbstractItemView.EditTrigger.DoubleClicked
        | QAbstractItemView.EditTrigger.EditKeyPressed
        | QAbstractItemView.EditTrigger.AnyKeyPressed
        | QAbstractItemView.EditTrigger.SelectedClicked
    )
    # Keep the category column editable with a combo box, but create the editor
    # only while it is open.  Persistent cell widgets inside a QTableWidget are
    # known to make Chinese/Korean IME input in neighbouring cells unstable on
    # Windows; this delegate avoids that failure mode entirely.
    table.setItemDelegateForColumn(category_column, _CategoryDelegate(table))
    header = table.horizontalHeader()
    for column, width in enumerate(widths):
        header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
        table.setColumnWidth(column, width)
    return table


def _make_category_combo(category: str = "专名", parent: QWidget | None = None) -> QComboBox:
    combo = QComboBox(parent)
    combo.addItems(list(GLOSSARY_CATEGORIES))
    combo.setCurrentText(category if category in GLOSSARY_CATEGORIES else "专名")
    combo.setMinimumHeight(_GLOSSARY_COMBO_MIN_HEIGHT)
    combo_font = QFont(combo.font())
    combo_font.setPixelSize(_GLOSSARY_FONT_PX)
    combo.setFont(combo_font)
    return combo


def _make_category_item(category: str) -> QTableWidgetItem:
    item = QTableWidgetItem(category if category in GLOSSARY_CATEGORIES else "专名")
    item.setToolTip("单击选择类别。")
    return item


class _CategoryDelegate(QStyledItemDelegate):
    """Provide an on-demand category combo editor without persistent cell widgets."""

    def createEditor(
        self, parent: QWidget, option: QStyleOptionViewItem, index: QModelIndex
    ) -> QWidget:
        del option
        category = str(index.data(Qt.ItemDataRole.EditRole) or "专名")
        return _make_category_combo(category, parent)

    def setEditorData(self, editor: QWidget, index: QModelIndex) -> None:  # noqa: N802
        if isinstance(editor, QComboBox):
            editor.setCurrentText(str(index.data(Qt.ItemDataRole.EditRole) or "专名"))

    def setModelData(  # noqa: N802
        self, editor: QWidget, model: QAbstractItemModel, index: QModelIndex
    ) -> None:
        if isinstance(editor, QComboBox):
            model.setData(index, editor.currentText(), Qt.ItemDataRole.EditRole)

    def updateEditorGeometry(  # noqa: N802
        self, editor: QWidget, option: QStyleOptionViewItem, index: QModelIndex
    ) -> None:
        del index
        editor.setGeometry(option.rect)

    def displayText(self, value: object, locale: QLocale) -> str:
        text = super().displayText(value, locale)
        return f"{text}  ▾" if text else text


class GlossaryTableDialog(QDialog):
    """Edit the recognition-stage proper-noun glossary."""

    def __init__(self, parent: QWidget, terms: list[GlossaryTerm]) -> None:
        super().__init__(parent)
        self.setWindowTitle("专名与术语表")
        self.resize(980, 600)
        self.terms = [GlossaryTerm.from_dict(term.to_dict()) for term in terms]
        self._original_terms = {term.id: term for term in self.terms}
        layout = QVBoxLayout(self)
        note = QLabel(
            "标准写法是识别后希望得到的正确文字；常见误识别写法用顿号、逗号或分号分隔，"
            "可填写多个。识别完成后会自动把误写替换为标准写法，时间码保持不变。"
        )
        note.setObjectName("mutedLabel")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.table = _make_table(
            ["标准写法", "常见误识别写法", "类别", "备注"],
            [210, 390, 130, 210],
        )
        layout.addWidget(self.table, 1)
        actions = QHBoxLayout()
        add = QPushButton("新增专名")
        add.clicked.connect(self._add_row)
        remove = QPushButton("删除选中")
        remove.clicked.connect(self._remove_selected)
        import_csv = QPushButton("导入 CSV…")
        import_csv.clicked.connect(self._import_csv)
        export_csv = QPushButton("导出 CSV…")
        export_csv.clicked.connect(self._export_csv)
        actions.addWidget(add)
        actions.addWidget(remove)
        actions.addStretch(1)
        actions.addWidget(import_csv)
        actions.addWidget(export_csv)
        layout.addLayout(actions)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        for term in self.terms:
            self._append_term(term)

    def _append_term(self, term: GlossaryTerm) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        canonical = QTableWidgetItem(term.canonical)
        canonical.setData(Qt.ItemDataRole.UserRole, term.id)
        self.table.setItem(row, 0, canonical)
        self.table.setItem(row, 1, QTableWidgetItem(_join_variants(term.variants)))
        self.table.setItem(row, 2, _make_category_item(term.category))
        self.table.setItem(row, 3, QTableWidgetItem(term.note))

    def _add_row(self) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        canonical = QTableWidgetItem("")
        canonical.setData(Qt.ItemDataRole.UserRole, "")
        self.table.setItem(row, 0, canonical)
        self.table.setItem(row, 1, QTableWidgetItem(""))
        self.table.setItem(row, 2, _make_category_item("专名"))
        self.table.setItem(row, 3, QTableWidgetItem(""))
        self.table.setCurrentCell(row, 0)
        self.table.editItem(self.table.item(row, 0))

    def _remove_selected(self) -> None:
        row = self.table.currentRow()
        if row >= 0:
            self.table.removeRow(row)

    def _terms_from_table(self) -> list[GlossaryTerm]:
        terms: list[GlossaryTerm] = []
        for row in range(self.table.rowCount()):
            canonical_item = self.table.item(row, 0)
            variants_item = self.table.item(row, 1)
            note_item = self.table.item(row, 3)
            canonical = canonical_item.text().strip() if canonical_item else ""
            variants = _split_variants(variants_item.text() if variants_item else "")
            category_item = self.table.item(row, 2)
            category = category_item.text().strip() if category_item else "专名"
            note = note_item.text().strip() if note_item else ""
            if not canonical and not variants and not note:
                continue
            term_id = (
                str(canonical_item.data(Qt.ItemDataRole.UserRole) or "") if canonical_item else ""
            )
            terms.append(
                GlossaryTerm(
                    id=term_id or f"g_{uuid4().hex}",
                    canonical=canonical,
                    variants=variants,
                    category=category if category in GLOSSARY_CATEGORIES else "专名",
                    note=note,
                )
            )
        return terms

    def accept(self) -> None:
        # The OK button may be clicked while a delegate editor is still open.
        # Move the current cell first so Qt commits that editor before reading.
        if self.table.state() == QAbstractItemView.State.EditingState:
            self.table.setCurrentCell(self.table.currentRow(), 0)
        terms = self._terms_from_table()
        errors = validate_glossary_terms(terms)
        if errors:
            QMessageBox.warning(self, APP_DISPLAY_NAME, "\n".join(errors))
            return
        if any(not term.canonical for term in terms):
            QMessageBox.warning(
                self, APP_DISPLAY_NAME, "存在没有标准写法的专名，请补全或删除该行。"
            )
            return
        # The recognition table edits canonical/variants/category/note only;
        # preserve translations and other per-language settings keyed by term id.
        merged: list[GlossaryTerm] = []
        for term in terms:
            original = self._original_terms.get(term.id)
            merged.append(
                GlossaryTerm(
                    id=term.id,
                    canonical=term.canonical,
                    variants=list(term.variants),
                    category=term.category,
                    note=term.note,
                    translations=dict(original.translations) if original else {},
                    fixed_languages=list(original.fixed_languages) if original else [],
                    enabled=original.enabled if original else True,
                )
            )
        self.terms = merged
        super().accept()

    def _import_csv(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "导入专名表 CSV", "", "CSV 文件 (*.csv);;所有文件 (*)"
        )
        if not path:
            return
        try:
            with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.reader(handle))
        except OSError as exc:
            QMessageBox.warning(self, APP_DISPLAY_NAME, f"无法读取 CSV：{exc}")
            return
        imported = 0
        for row in rows:
            if not row or not row[0].strip():
                continue
            if row[0].strip() in {"标准写法", "canonical", "term", "术语"}:
                continue
            canonical = row[0].strip()
            variants = _split_variants(row[1]) if len(row) > 1 else []
            category = row[2].strip() if len(row) > 2 else "专名"
            note = row[3].strip() if len(row) > 3 else ""
            self._append_term(
                GlossaryTerm(
                    canonical=canonical,
                    variants=variants,
                    category=category if category in GLOSSARY_CATEGORIES else "专名",
                    note=note,
                )
            )
            imported += 1
        QMessageBox.information(self, APP_DISPLAY_NAME, f"已导入 {imported} 条专名。")

    def _export_csv(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出专名表 CSV", "专名表.csv", "CSV 文件 (*.csv)"
        )
        if not path:
            return
        try:
            with Path(path).open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["标准写法", "常见误识别写法", "类别", "备注"])
                for term in self._terms_from_table():
                    writer.writerow(
                        [term.canonical, _join_variants(term.variants), term.category, term.note]
                    )
        except OSError as exc:
            QMessageBox.warning(self, APP_DISPLAY_NAME, f"无法写入 CSV：{exc}")
            return
        QMessageBox.information(self, APP_DISPLAY_NAME, "专名表已导出。")


class TranslationGlossaryDialog(QDialog):
    """Edit per-language renderings for the shared proper-noun glossary."""

    def __init__(self, parent: QWidget, terms: list[GlossaryTerm], target_language: str) -> None:
        super().__init__(parent)
        self.target_language = target_language
        self.setWindowTitle(f"术语与固定译法 — {target_language}")
        self.resize(940, 620)
        self.terms = [GlossaryTerm.from_dict(term.to_dict()) for term in terms]
        layout = QVBoxLayout(self)
        note = QLabel(
            "识别阶段的专名会自动出现在这里，无需重复录入。译法留空表示只标记为人名/地名，"
            "模型会按目标语言的音译规则处理、禁止意译；填写译法后默认是建议译法，"
            "勾选“固定”则要求逐字使用。"
        )
        note.setObjectName("mutedLabel")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.table = _make_table(
            ["术语", "类别", "译法（留空=仅标记）", "固定"],
            [230, 130, 410, 70],
            category_column=1,
        )
        layout.addWidget(self.table, 1)
        actions = QHBoxLayout()
        add = QPushButton("新增术语")
        add.clicked.connect(self._add_row)
        remove = QPushButton("删除选中")
        remove.clicked.connect(self._remove_selected)
        pinyin = QPushButton("按拼音生成建议")
        pinyin.setToolTip("把选中行的中文专名转成无声调拼音，例如“石头”→“ShiTou”。")
        pinyin.clicked.connect(self._fill_pinyin)
        actions.addWidget(add)
        actions.addWidget(remove)
        actions.addWidget(pinyin)
        actions.addStretch(1)
        layout.addLayout(actions)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        for term in self.terms:
            self._append_term(term)

    def _append_term(self, term: GlossaryTerm) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        canonical = QTableWidgetItem(term.canonical)
        canonical.setData(Qt.ItemDataRole.UserRole, term.id)
        self.table.setItem(row, 0, canonical)
        self.table.setItem(row, 1, _make_category_item(term.category))
        self.table.setItem(row, 2, QTableWidgetItem(term.translation_for(self.target_language)))
        fixed = QTableWidgetItem("")
        fixed.setFlags(
            Qt.ItemFlag.ItemIsUserCheckable
            | Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
        )
        fixed.setCheckState(
            Qt.CheckState.Checked
            if term.is_fixed_for(self.target_language)
            else Qt.CheckState.Unchecked
        )
        self.table.setItem(row, 3, fixed)

    def _add_row(self) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        canonical = QTableWidgetItem("")
        canonical.setData(Qt.ItemDataRole.UserRole, "")
        self.table.setItem(row, 0, canonical)
        self.table.setItem(row, 1, _make_category_item("专名"))
        self.table.setItem(row, 2, QTableWidgetItem(""))
        fixed = QTableWidgetItem("")
        fixed.setFlags(
            Qt.ItemFlag.ItemIsUserCheckable
            | Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
        )
        fixed.setCheckState(Qt.CheckState.Unchecked)
        self.table.setItem(row, 3, fixed)
        self.table.setCurrentCell(row, 0)
        self.table.editItem(self.table.item(row, 0))

    def _remove_selected(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            return
        response = QMessageBox.question(
            self,
            APP_DISPLAY_NAME,
            "删除该术语会同时移除它在识别专名表中的登记及所有语言的译法。是否继续？",
        )
        if response == QMessageBox.StandardButton.Yes:
            self.table.removeRow(row)

    def _fill_pinyin(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            QMessageBox.information(self, APP_DISPLAY_NAME, "请先选择一行术语。")
            return
        canonical_item = self.table.item(row, 0)
        canonical = canonical_item.text().strip() if canonical_item else ""
        suggestion = pinyin_suggestion(canonical)
        if not suggestion:
            QMessageBox.information(self, APP_DISPLAY_NAME, "该术语不含中文，无法生成拼音建议。")
            return
        translation_item = self.table.item(row, 2)
        if translation_item is None:
            translation_item = QTableWidgetItem("")
            self.table.setItem(row, 2, translation_item)
        existing = translation_item.text().strip()
        if existing and existing != suggestion:
            response = QMessageBox.question(
                self,
                APP_DISPLAY_NAME,
                f"该行已有译法“{existing}”，是否用拼音建议“{suggestion}”覆盖？",
            )
            if response != QMessageBox.StandardButton.Yes:
                return
        translation_item.setText(suggestion)

    def _terms_from_table(self) -> list[GlossaryTerm]:
        terms: list[GlossaryTerm] = []
        for row in range(self.table.rowCount()):
            canonical_item = self.table.item(row, 0)
            canonical = canonical_item.text().strip() if canonical_item else ""
            if not canonical:
                continue
            category_item = self.table.item(row, 1)
            category = category_item.text().strip() if category_item else "专名"
            translation_item = self.table.item(row, 2)
            translation = translation_item.text().strip() if translation_item else ""
            fixed_item = self.table.item(row, 3)
            fixed = bool(fixed_item and fixed_item.checkState() == Qt.CheckState.Checked)
            term_id = (
                str(canonical_item.data(Qt.ItemDataRole.UserRole) or "") if canonical_item else ""
            )
            terms.append(
                GlossaryTerm(
                    id=term_id or f"g_{uuid4().hex}",
                    canonical=canonical,
                    category=category if category in GLOSSARY_CATEGORIES else "专名",
                    translations={self.target_language: translation} if translation else {},
                    fixed_languages=[self.target_language] if translation and fixed else [],
                )
            )
        return terms

    def accept(self) -> None:
        # The OK button may be clicked while a delegate editor is still open.
        # Move the current cell first so Qt commits that editor before reading.
        if self.table.state() == QAbstractItemView.State.EditingState:
            self.table.setCurrentCell(self.table.currentRow(), 0)
        edited = self._terms_from_table()
        errors = validate_glossary_terms(edited)
        if errors:
            QMessageBox.warning(self, APP_DISPLAY_NAME, "\n".join(errors))
            return
        # Merge the edited target-language fields back into the full glossary so
        # renderings for other target languages are preserved.
        existing = {term.id: term for term in self.terms}
        merged: list[GlossaryTerm] = []
        for term in edited:
            original = existing.get(term.id)
            translations = dict(original.translations) if original else {}
            fixed_languages = list(original.fixed_languages) if original else []
            rendering = term.translation_for(self.target_language)
            if rendering:
                translations[self.target_language] = rendering
            else:
                translations.pop(self.target_language, None)
            fixed_languages = [item for item in fixed_languages if item != self.target_language]
            if rendering and term.is_fixed_for(self.target_language):
                fixed_languages.append(self.target_language)
            merged.append(
                GlossaryTerm(
                    id=term.id,
                    canonical=term.canonical,
                    variants=list(original.variants) if original else [],
                    category=term.category,
                    note=original.note if original else "",
                    translations=translations,
                    fixed_languages=fixed_languages,
                    enabled=original.enabled if original else True,
                )
            )
        self.terms = merged
        super().accept()


class GlossaryPreviewDialog(QDialog):
    """Preview every automatic replacement before applying it."""

    def __init__(
        self,
        parent: QWidget,
        application: GlossaryApplication,
        source_text: str,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("专名校正预览")
        self.resize(860, 560)
        layout = QVBoxLayout(self)
        summary = QLabel(
            f"将在识别原文中替换 {application.replacement_count} 处专名误写；"
            "替换后文字更新，时间锚点的起止范围保持不变。"
        )
        summary.setWordWrap(True)
        layout.addWidget(summary)
        self.table = _make_table(
            ["次数", "误识别写法", "标准写法", "类别", "上下文"], [70, 160, 160, 90, 360]
        )
        counts = application.counts_by_pair()
        contexts: dict[tuple[str, str], str] = {}
        for match in application.matches:
            key = (match.matched, match.canonical)
            if key in contexts:
                continue
            left = max(0, match.start - 12)
            right = min(len(source_text), match.end + 12)
            snippet = source_text[left:right].replace("\n", " ")
            contexts[key] = f"…{snippet}…"
        for (matched, canonical), count in sorted(
            counts.items(), key=lambda item: (-item[1], item[0][0])
        ):
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(str(count)))
            self.table.setItem(row, 1, QTableWidgetItem(matched))
            self.table.setItem(row, 2, QTableWidgetItem(canonical))
            category = next(
                (
                    match.category
                    for match in application.matches
                    if match.matched == matched and match.canonical == canonical
                ),
                "专名",
            )
            self.table.setItem(row, 3, QTableWidgetItem(category))
            self.table.setItem(row, 4, QTableWidgetItem(contexts[(matched, canonical)]))
        layout.addWidget(self.table, 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("应用替换")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

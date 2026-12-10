"""Окно «🛒 Продажи и склад»: касса (продажа), остатки, поставки, техкарты букетов, аналитика.

Чек сотрудник пробивает на кассе АТОЛ сам — здесь продажа нужна для склада, выручки смены и отчётов.
"""

import html
import os
import tempfile
from datetime import date, datetime, timedelta

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog,
    QFormLayout, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox,
    QPushButton, QRadioButton, QScrollArea, QSpinBox, QStyledItemDelegate, QTableView, QTableWidget, QTableWidgetItem,
    QTabWidget, QVBoxLayout, QWidget,
)

from . import stock_import
from .db import UserError
from .delivery_dialog import money, money_box
from .flow_layout import FlowLayout, flow_policy
from .icon import flower_icon
from .loyalty import norm_phone
from .photos import pick_photo, pixmap
from .shifts import WRITEOFF_REASONS
from .labels import (
    LAYOUTS, THERMAL_SIZES, Label, barcode_modules, labels_html, print_labels, printers, render_label_image,
    send_raw, tspl_job, tspl_probe,
)
from .stock_settings import (
    SCAN_ONLY, fresh_days, price_markup, direct_checked, label_direct, label_dpi, label_gap, label_offset,
    label_printer, label_size, scan_required,
    set_direct_checked, set_label_direct, set_label_print, set_label_printer, set_label_setup,
)
from .stock import (
    CATEGORIES, PAYMENTS, CartLine, Product, Recipe, day_range, ean13_check, qty_text, reorder_text, short_label,
    code_in, split_codes,
)
from .theme import C, fit_to_screen, primary, scrollable

MOVE_KINDS = {"supply": "Поставка", "sale": "Продажа", "writeoff": "Списание", "count": "Инвентаризация",
              "return": "Возврат", "assembly": "Собрали букет", "disassembly": "Разобрали букет",
              "assemble": "Собрали", "disassemble": "Разобрали"}
PERIODS = ("Сегодня", "Вчера", "7 дней", "30 дней", "Этот месяц", "Прошлый месяц")
MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь",
          "ноябрь", "декабрь"]


def period_range(name: str, today: date) -> tuple[date, date]:
    """Первый и последний день периода."""
    if name == "Вчера":
        return today - timedelta(days=1), today - timedelta(days=1)
    if name == "7 дней":
        return today - timedelta(days=6), today
    if name == "30 дней":
        return today - timedelta(days=29), today
    if name == "Этот месяц":
        return today.replace(day=1), today
    if name == "Прошлый месяц":
        last = today.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last
    return today, today


def previous_range(first: date, last: date) -> tuple[date, date]:
    """Такой же по длине период прямо перед этим — для сравнения."""
    days = (last - first).days + 1
    return first - timedelta(days=days), first - timedelta(days=1)


def delta_text(now: float, before: float, money_like: bool = True) -> tuple[str, str]:
    """(«▲ 12 %», цвет) — изменение к прошлому периоду."""
    if not before:
        return "в прошлом периоде — 0", C.gray
    change = 100 * (now - before) / abs(before)
    if abs(change) < 0.5:
        return "как в прошлом периоде", C.gray
    good = change > 0 if money_like else change < 0
    return f"{'▲' if change > 0 else '▼'} {abs(change):.0f} % к прошлому периоду", C.green if good else C.red


_READ_ONLY = Qt.ItemIsSelectable | Qt.ItemIsEnabled
_RIGHT = Qt.AlignRight | Qt.AlignVCenter


def _item(text: str, data=None, align_right: bool = False) -> QTableWidgetItem:
    item = QTableWidgetItem(text)
    item.setFlags(_READ_ONLY)
    if data is not None:
        item.setData(Qt.UserRole, data)
    if align_right:
        item.setTextAlignment(_RIGHT)
    return item


SUPPLY_PREVIEW = 8  # сколько позиций поставки показать в таблице, остальное — двойным щелчком


class Row:
    """Строка быстрой таблицы: тексты клеток, что за запись (id), цвета и подсказки по колонкам."""
    __slots__ = ("cells", "data", "colors", "tips")

    def __init__(self, cells: list[str], data=None, colors: dict | None = None, tips: dict | None = None):
        self.cells, self.data, self.colors, self.tips = cells, data, colors or {}, tips or {}


_DISPLAY, _USER, _ALIGN, _FOREGROUND, _TOOLTIP = (int(r.value) for r in (
    Qt.DisplayRole, Qt.UserRole, Qt.TextAlignmentRole, Qt.ForegroundRole, Qt.ToolTipRole))
_ROLES = frozenset((_DISPLAY, _USER, _ALIGN, _FOREGROUND, _TOOLTIP))


class _RowsModel(QAbstractTableModel):
    def __init__(self, headers: list[str], right_from: int):
        super().__init__()
        self.headers, self.right_from, self.rows = headers, right_from, []
        self._brushes: dict[str, QColor] = {}

    def rowCount(self, parent=QModelIndex()):  # noqa: N802 — имена из Qt
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self.headers[section]
        return None

    def data(self, index, role=0):
        role = int(getattr(role, "value", role))  # Qt зовёт это тысячи раз — сравниваем числа, а не перечисления
        if role not in _ROLES:
            return None
        row = self.rows[index.row()]
        col = index.column()
        if role == _DISPLAY:
            return row.cells[col]
        if role == _USER:
            return row.data
        if role == _ALIGN:
            return _RIGHT if col >= self.right_from else None
        if role == _FOREGROUND:
            color = row.colors.get(col)
            return None if color is None else self._brushes.setdefault(color, QColor(color))
        return row.tips.get(col)  # подсказка


class _Cell:
    """Клетка быстрой таблицы — как QTableWidgetItem: text() и data(роль)."""

    def __init__(self, model: _RowsModel, row: int, col: int):
        self.model, self.index = model, model.index(row, col)

    def text(self) -> str:
        return self.model.data(self.index)

    def data(self, role):
        return self.model.data(self.index, role)

    def foreground(self):
        return self.model.data(self.index, Qt.ForegroundRole)


class DataTable(QTableView):
    """Таблица на тысячи строк: данные лежат в модели, а не по объекту на клетку, — и открывается, и
    ищется, и прокручивается сразу. Ширина колонок считается по первым строкам, а не по всем."""
    itemDoubleClicked = Signal(object)

    def __init__(self, headers: list[str], stretch: int = 0, right_from: int = 2, wrap: bool = False):
        super().__init__()
        self._model = _RowsModel(headers, right_from)
        self.setModel(self._model)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.verticalHeader().setVisible(False)
        self.setWordWrap(wrap)
        header = self.horizontalHeader()
        header.setResizeContentsPrecision(60)
        for col in range(len(headers)):
            header.setSectionResizeMode(col, QHeaderView.Stretch if col == stretch else QHeaderView.ResizeToContents)
        if wrap:  # высота строк по тексту всех колонок (строк немного: поставки — последние 200, техкарты)
            self.verticalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
            self.verticalHeader().setResizeContentsPrecision(-1)
        self.doubleClicked.connect(self._double_clicked)

    def _double_clicked(self, index):
        self.itemDoubleClicked.emit(_Cell(self._model, index.row(), index.column()))

    def set_rows(self, rows: list[Row], select=None):
        """Заменить строки; select — id записи, которую снова выделить."""
        self._model.beginResetModel()
        self._model.rows = rows
        self._model.endResetModel()
        if select is not None:
            for i, row in enumerate(rows):
                if row.data == select:
                    self.selectRow(i)
                    self.scrollTo(self._model.index(i, 0))
                    break

    def rowCount(self) -> int:  # noqa: N802 — как у QTableWidget
        return len(self._model.rows)

    def item(self, row: int, col: int) -> _Cell | None:
        return _Cell(self._model, row, col) if 0 <= row < len(self._model.rows) else None

    def currentRow(self) -> int:  # noqa: N802
        rows = self.selectionModel().selectedRows()
        return rows[0].row() if rows else -1


def _table(headers: list[str], stretch: int = 0) -> QTableWidget:
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setSelectionMode(QAbstractItemView.SingleSelection)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.verticalHeader().setVisible(False)
    header = table.horizontalHeader()
    for col in range(len(headers)):
        header.setSectionResizeMode(col, QHeaderView.Stretch if col == stretch else QHeaderView.ResizeToContents)
    return table


def _gray(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet(f"color: {C.gray}")
    return label


def qty_box(unit: str = "") -> QDoubleSpinBox:
    box = QDoubleSpinBox()
    box.setRange(0, 100_000)
    box.setDecimals(2)
    box.setValue(1)
    if unit:
        box.setSuffix(f" {unit}")
    return box


class BarChart(QWidget):
    """Простая столбчатая диаграмма выручки по дням."""

    def __init__(self):
        super().__init__()
        self.values: list[tuple[str, int]] = []
        self.setMinimumHeight(170)

    def set_values(self, values: list[tuple[str, int]]):
        self.values = values
        self.update()

    def paintEvent(self, event):  # noqa: N802 — имя из Qt
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        top, bottom = 18, 22
        if not self.values or not max(v for _, v in self.values):
            p.setPen(QColor(C.gray))
            p.drawText(self.rect(), Qt.AlignCenter, "Продаж за период нет")
            return
        peak = max(v for _, v in self.values)
        n = len(self.values)
        slot = w / n
        bar = max(min(slot * 0.7, 48), 2)
        small = QFont(self.font())
        small.setPointSizeF(max(small.pointSizeF() - 1.5, 7))
        p.setFont(small)
        label_every = max(1, round(n / max(w // 46, 1)))
        for i, (label, value) in enumerate(self.values):
            height = (h - top - bottom) * value / peak
            x = i * slot + (slot - bar) / 2
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(C.green))
            p.drawRoundedRect(QRectF(x, h - bottom - height, bar, height), 3, 3)
            p.setPen(QColor(C.gray))
            if i % label_every == 0:
                p.drawText(QRectF(i * slot - 10, h - bottom + 3, slot + 20, bottom), Qt.AlignHCenter, label)
            if value and (value == peak or n <= 10):  # пустые дни без «0» — не засоряют
                p.drawText(QRectF(i * slot - 20, h - bottom - height - top, slot + 40, top),
                           Qt.AlignHCenter | Qt.AlignBottom, f"{value / 1000:.1f}k" if value >= 10_000 else str(value))


class Card(QFrame):
    """Плашка с цифрой (KPI) и изменением к прошлому периоду."""

    def __init__(self, title: str):
        super().__init__()
        self.setObjectName("card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        self.title = QLabel(title)
        self.value = QLabel()
        font = self.value.font()
        font.setPointSizeF(font.pointSizeF() + 6)
        font.setBold(True)
        self.value.setFont(font)
        self.delta = QLabel()
        for widget in (self.title, self.value, self.delta):
            layout.addWidget(widget)

    def set(self, value: str, delta: tuple[str, str]):
        self.setStyleSheet(f"#card {{ background: {C.card_bg}; border: 1px solid {C.card_border}; border-radius: 8px; }}")
        self.title.setStyleSheet(f"color: {C.gray}")
        self.value.setText(value)
        self.delta.setText(f"<span style='color:{delta[1]}'>{delta[0]}</span>")


TILE_PHOTO = 150  # ширина плитки и фото в продаже


def initials(title: str) -> str:
    """«Гелий» → «ГЕ», «Хриз Алтай» → «ХА» — вместо фото, пока его нет."""
    words = [w for w in title.replace("«", " ").replace("»", " ").split() if w[:1].isalpha()]
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    return (words[0][:2] if words else "?").upper()


class Tile(QFrame):
    """Плитка товара или букета: фото, название, цена, остаток, «+»."""

    def __init__(self, key: tuple[str, int], title: str, price: int, stock: str, low: bool,
                 photo: QPixmap | None, on_add):
        super().__init__()
        self.key, self.on_add = key, on_add
        self.setObjectName("tile")
        self.setCursor(Qt.PointingHandCursor)
        self.setStyleSheet(f"#tile {{ background: {C.card_bg}; border: 1px solid {C.card_border}; "
                           "border-radius: 10px; }")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(4)
        image = QLabel()
        image.setFixedSize(TILE_PHOTO, round(TILE_PHOTO * 0.72))
        image.setAlignment(Qt.AlignCenter)
        if photo is not None and not photo.isNull():
            cover = photo.scaled(image.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            x, y = (cover.width() - image.width()) // 2, (cover.height() - image.height()) // 2
            image.setPixmap(cover.copy(x, y, image.width(), image.height()))
        else:
            image.setText(("💐 " if key[0] == "recipe" else "") + initials(title))
            soft, ink = (C.pink_soft, C.pink) if key[0] == "recipe" else (C.accent_soft, C.accent)
            image.setStyleSheet(f"color: {ink}; font-size: 20pt; font-weight: bold; "
                                f"background: {soft}; border-radius: 8px;")
        layout.addWidget(image)
        name = QLabel(title)
        name.setWordWrap(True)
        name.setFixedSize(TILE_PHOTO, name.fontMetrics().lineSpacing() * 2 + 2)
        name.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        layout.addWidget(name)
        line = QHBoxLayout()
        price_label = QLabel(f"<b style='font-size:12pt'>{money(price)}</b>")
        line.addWidget(price_label)
        line.addStretch(1)
        if stock:
            left = QLabel(stock)
            left.setStyleSheet(f"color: {C.red if low else C.gray}")
            left.setToolTip("Осталось на складе")
            line.addWidget(left)
        layout.addLayout(line)
        plus = QPushButton("+")
        plus.setMinimumHeight(30)
        plus.setStyleSheet(f"QPushButton {{ font-size: 15pt; color: {C.accent}; border-color: {C.accent}; }}"
                           f"QPushButton:hover {{ background: {C.accent}; color: {C.on_accent}; }}")
        plus.clicked.connect(lambda: on_add(*key))
        layout.addWidget(plus)
        self.ensurePolished()  # размер — уже с крупными шрифтами цены и «+» из стилей
        self.setFixedSize(TILE_PHOTO + 16, self.sizeHint().height())  # все плитки одинаковые, сетка их не сжимает

    def mouseReleaseEvent(self, event):  # noqa: N802 — щелчок по плитке, как «+»
        if event.button() == Qt.LeftButton:
            self.on_add(*self.key)


TILE_PAGE = 40  # плиток за раз: 500 товаров сразу рисуются секунды — дальше «Показать ещё»


class TileGrid(QWidget):
    """Плитки сеткой: столбцов столько, сколько влезает по ширине; по TILE_PAGE за раз."""

    def __init__(self, on_add, photo_of):
        super().__init__()
        self.on_add, self.photo_of = on_add, photo_of  # photo_of(kind, id) — фото грузим только для видимых
        self.tiles: list[Tile] = []
        self.data: list[tuple] = []
        self.columns = 0
        self.layout_ = QGridLayout(self)
        self.layout_.setSpacing(10)
        self.layout_.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.empty = _gray("Ничего не нашлось. Нет товара — добавьте его в «📦 Остатки» "
                           "или продайте как «✏️ Своя позиция».")
        self.layout_.addWidget(self.empty, 0, 0)
        self.more = QPushButton(self)  # с родителем: без него show() в Windows открывает отдельное окно
        self.more.clicked.connect(self._show_more)
        self.more.hide()

    def set_tiles(self, tiles: list[tuple]):
        """tiles — (вид, номер, название, цена, остаток, мало, есть фото)."""
        for tile in self.tiles:  # убрать сразу: deleteLater сработает позже, а до того старые видны под новыми
            self.layout_.removeWidget(tile)
            tile.hide()
            tile.deleteLater()
        self.data, self.tiles = tiles, []
        self._add(TILE_PAGE)

    def _add(self, count: int):
        for kind, ident, title, price, stock, low, has_photo in self.data[len(self.tiles):len(self.tiles) + count]:
            photo = self.photo_of(kind, ident) if has_photo else None
            self.tiles.append(Tile((kind, ident), title, price, stock, low, photo, self.on_add))
        self.columns = 0
        self._place()

    def _show_more(self):
        self._add(TILE_PAGE)

    def _place(self):
        columns = max(1, (self.width() - 10) // (TILE_PHOTO + 26))
        if columns == self.columns and all(t.parent() is self for t in self.tiles):
            return
        self.columns = columns
        for tile in self.tiles:
            self.layout_.removeWidget(tile)
        self.layout_.removeWidget(self.more)
        self.empty.setVisible(not self.tiles)
        for i, tile in enumerate(self.tiles):
            self.layout_.addWidget(tile, i // columns, i % columns)
        rows = -(-len(self.tiles) // columns)
        left = len(self.data) - len(self.tiles)
        if left > 0:  # сначала в сетку, потом показать
            self.more.setText(f"⬇ Показать ещё (осталось {left}) — или найдите поиском")
            self.layout_.addWidget(self.more, rows, 0, 1, columns)
        self.more.setVisible(left > 0)
        margins = self.layout_.contentsMargins()
        height = self.tiles[0].height() if self.tiles else 0
        extra = (self.more.sizeHint().height() + self.layout_.verticalSpacing()) if left > 0 else 0
        # прокрутка сама не узнаёт высоту сетки — иначе она ужимает ряды, и плитки наезжают друг на друга
        self.setMinimumHeight(rows * height + max(rows - 1, 0) * self.layout_.verticalSpacing() + extra
                              + margins.top() + margins.bottom())

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._place()


class CartRow(QFrame):
    """Строка корзины: название, − сколько +, цена за штуку, сумма, ✕."""

    def __init__(self, line: CartLine, unit: str, on_change, on_remove):
        super().__init__()
        self.key = (line.title, line.recipe_id, line.product_id)
        self.setObjectName("cartrow")
        self.setStyleSheet(f"#cartrow {{ border-bottom: 1px solid {C.card_border}; }}")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 6, 4, 6)
        head = QHBoxLayout()
        title = QLabel(line.title)
        title.setWordWrap(True)
        head.addWidget(title, 1)
        remove = QPushButton("✕")
        remove.setFixedWidth(28)
        remove.setProperty("small", True)
        remove.setToolTip("Убрать из корзины")
        remove.clicked.connect(lambda: on_remove(self))
        head.addWidget(remove)
        layout.addLayout(head)
        row = QHBoxLayout()
        minus = QPushButton("−")
        plus = QPushButton("+")
        for b in (minus, plus):
            b.setFixedSize(34, 30)
            b.setProperty("small", True)
        self.qty = QDoubleSpinBox()
        self.qty.setProperty("small", True)  # стрелочки нулевой ширины: NoButtons под стилем ломает поле в Qt
        self.qty.setAlignment(Qt.AlignCenter)
        self.qty.setFixedWidth(82)
        self.qty.setSuffix(f" {unit or 'шт'}")  # чтобы не спутать количество с ценой
        self.qty.setRange(1 if line.recipe_id else 0.01, 100_000)
        self.qty.setDecimals(0 if line.recipe_id or unit in ("", "шт") else 2)
        self.qty.setValue(line.qty)
        minus.clicked.connect(lambda: self.qty.setValue(max(self.qty.value() - 1, self.qty.minimum())))
        plus.clicked.connect(lambda: self.qty.setValue(self.qty.value() + 1))
        for widget in (minus, self.qty, plus):
            row.addWidget(widget)
        row.addWidget(QLabel("×"))
        self.price = money_box()
        self.price.setSingleStep(10)
        self.price.setValue(line.price)
        self.price.setToolTip("Цена за штуку — можно поменять")
        row.addWidget(self.price)
        row.addStretch(1)
        self.amount = QLabel()
        row.addWidget(self.amount)
        layout.addLayout(row)
        self.qty.valueChanged.connect(on_change)
        self.price.valueChanged.connect(on_change)
        self.qty.valueChanged.connect(self._show)
        self.price.valueChanged.connect(self._show)
        self._show()

    def line(self) -> CartLine:
        title, recipe_id, product_id = self.key
        return CartLine(title, self.qty.value(), self.price.value(), recipe_id, product_id)

    def _show(self):
        self.amount.setText(f"<b>{money(self.line().amount)}</b>")


ADJUST_REASONS = {
    "discount": ("Постоянный клиент", "Вялый / сломанный цветок", "Акция", "Не было сдачи — округлили"),
    "markup": ("Срочно", "Сложная упаковка", "Доставка к двери", "Подбор под заказ"),
}


class AdjustDialog(QDialog):
    """Скидка или наценка (в ₽ или %) или новая итоговая сумма — всегда с причиной."""

    def __init__(self, parent, mode: str, gross: int, current: int = 0, note: str = ""):
        super().__init__(parent)
        self.mode, self.gross = mode, gross  # mode: "discount", "markup" или "total"
        self.setWindowTitle({"discount": "Скидка", "markup": "Наценка", "total": "Изменить сумму"}[mode])
        form = QFormLayout(self)
        form.addRow(QLabel(f"Сумма по корзине: <b>{money(gross)}</b>"))
        line = QHBoxLayout()
        self.value_box = QSpinBox()
        self.value_box.setRange(0, 10_000_000)
        self.value_box.setGroupSeparatorShown(True)
        line.addWidget(self.value_box, 1)
        self.kind_box = QComboBox()
        self.kind_box.addItems(["₽", "%"])
        if mode == "total":
            self.kind_box.hide()
            self.value_box.setSuffix(" ₽")
            self.value_box.setSingleStep(50)
            self.value_box.setValue(gross - current)
        line.addWidget(self.kind_box)
        form.addRow({"discount": "Скидка:", "markup": "Наценка:", "total": "К оплате:"}[mode], line)
        if mode != "total":
            quick = QHBoxLayout()
            for pct in (5, 10, 15, 20):
                b = QPushButton(f"{pct} %")
                b.clicked.connect(lambda _=False, v=pct: (self.kind_box.setCurrentIndex(1), self.value_box.setValue(v)))
                quick.addWidget(b)
            form.addRow(quick)
        self.note_box = QComboBox()
        self.note_box.setEditable(True)
        reasons = ADJUST_REASONS["markup" if mode == "markup" else "discount"]
        self.note_box.addItems(reasons if mode != "total" else (*ADJUST_REASONS["discount"], *ADJUST_REASONS["markup"]))
        self.note_box.setCurrentText(note)
        self.note_box.lineEdit().setPlaceholderText("Почему — обязательно (выберите или напишите)")
        form.addRow("Причина:", self.note_box)
        self.result_label = QLabel()
        form.addRow(self.result_label)
        form.addRow(_buttons(self, "Применить"))
        self.value_box.valueChanged.connect(self._show)
        self.kind_box.currentIndexChanged.connect(self._show)
        self._show()
        self.value_box.setFocus()
        self.value_box.selectAll()

    def amount(self) -> int:
        """Скидка (больше нуля) или наценка (меньше нуля) в рублях."""
        value = self.value_box.value()
        if self.mode == "total":
            return self.gross - value
        rub = round(self.gross * value / 100) if self.kind_box.currentIndex() == 1 else value
        return -rub if self.mode == "markup" else min(rub, self.gross)

    def note(self) -> str:
        return self.note_box.currentText().strip()

    def _show(self):
        adjust = self.amount()
        what = "" if not adjust else f" ({'скидка' if adjust > 0 else 'наценка'} {money(abs(adjust))})"
        self.result_label.setText(f"К оплате: <b>{money(self.gross - adjust)}</b>{what}")

    def accept(self):
        if self.amount() and not self.note():
            QMessageBox.warning(self, self.windowTitle(), "Напишите причину — её увидит администратор.")
            self.note_box.setFocus()
            return
        super().accept()


class ScanEdit(QLineEdit):
    """Поле для сканера: Enter после кода не уходит в окно — не нажмёт «Своя позиция», «Принять поставку»,
    «Сохранить» (сканер «печатает» код и сам жмёт Enter)."""

    def keyPressEvent(self, event):  # noqa: N802 — имя из Qt
        super().keyPressEvent(event)
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            event.accept()


def _confirm(parent, title: str, text: str) -> bool:
    """Переспросить; по умолчанию — «Нет» (Enter случайно не подтвердит)."""
    return QMessageBox.question(parent, title, text, QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) == QMessageBox.Yes


def _buttons(dialog: QDialog, ok: str = "Сохранить") -> QDialogButtonBox:
    """«Сохранить» / «Отмена» по-русски, даже если перевод Qt не загрузился."""
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    buttons.button(QDialogButtonBox.Ok).setText(ok)
    buttons.button(QDialogButtonBox.Cancel).setText("Отмена")
    primary(buttons.button(QDialogButtonBox.Ok))
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    return buttons


# ----- диалоги -----

class CodesEdit(QWidget):
    """Штрихкоды товара или букета: свой (кнопка) и заводские (отсканировать / вписать), через запятую."""

    def __init__(self, db, codes: str):
        super().__init__()
        self.db = db
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.edit = ScanEdit(codes)
        self.edit.setPlaceholderText("отсканируйте заводской или нажмите «Создать свой»; несколько — через запятую")
        self.edit.returnPressed.connect(self._next_code)
        layout.addWidget(self.edit, 1)
        own = QPushButton("🏷 Создать свой")
        own.setToolTip("Свой штрихкод магазина (EAN-13 на 200…) — напечатать на этикетке")
        own.clicked.connect(self._add_own)
        layout.addWidget(own)

    def _next_code(self):
        """Отсканировали код — запятая, чтобы следующий скан стал отдельным кодом."""
        text = self.edit.text().rstrip()
        if text and not text.endswith((",", ";")):
            self.edit.setText(text + ", ")

    def _add_own(self):
        codes = split_codes(self.edit.text())
        mine = self.db.new_own_code()
        while mine in codes:  # уже вписан, но ещё не сохранён — следующий
            mine = mine[:3] + f"{int(mine[3:12]) + 1:09d}"
            mine += ean13_check(mine)
        self.edit.setText(", ".join([*codes, mine]))

    def text(self) -> str:
        return self.edit.text()


class PhotoPicker(QWidget):
    """Фото товара или букета для плитки в продаже: выбрать с компьютера или убрать."""

    def __init__(self, photo: bytes | None):
        super().__init__()
        self.photo, self.changed = photo, False
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.preview = QLabel()
        self.preview.setFixedSize(96, 70)
        self.preview.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.preview)
        pick = QPushButton("📷 Выбрать…")
        pick.clicked.connect(self._pick)
        layout.addWidget(pick)
        self.remove = QPushButton("Убрать")
        self.remove.clicked.connect(lambda: self._set(None))
        layout.addWidget(self.remove)
        layout.addStretch(1)
        self._show()

    def _pick(self):
        data = pick_photo(self, "Фото для плитки в продаже", 800, 85)
        if data:
            self._set(data)

    def _set(self, data: bytes | None):
        self.photo, self.changed = data, True
        self._show()

    def _show(self):
        pm = pixmap(self.photo, 96)
        if pm.isNull():
            self.preview.setText("нет фото")
            self.preview.setStyleSheet(f"color: {C.gray}; border: 1px dashed {C.card_border};")
        else:
            self.preview.setPixmap(pm.scaled(96, 70, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            self.preview.setStyleSheet("")
        self.remove.setVisible(self.photo is not None)


class ProductDialog(QDialog):
    def __init__(self, parent, product: Product):
        super().__init__(parent)
        self.product = product
        self.setWindowTitle("Новый товар" if not product.id else "Товар")
        form = QFormLayout(self)
        self.name_edit = QLineEdit(product.name)
        self.name_edit.setPlaceholderText("Роза Эквадор 60 см красная")
        form.addRow("Название:", self.name_edit)
        self.category_box = QComboBox()
        self.category_box.addItems(CATEGORIES)
        self.category_box.setEditable(True)
        self.category_box.setCurrentText(product.category)
        form.addRow("Раздел:", self.category_box)
        self.unit_edit = QLineEdit(product.unit)
        self.unit_edit.setPlaceholderText("шт, ветка, лист, м")
        form.addRow("Единица:", self.unit_edit)
        self.price_box = money_box()
        self.price_box.setSingleStep(10)
        self.price_box.setValue(product.price)
        form.addRow("Цена продажи:", self.price_box)
        self.min_box = qty_box()
        self.min_box.setValue(product.min_stock)
        form.addRow("Мало, если остаток ≤:", self.min_box)
        self.barcode_edit = CodesEdit(parent.db, product.barcode)
        form.addRow("Штрихкоды:", self.barcode_edit)
        self.photo = PhotoPicker(parent.db.photo_of("product", product.id) if product.id else None)
        form.addRow("Фото:", self.photo)
        form.addRow(_gray("Себестоимость считается сама — по ценам из поставок. 0 в «мало» — не следить."))
        form.addRow(_buttons(self))

    def accept(self):
        p = self.product
        p.name, p.category = self.name_edit.text(), self.category_box.currentText().strip() or "Цветы"
        p.unit, p.price, p.min_stock = self.unit_edit.text(), self.price_box.value(), self.min_box.value()
        p.barcode = self.barcode_edit.text()
        try:
            self.parent().db.save_product(p)
        except UserError as e:
            QMessageBox.warning(self, "Товар", str(e))
            return
        if self.photo.changed:
            self.parent().db.set_photo("product", p.id, self.photo.photo)
        super().accept()


class LinesEditor(QWidget):
    """Таблица «товар — сколько [— цена]» для поставки и техкарты."""

    def __init__(self, products: list[Product], with_cost: bool, on_unknown=None, scan_only: bool = False):
        super().__init__()
        self.products, self.with_cost, self.scan_only = products, with_cost, scan_only
        self.on_unknown = on_unknown  # отсканировали код, которого нет ни у одного товара
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        add = QHBoxLayout()
        self.pick = QComboBox()
        self.pick.setEditable(True)
        self.pick.setLineEdit(ScanEdit())  # Enter сканера не примет поставку раньше времени
        self.pick.setInsertPolicy(QComboBox.NoInsert)
        for p in products:
            self.pick.addItem(f"{p.name} · {p.category}", p.id)
        self.pick.setCurrentIndex(-1)
        self.pick.lineEdit().setPlaceholderText("🔒 Сканируйте штрихкод товара…" if scan_only
                                                else "Начните писать название…")
        if scan_only:  # выпадающий список и подсказки по названию не нужны — только код
            self.pick.setCompleter(None)
            self.pick.view().setEnabled(False)
        add.addWidget(self.pick, 1)
        add_btn = QPushButton("＋ Добавить")
        add_btn.clicked.connect(self._add_picked)
        add_btn.setVisible(not scan_only)
        self.pick.lineEdit().returnPressed.connect(self._add_picked)
        add.addWidget(add_btn)
        layout.addLayout(add)
        self.scan_note = QLabel()
        self.scan_note.setWordWrap(True)
        self.scan_note.setVisible(scan_only)
        self.scan_note.setText(f"<b style='color:{C.pink}'>🔒 Только сканером</b> — товар добавляется по штрихкоду, "
                               "количество потом можно поправить.")
        layout.addWidget(self.scan_note)
        headers = ["Товар", "Сколько"] + (["Цена закупки, ₽ за ед.", "Сумма"] if with_cost else []) + [""]
        self.table = _table(headers)
        layout.addWidget(self.table, 1)
        self.total = QLabel()
        if with_cost:
            layout.addWidget(self.total)

    def _product(self, pid: int) -> Product | None:
        return next((p for p in self.products if p.id == pid), None)

    def _add_picked(self):
        if self.scan_only:
            self._add_scanned()
            return
        pid = self.pick.currentData()
        if pid is None:
            text = self.pick.currentText().strip().lower()
            code = "".join(text.split())
            pid = next((p.id for p in self.products if code_in(code, p.barcode)), None)  # сканер
            if pid is None:
                pid = next((p.id for p in self.products if text and text in p.name.lower()), None)
            if pid is None and code.isdigit() and len(code) >= 6 and self.on_unknown:
                self.pick.setCurrentIndex(-1)
                self.pick.clearEditText()
                self.on_unknown(code)
                return
        if pid is not None:
            self.add(pid, 1, self._product(pid).avg_cost)
            self.pick.setCurrentIndex(-1)
            self.pick.clearEditText()

    def _add_scanned(self):
        code = "".join(self.pick.currentText().split())
        self.pick.setCurrentIndex(-1)
        self.pick.clearEditText()
        pid = next((p.id for p in self.products if code_in(code, p.barcode)), None)
        if pid is not None:
            self.add(pid, 1, self._product(pid).avg_cost)
            self.scan_note.setText(f"<b style='color:{C.green}'>✓ {html.escape(self._product(pid).name)}</b>")
        elif code.isdigit() and len(code) >= 6 and self.on_unknown:
            self.on_unknown(code)
        elif code:
            self.scan_note.setText(f"<b style='color:{C.red}'>{SCAN_ONLY}</b> — «{html.escape(code)}» не штрихкод "
                                   "товара, по названию не добавляется.")

    def add_product(self, p: Product):
        """Новый товар (завели прямо отсюда) — в список выбора и сразу строкой."""
        self.products.append(p)
        self.pick.addItem(f"{p.name} · {p.category}", p.id)
        self.add(p.id, 1, 0)

    def add(self, pid: int, qty: float, cost: float = 0):
        p = self._product(pid)
        if p is None:
            return
        for row in range(self.table.rowCount()):  # такой товар уже есть — прибавить
            if self.table.item(row, 0).data(Qt.UserRole) == pid:
                box = self.table.cellWidget(row, 1)
                box.setValue(box.value() + qty)
                return
        order = {c: i for i, c in enumerate(CATEGORIES)}
        rank = order.get(p.category, len(order))
        row = self.table.rowCount()  # по разделам: цветы, зелень, упаковка…
        for r in range(self.table.rowCount()):
            other = self._product(self.table.item(r, 0).data(Qt.UserRole))
            if other is not None and order.get(other.category, len(order)) > rank:
                row = r
                break
        self.table.insertRow(row)
        name = _item(f"{p.name}  ·  {p.category.lower()}", pid)
        self.table.setItem(row, 0, name)
        box = qty_box(p.unit)
        box.setDecimals(0 if p.unit == "шт" else 2)  # «100 шт», а «1,5 м» — дробно
        box.setValue(qty)
        box.valueChanged.connect(self._update)
        self.table.setCellWidget(row, 1, box)
        col = 2
        if self.with_cost:
            cost_box = QDoubleSpinBox()
            cost_box.setRange(0, 1_000_000)
            cost_box.setDecimals(2)
            cost_box.setSuffix(" ₽")
            cost_box.setValue(round(cost, 2))
            cost_box.valueChanged.connect(self._update)
            self.table.setCellWidget(row, 2, cost_box)
            self.table.setItem(row, 3, _item("", align_right=True))
            col = 4
        remove = QPushButton("✕")
        remove.setProperty("small", True)
        remove.setToolTip("Убрать строку")
        remove.clicked.connect(lambda: self._remove(remove))
        self.table.setCellWidget(row, col, remove)
        self._update()
        box.setFocus()
        box.selectAll()

    def _remove(self, button):
        for row in range(self.table.rowCount()):
            if self.table.cellWidget(row, self.table.columnCount() - 1) is button:
                self.table.removeRow(row)
                break
        self._update()

    def lines(self) -> list[tuple]:
        result = []
        for row in range(self.table.rowCount()):
            pid = self.table.item(row, 0).data(Qt.UserRole)
            qty = self.table.cellWidget(row, 1).value()
            result.append((pid, qty, self.table.cellWidget(row, 2).value()) if self.with_cost else (pid, qty))
        return result

    def _update(self):
        if not self.with_cost:
            return
        total = 0.0
        for row in range(self.table.rowCount()):
            amount = self.table.cellWidget(row, 1).value() * self.table.cellWidget(row, 2).value()
            total += amount
            self.table.item(row, 3).setText(money(round(amount)))
        self.total.setText(f"<b>Итого по поставке: {money(round(total))}</b>")


class SupplyDialog(QDialog):
    def __init__(self, parent, db, user_id: int | None, admin: bool = False):
        super().__init__(parent)
        self.db, self.user_id, self.admin = db, user_id, admin
        self.setWindowTitle("Новая поставка")
        self.resize(720, 520)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.supplier_box = QComboBox()
        self.supplier_box.setEditable(True)
        self.supplier_box.addItems(db.suppliers())
        self.supplier_box.setCurrentText("")
        self.supplier_box.lineEdit().setPlaceholderText("Кто привёз (база, оптовик)")
        form.addRow("Поставщик:", self.supplier_box)
        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText("Номер накладной, что не довезли…")
        form.addRow("Заметка:", self.note_edit)
        layout.addLayout(form)
        self.scan_only = scan_required("supply")
        self.lines = LinesEditor(db.products(), with_cost=True, on_unknown=self._unknown_code,
                                 scan_only=self.scan_only)
        layout.addWidget(self.lines, 1)
        row = QHBoxLayout()
        row.addWidget(_gray(("Сканируйте штрихкод каждого товара" if self.scan_only else
                             "Печатайте название и Enter или сканируйте заводской штрихкод")
                            + ". Цена закупки — за одну штуку / ветку (подставлена прошлая); себестоимость "
                            "пересчитается сама."), 1)
        new_btn = QPushButton("➕ Новый товар")
        new_btn.setToolTip("Приехал товар, которого ещё нет в программе — завести и сразу добавить в поставку")
        new_btn.clicked.connect(lambda: self._new_product(""))
        new_btn.setVisible(admin and not self.scan_only)  # только сканером — новый товар заводится по его коду
        row.addWidget(new_btn)
        layout.addLayout(row)
        if not admin:
            layout.addWidget(_gray("Нет товара в списке — попросите администратора завести его."))
        layout.addWidget(_buttons(self, "Принять поставку"))

    def _unknown_code(self, code: str):
        if not self.admin:
            QMessageBox.information(self, "Поставка", f"Товара со штрихкодом {code} нет в программе. Попросите "
                                    "администратора завести его.")
        elif _confirm(self, "Поставка", f"Товара со штрихкодом {code} ещё нет. Завести новый товар?"):
            self._new_product(code)

    def _new_product(self, code: str):
        p = Product(0, "", "Цветы", barcode=code)
        if ProductDialog(self, p).exec() == QDialog.Accepted:
            self.lines.add_product(self.db.get_product(p.id))
            self.created = getattr(self, "created", []) + [p.name]

    def accept(self):
        try:
            self.supply_id = self.db.add_supply(self.supplier_box.currentText(), self.lines.lines(), self.user_id,
                                                datetime.now(), self.note_edit.text())
        except UserError as e:
            QMessageBox.warning(self, "Поставка", str(e))
            return
        super().accept()


class RecipeDialog(QDialog):
    def __init__(self, parent, db, recipe: Recipe):
        super().__init__(parent)
        self.db, self.recipe = db, recipe
        self.setWindowTitle("Букет — состав и цена")
        self.resize(640, 520)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.title_edit = QLineEdit(recipe.title)
        self.title_edit.setPlaceholderText("Букет «Нежность» (15 роз)")
        form.addRow("Название:", self.title_edit)
        self.price_box = money_box()
        self.price_box.setValue(recipe.price)
        form.addRow("Цена продажи:", self.price_box)
        self.photo = PhotoPicker(db.photo_of("recipe", recipe.id) if recipe.id else None)
        form.addRow("Фото:", self.photo)
        self.codes = CodesEdit(db, recipe.barcode)
        form.addRow("Штрихкоды:", self.codes)
        self.in_bot = QCheckBox("Собранные показывать в витрине ботов (Telegram и MAX)")
        self.in_bot.setChecked(recipe.in_bot)
        form.addRow(self.in_bot)
        layout.addLayout(form)
        layout.addWidget(_gray("Состав до последнего стебля: основной цветок, заполнители, зелень и расходники "
                               "(бумага, лента, анкерная лента, аквапак). Можно дробно: 1,5 м ленты."))
        self.lines = LinesEditor(db.products(active_only=False), with_cost=False)
        for pid, qty in recipe.items:
            self.lines.add(pid, qty)
        layout.addWidget(self.lines, 1)
        self.cost_label = QLabel()
        layout.addWidget(self.cost_label)
        self.lines.table.model().rowsInserted.connect(self._update)
        self.lines.table.model().rowsRemoved.connect(self._update)
        self.price_box.valueChanged.connect(self._update)
        self.lines.table.cellChanged.connect(self._update)
        layout.addWidget(_buttons(self))
        self._update()
        self.startTimer(700)  # количество меняют в полях — пересчитывать себестоимость

    def timerEvent(self, event):  # noqa: N802
        self._update()

    def _update(self, *args):
        r = Recipe(0, "", self.price_box.value(), items=self.lines.lines())
        cost = self.db.recipe_cost(r)
        margin = 100 * (r.price - cost) / r.price if r.price else 0
        color = C.green if margin >= 50 else C.orange if margin >= 30 else C.red
        self.cost_label.setText(f"Себестоимость: <b>{money(round(cost))}</b> · наценка: "
                                f"<b style='color:{color}'>{money(round(r.price - cost))} ({margin:.0f} %)</b>")

    def accept(self):
        r = self.recipe
        items = self.lines.lines()
        names = {p.id: p for p in self.db.products(active_only=False)}
        huge = [f"{names[pid].name} × {qty_text(q)} {names[pid].unit}" for pid, q in items
                if pid in names and q > 100]
        if huge and not _confirm(self, "Техкарта", "Столько на ОДИН букет?\n• " + "\n• ".join(huge)
                                 + "\n\nПроверьте: может, в количество вписали цену."):
            return
        r.title, r.price, r.items = self.title_edit.text(), self.price_box.value(), items
        r.in_bot = self.in_bot.isChecked()
        r.barcode = self.codes.text()
        try:
            self.db.save_recipe(r)
        except UserError as e:
            QMessageBox.warning(self, "Техкарта", str(e))
            return
        if self.photo.changed:
            self.db.set_photo("recipe", r.id, self.photo.photo)
        super().accept()


class NewBouquetDialog(QDialog):
    """Собрать составной товар на лету: цветы и упаковка → себестоимость и цена сами,
    цену можно поправить. Сохраняет букет и создаёт штрихкод; сборку делает окно склада."""

    def __init__(self, parent, db):
        super().__init__(parent)
        self.db, self.recipe = db, None
        self.setWindowTitle("＋ Собрать букет")
        self.resize(660, 580)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("Название — пусто: назовём по главному цветку")
        form.addRow("Название:", self.title_edit)
        self.qty_box = QSpinBox()
        self.qty_box.setRange(1, 100)
        self.qty_box.setValue(1)
        self.qty_box.setSuffix(" шт")
        form.addRow("Сколько букетов:", self.qty_box)
        self.price_box = money_box()
        self.price_box.valueChanged.connect(self._price_edited)
        form.addRow("Цена продажи:", self.price_box)
        self.photo = PhotoPicker(None)
        form.addRow("Фото:", self.photo)
        self.in_bot = QCheckBox("Добавить на витрину в боте")
        self.in_bot.setChecked(True)
        form.addRow(self.in_bot)
        self.print_label = QCheckBox("После сборки — этикетка со штрихкодом")
        self.print_label.setChecked(True)
        form.addRow(self.print_label)
        layout.addLayout(form)
        layout.addWidget(_gray("Выберите цветы, зелень и упаковку. Себестоимость и цена посчитаются сами "
                               "(по наценке из настроек) — цену можно изменить. Цветы спишутся со склада, "
                               "букет встанет в учёт."))
        self.lines = LinesEditor(db.products(), with_cost=False)
        layout.addWidget(self.lines, 1)
        self.cost_label = QLabel()
        layout.addWidget(self.cost_label)
        self._auto_price = False
        self._manual_price = False
        self.lines.table.model().rowsInserted.connect(self._update)
        self.lines.table.model().rowsRemoved.connect(self._update)
        self.lines.table.cellChanged.connect(self._update)
        buttons = _buttons(self, "💐 Собрать")
        layout.addWidget(buttons)
        self._timer_id = self.startTimer(700)
        self._update()

    def timerEvent(self, event):  # noqa: N802
        self._update()

    def _price_edited(self, value: int):
        if not self._auto_price:
            self._manual_price = True
            self._update()

    def _update(self, *args):
        try:
            items = self.lines.lines()
        except AttributeError:  # строка таблицы ещё заполняется
            return
        cost = self.db.recipe_cost(Recipe(0, "", items=items)) if items else 0.0
        if not self._manual_price:
            markup = price_markup()
            self._auto_price = True
            self.price_box.setValue(int(-(-cost * markup // 10) * 10) if cost else 0)
            self._auto_price = False
        price = self.price_box.value()
        if getattr(self.parent(), "admin", True):
            margin = 100 * (price - cost) / price if price else 0
            color = C.green if margin >= 50 else C.orange if margin >= 30 else C.red
            self.cost_label.setText(f"Себестоимость: <b>{money(round(cost))}</b> · наценка: "
                                    f"<b style='color:{color}'>{money(round(price - cost))} ({margin:.0f} %)</b>")
        else:  # как и в списке букетов, себестоимость и наценка — только администратору
            self.cost_label.setText(f"Сумма за букет: <b>{money(price)}</b>" if items else "")

    def accept(self):
        items = self.lines.lines()
        names = {p.id: p for p in self.db.products(active_only=False)}
        huge = [f"{names[pid].name} × {qty_text(q)} {names[pid].unit}" for pid, q in items
                if pid in names and q > 100]
        if huge and not _confirm(self, "Собрать букет", "Столько на ОДИН букет?\n• " + "\n• ".join(huge)
                                 + "\n\nПроверьте: может, в количество вписали цену."):
            return
        qty = self.qty_box.value()  # нехватку проверяем ДО сохранения: иначе отмена оставит пустой букет
        short = [f"{names[pid].name}: на складе {qty_text(self.db.stock_of(pid))} {names[pid].unit}, "
                 f"нужно {qty_text(q * qty)} {names[pid].unit}"
                 for pid, q in items if pid in names and self.db.stock_of(pid) < q * qty]
        if short and not _confirm(self, "Собрать букет", "По программе не хватает:\n• " + "\n• ".join(short)
                                  + "\n\nЕсли на самом деле есть — значит, не внесли поставку, остаток уйдёт "
                                  "в минус. Собрать всё равно?"):
            return
        title = self.title_edit.text().strip()
        if not title and items:
            main_pid, main_qty = max(items, key=lambda x: self.db._avg_cost(x[0]) * x[1])
            p = names.get(main_pid)
            title = f"{p.name} × {qty_text(main_qty)}" if p else "Букет"
        self.recipe = Recipe(0, title, self.price_box.value(), items=items, in_bot=self.in_bot.isChecked())
        try:
            self.recipe.id = self.db.save_recipe(self.recipe)
        except UserError as e:
            QMessageBox.warning(self, "Собрать букет", str(e))
            return
        self.db.ensure_code("recipe", self.recipe.id)  # штрихкод — сразу
        if self.photo.changed:
            self.db.set_photo("recipe", self.recipe.id, self.photo.photo)
        self.killTimer(self._timer_id)
        super().accept()


class ScanGate(QWidget):
    """«Только сканером»: кнопка действия включится, когда отсканируют штрихкод именно этого товара или букета."""

    def __init__(self, codes: str, button: QPushButton):
        super().__init__()
        self.codes, self.button, self.ok = split_codes(codes), button, False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.edit = ScanEdit()
        self.edit.setPlaceholderText("🔒 Отсканируйте штрихкод с товара")
        self.edit.setMinimumWidth(280)
        self.edit.returnPressed.connect(self._check)
        layout.addWidget(self.edit)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        if self.codes:
            self.status.setText(f"<span style='color:{C.pink}'>Без штрихкода не пробивается.</span>")
        else:
            self.status.setText(f"<span style='color:{C.red}'>У него нет штрихкода — напечатайте этикетку "
                                "(«🏷 Этикетки»), наклейте и отсканируйте.</span>")
        button.setEnabled(False)
        QTimer.singleShot(0, self.edit.setFocus)

    def _check(self):
        code = "".join(self.edit.text().split())
        self.edit.clear()
        self.ok = code_in(code, self.codes)
        self.button.setEnabled(self.ok)
        self.status.setText(f"<b style='color:{C.green}'>✓ Штрихкод совпал</b>" if self.ok else
                            f"<b style='color:{C.red}'>✕ Это не тот штрихкод ({html.escape(code)})</b>")


def _scan_gate(form: QFormLayout, buttons: QDialogButtonBox, codes: str) -> ScanGate | None:
    if not scan_required("writeoff"):
        return None
    gate = ScanGate(codes, buttons.button(QDialogButtonBox.Ok))
    form.insertRow(form.rowCount() - 1, "Штрихкод:", gate)
    return gate


class WriteOffDialog(QDialog):
    def __init__(self, parent, product: Product):
        super().__init__(parent)
        self.setWindowTitle("Списание")
        form = QFormLayout(self)
        form.addRow(QLabel(f"<b>{html.escape(product.name)}</b> · на складе {qty_text(product.stock)} {product.unit}"))
        self.qty_box = qty_box(product.unit)
        form.addRow("Сколько списать:", self.qty_box)
        self.reason_box = QComboBox()
        self.reason_box.addItems(WRITEOFF_REASONS)
        form.addRow("Причина:", self.reason_box)
        form.addRow(_gray("Сумма по себестоимости сама попадёт в «Списано» при сдаче смены."))
        buttons = _buttons(self, "Списать")
        form.addRow(buttons)
        self.gate = _scan_gate(form, buttons, product.barcode)


class AssembleDialog(QDialog):
    """Собрать букет(ы) по техкарте: что и сколько уйдёт со склада, хватает ли."""

    def __init__(self, parent, db, recipe: Recipe):
        super().__init__(parent)
        self.db, self.recipe = db, recipe
        self.setWindowTitle(f"Собрать — {recipe.title}")
        self.resize(560, 420)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.qty_box = QSpinBox()
        self.qty_box.setRange(1, 100)
        self.qty_box.setSuffix(" шт")
        form.addRow("Сколько букетов собрали:", self.qty_box)
        layout.addLayout(form)
        self.table = _table(["Со склада", "На букет", "Нужно", "Есть на складе"])
        layout.addWidget(self.table, 1)
        self.short = QLabel()
        self.short.setWordWrap(True)
        layout.addWidget(self.short)
        layout.addWidget(_gray("Цветы и упаковка спишутся со склада сейчас. Букет появится на витрине "
                               + ("и в ботах." if recipe.in_bot else "(в ботах не показывается).")))
        layout.addWidget(_buttons(self, "💐 Собрал"))
        self.qty_box.valueChanged.connect(self._show)
        self._show()

    def _show(self):
        n = self.qty_box.value()
        names = {p.id: p for p in self.db.products(active_only=False)}
        self.table.setRowCount(len(self.recipe.items))
        short = []
        for i, (pid, q) in enumerate(self.recipe.items):
            p = names.get(pid)
            need, have = q * n, p.stock if p else 0
            unit = f" {p.unit}" if p else ""
            for col, text in enumerate((p.name if p else "?", qty_text(q) + unit, qty_text(need) + unit,
                                        qty_text(have) + unit)):
                item = _item(text, align_right=col > 0)
                if col == 3 and have < need:
                    item.setForeground(QColor(C.red))
                self.table.setItem(i, col, item)
            if have < need and p:
                short.append(f"{p.name}: на складе {qty_text(have)}{unit}, нужно {qty_text(need)}{unit}")
        self.short_list = short
        self.short.setText(f"<span style='color:{C.orange}'>⚠ По программе не хватает: {html.escape('; '.join(short))}. "
                           "Если на самом деле есть — значит, поставку не внесли; собрать всё равно можно.</span>"
                           if short else "")


class ReadyWriteOffDialog(QDialog):
    def __init__(self, parent, recipe: Recipe):
        super().__init__(parent)
        self.setWindowTitle("Списать с витрины")
        form = QFormLayout(self)
        form.addRow(QLabel(f"<b>{html.escape(recipe.title)}</b> · на витрине {qty_text(recipe.ready)} шт"))
        self.qty_box = QSpinBox()
        self.qty_box.setRange(1, max(int(recipe.ready), 1))
        self.qty_box.setSuffix(" шт")
        form.addRow("Сколько списать:", self.qty_box)
        self.reason_box = QComboBox()
        self.reason_box.addItems(WRITEOFF_REASONS)
        form.addRow("Причина:", self.reason_box)
        form.addRow(_gray("Списывается весь букет по себестоимости сборки — сумма попадёт в сдачу смены. "
                          "Часть цветов ещё живая? Тогда лучше «🔧 Разобрать»."))
        buttons = _buttons(self, "Списать")
        form.addRow(buttons)
        self.gate = _scan_gate(form, buttons, recipe.barcode)


class DisassembleDialog(QDialog):
    """Разобрать готовый букет: что выкинули — в списание, остальное на склад; можно сразу пересобрать."""

    def __init__(self, parent, db, recipe: Recipe):
        super().__init__(parent)
        self.db, self.recipe = db, recipe
        self.setWindowTitle(f"Разобрать — {recipe.title}")
        self.resize(620, 520)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.qty_box = QSpinBox()
        self.qty_box.setRange(1, max(int(recipe.ready), 1))
        self.qty_box.setSuffix(f" шт (на витрине {qty_text(recipe.ready)})")
        form.addRow("Сколько букетов разобрали:", self.qty_box)
        layout.addLayout(form)
        layout.addWidget(QLabel("Что выкинули (завяло, сломалось) — остальное вернётся на склад:"))
        names = {p.id: p for p in db.products(active_only=False)}
        self.table = _table(["Товар", "В букетах", "Выкинули", "Вернётся на склад"])
        self.table.setRowCount(len(recipe.items))
        self.broken_boxes: list[tuple[int, float, QDoubleSpinBox]] = []
        for i, (pid, q) in enumerate(recipe.items):
            p = names.get(pid)
            self.table.setItem(i, 0, _item(p.name if p else "?"))
            self.table.setItem(i, 1, _item("", align_right=True))
            box = qty_box(p.unit if p else "")
            box.setValue(0)
            box.valueChanged.connect(self._show)
            self.table.setCellWidget(i, 2, box)
            self.table.setItem(i, 3, _item("", align_right=True))
            self.broken_boxes.append((pid, q, box))
        layout.addWidget(self.table, 1)
        reason = QFormLayout()
        self.reason_box = QComboBox()
        self.reason_box.addItems(WRITEOFF_REASONS)
        reason.addRow("Причина списания:", self.reason_box)
        layout.addLayout(reason)
        self.to_stock = QRadioButton("Всё целое — вернуть на склад")
        self.to_stock.setChecked(True)
        self.rebuild = QRadioButton("Пересобрать в:")
        row = QHBoxLayout()
        row.addWidget(self.rebuild)
        self.target_box = QComboBox()
        for other in db.recipes():
            if other.id != recipe.id:
                self.target_box.addItem(other.title, other.id)
        row.addWidget(self.target_box, 1)
        self.target_qty = QSpinBox()
        self.target_qty.setRange(1, 100)
        self.target_qty.setSuffix(" шт")
        row.addWidget(self.target_qty)
        layout.addWidget(self.to_stock)
        layout.addLayout(row)
        self.rebuild.setEnabled(self.target_box.count() > 0)
        layout.addWidget(_gray("Пересобрать: целое из разобранного пойдёт в новый букет, чего не хватит — "
                               "возьмётся со склада, лишнее останется на складе."))
        buttons = _buttons(self, "🔧 Разобрал")
        self.gate = None
        if scan_required("writeoff"):  # разбор со списанием — тоже только по штрихкоду букета
            self.gate = ScanGate(recipe.barcode, buttons.button(QDialogButtonBox.Ok))
            layout.addWidget(self.gate)
        layout.addWidget(buttons)
        self.qty_box.valueChanged.connect(self._show)
        self._show()

    def broken(self) -> dict[int, float]:
        return {pid: box.value() for pid, _, box in self.broken_boxes if box.value() > 0}

    def target(self) -> tuple[int, int] | None:
        if self.rebuild.isChecked() and self.target_box.currentData() is not None:
            return self.target_box.currentData(), self.target_qty.value()
        return None

    def _show(self):
        n = self.qty_box.value()
        for i, (pid, q, box) in enumerate(self.broken_boxes):
            total = q * n
            box.setMaximum(total)
            self.table.item(i, 1).setText(qty_text(total))
            self.table.item(i, 3).setText(qty_text(max(total - box.value(), 0)))


class _CheckCell:
    """Флажок-клетка таблицы (без отдельного QCheckBox на строку — их тысячи)."""

    def __init__(self, item: QTableWidgetItem):
        self.item = item

    def isChecked(self) -> bool:  # noqa: N802 — как у QCheckBox
        return self.item.checkState() == Qt.Checked

    def setChecked(self, on: bool):  # noqa: N802
        self.item.setCheckState(Qt.Checked if on else Qt.Unchecked)


class _TextCell:
    def __init__(self, item: QTableWidgetItem):
        self.item = item

    def text(self) -> str:
        return self.item.text()

    def setText(self, text: str):  # noqa: N802
        self.item.setText(text)


_VALUE = Qt.UserRole + 1  # число в клетке; показывается текстом с единицей


class _NumberCell:
    """Число-клетка вместо счётчика на строку: value() / setValue() как у QSpinBox; −1 — пусто."""

    def __init__(self, item: QTableWidgetItem, fmt, empty: str = "—", read_only: bool = False):
        self.item, self.fmt, self.empty, self.read_only = item, fmt, empty, read_only
        item.setTextAlignment(_RIGHT)
        item.setFlags(_READ_ONLY if read_only else _READ_ONLY | Qt.ItemIsEditable)

    def value(self) -> float:
        v = self.item.data(_VALUE)
        return -1 if v is None else v

    def setValue(self, v):  # noqa: N802
        if v is None or v < 0:
            self.item.setData(_VALUE, None)
            self.item.setText(self.empty)
        else:
            self.item.setData(_VALUE, v)
            self.item.setText(self.fmt(v))

    def isReadOnly(self) -> bool:  # noqa: N802
        return self.read_only


class _SpinDelegate(QStyledItemDelegate):
    """Правка числа в клетке счётчиком — счётчик живёт, только пока правят одну клетку."""

    def __init__(self, parent, cells: list, minimum: float, maximum: float, decimals=lambda row: 0):
        super().__init__(parent)
        self.cells, self.minimum, self.maximum, self.decimals = cells, minimum, maximum, decimals

    def createEditor(self, parent, option, index):  # noqa: N802 — имена из Qt
        decimals = self.decimals(index.row())
        box = QDoubleSpinBox(parent) if decimals else QSpinBox(parent)
        if decimals:
            box.setDecimals(decimals)
        box.setRange(self.minimum, self.maximum)
        return box

    def setEditorData(self, editor, index):  # noqa: N802
        v = self.cells[index.row()].value()
        editor.setValue(v if v >= 0 else max(self.minimum, 0))
        editor.selectAll()

    def setModelData(self, editor, model, index):  # noqa: N802
        editor.interpretText()
        self.cells[index.row()].setValue(editor.value())


class LabelsDialog(QDialog):
    """Этикетки со штрихкодами: отметить товары и букеты, сколько штук, с ценой или без — печать из браузера."""

    def __init__(self, parent, db, kind: str = "product", ident: int | None = None):
        super().__init__(parent)
        self.db, self.created = db, 0
        self.setWindowTitle("Этикетки со штрихкодами")
        fit_to_screen(self, 860, 640)
        layout = QVBoxLayout(self)
        layout.addWidget(_gray("Отметьте, на что нужны этикетки, и сколько штук. У кого штрихкода ещё нет — программа "
                               "создаст свой (EAN-13 на 200…). Есть заводской — напечатается он. Клеите этикетку на "
                               "ведро, упаковку или букет — и в продаже просто сканируете."))
        top = QHBoxLayout()
        self.search = ScanEdit()
        self.search.setPlaceholderText("🔍 Найти…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        top.addWidget(self.search, 1)
        self.only_marked = QCheckBox("Только отмеченные")
        self.only_marked.toggled.connect(self._filter)
        top.addWidget(self.only_marked)
        self.only_new = QCheckBox("Только без штрихкода")
        self.only_new.toggled.connect(self._filter)
        top.addWidget(self.only_new)
        mark_all = QPushButton("☑ Отметить показанные")
        mark_all.setProperty("small", True)
        mark_all.clicked.connect(self._mark_shown)
        top.addWidget(mark_all)
        layout.addLayout(top)
        self.items = [("recipe", r.id, "💐 " + r.title, r.sell_price, r.barcode, r.label_text or short_label(r.title))
                      for r in db.recipes()]
        self.items += [("product", p.id, p.name, p.price, p.barcode, p.label_text or short_label(p.name))
                       for p in db.products()]
        self.table = _table(["", "Что", "Подпись сверху", "Цена", "Штрихкод", "Сколько этикеток"], stretch=1)
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.SelectedClicked
                                   | QAbstractItemView.EditKeyPressed | QAbstractItemView.AnyKeyPressed)
        self.checks, self.copies, self.tops = [], [], []
        self.table.setItemDelegateForColumn(5, _SpinDelegate(self.table, self.copies, 1, 500))
        self.table.setToolTip("Подпись сверху и сколько этикеток — двойной щелчок по клетке, чтобы поправить")
        self.table.setUpdatesEnabled(False)
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.items))
        editable = Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsEditable
        gray = QColor(C.gray)
        for i, (k, item_id, title, price, codes, top) in enumerate(self.items):
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            check.setCheckState(Qt.Checked if k == kind and item_id == ident else Qt.Unchecked)
            self.table.setItem(i, 0, check)
            self.table.setItem(i, 1, _item(title))
            top_item = QTableWidgetItem(top)
            top_item.setFlags(editable)
            self.table.setItem(i, 2, top_item)
            self.table.setItem(i, 3, _item(money(price), align_right=True))
            code = split_codes(codes)[0] if codes else ""
            code_item = _item(code or "— создастся свой")
            if not code:
                code_item.setForeground(gray)
            self.table.setItem(i, 4, code_item)
            count = _NumberCell(QTableWidgetItem(), lambda v: f"{v:g} шт")
            count.setValue(1)
            self.table.setItem(i, 5, count.item)
            self.checks.append(_CheckCell(check))
            self.copies.append(count)
            self.tops.append(_TextCell(top_item))
        self.table.blockSignals(False)
        self.table.setUpdatesEnabled(True)
        self.table.itemChanged.connect(self._item_changed)
        layout.addWidget(self.table, 1)
        options = QHBoxLayout()
        self.layout_box = QComboBox()
        for key, title in LAYOUTS.items():
            self.layout_box.addItem(title, key)
        options.addWidget(QLabel("Печатать на:"))
        options.addWidget(self.layout_box)
        self.with_price = QCheckBox("С ценой")
        self.with_price.setChecked(True)
        options.addWidget(self.with_price)
        options.addStretch(1)
        self.summary = QLabel()
        options.addWidget(self.summary)
        layout.addLayout(options)
        printer_row = QHBoxLayout()
        printer_row.addWidget(QLabel("Принтер:"))
        self.printer = QComboBox()
        names, guess = printers()
        saved = label_printer()
        for name in names:
            self.printer.addItem(name, name)
        if not names:
            self.printer.addItem("— принтеров нет (установите драйвер Xprinter)", "")
        self.printer.setCurrentIndex(max(self.printer.findData(saved if saved in names else guess), 0))
        printer_row.addWidget(self.printer, 1)
        layout.addLayout(printer_row)
        setup = QHBoxLayout()  # подогнать печать под рулон и принтер
        setup.addWidget(QLabel("Размер этикетки:"))
        self.size_box = QComboBox()
        for key, (w_mm, h_mm) in THERMAL_SIZES.items():
            self.size_box.addItem(f"{w_mm}×{h_mm} мм", key)
        self.size_box.setCurrentIndex(max(self.size_box.findData(label_size()), 0))
        setup.addWidget(self.size_box)
        dx, dy = label_offset()
        setup.addWidget(QLabel("Сдвиг: вниз"))
        self.shift_y = QDoubleSpinBox()
        self.shift_y.setRange(-15, 15)
        self.shift_y.setSingleStep(0.5)
        self.shift_y.setDecimals(1)
        self.shift_y.setSuffix(" мм")
        self.shift_y.setValue(dy)
        self.shift_y.setToolTip("Печать уехала вниз — поставьте минус (−3 мм поднимет на 3 мм)")
        setup.addWidget(self.shift_y)
        setup.addWidget(QLabel("вправо"))
        self.shift_x = QDoubleSpinBox()
        self.shift_x.setRange(-15, 15)
        self.shift_x.setSingleStep(0.5)
        self.shift_x.setDecimals(1)
        self.shift_x.setSuffix(" мм")
        self.shift_x.setValue(dx)
        self.shift_x.setToolTip("Печать уехала вправо — поставьте минус")
        setup.addWidget(self.shift_x)
        setup.addWidget(QLabel("Принтер:"))
        self.dpi_box = QComboBox()
        self.dpi_box.addItem("203 dpi", 203)
        self.dpi_box.addItem("300 dpi", 300)
        self.dpi_box.setCurrentIndex(max(self.dpi_box.findData(label_dpi()), 0))
        self.dpi_box.setToolTip("Разрешение термопринтера (написано в его инструкции). Если этикетка выходит "
                                "больше и обрезается — принтер 300 dpi, а стоит 203.")
        setup.addWidget(self.dpi_box)
        setup.addWidget(QLabel("Зазор:"))
        self.gap_box = QDoubleSpinBox()
        self.gap_box.setRange(0, 6)
        self.gap_box.setSingleStep(0.5)
        self.gap_box.setDecimals(1)
        self.gap_box.setSuffix(" мм")
        self.gap_box.setValue(label_gap())
        self.gap_box.setToolTip("Расстояние между этикетками на рулоне. Если печать съезжает всё сильнее "
                                "с каждой следующей этикеткой — зазор не совпадает (обычно 2–3 мм).")
        setup.addWidget(self.gap_box)
        self.test_btn = QPushButton("🧪 Пробная")
        self.test_btn.setToolTip("Одна этикетка с рамкой по краю — видно, ровно ли ложится печать")
        self.test_btn.clicked.connect(self._print_test)
        setup.addWidget(self.test_btn)
        self.preview_btn = QPushButton("👁 Просмотр")
        self.preview_btn.setToolTip("Показать этикетку на экране так, как её напечатает принтер — "
                                    "до траты рулона")
        self.preview_btn.clicked.connect(self._preview)
        setup.addWidget(self.preview_btn)
        setup.addStretch(1)
        direct, flip = label_direct()
        self.direct = QCheckBox("Напрямую, минуя драйвер (принтер в режиме этикеток)")
        self.direct.setToolTip("Программа сама говорит принтеру размер этикетки и зазор — печать ложится ровно, "
                               "даже если в драйвере Windows стоит другая бумага")
        self.direct.setChecked(direct)
        self.flip = QCheckBox("↻ Перевернуть")
        self.flip.setToolTip("Этикетка выходит вверх ногами — отметьте")
        self.flip.setChecked(flip)
        modes = QHBoxLayout()
        modes.addWidget(self.direct)
        modes.addWidget(self.flip)
        modes.addStretch(1)
        modes.setContentsMargins(0, 0, 0, 0)
        setup_all = QVBoxLayout()
        setup_all.setContentsMargins(0, 0, 0, 0)
        setup_all.addLayout(setup)
        setup_all.addLayout(modes)
        self.setup_box = QWidget()
        self.setup_box.setLayout(setup_all)
        setup.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.setup_box)
        self.layout_box.currentIndexChanged.connect(self._layout_changed)
        layout.addWidget(_gray("Выберите размер рулона и нажмите «🧪 Пробная»: рамка должна идти по краю этикетки. "
                               "Немного мимо — подвиньте «Сдвигом» (минус — вверх / влево). «Напрямую» — только "
                               "если принтер переключён в режим этикеток; сначала программа печатает одну маленькую "
                               "пробную и спрашивает, ровно ли вышло."))
        row = QHBoxLayout()
        self.browser_btn = QPushButton("🌐 В браузере")
        self.browser_btn.setToolTip("Открыть этикетки страницей в браузере и напечатать оттуда (Ctrl+P)")
        self.browser_btn.clicked.connect(self._print_browser)
        row.addWidget(self.browser_btn)
        row.addStretch(1)
        self.print_btn = QPushButton("🖨 Напечатать")
        primary(self.print_btn)
        self.print_btn.clicked.connect(self._print_direct)
        row.addWidget(self.print_btn)
        close = QPushButton("Закрыть")
        close.clicked.connect(self.reject)
        row.addWidget(close)
        layout.addLayout(row)
        self._update()
        for i, check in enumerate(self.checks):
            if check.isChecked():
                self.table.scrollToItem(self.table.item(i, 1))

    def _filter(self):
        query = self.search.text().strip().casefold()
        for i, (_, _, title, _, codes, _) in enumerate(self.items):
            hidden = (bool(query) and query not in title.casefold() and query not in codes
                      and query not in self.tops[i].text().casefold()) or \
                (self.only_marked.isChecked() and not self.checks[i].isChecked()) or \
                (self.only_new.isChecked() and bool(codes))
            self.table.setRowHidden(i, hidden)

    def _item_changed(self, item):
        if item.column() in (0, 5):
            self._update()

    def _mark_shown(self):
        self.table.blockSignals(True)  # тысячи галочек — пересчитать итог один раз в конце
        for i, check in enumerate(self.checks):
            if not self.table.isRowHidden(i):
                check.setChecked(True)
        self.table.blockSignals(False)
        self.table.viewport().update()
        self._update()

    def _update(self):
        marked = [i for i, c in enumerate(self.checks) if c.isChecked()]
        total = sum(self.copies[i].value() for i in marked)
        free = sum(1 for i in marked if self.items[i][3] <= 0)
        self.summary.setText((f"Отмечено: <b>{len(marked)}</b>, этикеток: <b>{total}</b>" if marked else "")
                             + (f"<br><span style='color:{C.orange}'>⚠ Цена 0 ₽ у {free} — напечатаются без цены. "
                                "Впишите цену в карточке товара.</span>" if free else ""))
        self.print_btn.setEnabled(bool(marked))
        self.browser_btn.setEnabled(bool(marked))

    def labels(self) -> list[Label]:
        """Отмеченное — в этикетки; у кого нет штрихкода, создаётся свой."""
        result = []
        for i, check in enumerate(self.checks):
            if not check.isChecked():
                continue
            kind, item_id, title, price, codes, top = self.items[i]
            if not codes:
                self.created += 1
            code = self.db.ensure_code(kind, item_id)
            text = self.tops[i].text().strip() or title.removeprefix("💐 ")
            if text != top:  # поправили подпись — запомнить на следующий раз
                self.db.set_label_text(kind, item_id, text)
            show = self.with_price.isChecked() and price > 0  # «0 ₽» на этикетке ни к чему
            result.append(Label(text, code, price if show else None, self.copies[i].value()))
        return result

    def _print_direct(self):
        self._print()

    def _layout_changed(self):
        self.setup_box.setVisible(self.layout_box.currentData() == "thermal")

    def _thermal_setup(self) -> dict:
        size_key = self.size_box.currentData()
        offset = (self.shift_x.value(), self.shift_y.value())
        dpi, gap = int(self.dpi_box.currentData()), self.gap_box.value()
        set_label_setup(size_key, offset)
        set_label_print(dpi, gap)
        set_label_direct(self.direct.isChecked(), self.flip.isChecked())
        return {"size": THERMAL_SIZES[size_key], "offset": offset, "dpi": dpi, "gap": gap}

    def _preview(self):
        marked = [i for i, c in enumerate(self.checks) if c.isChecked()]
        if not marked:
            QMessageBox.information(self, "Просмотр", "Отметьте хотя бы одну этикетку.")
            return
        i = marked[0]
        _, _, title, price, codes, _ = self.items[i]
        text = self.tops[i].text().strip() or title.removeprefix("💐 ")
        show = self.with_price.isChecked() and price > 0
        label = Label(text, codes or "2000000000015", price if show else None)
        setup = self._thermal_setup()
        image = render_label_image(label, "thermal", dpi=setup["dpi"], size=setup["size"])
        dlg = QDialog(self)
        dlg.setWindowTitle("Просмотр этикетки")
        box = QVBoxLayout(dlg)
        pic = QLabel()
        pic.setPixmap(QPixmap.fromImage(image).scaled(image.width() * 2, image.height() * 2,
                                                      Qt.KeepAspectRatio, Qt.SmoothTransformation))
        box.addWidget(pic, 0, Qt.AlignCenter)
        box.addWidget(_gray(f"Так этикетка ляжет на принтер: {setup['size'][0]:g}×{setup['size'][1]:g} мм, "
                            f"{setup['dpi']} dpi. Если на бумаге выходит иначе — проверьте размер, dpi и зазор."))
        dlg.exec()

    def _send_thermal(self, labels: list[Label], name: str, frame: bool = False):
        """На термопринтер: напрямую (TSPL) или через драйвер Windows."""
        setup = self._thermal_setup()
        if self.direct.isChecked():
            send_raw(name, tspl_job(labels, frame=frame, flip=self.flip.isChecked(), **setup))
        else:
            print_labels(labels, "thermal", name, frame=frame, size=setup["size"], offset=setup["offset"])

    def _direct_test(self, name: str) -> bool:
        """Прямая печать: сначала крошечная пробная, человек подтверждает — иначе обратно на драйвер."""
        setup = self._thermal_setup()
        send_raw(name, tspl_probe(flip=self.flip.isChecked(), **setup))
        if QMessageBox.question(self, "Пробная напрямую", "Вышла этикетка с рамкой и надписью «OK»?\n\n"
                                "«Нет» — если вышли непонятные символы или ничего: значит, принтер стоит в режиме "
                                "чеков, а не этикеток. Печать пойдёт через драйвер.",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            set_direct_checked(name)
            return True
        self.direct.setChecked(False)
        set_label_direct(False, self.flip.isChecked())
        return False

    def _print_test(self):
        name = self.printer.currentData()
        if not name:
            QMessageBox.information(self, "Этикетки", "Принтер не найден — установите драйвер Xprinter.")
            return
        set_label_printer(name)
        try:
            if self.direct.isChecked():
                self._direct_test(name)
                return
            self._send_thermal([Label("Пробная · н15", "2000000000015", 1250)], name, frame=True)
        except OSError as e:
            QMessageBox.warning(self, "Этикетки", f"Не получилось напечатать: {e}.")

    def _print_browser(self):
        self._print(browser=True)

    def _print(self, browser: bool = False):
        layout = self.layout_box.currentData()
        try:
            labels = self.labels()
            for label in labels:  # штрихкод рисуется? (латиница и цифры)
                barcode_modules(label.code)
        except ValueError as e:
            QMessageBox.warning(self, "Этикетки", f"Не получилось нарисовать штрихкод: {e}.")
            return
        name = self.printer.currentData()
        if not browser and name:
            set_label_printer(name)
            try:
                if layout == "thermal" and self.direct.isChecked() and not direct_checked(name):
                    QMessageBox.information(self, "Этикетки", "Прямую печать на этом принтере ещё не проверяли. "
                                            "Нажмите «🧪 Пробная» — выйдет одна маленькая этикетка — и подтвердите, "
                                            "что она ровная. Без этого рулон не трачу.")
                    return
                if layout == "thermal":
                    self._send_thermal(labels, name)
                else:
                    print_labels(labels, layout, name)
                self.accept()
                return
            except OSError as e:
                if not _confirm(self, "Этикетки", f"Не получилось напечатать: {e}.\n\nОткрыть этикетки в браузере "
                                "и напечатать оттуда?"):
                    return
        elif not browser and not _confirm(self, "Этикетки", "Принтер не найден — установите драйвер Xprinter. "
                                          "Пока открыть этикетки в браузере?"):
            return
        path = os.path.join(tempfile.gettempdir(), "AloFlorist-etiketki.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(labels_html(labels, layout))
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        self.accept()


class PriceRiseDialog(QDialog):
    """После поставки: закупка выросла — новая цена продажи по наценке; и какие букеты стали дешевле себе в минус."""

    def __init__(self, parent, db, rises: list, markup: float):
        super().__init__(parent)
        self.db, self.rises, self.changed = db, rises, []
        self.setWindowTitle("Подорожало в поставке")
        fit_to_screen(self, 820, 520)
        layout = QVBoxLayout(self)
        layout.addWidget(_gray(f"Закупка выросла, а цена продажи прежняя. Предлагаю новую: закупка × {markup:g}, "
                               "вверх до 10 ₽. Снимите галочку, чтобы оставить, или поправьте цену (двойной щелчок)."))
        self.table = _table(["", "Товар", "Закупка: было → стало", "Цена сейчас", "Новая цена"], stretch=1)
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.SelectedClicked
                                   | QAbstractItemView.EditKeyPressed | QAbstractItemView.AnyKeyPressed)
        self.checks, self.prices = [], []
        self.table.setItemDelegateForColumn(4, _SpinDelegate(self.table, self.prices, 0, 10_000_000))
        self.table.setRowCount(len(rises))
        for i, r in enumerate(rises):
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            check.setCheckState(Qt.Checked)
            self.table.setItem(i, 0, check)
            self.table.setItem(i, 1, _item(r.product.name))
            grew = 100 * (r.new_cost - r.old_cost) / r.old_cost
            self.table.setItem(i, 2, _item(f"{money(round(r.old_cost))} → {money(round(r.new_cost))} (+{grew:.0f} %)",
                                           align_right=True))
            now_markup = r.product.price / r.new_cost if r.new_cost else 0
            current = _item(f"{money(r.product.price)} (× {now_markup:.1f})", align_right=True)
            current.setForeground(QColor(C.red if now_markup < 1.5 else C.orange))
            self.table.setItem(i, 3, current)
            price = _NumberCell(QTableWidgetItem(), lambda v: money(int(v)))
            price.setValue(r.suggested)
            self.table.setItem(i, 4, price.item)
            self.checks.append(_CheckCell(check))
            self.prices.append(price)
        layout.addWidget(self.table, 1)
        ids = {r.product.id for r in rises}
        names = {p.id: p for p in db.products(active_only=False, ids={pid for rc in db.recipes() for pid, _ in rc.items})}
        hit = []
        for rc in db.recipes():
            if any(pid in ids for pid, _ in rc.items):
                cost = sum(q * names[pid].avg_cost for pid, q in rc.items if pid in names)
                margin = rc.price / cost if cost else 0
                hit.append(f"{html.escape(rc.title)} — себестоимость {money(round(cost))}, цена {money(rc.price)} "
                           f"(<b style='color:{C.red if margin < 2 else C.green}'>× {margin:.1f}</b>)")
        if hit:
            label = QLabel("<b>Букеты с этими цветами</b> (цену букета меняют в «📋 Техкартах»):<br>"
                           + "<br>".join(hit[:8]) + ("<br>…" if len(hit) > 8 else ""))
            label.setWordWrap(True)
            layout.addWidget(label)
        buttons = _buttons(self, "Поставить новые цены")
        buttons.button(QDialogButtonBox.Cancel).setText("Оставить как есть")
        layout.addWidget(buttons)

    def accept(self):
        for r, check, price in zip(self.rises, self.checks, self.prices):
            if check.isChecked() and int(price.value()) != r.product.price:
                self.db.set_price(r.product.id, int(price.value()))
                self.changed.append((r.product.name, r.product.price, int(price.value())))
        super().accept()


class PromoDialog(QDialog):
    """Уценить собранные букеты: −10 / −20 / −30 % или своя цена; снять уценку."""

    def __init__(self, parent, recipe: Recipe, since: datetime | None):
        super().__init__(parent)
        self.recipe, self.new_price = recipe, recipe.promo_price
        self.setWindowTitle(f"Уценить — {recipe.title}")
        layout = QVBoxLayout(self)
        days = (date.today() - since.date()).days if since else None
        layout.addWidget(QLabel(f"<b>{html.escape(recipe.title)}</b> · на витрине {qty_text(recipe.ready)} шт"
                                + (f", стоит {days} дн." if days else ", собран сегодня" if days == 0 else "")
                                + f"<br>Обычная цена: <b>{money(recipe.price)}</b>"))
        quick = QHBoxLayout()
        for pct in (10, 20, 30, 50):
            b = QPushButton(f"−{pct} %")
            b.setProperty("pct", pct)
            b.clicked.connect(self._quick)
            quick.addWidget(b)
        layout.addLayout(quick)
        form = QFormLayout()
        self.price_box = money_box()
        self.price_box.setValue(recipe.promo_price or round(recipe.price * 0.8 / 10) * 10)
        form.addRow("Цена со скидкой:", self.price_box)
        layout.addLayout(form)
        layout.addWidget(_gray("Скидка — только на уже собранные: в продаже, на этикетке и в ботах («🔥 было … — "
                               "сейчас …»). Раскупят — снимется сама, новые соберутся по обычной цене."))
        buttons = _buttons(self, "🏷 Уценить")
        if recipe.promo_price:
            remove = buttons.addButton("Снять уценку", QDialogButtonBox.ResetRole)
            remove.clicked.connect(self._remove)
        layout.addWidget(buttons)

    def _quick(self):
        pct = self.sender().property("pct")
        self.price_box.setValue(int(self.recipe.price * (100 - pct) / 100 // 10 * 10))

    def _remove(self):
        self.new_price = None
        super().accept()

    def accept(self):
        self.new_price = self.price_box.value()
        super().accept()


class ReorderDialog(QDialog):
    """Что заказать: заканчивается и сколько взять, с правкой количества и копированием для поставщика."""

    def __init__(self, parent, lines: list):
        super().__init__(parent)
        self.lines = lines
        self.setWindowTitle("Что заказать")
        fit_to_screen(self, 760, 560)
        layout = QVBoxLayout(self)
        layout.addWidget(_gray("Сколько заказать, чтобы хватило на 3 дня — по тому, сколько уходило за последние "
                               "две недели (продажи, сборка букетов, списания), и не меньше двух «минимальных остатков». "
                               "Количество можно поправить."))
        self.table = _table(["Товар", "Осталось", "Уходит в день", "Заказать"], stretch=0)
        self.table.setRowCount(len(lines))
        self.boxes = []
        for i, x in enumerate(lines):
            p = x.product
            stock = _item(f"{qty_text(p.stock)} {p.unit}", align_right=True)
            if p.low:
                stock.setForeground(QColor(C.red))
            for col, item in enumerate((_item(p.name), stock, _item(qty_text(x.per_day) if x.per_day else "—",
                                                                     align_right=True))):
                self.table.setItem(i, col, item)
            box = qty_box(p.unit)
            box.setDecimals(0 if p.unit == "шт" else 2)
            box.setValue(x.need)
            self.table.setCellWidget(i, 3, box)
            self.boxes.append(box)
        layout.addWidget(self.table, 1)
        if not lines:
            layout.addWidget(QLabel("Всего хватает — заказывать нечего 🌷"))
        row = QHBoxLayout()
        copy = QPushButton("📋 Скопировать для поставщика")
        primary(copy)
        copy.clicked.connect(self._copy)
        copy.setEnabled(bool(lines))
        row.addWidget(copy)
        row.addStretch(1)
        close = QPushButton("Закрыть")
        close.clicked.connect(self.accept)
        row.addWidget(close)
        layout.addLayout(row)

    def text(self) -> str:
        for x, box in zip(self.lines, self.boxes):
            x.need = box.value()
        return reorder_text(self.lines, date.today() + timedelta(days=1))

    def _copy(self):
        text = self.text()
        QApplication.clipboard().setText(text)
        QMessageBox.information(self, "Что заказать", "Скопировано — вставьте поставщику в мессенджер."
                                if text else "Везде 0 — копировать нечего.")


class InventoryDialog(QDialog):
    """Инвентаризация списком: «по программе» и «на самом деле» для всех товаров, недостача в рублях."""

    def __init__(self, parent, products: list, scan_only: bool = False, weekly: bool = False):
        super().__init__(parent)
        scan_only = scan_only or weekly  # еженедельная — всегда только сканером
        self.products, self.scan_only, self.weekly = products, scan_only, weekly
        self.history: list[int] = []  # строки по порядку сканов — чтобы убрать ошибочный
        self.missing: list[int] = []  # еженедельная: не нашли — запишутся в ноль
        self.setWindowTitle("Инвентаризация недели" if weekly else "Инвентаризация списком")
        fit_to_screen(self, 820, 640)
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.category = QComboBox()
        self.category.addItem("Все разделы", "")
        for c in sorted({p.category for p in products}, key=lambda c: (c not in CATEGORIES, c)):
            self.category.addItem(c, c)
        self.category.currentIndexChanged.connect(self._filter)
        top.addWidget(QLabel("Пересчитываю:"))
        top.addWidget(self.category)
        top.addStretch(1)
        layout.addLayout(top)
        if scan_only:
            self.scan_edit = ScanEdit()
            self.scan_edit.setPlaceholderText("🔒 Сканируйте штрихкод каждой штуки: один скан — одна штука")
            self.scan_edit.returnPressed.connect(self._scanned)
            scan_row = QHBoxLayout()
            scan_row.addWidget(self.scan_edit, 1)
            self.undo_btn = QPushButton("↩ Убрать последний скан")
            self.undo_btn.clicked.connect(self._undo)
            self.undo_btn.setEnabled(False)
            scan_row.addWidget(self.undo_btn)
            layout.addLayout(scan_row)
            self.scan_note = QLabel(f"<b style='color:{C.pink}'>🔒 Только сканером</b> — вписать количество нельзя: "
                                    "сколько раз отсканировали, столько и есть."
                                    + (" Что не отсканируете — запишется недостачей." if weekly else ""))
            self.scan_note.setWordWrap(True)
            layout.addWidget(self.scan_note)
            QTimer.singleShot(0, self.scan_edit.setFocus)
        else:
            layout.addWidget(_gray("Сколько на самом деле: щёлкните клетку «На самом деле» и наберите число, Enter. "
                                   "Не пересчитывали — оставьте «—»: этот товар не тронется."))
        self.table = _table(["Товар", "Раздел", "По программе", "На самом деле", "Разница"])
        self.boxes: list[_NumberCell] = []
        if not scan_only:  # вписать — двойной щелчок или просто начать печатать цифры в клетке
            self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.SelectedClicked
                                       | QAbstractItemView.EditKeyPressed | QAbstractItemView.AnyKeyPressed)
            self.table.setItemDelegateForColumn(3, _SpinDelegate(
                self.table, self.boxes, 0, 1_000_000, lambda row: 0 if self.products[row].unit == "шт" else 2))
        self.table.setUpdatesEnabled(False)
        self.table.blockSignals(True)
        self.table.setRowCount(len(products))
        for i, p in enumerate(products):
            self.table.setItem(i, 0, _item(p.name))
            self.table.setItem(i, 1, _item(p.category))
            self.table.setItem(i, 2, _item(f"{qty_text(p.stock)} {p.unit}", align_right=True))
            # «—» — не пересчитывали; только сканером — вписать руками нельзя
            empty = ("— сканируйте" if p.barcode else "— нет штрихкода") if scan_only else "—"
            box = _NumberCell(QTableWidgetItem(), lambda v, unit=p.unit: f"{qty_text(v)} {unit}", empty, scan_only)
            box.setValue(-1)
            self.table.setItem(i, 3, box.item)
            self.table.setItem(i, 4, _item("", align_right=True))
            self.boxes.append(box)
        self.table.blockSignals(False)
        self.table.setUpdatesEnabled(True)
        self.table.itemChanged.connect(self._item_changed)
        layout.addWidget(self.table, 1)
        self.total = QLabel()
        layout.addWidget(self.total)
        if weekly:  # сколько «должно быть» не показываем — считают то, что есть на самом деле
            self.table.setColumnHidden(2, True)
            self.table.setColumnHidden(4, True)
            bare = sum(1 for p in products if not p.barcode and p.stock > 0)
            if bare:
                layout.addWidget(_gray(f"⚠ Без штрихкода: {bare} — их не проверить. Напечатайте им этикетки "
                                       "(«🏷 Этикетки» → «Только без штрихкода»)."))
        layout.addWidget(_buttons(self, "Записать пересчёт"))
        self._update()

    def _item_changed(self, item):
        if item.column() == 3:
            self._update()

    def _undo(self):
        if not self.history:
            return
        i = self.history.pop()
        box = self.boxes[i]
        box.setValue(box.value() - 1 if box.value() > 1 else -1)
        self.undo_btn.setEnabled(bool(self.history))
        p = self.products[i]
        self.scan_note.setText(f"↩ Убрала один скан: {html.escape(p.name)} — "
                               + (f"{qty_text(box.value())} {p.unit}" if box.value() >= 0 else "не пересчитан"))
        self.scan_edit.setFocus()

    def accept(self):
        if self.weekly:
            gone = [i for i, (p, box) in enumerate(zip(self.products, self.boxes))
                    if box.value() < 0 and p.barcode and p.stock > 0]
            if gone:
                names = [f"{self.products[i].name} ({qty_text(self.products[i].stock)} {self.products[i].unit})"
                         for i in gone]
                if not _confirm(self, "Инвентаризация", f"Не отсканировано: {len(gone)}.\n• "
                                + "\n• ".join(names[:15]) + ("\n…" if len(names) > 15 else "")
                                + "\n\nИх нет на месте? Они запишутся недостачей (в ноль), администраторы "
                                "увидят. «Нет» — вернуться и досканировать."):
                    return
            self.missing = [self.products[i].id for i in gone]
        super().accept()

    def _scanned(self):
        code = "".join(self.scan_edit.text().split())
        self.scan_edit.clear()
        i = next((i for i, p in enumerate(self.products) if code_in(code, p.barcode)), None)
        if i is None:
            if code:
                self.scan_note.setText(f"<b style='color:{C.red}'>✕ Штрихкода {html.escape(code)} нет ни у одного "
                                       "товара.</b>")
            return
        p, box = self.products[i], self.boxes[i]
        box.setValue(1 if box.value() < 0 else box.value() + 1)
        self.history.append(i)
        self.undo_btn.setEnabled(True)
        self.table.setRowHidden(i, False)
        self.table.selectRow(i)
        self.table.scrollToItem(self.table.item(i, 0))
        self.scan_note.setText(f"<b style='color:{C.green}'>✓ {html.escape(p.name)}: {qty_text(box.value())} "
                               f"{p.unit}</b>")
        self.scan_edit.setFocus()

    def _filter(self):
        category = self.category.currentData()
        for i, p in enumerate(self.products):
            self.table.setRowHidden(i, bool(category) and p.category != category)

    def actual(self) -> dict[int, float]:
        return {p.id: box.value() for p, box in zip(self.products, self.boxes) if box.value() >= 0}

    def _update(self):
        counted = money_diff = 0
        self.table.blockSignals(True)  # пишем «Разницу» — это не правка количества
        for i, (p, box) in enumerate(zip(self.products, self.boxes)):
            item = self.table.item(i, 4)
            value = box.value()
            if value < 0:
                if item.text():
                    item.setText("")
                continue
            counted += 1
            diff = value - p.stock
            money_diff += diff * p.avg_cost
            item.setText(("+" if diff > 0 else "") + qty_text(diff) if diff else "сошлось")
            item.setForeground(QColor(C.green if diff >= 0 else C.red))
        self.table.blockSignals(False)
        self.table.viewport().update()
        if self.weekly:
            self.total.setText(f"Отсканировано товаров: <b>{counted}</b> из "
                               f"{sum(1 for p in self.products if p.barcode)}")
            return
        word = "недостача" if money_diff < 0 else "излишек"
        self.total.setText(f"Пересчитано: <b>{counted}</b> из {len(self.products)}"
                           + (f" · {word} <b style='color:{C.red if money_diff < 0 else C.green}'>"
                              f"{money(abs(round(money_diff)))}</b> по себестоимости" if round(money_diff) else ""))


class ImportDialog(QDialog):
    """Предпросмотр загрузки из таблицы: что добавится, что обновится, что не так."""

    def __init__(self, parent, rows: list, problems: list[str], file_name: str):
        super().__init__(parent)
        self.setWindowTitle("Загрузить товары из таблицы")
        fit_to_screen(self, 900, 560)
        layout = QVBoxLayout(self)
        new = sum(r.existing is None for r in rows)
        layout.addWidget(QLabel(f"<b>{html.escape(file_name)}</b>: товаров {len(rows)} — добавить {new}, "
                                f"обновить {len(rows) - new}"))
        table = _table(["Что сделать", "Название", "Раздел", "Ед.", "Цена", "Закупка", "Остаток", "Мало ≤"], stretch=1)
        table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            cells = [r.action, r.name, r.category or "—", r.unit or "—",
                     money(r.price) if r.price is not None else "—",
                     f"{r.cost:g} ₽".replace(".", ",") if r.cost is not None else "—",
                     qty_text(r.stock) if r.stock is not None else "—",
                     qty_text(r.min_stock) if r.min_stock is not None else "—"]
            for col, text in enumerate(cells):
                item = _item(text, align_right=col >= 4)
                if col == 0:
                    item.setForeground(QColor(C.blue if r.existing else C.green))
                table.setItem(i, col, item)
        layout.addWidget(table, 1)
        if problems:
            warn = QLabel("<br>".join(f"⚠ {html.escape(p)}" for p in problems[:12])
                          + ("<br>…" if len(problems) > 12 else ""))
            warn.setWordWrap(True)
            warn.setStyleSheet(f"color: {C.orange}")
            layout.addWidget(warn)
        layout.addWidget(_gray("Остатки новых товаров занесутся поставкой «Загрузка из таблицы» с закупочными ценами, "
                               "у уже заведённых — инвентаризацией (станет ровно как в таблице)."))
        buttons = _buttons(self, f"📥 Загрузить ({len(rows)})")
        buttons.button(QDialogButtonBox.Ok).setEnabled(bool(rows))
        layout.addWidget(buttons)


# ----- окно -----

class StockWindow(QDialog):
    def __init__(self, window):
        super().__init__(window, Qt.Window)
        self.main = window
        self.db = window.db
        self.setWindowTitle("Продажи и склад")
        self.setWindowIcon(flower_icon())
        self._photos: dict[tuple[str, int], QPixmap] = {}
        self._fresh: dict[int, tuple] = {}  # вкладка → состояние базы, с которым её показали
        fit_to_screen(self, 1180, 720)
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._sale_tab(), "🛒 Продажа")
        self.tabs.addTab(self._stock_tab(), "📦 Остатки")
        self.tabs.addTab(self._supplies_tab(), "🚚 Поставки")
        self.tabs.addTab(self._recipes_tab(), "💐 Сборка букетов")
        self.analytics_index = self.tabs.addTab(scrollable(self._analytics_tab()), "📊 Аналитика")  # узкое окно — прокрутка
        layout.addWidget(self.tabs, 1)
        self.tabs.currentChanged.connect(lambda _: self.refresh())
        QShortcut(QKeySequence("Ctrl+F"), self, activated=self.start_sale)
        QShortcut(QKeySequence("F2"), self, activated=self.start_sale)
        for key, code in (("F5", "cash"), ("F6", "card"), ("F7", "qr")):  # оплата с клавиатуры
            QShortcut(QKeySequence(key), self, activated=lambda c=code: self._sell_key(c))
        self.refresh()

    def keyPressEvent(self, event):  # noqa: N802 — имя из Qt
        """Enter (его жмёт и сканер после кода) не нажимает кнопки окна — например, «Своя позиция»."""
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            event.accept()
            return
        super().keyPressEvent(event)

    def start_sale(self):
        """На продажу, курсор в поиске — можно сразу печатать название."""
        if self.tabs.currentIndex() != 0:
            self.tabs.setCurrentIndex(0)  # само обновит плитки
        else:
            self.refresh()
        self.search_edit.setFocus()
        self.search_edit.selectAll()

    def _sell_key(self, payment: str):
        if self.tabs.currentIndex() == 0 and self.rows:
            self._sell(payment)

    @property
    def admin(self) -> bool:
        return bool(self.main.user and self.main.user.is_admin)

    @property
    def user_id(self) -> int | None:
        return self.main.user.id if self.main.user else None

    def refresh(self):
        self.tabs.setTabVisible(self.analytics_index, self.admin)
        for widget in (self.add_product_btn, self.edit_product_btn, self.count_btn, self.archive_btn, self.import_btn,
                       self.inventory_btn,
                       self.edit_recipe_btn, self.archive_recipe_btn, self.promo_btn):
            widget.setVisible(self.admin)
        page = self.tabs.currentIndex()
        if page == 0:
            self._update_scan_mode()
        # вкладку не пересобираем, если в базе с прошлого раза ничего не менялось (переключение — мгновенно)
        key = (self.db.conn.total_changes, self.admin, date.today())
        if self._fresh.get(page) == key:
            return
        self._fresh[page] = key
        if page == 0:
            self._photos.clear()  # фото могли поменять в «Остатках» / «Техкартах»
            self._refresh_chips()
            self._refresh_catalog()
            self._refresh_today()
        elif page == 1:
            self._refresh_stock()
        elif page == 2:
            self._refresh_supplies()
        elif page == 3:
            self._refresh_recipes()
        elif page == self.analytics_index:
            self._refresh_analytics()

    # ----- продажа -----

    def _sale_tab(self) -> QWidget:
        page = QWidget()
        layout = QHBoxLayout(page)
        left = QVBoxLayout()
        top = QHBoxLayout()
        self.scan_only = False
        self.search_edit = ScanEdit()
        self.search_edit.setPlaceholderText("🔍 Печатайте название (F2), Enter — в корзину; оплата F5 / F6 / F7")
        self.search_edit.setClearButtonEnabled(True)
        self._search_timer = QTimer(self, singleShot=True, interval=150)  # ищем, когда допечатали
        self._search_timer.timeout.connect(self._refresh_catalog)
        self.search_edit.textChanged.connect(self._search_timer.start)
        self.search_edit.returnPressed.connect(self._add_selected)
        top.addWidget(self.search_edit, 1)
        free_btn = QPushButton("✏️ Своя позиция")
        free_btn.setToolTip("Букет не по техкарте, открытка, услуга — без списания со склада")
        free_btn.clicked.connect(self._add_free)
        top.addWidget(free_btn)
        left.addLayout(top)
        self.scan_note = QLabel()
        self.scan_note.setWordWrap(True)
        self.scan_note.hide()
        left.addWidget(self.scan_note)
        chips_box = flow_policy(QWidget())  # разделы переносятся на новую строку, а не растягивают окно
        self.chips_row = FlowLayout(chips_box)
        self.chips = QButtonGroup(self)
        self.chips.setExclusive(True)
        self.chips.buttonClicked.connect(lambda _: self._refresh_catalog())
        left.addWidget(chips_box)
        self.grid = TileGrid(self._tile_clicked, self._photo)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(self.grid)
        left.addWidget(scroll, 1)
        layout.addLayout(left, 3)

        right = QVBoxLayout()
        head = QHBoxLayout()
        head.addWidget(QLabel("<b style='font-size:13pt'>Корзина</b>"))
        head.addStretch(1)
        self.adjust_btn = QPushButton("🧮 Скидка / наценка")
        menu = QMenu(self.adjust_btn)
        menu.addAction("💸 Добавить наценку", lambda: self._ask_adjust("markup"))
        menu.addAction("％ Добавить скидку", lambda: self._ask_adjust("discount"))
        menu.addAction("✏️ Изменить сумму", lambda: self._ask_adjust("total"))
        self.adjust_btn.setMenu(menu)
        head.addWidget(self.adjust_btn)
        clear_btn = QPushButton("🗑")
        clear_btn.setToolTip("Очистить корзину")
        clear_btn.clicked.connect(self._clear_cart)
        head.addWidget(clear_btn)
        right.addLayout(head)
        self.cart_box = QWidget()
        self.cart_layout = QVBoxLayout(self.cart_box)
        self.cart_layout.setContentsMargins(0, 0, 0, 0)
        self.cart_empty = _gray("Корзина пуста — нажмите на букет или товар слева.")
        self.cart_layout.addWidget(self.cart_empty)
        self.cart_layout.addStretch(1)
        cart_scroll = QScrollArea()
        cart_scroll.setWidgetResizable(True)
        cart_scroll.setWidget(self.cart_box)
        cart_scroll.setMinimumHeight(200)
        right.addWidget(cart_scroll, 3)
        self.rows: list[CartRow] = []
        self.adjust = 0  # больше нуля — скидка, меньше — наценка
        self.adjust_note = ""  # почему
        self.client_phone = ""
        self.bonus_limit = 0
        self.bonus_spent = 0

        self.sum_label = QLabel()
        self.adjust_row = QHBoxLayout()
        self.adjust_label = QLabel()
        self.adjust_row.addWidget(self.adjust_label, 1)
        self.adjust_clear = QPushButton("✕")
        self.adjust_clear.setFixedWidth(28)
        self.adjust_clear.setProperty("small", True)
        self.adjust_clear.setToolTip("Убрать скидку / наценку")
        self.adjust_clear.clicked.connect(lambda: self.set_adjust(0))
        self.adjust_label.setWordWrap(True)
        self.adjust_row.addWidget(self.adjust_clear)
        right.addWidget(self.sum_label)
        right.addLayout(self.adjust_row)
        self.bonus_label = QLabel()
        self.bonus_label.setWordWrap(True)
        right.addWidget(self.bonus_label)
        total_row = QHBoxLayout()
        total_row.addWidget(QLabel("К оплате"))
        total_row.addStretch(1)
        self.total_label = QLabel()
        total_row.addWidget(self.total_label)
        right.addLayout(total_row)
        loyalty_row = QHBoxLayout()
        self.phone_edit = QLineEdit()
        self.phone_edit.setPlaceholderText("📱 Телефон клиента — бонусы")
        self.phone_edit.setClearButtonEnabled(True)
        self.phone_edit.editingFinished.connect(self._update_cart)
        loyalty_row.addWidget(self.phone_edit, 1)
        self.bonus_btn = QPushButton("🎁 Списать")
        self.bonus_btn.setToolTip("Оплатить баллами до 30% подходящей суммы")
        self.bonus_btn.clicked.connect(self._toggle_bonus)
        loyalty_row.addWidget(self.bonus_btn)
        right.addLayout(loyalty_row)
        self.loyalty_info = _gray("")
        self.loyalty_info.setWordWrap(True)
        right.addWidget(self.loyalty_info)
        pay_box = flow_policy(QWidget())
        pay = FlowLayout(pay_box)
        self.pay_buttons = []
        for code, title in PAYMENTS.items():
            icon, key = {"cash": ("💵", "F5"), "card": ("💳", "F6"), "qr": ("📱", "F7")}[code]
            button = QPushButton(f"{icon} {title}  ·  {key}")
            button.setMinimumHeight(46)
            primary(button)
            button.clicked.connect(lambda _=False, c=code: self._sell(c))
            pay.addWidget(button)
            self.pay_buttons.append(button)
        right.addWidget(pay_box)
        self.shift_hint = _gray("")
        right.addWidget(self.shift_hint)
        right.addWidget(_gray("🧾 Чек пробейте на АТОЛ, как обычно — при сдаче смены суммы подставятся сами."))
        today_head = QHBoxLayout()
        self.today_total = QLabel()
        self.today_total.setWordWrap(True)
        today_head.addWidget(self.today_total, 1)
        cancel_btn = QPushButton("↩ Отменить продажу")
        cancel_btn.setToolTip("Возврат или ошиблись: товар вернётся на склад, сумма уйдёт из выручки")
        cancel_btn.clicked.connect(self._cancel_sale)
        today_head.addWidget(cancel_btn)
        right.addLayout(today_head)
        self.today_table = _table(["Время", "Что", "Сумма", "Оплата", "Кто"], stretch=1)
        right.addWidget(self.today_table, 2)
        layout.addLayout(right, 2)
        self._update_cart()
        return page

    def _refresh_chips(self):
        current = self.chips.checkedButton().property("chip") if self.chips.checkedButton() else None
        for button in self.chips.buttons():
            self.chips.removeButton(button)
            button.deleteLater()
        while self.chips_row.count():
            self.chips_row.takeAt(0)
        names = []
        if self.db.popular(datetime.now() - timedelta(days=30), 1):
            names.append(("popular", "⭐ Частые"))
        names.append(("all", "Все"))
        if self.db.recipes():
            names.append(("recipes", "💐 Букеты"))
        present = {p.category for p in self.db.products()}
        names += [(c, c) for c in (*CATEGORIES, *sorted(present - set(CATEGORIES))) if c in present]
        for key, title in names:
            chip = QPushButton(title)
            chip.setCheckable(True)
            chip.setProperty("chip", key)
            chip.setCursor(Qt.PointingHandCursor)
            chip.setStyleSheet(
                f"QPushButton {{ border: 1px solid {C.pink_line}; border-radius: 11px; padding: 4px 14px; }}"
                f"QPushButton:checked {{ background: {C.accent}; color: {C.on_accent}; border-color: {C.accent}; }}")
            self.chips.addButton(chip)
            self.chips_row.addWidget(chip)
            chip.setChecked(key == (current or ("popular" if names[0][0] == "popular" else "all")))
        if self.chips.checkedButton() is None and self.chips.buttons():
            self.chips.buttons()[0].setChecked(True)
        self.chips_row.invalidate()

    def _catalog_items(self) -> tuple[dict, dict]:
        """Букеты и товары для плиток; пока в базе ничего не менялось — из памяти (поиск по буквам не ждёт базу)."""
        key = self.db.conn.total_changes
        if getattr(self, "_catalog_cache", (None,))[0] != key:
            self._catalog_cache = (key, {r.id: r for r in self.db.recipes()}, {p.id: p for p in self.db.products()})
        return self._catalog_cache[1], self._catalog_cache[2]

    def _refresh_catalog(self):
        query = self.search_edit.text().strip().lower()
        chip = self.chips.checkedButton().property("chip") if self.chips.checkedButton() else "all"
        if query:
            chip = "all"  # ищем везде
        recipes, products = self._catalog_items()
        if chip == "popular":
            keys = self.db.popular(datetime.now() - timedelta(days=30), 24)
        else:
            keys = ([("recipe", r) for r in recipes] if chip in ("all", "recipes") else [])
            keys += [("product", p.id) for p in products.values() if chip == "all" or p.category == chip]
        tiles = []
        for kind, ident in keys:
            item = recipes.get(ident) if kind == "recipe" else products.get(ident)
            if item is None:
                continue
            title = item.title if kind == "recipe" else item.name
            if query and query not in title.lower() and (kind == "recipe" or query not in item.category.lower()):
                continue
            stock = (f"готово: {qty_text(item.ready)}" + (" 🔥" if item.sell_price != item.price else "")
                     if item.ready > 0 else "") if kind == "recipe" else \
                f"{qty_text(item.stock)} {item.unit}"
            price = item.sell_price if kind == "recipe" else item.price  # уценённые букеты — по скидке
            tiles.append((kind, ident, title, price, stock, kind == "product" and item.low, item.has_photo))
        self.grid.set_tiles(tiles)

    def _photo(self, kind: str, ident: int) -> QPixmap:
        key = (kind, ident)
        if key not in self._photos:
            self._photos[key] = pixmap(self.db.photo_of(kind, ident), TILE_PHOTO * 2)
        return self._photos[key]

    def _add_selected(self):
        """Enter в поиске — первая плитка в корзину; цифры штрихкода (сканер) — этот товар."""
        text = self.search_edit.text().strip()
        found = self.db.find_code(text) if text and " " not in text else None
        if found is not None:  # отсканировали свой или заводской штрихкод — товар или готовый букет
            self._add_tile(*found)
            self.search_edit.clear()
            return
        code = "".join(text.split())
        if code.isdigit() and len(code) >= 6:  # цифры, но такого кода нет
            self._unknown_barcode(code)
            return
        if self.scan_only:  # по названию в корзину нельзя — только штрихкодом
            self._scan_refused()
            return
        if self._search_timer.isActive():  # нажали Enter, не дождавшись поиска
            self._search_timer.stop()
            self._refresh_catalog()
        if self.grid.tiles:
            kind, ident = self.grid.tiles[0].key
            self._add_tile(kind, ident)
            self.search_edit.selectAll()
            self.search_edit.setFocus()

    def _unknown_barcode(self, code: str):
        self.search_edit.clear()
        if not self.admin:
            QMessageBox.information(self, "Штрихкод", f"Товара со штрихкодом {code} нет. Попросите администратора "
                                    "завести его («📦 Остатки» → «➕ Товар») или продайте как «✏️ Своя позиция».")
            return
        if not _confirm(self, "Штрихкод", f"Товара со штрихкодом {code} ещё нет. Завести новый товар?"):
            return
        p = Product(0, "", "Сопутствующие", barcode=code)
        if ProductDialog(self, p).exec() == QDialog.Accepted:
            self.main.audit("Товар добавлен", f"{p.name}, {money(p.price)}, штрихкод {code}")
            self._refresh_chips()
            self._refresh_catalog()
            self._add_line(CartLine(p.name, 1, p.price, product_id=p.id), unit=p.unit)

    def _update_scan_mode(self):
        """Включили «Продажа только сканером» в настройках — плитки и поиск только показывают товар."""
        self.scan_only = scan_required("sale")
        self.scan_note.setVisible(self.scan_only)
        self.scan_note.setText(f"<b style='color:{C.pink}'>🔒 Продажа только сканером</b> — нажатие на плитку "
                               "не добавляет товар, сканируйте штрихкод. Количество в корзине поправить можно.")
        self.search_edit.setPlaceholderText(
            "🔍 Сканируйте штрихкод (F2) — товар в корзину; поиск по названию только показывает; оплата F5 / F6 / F7"
            if self.scan_only else "🔍 Печатайте название (F2), Enter — в корзину; оплата F5 / F6 / F7")

    def _scan_refused(self):
        self.scan_note.setText(f"<b style='color:{C.red}'>{SCAN_ONLY}</b> — без штрихкода товар не пробивается.")
        self.search_edit.selectAll()
        self.search_edit.setFocus()

    def _tile_clicked(self, kind: str, ident: int):
        if self.scan_only:
            self._scan_refused()
            return
        self._add_tile(kind, ident)

    def _add_tile(self, kind: str, ident: int):
        if kind == "recipe":
            r = self.db.get_recipe(ident)
            self._add_line(CartLine(r.title, 1, r.sell_price, recipe_id=r.id))
        else:
            p = self.db.get_product(ident)
            self._add_line(CartLine(p.name, 1, p.price, product_id=p.id), unit=p.unit)

    def _add_free(self):
        if self.scan_only and not self.admin:
            QMessageBox.information(self, "Своя позиция", "Включена продажа только сканером — «Своя позиция» "
                                    "только у администратора.")
            return
        title, ok = QInputDialog.getText(self, "Своя позиция", "Что продали:")
        if not ok or not title.strip():
            return
        price, ok = QInputDialog.getInt(self, "Своя позиция", f"Цена «{title.strip()}», ₽:", 0, 0, 10_000_000, 50)
        if ok:
            self._add_line(CartLine(title.strip(), 1, price))

    def _add_line(self, line: CartLine, unit: str = ""):
        for row in self.rows:
            if (line.recipe_id or line.product_id) and row.key == (line.title, line.recipe_id, line.product_id):
                row.qty.setValue(row.qty.value() + 1)
                return
        row = CartRow(line, unit, self._update_cart, self._remove_row)
        self.rows.append(row)
        self.cart_layout.insertWidget(self.cart_layout.count() - 1, row)
        self._update_cart()

    def _remove_row(self, row: "CartRow"):
        self.rows.remove(row)
        self.cart_layout.removeWidget(row)
        row.hide()
        row.deleteLater()
        self._update_cart()

    def _clear_cart(self):
        for row in list(self.rows):
            self._remove_row(row)
        self.phone_edit.clear()
        self.bonus_spent = 0
        self.set_adjust(0)

    def cart_lines(self) -> list[CartLine]:
        return [row.line() for row in self.rows]

    def gross(self) -> int:
        return sum(line.amount for line in self.cart_lines())

    def set_adjust(self, value: int, note: str = ""):
        self.adjust, self.adjust_note = value, note.strip() if value else ""
        self._update_cart()

    def _ask_adjust(self, mode: str):
        gross = self.gross()
        if not gross:
            return
        dialog = AdjustDialog(self, mode, gross, self.adjust, self.adjust_note)
        if dialog.exec() == QDialog.Accepted:
            self.set_adjust(dialog.amount(), dialog.note())

    def _update_cart(self):
        lines = self.cart_lines()
        gross = sum(line.amount for line in lines)
        if not lines:
            self.adjust = 0
        self.adjust = min(self.adjust, gross)
        self._refresh_loyalty()  # лимит и списание могут измениться после правки корзины/скидки
        total = max(0, gross - self.adjust - self.bonus_spent)
        self.cart_empty.setVisible(not lines)
        self.sum_label.setText(f"Сумма: {money(gross)}" if self.adjust else "")
        self.sum_label.setVisible(bool(self.adjust))
        what = f"Скидка: −{money(self.adjust)}" if self.adjust > 0 else f"Наценка: +{money(-self.adjust)}"
        self.adjust_label.setText(f"<span style='color:{C.green if self.adjust > 0 else C.orange}'>{what}</span>"
                                  + (f" ({100 * abs(self.adjust) / gross:.0f} %)" if gross else "")
                                  + (f" — {html.escape(self.adjust_note)}" if self.adjust_note else ""))
        for widget in (self.adjust_label, self.adjust_clear):
            widget.setVisible(bool(self.adjust))
        self.bonus_label.setText(
            f"<span style='color:{C.green}'>Оплата баллами: −{money(self.bonus_spent)}</span>"
            if self.bonus_spent else "")
        self.bonus_label.setVisible(bool(self.bonus_spent))
        self.total_label.setText(f"<span style='font-size:20pt; font-weight:bold'>{money(total)}</span>")
        self.adjust_btn.setEnabled(bool(lines))
        for button in self.pay_buttons:
            button.setEnabled(bool(lines))
        shift_id = self.main.sale_shift_id()
        self.shift_hint.setText("" if shift_id else "⚠ Смена не начата — продажа не попадёт в выручку смены.")
        self.shift_hint.setStyleSheet(f"color: {C.orange}")

    def _eligible_total(self) -> int:
        """Сумма корзины без уценённых букетов — по ним баллы не начисляются и не тратятся."""
        total = 0
        for line in self.cart_lines():
            if line.recipe_id:
                promo = self.db.conn.execute("SELECT promo_price FROM recipes WHERE id=?",
                                             (line.recipe_id,)).fetchone()
                if promo and promo[0]:
                    continue
            total += line.amount
        return total

    def _refresh_loyalty(self):
        phone = norm_phone(self.phone_edit.text())
        self.client_phone = phone
        loyalty = self.db.loyalty()
        if not phone:
            self.bonus_limit = 0
            self.bonus_spent = 0
            self.loyalty_info.setText("")
            self.bonus_btn.setText("🎁 Списать")
            self.bonus_btn.setEnabled(False)
            return
        eligible = self._eligible_total()
        self.bonus_limit = min(loyalty.max_spend(phone, eligible), max(0, self.gross() - self.adjust))
        self.bonus_spent = min(self.bonus_spent, self.bonus_limit)
        tier = loyalty.tier_info(phone)
        balance = loyalty.balance(phone)
        self.loyalty_info.setText(
            f"{balance} баллов · {tier['rate']}%"
            + (f" · до {tier['next_rate']}% осталось {tier['left']:,} ₽".replace(",", " ")
               if tier["next_rate"] else " · максимальный уровень")
            + (f" · можно списать {self.bonus_limit}" if self.bonus_limit else " · пока нечем платить"))
        self.bonus_btn.setText(f"🎁 Списать {self.bonus_spent}" if self.bonus_spent else "🎁 Списать")
        self.bonus_btn.setEnabled(self.bonus_limit > 0)

    def _toggle_bonus(self):
        self._refresh_loyalty()
        if not self.bonus_limit:
            return
        self.bonus_spent = self.bonus_limit - self.bonus_spent  # второе нажатие — отменить
        self._update_cart()

    def _sell(self, payment: str):
        lines = self.cart_lines()
        short = self.db.shortages(lines)
        if short and not _confirm(self, "Продажа", "Не хватает на складе:\n• " + "\n• ".join(short)
                                  + "\n\nПроверьте количество в корзине. Если на самом деле товар есть — значит, "
                                  "не внесли поставку, остаток уйдёт в минус.\n\nВсё равно продать?"):
            return
        now = datetime.now()
        loyalty = self.db.loyalty()
        phone = self.client_phone
        eligible = self._eligible_total()
        bonus_spent = min(self.bonus_spent, self.bonus_limit)
        rate = loyalty.rate(phone, now)
        try:
            sale_id = self.db.add_sale(lines, payment, self.user_id, self.main.sale_shift_id(), now,
                                       discount=self.adjust, adjust_note=self.adjust_note,
                                       client_phone=phone, bonus_spent=bonus_spent, loyalty_rate=rate)
        except UserError as e:
            QMessageBox.warning(self, "Продажа", str(e))
            return
        if bonus_spent:
            loyalty.spend(phone, bonus_spent, now=now, source=f"Продажа №{sale_id}",
                          author=self.main.user.name if self.main.user else "")
        points = loyalty.accrue(phone, max(0, eligible - bonus_spent), now=now,
                                source=f"Продажа №{sale_id}",
                                author=self.main.user.name if self.main.user else "")
        if points:
            self.db.set_sale_bonus(sale_id, points, rate)
        total = sum(line.amount for line in lines) - self.adjust - bonus_spent
        adjust = ("скидка" if self.adjust > 0 else "наценка") + f" {money(abs(self.adjust))} — {self.adjust_note}"
        self.main.audit("Продажа", f"№{sale_id}: {money(total)}, {PAYMENTS[payment]} — "
                        + ", ".join(f"{x.title} × {qty_text(x.qty)}" for x in lines)
                        + (f"; {adjust}" if self.adjust else "")
                        + (f"; бонусами {bonus_spent} ₽" if bonus_spent else "")
                        + (f"; начислено {points} баллов" if points else ""))
        self._clear_cart()
        self._refresh_chips()
        self._refresh_catalog()
        self._refresh_today()
        self.search_edit.setFocus()

    def _refresh_today(self):
        sales = self.db.sales_between(*day_range(date.today(), date.today()))
        self.today_table.setRowCount(len(sales))
        total = count = 0
        for i, s in enumerate(sales):
            extra = f" ({s.adjust_text})" if s.discount else ""
            cells = [f"{s.at:%H:%M}", s.what + extra, money(s.total), PAYMENTS.get(s.payment, s.payment),
                     s.user_name or "бот"]
            for col, text in enumerate(cells):
                item = _item(text, s.id, align_right=col == 2)
                if s.cancelled_at:
                    font = item.font()
                    font.setStrikeOut(True)
                    item.setFont(font)
                    item.setForeground(QColor(C.gray))
                    item.setToolTip(f"Отменена {s.cancelled_at:%H:%M}: {s.cancel_reason or 'без причины'}")
                elif col == 1 or s.note:  # «Что» обрезается — полностью во всплывающей подсказке
                    item.setToolTip("\n".join(x for x in (cells[1] if col == 1 else "", s.note) if x))
                self.today_table.setItem(i, col, item)
            if not s.cancelled_at:
                total += s.total
                count += 1
        self.today_total.setText(f"<b>Продажи за сегодня:</b> {count} на <b>{money(total)}</b>")

    def _cancel_sale(self):
        row = self.today_table.currentRow()
        if row < 0:
            QMessageBox.information(self, "Отменить продажу", "Выберите продажу в списке «Продажи за сегодня».")
            return
        sale_id = self.today_table.item(row, 0).data(Qt.UserRole)
        reason, ok = QInputDialog.getText(self, "Отменить продажу",
                                          f"Продажа: {self.today_table.item(row, 1).text()} — "
                                          f"{self.today_table.item(row, 2).text()}\n\nПричина (возврат, ошиблись…):")
        if not ok:
            return
        try:
            self.db.cancel_sale(sale_id, reason, self.user_id, datetime.now())
        except UserError as e:
            QMessageBox.warning(self, "Отменить продажу", str(e))
            return
        self.main.audit("Продажа отменена", f"№{sale_id}: {reason.strip() or 'без причины'}")
        self._refresh_today()
        self._refresh_catalog()

    # ----- остатки -----

    def _stock_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        filters = QHBoxLayout()
        self.stock_search = ScanEdit()
        self.stock_search.setPlaceholderText("🔍 Поиск товара…")
        self.stock_search.setClearButtonEnabled(True)
        self._stock_timer = QTimer(self, singleShot=True, interval=200)  # фильтруем, когда допечатали
        self._stock_timer.timeout.connect(self._fill_stock)
        self.stock_search.textChanged.connect(self._stock_timer.start)
        filters.addWidget(self.stock_search, 1)
        self.category_filter = QComboBox()
        self.category_filter.addItem("Все разделы", "")
        for c in CATEGORIES:
            self.category_filter.addItem(c, c)
        self.category_filter.currentIndexChanged.connect(self._fill_stock)
        self._fresh_limit = 5
        filters.addWidget(self.category_filter)
        self.low_only = QCheckBox("Только заканчивается")
        self.low_only.toggled.connect(self._fill_stock)
        filters.addWidget(self.low_only)
        self.stale_only = QCheckBox("🥀 Залежались")
        self.stale_only.setToolTip("Цветы и зелень, которые лежат дольше, чем задано в настройках (по умолчанию "
                                   "5 дней), — пора в букеты или в уценку")
        self.stale_only.toggled.connect(self._fill_stock)
        filters.addWidget(self.stale_only)
        layout.addLayout(filters)
        self.stock_table = DataTable(["Товар", "Раздел", "Остаток", "Цена", "Себестоимость", "Мало, если ≤", "Лежит"])
        self._stock_products: list[Product] = []
        self._stock_ages: dict[int, tuple[int, float]] = {}
        self.stock_table.itemDoubleClicked.connect(self._stock_double_clicked)
        layout.addWidget(self.stock_table, 1)
        buttons_box = flow_policy(QWidget())
        buttons = FlowLayout(buttons_box)
        self.add_product_btn = QPushButton("➕ Товар")
        self.add_product_btn.clicked.connect(lambda: self._edit_product(new=True))
        self.edit_product_btn = QPushButton("✏️ Изменить")
        self.edit_product_btn.clicked.connect(self._edit_product)
        writeoff_btn = QPushButton("🗑 Списать")
        writeoff_btn.setToolTip("Завяло, сломалось, брак — спишется со склада и попадёт в сдачу смены")
        writeoff_btn.clicked.connect(self._write_off)
        self.count_btn = QPushButton("🔢 Инвентаризация")
        self.count_btn.setToolTip("Пересчитали — ввести, сколько на самом деле")
        self.count_btn.clicked.connect(self._count)
        history_btn = QPushButton("📜 История")
        history_btn.clicked.connect(self._history)
        self.archive_btn = QPushButton("📁 В архив")
        self.archive_btn.setToolTip("Больше не возим — скрыть из списков (история останется)")
        self.archive_btn.clicked.connect(self._archive_product)
        reorder_btn = QPushButton("🛒 Что заказать")
        reorder_btn.setToolTip("Что заканчивается и сколько заказать — по расходу за две недели")
        reorder_btn.clicked.connect(self._reorder)
        self.inventory_btn = QPushButton("📋 Инвентаризация списком")
        self.inventory_btn.setToolTip("Пересчитали склад — вписать всё сразу, видна недостача")
        self.inventory_btn.clicked.connect(self._inventory)
        labels_btn = QPushButton("🏷 Этикетки")
        labels_btn.setToolTip("Напечатать этикетки со штрихкодами (свои или заводские) — потом продавать сканером")
        labels_btn.clicked.connect(lambda: self._labels("product", self._selected_product_id()))
        self.import_btn = QPushButton("📥 Загрузить из таблицы")
        self.import_btn.setToolTip("Excel (.xlsx) или CSV: шаблон программы или выгрузка из Hoog")
        self.import_btn.clicked.connect(self._import)
        # кнопки переносятся: в один ряд десять кнопок растягивали окно шире экрана
        for b in (self.add_product_btn, self.edit_product_btn, writeoff_btn, self.count_btn, history_btn,
                  self.archive_btn, reorder_btn, labels_btn, self.inventory_btn, self.import_btn):
            b.setMinimumHeight(30)
            buttons.addWidget(b)
        layout.addWidget(buttons_box)
        self.stock_summary = QLabel()
        self.stock_summary.setWordWrap(True)
        layout.addWidget(self.stock_summary)
        return page

    def _stock_double_clicked(self, _cell):
        if self.admin:
            self._edit_product()
        else:
            self._history()

    def _refresh_stock(self):
        """Перечитать склад из базы (после поставки, продажи…) и показать с текущими фильтрами."""
        self._stock_products = self.db.products()
        self._fresh_limit = fresh_days()
        self._stock_ages = self.db.stock_ages(datetime.now(), self._fresh_limit)
        low = sum(p.low for p in self._stock_products)
        stale = sum(1 for _, old in self._stock_ages.values() if old > 0)
        text = f"Заканчивается: <b style='color:{C.red if low else C.green}'>{low}</b>"
        if stale:
            text += f" · 🥀 залежались: <b style='color:{C.orange}'>{stale}</b>"
        if self.admin:
            text += f" · на складе на <b>{money(self.db.stock_value())}</b> (по себестоимости)"
        self.stock_summary.setText(text)
        self._fill_stock()

    def _fill_stock(self):
        """Фильтр по уже загруженному списку — без базы, сразу."""
        self._stock_timer.stop()
        query = self.stock_search.text().strip().lower()
        category = self.category_filter.currentData()
        low_only, stale_only = self.low_only.isChecked(), self.stale_only.isChecked()
        admin, ages, limit = self.admin, self._stock_ages, getattr(self, "_fresh_limit", 5)
        rows = []
        for p in self._stock_products:
            age, old = ages.get(p.id, (None, 0))
            if (query and query not in p.name.lower() and query not in p.barcode) or \
                    (category and p.category != category) or (low_only and not p.low) or (stale_only and not old):
                continue
            cells = [p.name, p.category, f"{qty_text(p.stock)} {p.unit}", money(p.price),
                     money(round(p.avg_cost)) if admin and p.avg_cost else "—",
                     f"{qty_text(p.min_stock)} {p.unit}" if p.min_stock else "",
                     "" if age is None or p.stock <= 0 else ("сегодня" if age == 0 else f"{age} дн.")
                     + (" 🥀" if old else "")]
            colors, tips = {}, {}
            if old:
                colors[6] = C.orange
                tips[6] = (f"Дольше {limit} дн. лежит {qty_text(old)} {p.unit} — пора в букеты или в уценку"
                           if old < p.stock else f"Всё лежит дольше {limit} дн. — пора в букеты или в уценку")
            if admin and not p.avg_cost:
                tips[4] = "Поставок с закупочной ценой не было — себестоимость неизвестна"
            if p.low:
                colors[2] = C.red
                tips[2] = ("Отрицательный остаток — значит, поставку не внесли" if p.stock < 0
                           else "Заканчивается — пора заказать")
            rows.append(Row(cells, p.id, colors, tips))
        self.stock_table.set_rows(rows, select=self._selected_product_id())

    def _selected_product_id(self) -> int | None:
        row = self.stock_table.currentRow()
        return self.stock_table.item(row, 0).data(Qt.UserRole) if row >= 0 and self.stock_table.item(row, 0) else None

    def _selected_product(self) -> Product | None:
        pid = self._selected_product_id()
        if pid is None:
            QMessageBox.information(self, "Остатки", "Выберите товар в списке.")
            return None
        return self.db.get_product(pid)

    def _edit_product(self, new: bool = False):
        p = Product(0, "") if new else self._selected_product()
        if p is None:
            return
        if ProductDialog(self, p).exec() == QDialog.Accepted:
            self.main.audit("Товар " + ("добавлен" if new else "изменён"), f"{p.name}, {money(p.price)}")
            self._refresh_stock()

    def _write_off(self):
        p = self._selected_product()
        if p is None:
            return
        dialog = WriteOffDialog(self, p)
        if dialog.exec() != QDialog.Accepted:
            return
        qty, reason = dialog.qty_box.value(), dialog.reason_box.currentText()
        if qty > max(p.stock, 0) and not _confirm(
                self, "Списание", f"На складе по программе {qty_text(p.stock)} {p.unit}, а списываете "
                f"{qty_text(qty)} {p.unit}. Остаток уйдёт в минус.\n\nТочно списать?"):
            return
        try:
            self.db.write_off(p.id, qty, reason, self.user_id, self.main.sale_shift_id(), datetime.now())
        except UserError as e:
            QMessageBox.warning(self, "Списание", str(e))
            return
        self.main.audit("Списание", f"{p.name} × {qty_text(qty)} {p.unit} — {reason}, "
                        f"{money(round(qty * p.avg_cost))}")
        self._refresh_stock()

    def _count(self):
        if scan_required("inventory"):  # пересчёт только сканером — в окне инвентаризации
            self._inventory()
            return
        p = self._selected_product()
        if p is None:
            return
        actual, ok = QInputDialog.getDouble(self, "Инвентаризация",
                                            f"{p.name}\nПо программе: {qty_text(p.stock)} {p.unit}\n\n"
                                            "Сколько на самом деле:", max(p.stock, 0), 0, 1_000_000, 2)
        if not ok:
            return
        diff = self.db.count_stock(p.id, actual, self.user_id, datetime.now())
        if diff:
            self.main.audit("Инвентаризация", f"{p.name}: {qty_text(p.stock)} → {qty_text(actual)} {p.unit}")
        self._refresh_stock()

    def _history(self):
        p = self._selected_product()
        if p is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"История — {p.name}")
        dialog.resize(560, 440)
        layout = QVBoxLayout(dialog)
        table = _table(["Когда", "Что", "Сколько", "Причина"], stretch=3)
        moves = self.db.stock_moves_of(p.id)
        table.setRowCount(len(moves))
        for i, (at, kind, qty, reason) in enumerate(moves):
            for col, text in enumerate((f"{at:%d.%m %H:%M}", MOVE_KINDS.get(kind, kind),
                                        ("+" if qty > 0 else "") + qty_text(qty), reason)):
                item = _item(text, align_right=col == 2)
                if col == 2:
                    item.setForeground(QColor(C.green if qty > 0 else C.red))
                table.setItem(i, col, item)
        layout.addWidget(table)
        layout.addWidget(QLabel(f"Сейчас на складе: <b>{qty_text(p.stock)} {p.unit}</b>"))
        dialog.exec()

    def _archive_product(self):
        p = self._selected_product()
        if p is None:
            return
        if QMessageBox.question(self, "В архив", f"Убрать «{p.name}» из списков? История продаж останется.",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        p.active = False
        self.db.save_product(p)
        self.main.audit("Товар в архиве", p.name)
        self._refresh_stock()

    def _import(self, path: str = ""):
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, "Таблица с товарами", "",
                                                  "Таблицы (*.xlsx *.xlsm *.csv);;Все файлы (*)")
        if not path:
            return
        try:
            rows, problems = stock_import.parse(self.db, stock_import.read_table(path))
        except UserError as e:
            QMessageBox.warning(self, "Загрузка из таблицы", str(e))
            return
        if ImportDialog(self, rows, problems, os.path.basename(path)).exec() != QDialog.Accepted:
            return
        try:
            added, updated = stock_import.apply(self.db, rows, self.user_id, datetime.now())
        except UserError as e:
            QMessageBox.warning(self, "Загрузка из таблицы", str(e))
            return
        self.main.audit("Товары загружены из таблицы", f"{os.path.basename(path)}: добавлено {added}, "
                        f"обновлено {updated}")
        QMessageBox.information(self, "Загрузка из таблицы", f"Готово: добавлено {added}, обновлено {updated}.")
        self._refresh_stock()

    def _labels(self, kind: str = "product", ident: int | None = None):
        dialog = LabelsDialog(self, self.db, kind, ident)
        dialog.exec()
        if dialog.created:
            self.main.audit("Свои штрихкоды созданы", f"для {dialog.created} товаров / букетов")
            self.refresh()

    def _reorder(self):
        ReorderDialog(self, self.db.reorder(datetime.now())).exec()

    def _inventory(self):
        dialog = InventoryDialog(self, self.db.products(), scan_only=scan_required("inventory"))
        if dialog.exec() != QDialog.Accepted:
            return
        actual = dialog.actual()
        if not actual:
            return
        changed, diff = self.db.count_many(actual, self.user_id, datetime.now())
        self.main.audit("Инвентаризация списком", f"поправлено товаров: {changed}, разница {money(round(diff))}")
        QMessageBox.information(self, "Инвентаризация", f"Готово. Поправлено товаров: {changed}.\n"
                                + ("Недостача" if diff < 0 else "Излишек") + f" на {money(abs(round(diff)))} "
                                "(по себестоимости)." if changed else "Всё сошлось — ничего не поправлено.")
        self._refresh_stock()

    # ----- поставки -----

    def _supplies_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        top = QHBoxLayout()
        add = QPushButton("➕ Новая поставка")
        add.setMinimumHeight(32)
        add.clicked.connect(self._add_supply)
        top.addWidget(add)
        top.addStretch(1)
        self.supplies_summary = QLabel()
        self.supplies_summary.setWordWrap(True)
        top.addWidget(self.supplies_summary)
        layout.addLayout(top)
        self.supplies_table = DataTable(["Когда", "Поставщик", "Что привезли", "Сумма", "Принял(а)"], stretch=2,
                                        right_from=3, wrap=True)
        self.supplies_table.itemDoubleClicked.connect(self._supply_details)
        layout.addWidget(_gray("Двойной щелчок по поставке — весь список, что привезли."))
        layout.addWidget(self.supplies_table, 1)
        return page

    def _refresh_supplies(self):
        supplies = self.db.supplies()
        self._supplies = {sp.id: sp for sp in supplies}
        rows = []
        for sp in supplies:
            shown = ", ".join(f"{name} × {qty_text(qty)}" for name, qty, _ in sp.lines[:SUPPLY_PREVIEW])
            more = len(sp.lines) - SUPPLY_PREVIEW
            what = shown + (f"… и ещё {qty_text(more)} поз." if more > 0 else "")  # тысячи строк в клетке вешали окно
            rows.append(Row([f"{sp.at:%d.%m.%Y %H:%M}", sp.supplier or "—", what + (f"\n{sp.note}" if sp.note else ""),
                             money(sp.total), sp.user_name], sp.id))
        self.supplies_table.set_rows(rows)
        month = date.today().replace(day=1)
        self.supplies_summary.setText(f"Поставок за {MONTHS[month.month - 1]}: "
                                      f"<b>{money(self.db.supplies_total(*day_range(month, date.today())))}</b>")

    def _supply_details(self, cell):
        sp = self._supplies.get(cell.data(Qt.UserRole))
        if sp is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Поставка №{sp.id} — {sp.supplier or 'без поставщика'}")
        fit_to_screen(dialog, 640, 560)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(f"{sp.at:%d.%m.%Y %H:%M} · позиций: <b>{len(sp.lines)}</b> · на "
                                f"<b>{money(sp.total)}</b>" + (f"<br>{html.escape(sp.note)}" if sp.note else "")))
        table = DataTable(["Товар", "Сколько", "Цена закупки", "Сумма"], stretch=0, right_from=1)
        table.set_rows([Row([name, qty_text(qty), money(round(cost)) if cost else "—",
                             money(round(qty * cost)) if cost else "—"]) for name, qty, cost in sp.lines])
        layout.addWidget(table, 1)
        close = QPushButton("Закрыть")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close, 0, Qt.AlignRight)
        dialog.exec()

    def _add_supply(self):
        if not self.db.products() and not self.admin:
            QMessageBox.information(self, "Поставка", "Товаров в программе ещё нет — их заводит администратор "
                                    "(«📦 Остатки» → «➕ Товар» или прямо в окне поставки).")
            return
        dialog = SupplyDialog(self, self.db, self.user_id, admin=self.admin)
        accepted = dialog.exec() == QDialog.Accepted
        for name in getattr(dialog, "created", []):
            self.main.audit("Товар добавлен", f"{name} (при приёмке поставки)")
        if accepted:
            s = self.db.supplies(1)[0]
            self.main.audit("Поставка", f"№{s.id} от {s.supplier or '—'} на {money(s.total)}")
            self._refresh_supplies()
            self._check_price_rises(s.id)

    def _check_price_rises(self, supply_id: int):
        """Подорожало — администратору предложить новые цены; сотрудник цены не меняет — сказать администраторам."""
        markup = price_markup()
        rises = self.db.price_rises(supply_id, markup)
        if not rises:
            return
        if not self.admin:
            telegram = getattr(self.main, "telegram", None)
            if telegram is not None:
                telegram.queue("📈 Подорожало в поставке, цена продажи прежняя:\n" + "\n".join(
                    f"• {r.product.name}: закупка {money(round(r.old_cost))} → {money(round(r.new_cost))}, "
                    f"цена {money(r.product.price)} — предлагаю {money(r.suggested)}" for r in rises)
                    + "\nПоменять: «📦 Склад» → «Остатки» → «✏️ Изменить».", key=f"price_rise:{supply_id}")
            return
        dialog = PriceRiseDialog(self, self.db, rises, markup)
        if dialog.exec() == QDialog.Accepted and dialog.changed:
            self.main.audit("Цены после подорожания", ", ".join(f"{n}: {money(a)} → {money(b)}"
                                                                for n, a, b in dialog.changed))
            QMessageBox.information(self, "Цены", f"Новые цены поставлены ({len(dialog.changed)}). Не забудьте "
                                    "перепечатать этикетки: «🏷 Этикетки».")
            self._fresh.clear()

    # ----- техкарты -----

    def _recipes_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(_gray("«＋ Собрать букет» — выбираете цветы и упаковку, себестоимость и цена считаются сами "
                               "(цену можно поправить). Цветы списываются со склада сразу, букет встаёт в учёт и на "
                               "витрину, штрихкод печатается сразу. «🔧 Разобрать» — цветы возвращаются на склад."))
        self.recipes_table = DataTable(["Букет", "Состав", "Цена", "На витрине", "Себестоимость", "Наценка"], stretch=1,
                                       wrap=True)
        self.recipes_table.itemDoubleClicked.connect(self._recipe_double_clicked)
        layout.addWidget(self.recipes_table, 1)
        actions_box, admin_box = flow_policy(QWidget()), flow_policy(QWidget())
        buttons = FlowLayout(actions_box)
        self.new_bouquet_btn = QPushButton("＋ Собрать букет")
        primary(self.new_bouquet_btn)
        self.new_bouquet_btn.setToolTip("Собрать из цветов и упаковки: себестоимость и цена посчитаются сами")
        self.new_bouquet_btn.clicked.connect(self._new_bouquet)
        assemble_btn = QPushButton("💐 Ещё такой же")
        assemble_btn.clicked.connect(self._assemble)
        disassemble_btn = QPushButton("🔧 Разобрать")
        disassemble_btn.setToolTip("Компоненты вернутся на склад, испорченное — в списание")
        disassemble_btn.clicked.connect(self._disassemble)
        writeoff_btn = QPushButton("🗑 Списать с витрины")
        writeoff_btn.setToolTip("Готовый букет завял или сломался — списать целиком")
        writeoff_btn.clicked.connect(self._write_off_ready)
        recipe_labels = QPushButton("🏷 Штрихкод")
        recipe_labels.setToolTip("Этикетка со штрихкодом на собранный букет — продать сканером")
        recipe_labels.clicked.connect(lambda: self._labels("recipe", self._selected_recipe_id()))
        history_btn = QPushButton("📜 История")
        history_btn.clicked.connect(self._recipe_history)
        for b in (self.new_bouquet_btn, assemble_btn, disassemble_btn, writeoff_btn, recipe_labels, history_btn):
            b.setMinimumHeight(32)
            buttons.addWidget(b)
        self.promo_btn = QPushButton("🏷 Уценить")
        self.promo_btn.setToolTip("Собранный букет стоит не первый день — скидка, и она сразу видна в ботах")
        self.promo_btn.clicked.connect(self._promo)
        self.edit_recipe_btn = QPushButton("✏️ Изменить букет")
        self.edit_recipe_btn.clicked.connect(self._edit_recipe)
        self.archive_recipe_btn = QPushButton("📁 В архив")
        self.archive_recipe_btn.clicked.connect(self._archive_recipe)
        admin = FlowLayout(admin_box, align_right=True)
        for b in (self.promo_btn, self.edit_recipe_btn, self.archive_recipe_btn):
            b.setMinimumHeight(32)
            admin.addWidget(b)
        row = QHBoxLayout()
        row.addWidget(actions_box, 3)
        row.addWidget(admin_box, 2)
        layout.addLayout(row)
        return page

    def _recipe_double_clicked(self, _cell):
        if self.admin:
            self._edit_recipe()

    def _refresh_recipes(self):
        selected = self._selected_recipe_id()
        recipes = self.db.recipes()
        used = {pid for r in recipes for pid, _ in r.items}  # один запрос на все техкарты, а не на каждую
        names = {p.id: p for p in self.db.products(active_only=False, ids=used)}
        order = {c: i for i, c in enumerate(CATEGORIES)}
        since, today = self.db.ready_since(), date.today()
        rows = []
        for r in recipes:
            cost = sum(q * names[pid].avg_cost for pid, q in r.items if pid in names)
            margin = 100 * (r.price - cost) / r.price if r.price else 0
            groups: dict[str, list[str]] = {}
            for pid, q in r.items:
                p = names.get(pid)
                if p is not None:
                    unit = f" {p.unit}" if p.unit != "шт" else ""
                    groups.setdefault(p.category, []).append(f"{p.name} × {qty_text(q)}{unit}")
            parts = "\n".join(f"{g}: {', '.join(items)}"
                               for g, items in sorted(groups.items(), key=lambda g: order.get(g[0], len(order))))
            reserved = self.db.reserved_of(r.id)
            days = (today - since[r.id].date()).days if r.ready > 0 and r.id in since else None
            stands = "" if days is None else ", собран сегодня" if days == 0 else ", со вчера" if days == 1 \
                else f", стоит {days} дн."
            ready = qty_text(r.ready) + stands + (f" (заказано в боте: {reserved})" if reserved else "") \
                if r.ready else "—"
            price = f"{money(r.price)}\n🔥 {money(r.sell_price)}" if r.sell_price != r.price else money(r.price)
            cells = [r.title + ("" if r.in_bot else "\n(не в боте)"), parts, price, ready,
                     money(round(cost)) if self.admin else "—", f"{margin:.0f} %" if self.admin else "—"]
            colors = {}
            if r.sell_price != r.price:
                colors[2] = C.pink
            if r.ready:
                colors[3] = C.green if not days else C.orange
            if self.admin:
                colors[5] = C.green if margin >= 50 else C.orange if margin >= 30 else C.red
            rows.append(Row(cells, r.id, colors))
        self.recipes_table.set_rows(rows, select=selected)

    def _promo(self):
        r = self._selected_recipe()
        if r is None:
            return
        if r.ready <= 0 and not r.promo_price:
            QMessageBox.information(self, "Уценить", "Уценить можно только собранные букеты — этого на витрине нет. "
                                    "Соберите: «💐 Собрать на витрину».")
            return
        dialog = PromoDialog(self, r, self.db.ready_since().get(r.id))
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            self.db.set_promo(r.id, dialog.new_price)
        except UserError as e:
            QMessageBox.warning(self, "Уценить", str(e))
            return
        self.main.audit("Уценка букета" if dialog.new_price else "Уценка снята",
                        f"{r.title}: {money(r.price)}" + (f" → {money(dialog.new_price)}" if dialog.new_price else ""))
        self._refresh_recipes()

    def _selected_recipe_id(self) -> int | None:
        row = self.recipes_table.currentRow()
        item = self.recipes_table.item(row, 0) if row >= 0 else None
        return item.data(Qt.UserRole) if item else None

    def _selected_recipe(self) -> Recipe | None:
        rid = self._selected_recipe_id()
        if rid is None:
            QMessageBox.information(self, "Сборка букетов", "Выберите букет в списке.")
            return None
        return self.db.get_recipe(rid)

    def _new_bouquet(self):
        """Собрать букет на лету: состав → авто-цена → в учёт и на витрину → этикетка со штрихкодом."""
        if not self.db.products():
            QMessageBox.information(self, "Сборка букета", "Сначала заведите цветы и упаковку во вкладке «📦 Остатки».")
            return
        dialog = NewBouquetDialog(self, self.db)  # нехватку и «слишком много» проверяет сам диалог до записи
        if dialog.exec() != QDialog.Accepted or dialog.recipe is None:
            return
        r = dialog.recipe
        qty, now, shift_id = dialog.qty_box.value(), datetime.now(), self.main.sale_shift_id()
        try:
            self.db.assemble(r.id, qty, self.user_id, shift_id, now)
        except UserError as e:
            QMessageBox.warning(self, "Собрать букет", str(e))
            return
        self.main.audit("Букет собран на лету", f"{r.title} × {qty} по {money(r.price)}")
        self._showcase_changed()
        if dialog.print_label.isChecked():
            LabelsDialog(self, self.db, "recipe", r.id).exec()

    def _edit_recipe(self, new: bool = False):
        if new and not self.db.products():
            QMessageBox.information(self, "Техкарта", "Сначала заведите цветы и упаковку во вкладке «📦 Остатки».")
            return
        r = Recipe(0, "") if new else self._selected_recipe()
        if r is None:
            return
        if RecipeDialog(self, self.db, r).exec() == QDialog.Accepted:
            self.main.audit("Техкарта " + ("добавлена" if new else "изменена"), f"{r.title}, {money(r.price)}")
            self._refresh_recipes()

    def _archive_recipe(self):
        r = self._selected_recipe()
        if r is None:
            return
        if QMessageBox.question(self, "В архив", f"Убрать букет «{r.title}» из списка?",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self.db.archive_recipe(r.id)
            self.main.audit("Техкарта в архиве", r.title)
            self._refresh_recipes()

    def _assemble(self):
        r = self._selected_recipe()
        if r is None:
            return
        dialog = AssembleDialog(self, self.db, r)
        if dialog.exec() != QDialog.Accepted:
            return
        qty = dialog.qty_box.value()
        short = dialog.short_list
        if short and not _confirm(self, "Собрать", "По программе не хватает:\n• " + "\n• ".join(short)
                                  + "\n\nЕсли на самом деле есть — значит, не внесли поставку, остаток уйдёт "
                                  "в минус. Собрать всё равно?"):
            return
        try:
            self.db.assemble(r.id, qty, self.user_id, self.main.sale_shift_id(), datetime.now())
        except UserError as e:
            QMessageBox.warning(self, "Собрать", str(e))
            return
        self.main.audit("Букет собран на витрину", f"{r.title} × {qty}")
        self._showcase_changed()

    def _write_off_ready(self):
        r = self._selected_recipe()
        if r is None:
            return
        if r.ready <= 0:
            QMessageBox.information(self, "Списать с витрины", f"Собранных «{r.title}» на витрине нет.")
            return
        dialog = ReadyWriteOffDialog(self, r)
        if dialog.exec() != QDialog.Accepted:
            return
        qty, reason = dialog.qty_box.value(), dialog.reason_box.currentText()
        try:
            self.db.write_off_ready(r.id, qty, reason, self.user_id, self.main.sale_shift_id(), datetime.now())
        except UserError as e:
            QMessageBox.warning(self, "Списать с витрины", str(e))
            return
        self.main.audit("Букет списан с витрины", f"{r.title} × {qty} — {reason}")
        self._showcase_changed()

    def _disassemble(self):
        r = self._selected_recipe()
        if r is None:
            return
        if r.ready <= 0:
            QMessageBox.information(self, "Разобрать", f"Собранных «{r.title}» на витрине нет.")
            return
        dialog = DisassembleDialog(self, self.db, r)
        if dialog.exec() != QDialog.Accepted:
            return
        qty, now, shift_id = dialog.qty_box.value(), datetime.now(), self.main.sale_shift_id()
        try:
            self.db.disassemble(r.id, qty, dialog.broken(), dialog.reason_box.currentText(), self.user_id, shift_id, now)
            target = dialog.target()
            if target:
                self.db.assemble(target[0], target[1], self.user_id, shift_id, now)
        except UserError as e:
            QMessageBox.warning(self, "Разобрать", str(e))
            self._showcase_changed()
            return
        broken = ", ".join(f"{self.db.get_product(pid).name} × {qty_text(q)}" for pid, q in dialog.broken().items() if q)
        then = (f" → пересобрали в «{self.db.get_recipe(target[0]).title}» × {target[1]}" if target
                else " → на склад")
        self.main.audit("Букет разобран", f"{r.title} × {qty}{then}" + (f"; выкинули: {broken}" if broken else ""))
        self._showcase_changed()

    def _recipe_history(self):
        r = self._selected_recipe()
        if r is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Витрина — {r.title}")
        dialog.resize(560, 420)
        layout = QVBoxLayout(dialog)
        table = _table(["Когда", "Что", "Сколько", "Причина"], stretch=3)
        moves = self.db.ready_moves_of(r.id)
        table.setRowCount(len(moves))
        for i, (at, kind, qty, reason) in enumerate(moves):
            for col, text in enumerate((f"{at:%d.%m %H:%M}", MOVE_KINDS.get(kind, kind),
                                        ("+" if qty > 0 else "") + qty_text(qty), reason)):
                item = _item(text, align_right=col == 2)
                if col == 2:
                    item.setForeground(QColor(C.green if qty > 0 else C.red))
                table.setItem(i, col, item)
        layout.addWidget(table)
        layout.addWidget(QLabel(f"Сейчас на витрине: <b>{qty_text(r.ready)}</b>"))
        dialog.exec()

    def _showcase_changed(self):
        """Собрали / продали / разобрали — обновить здесь и витрину в «🛍 Клиенты» (боты читают базу сами)."""
        self._refresh_recipes()
        center = getattr(self.main, "client_center", None)
        if center is not None and center.isVisible():
            center.refresh_showcase()

    # ----- аналитика -----

    def _analytics_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        top = QHBoxLayout()
        top.addWidget(QLabel("Период:"))
        self.period_box = QComboBox()
        self.period_box.addItems(PERIODS)
        self.period_box.setCurrentText("7 дней")
        self.period_box.currentIndexChanged.connect(self._refresh_analytics)
        top.addWidget(self.period_box)
        self.period_label = QLabel()
        self.period_label.setWordWrap(True)
        self.period_label.setStyleSheet(f"color: {C.gray}")
        top.addWidget(self.period_label)
        top.addStretch(1)
        layout.addLayout(top)
        cards_box = flow_policy(QWidget())
        cards = FlowLayout(cards_box, spacing=8)
        self.cards = {}
        for key, title in (("revenue", "Выручка"), ("count", "Продаж"), ("average", "Средний чек"),
                           ("profit", "Валовая прибыль"), ("margin", "Маржа"), ("writeoff", "Списано")):
            self.cards[key] = Card(title)
            cards.addWidget(self.cards[key])
        layout.addWidget(cards_box)
        layout.addWidget(QLabel("<b>Выручка по дням</b>"))
        self.chart = BarChart()
        layout.addWidget(self.chart)
        more = QTabWidget()
        page_top = QWidget()
        tables = QHBoxLayout(page_top)
        self.top_table = _table(["Топ продаж", "Сколько", "Выручка"])
        self.people_table = _table(["Сотрудник", "Продаж", "Выручка"])
        self.money_table = _table(["Оплата / списание", "Сумма"])
        for table in (self.top_table, self.people_table, self.money_table):
            tables.addWidget(table)
        more.addTab(page_top, "🏆 Топ и оплаты")
        page_time = QWidget()
        times = QHBoxLayout(page_time)
        hours_box, days_box = QVBoxLayout(), QVBoxLayout()
        hours_box.addWidget(QLabel("<b>По часам</b> — когда собирать витрину"))
        self.hours_chart = BarChart()
        hours_box.addWidget(self.hours_chart, 1)
        days_box.addWidget(QLabel("<b>По дням недели</b> — где ставить вторую смену"))
        self.days_chart = BarChart()
        days_box.addWidget(self.days_chart, 1)
        times.addLayout(hours_box, 3)
        times.addLayout(days_box, 2)
        more.addTab(page_time, "⏰ Когда продают")
        page_stale = QWidget()
        stale = QHBoxLayout(page_stale)
        self.stale_table = _table(["Лежит без продаж 2 недели", "Остаток", "На сумму", "Уходил"])
        self.writeoff_table = _table(["Чаще всего списывают", "Сколько", "На сумму"])
        stale.addWidget(self.stale_table, 3)
        stale.addWidget(self.writeoff_table, 2)
        more.addTab(page_stale, "💤 Залёживается и списания")
        layout.addWidget(more, 1)
        self.stock_line = QLabel()
        self.stock_line.setWordWrap(True)
        layout.addWidget(self.stock_line)
        return page

    def _refresh_analytics(self):
        today = date.today()
        first, last = period_range(self.period_box.currentText(), today)
        before = previous_range(first, last)
        now, then = self.db.sales_report(*day_range(first, last)), self.db.sales_report(*day_range(*before))
        writeoffs = self.db.writeoffs_between(*day_range(first, last))
        writeoffs_before = sum(self.db.writeoffs_between(*day_range(*before)).values())
        self.period_label.setText(f"{first:%d.%m.%Y}" + (f" — {last:%d.%m.%Y}" if last != first else "")
                                  + f" · сравнение с {before[0]:%d.%m} — {before[1]:%d.%m}")
        self.cards["revenue"].set(money(now.revenue), delta_text(now.revenue, then.revenue))
        self.cards["count"].set(str(now.count), delta_text(now.count, then.count))
        self.cards["average"].set(money(now.average), delta_text(now.average, then.average))
        self.cards["profit"].set(money(now.profit), delta_text(now.profit, then.profit))
        margin_delta = now.margin - then.margin
        self.cards["margin"].set(f"{now.margin:.0f} %", (
            (f"{'▲' if margin_delta > 0 else '▼'} {abs(margin_delta):.0f} п.п. к прошлому периоду",
             C.green if margin_delta > 0 else C.red) if then.revenue and abs(margin_delta) >= 0.5
            else ("в прошлом периоде — 0" if not then.revenue else "как в прошлом периоде", C.gray)))
        written = sum(writeoffs.values())
        self.cards["writeoff"].set(money(written), delta_text(written, writeoffs_before, money_like=False))
        days = [(first + timedelta(days=k)) for k in range((last - first).days + 1)]
        self.chart.set_values([(f"{d:%d.%m}", now.by_day.get(d, 0)) for d in days])

        self.top_table.setRowCount(len(now.top))
        for i, (title, qty, amount) in enumerate(now.top):
            for col, text in enumerate((title, qty_text(qty), money(amount))):
                self.top_table.setItem(i, col, _item(text, align_right=col > 0))
        people = sorted(now.by_user.items(), key=lambda x: -x[1][1])
        self.people_table.setRowCount(len(people))
        for i, (who, (n, amount)) in enumerate(people):
            for col, text in enumerate((who, str(n), money(amount))):
                self.people_table.setItem(i, col, _item(text, align_right=col > 0))
        rows = [(PAYMENTS.get(k, k), v) for k, v in sorted(now.by_payment.items(), key=lambda x: -x[1])]
        rows += [(f"🗑 {reason}", amount) for reason, amount in writeoffs.items()]
        rows += [(f"{'％' if key.startswith('Скидка') else '💸'} {key}", amount)
                 for key, amount in sorted(now.adjust_notes.items(), key=lambda x: -x[1])]
        self.money_table.setRowCount(len(rows))
        for i, (title, amount) in enumerate(rows):
            self.money_table.setItem(i, 0, _item(title))
            self.money_table.setItem(i, 1, _item(money(amount), align_right=True))
        hours, weekdays = self.db.sales_by_time(*day_range(first, last))
        busy = [h for h in range(24) if hours[h]]
        span = range(min(busy), max(busy) + 1) if busy else range(8, 22)
        self.hours_chart.set_values([(f"{h}:00", hours[h]) for h in span])
        self.days_chart.set_values([(d, weekdays[i]) for i, d in enumerate(("пн", "вт", "ср", "чт", "пт", "сб", "вс"))])
        stale = self.db.stale(datetime.now())
        self.stale_table.setRowCount(len(stale))
        for i, (p, moved) in enumerate(stale):
            for col, text in enumerate((p.name, f"{qty_text(p.stock)} {p.unit}", money(round(p.stock * p.avg_cost)),
                                        f"{moved:%d.%m}" if moved else "не продавался")):
                self.stale_table.setItem(i, col, _item(text, align_right=col in (1, 2)))
        top_off = self.db.writeoff_top(*day_range(first, last))
        self.writeoff_table.setRowCount(len(top_off))
        for i, (name, qty, amount) in enumerate(top_off):
            for col, text in enumerate((name, qty_text(qty), money(amount))):
                self.writeoff_table.setItem(i, col, _item(text, align_right=col > 0))
        low = [p for p in self.db.products() if p.low]
        self.stock_line.setText(
            f"На складе на <b>{money(self.db.stock_value())}</b> · поставок за период "
            f"<b>{money(self.db.supplies_total(*day_range(first, last)))}</b> · заканчивается: "
            + (f"<span style='color:{C.red}'>{', '.join(p.name for p in low[:8])}"
               f"{' …' if len(low) > 8 else ''}</span>" if low else f"<span style='color:{C.green}'>ничего</span>"))

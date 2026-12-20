"""The annotation editor widget.

We keep the *original* text in `Document.text` (with raw ``\\r\\n`` line
endings, exactly as it appears in the source JSON), because that is what gets
serialised into ``.lexa`` / ``.txt`` output and what the user's MTL pipeline
preprocesses later.

For *display*, ``\\r\\n`` is normalised to ``\\n`` so Qt renders nicely. Qt
cursor positions also count UTF-16 code units (non-BMP characters take two),
while storage offsets are Python code points. We maintain two-way maps between
the two coordinate systems so annotation offsets always refer to the original
(storage) text.
"""

from __future__ import annotations

import logging
from typing import Optional

log = logging.getLogger(__name__)

from PySide6.QtCore import Qt, QEvent, QPoint, QRectF, Signal
from PySide6.QtGui import (
    QAction, QColor, QGuiApplication, QKeySequence, QShortcut, QTextCharFormat,
    QTextBlockFormat, QTextCursor, QFont, QPalette, QPainter, QPainterPath,
)
from PySide6.QtWidgets import QMenu, QTextEdit, QToolTip

from ..core.config import AnnotationMode, UserPreferences, default_ui_font
from ..core.models import Annotation, Document, detect_same_group_conflicts


class _OffsetMap:
    """Bidirectional map between storage offsets and display offsets.

    storage：Python 字串索引（code point），保留原始 \\r\\n。
    display：Qt 游標位置（UTF-16 code unit），\\r\\n 正規化為 \\n。
    BMP 以外的字元（如 emoji、CJK 擴充 B 區罕用字）在 Qt 佔 2 個單位，
    在 Python 只佔 1 個，必須在此換算，否則其後的標註位置會整體偏移。
    """

    def __init__(self, raw: str):
        # Walk through `raw` and build a mapping.
        self.storage_to_display: list[int] = [0] * (len(raw) + 1)
        self.display_to_storage: list[int] = []
        d = 0
        i = 0
        while i < len(raw):
            self.storage_to_display[i] = d
            ch = raw[i]
            if ch == "\r" and i + 1 < len(raw) and raw[i + 1] == "\n":
                # Skip the \r entirely in display.
                self.storage_to_display[i + 1] = d  # \n still maps to current d
                self.display_to_storage.append(i + 1)  # display position d -> storage \n
                d += 1
                i += 2
            elif ord(ch) > 0xFFFF:
                # Qt 以 surrogate pair 表示：佔 display d、d+1 兩個位置。
                # d+1（pair 中間）游標正常不會停留，保守對回同一字元開頭。
                self.display_to_storage.append(i)
                self.display_to_storage.append(i)
                d += 2
                i += 1
            else:
                self.display_to_storage.append(i)
                d += 1
                i += 1
        self.storage_to_display[len(raw)] = d
        self.display_to_storage.append(len(raw))

    def to_display(self, storage_offset: int) -> int:
        if storage_offset <= 0:
            return 0
        if storage_offset >= len(self.storage_to_display):
            return self.storage_to_display[-1]
        return self.storage_to_display[storage_offset]

    def to_storage(self, display_offset: int) -> int:
        if display_offset <= 0:
            return 0
        if display_offset >= len(self.display_to_storage):
            return self.display_to_storage[-1]
        return self.display_to_storage[display_offset]


def _hex_to_qcolor(value: Optional[str], alpha: int = 110) -> Optional[QColor]:
    if not value:
        return None
    c = QColor(value)
    if not c.isValid():
        return None
    c.setAlpha(alpha)
    return c


def _is_dark_palette(widget) -> bool:
    """判斷 widget 目前是否處於深色背景主題。

    優先讀 Qt 6.5+ 的 ``styleHints().colorScheme()``；舊版或回報 Unknown 時
    退回以 ``QPalette.Base`` 亮度判斷（< 128 視為深色）。
    """
    try:
        scheme = QGuiApplication.styleHints().colorScheme()
        if scheme == Qt.ColorScheme.Dark:
            return True
        if scheme == Qt.ColorScheme.Light:
            return False
    except (AttributeError, RuntimeError):
        pass
    return widget.palette().color(QPalette.Base).lightness() < 128


def _text_color_for_bg(bg_color: QColor) -> QColor:
    """根據背景顏色的明度回傳高對比的文字顏色（深色或淺色）。"""
    luminance = (0.299 * bg_color.red() + 0.587 * bg_color.green() + 0.114 * bg_color.blue()) / 255.0
    return QColor("#1B1B1B") if luminance > 0.5 else QColor("#FAFAFA")


class AnnotationEditor(QTextEdit):
    """Read-only-ish text view that renders annotations as background highlights.

    Selection is editable in the sense that the user can click and drag to
    select text spans, and we expose those spans for the host window to apply
    annotations to. The text content itself cannot be modified.
    """

    annotation_clicked = Signal(str)  # annotation id
    # 滑鼠停留的標註改變時 emit；參數為 annotation id，移出所有標註時為空字串
    annotation_hovered = Signal(str)
    selection_changed = Signal(int, int)  # storage start, storage end
    # 滑鼠左鍵拖選結束、且選取範圍非空時 emit；參數為放開滑鼠的 global 座標，
    # 讓 host window 可以在原地附近彈出快速標註選單。
    selection_finished = Signal(QPoint)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        # Allow text selection but keep cursor visible.
        self.setTextInteractionFlags(
            Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard
        )
        self.setMouseTracking(True)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)
        self.selectionChanged.connect(self._on_selection_changed)

        self._doc: Optional[Document] = None
        self._mode: Optional[AnnotationMode] = None
        self._prefs: Optional[UserPreferences] = None
        self._omap: Optional[_OffsetMap] = None
        self._context_menu_builder = None
        # 追蹤是不是「正在拖左鍵」；右鍵 / 中鍵 / 鍵盤選取都不應觸發 popup。
        self._left_drag_active: bool = False
        self._expl_highlight: Optional[tuple[int, int, str]] = None
        self._pending_term_highlight: Optional[tuple[int, int, str]] = None
        # 最近一次重繪時偵測到的同群組衝突段（storage offset），供標示與滑鼠提示使用
        self._conflicts: list[tuple[int, int, str, list[str]]] = []
        # 快取的標註 + 衝突 ExtraSelection，只在 refresh_highlights 重建
        self._base_selections: list = []
        # 滑鼠目前停留的標註 id（None = 不在任何標註上），變動時才 emit annotation_hovered
        self._hover_ann_id: Optional[str] = None

        # 系統深 / 淺色主題切換時自動重繪。Qt 6.5+ 才有此 signal，
        # 舊版直接 fallback 到「重啟程式才生效」。
        try:
            QGuiApplication.styleHints().colorSchemeChanged.connect(
                lambda _scheme: self.refresh_highlights()
            )
        except (AttributeError, RuntimeError):
            pass

    # ------------------------------------------------------------------ setup

    def attach(self, doc: Document, mode: AnnotationMode, prefs: UserPreferences):
        self._doc = doc
        self._mode = mode
        self._prefs = prefs
        self._hover_ann_id = None

        font = QFont(prefs.ui.get("font_family", default_ui_font()),
                     prefs.ui.get("font_size", 14))
        self.setFont(font)

        # Normalise \r\n -> \n for display.
        display_text = doc.text.replace("\r\n", "\n")
        self._omap = _OffsetMap(doc.text)
        self.setPlainText(display_text)

        # Block-format with line spacing.
        self._apply_line_spacing(prefs.ui.get("line_spacing", 1.4))
        self.refresh_highlights()

    def _apply_line_spacing(self, factor: float):
        if not self._doc:
            return
        cursor = QTextCursor(self.document())
        cursor.select(QTextCursor.Document)
        block_fmt = cursor.blockFormat()
        block_fmt.setLineHeight(int(factor * 100), 1)  # ProportionalHeight
        cursor.setBlockFormat(block_fmt)

    def set_context_menu_builder(self, fn):
        """`fn(menu, ann_id_or_None, sel_start, sel_end)` populates the menu."""
        self._context_menu_builder = fn

    # ----------------------------------------------------------- selection

    def storage_selection(self) -> tuple[int, int]:
        if self._omap is None:
            return (0, 0)
        cur = self.textCursor()
        d_start = cur.selectionStart()
        d_end = cur.selectionEnd()
        return (self._omap.to_storage(d_start), self._omap.to_storage(d_end))

    def has_selection(self) -> bool:
        s, e = self.storage_selection()
        return e > s

    def _on_selection_changed(self):
        s, e = self.storage_selection()
        self.selection_changed.emit(s, e)

    # --------------------------------------------------- mouse drag detection

    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self._left_drag_active = True
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        super().mouseMoveEvent(ev)
        # 拖選中不切換停留標註，避免解釋段落高亮干擾選取
        if ev.buttons() == Qt.NoButton:
            self._update_hover(ev.position().toPoint())

    def _char_storage_pos_at(self, viewport_pos: QPoint) -> int:
        """滑鼠所指字元的 storage offset。

        cursorForPosition 回傳最近的字元「邊界」；滑鼠在邊界左側時實際指著前一個字，
        不修正的話滑過字的右半邊就會被判成下一個字，標註邊緣的停留判斷會閃爍。
        """
        cursor = self.cursorForPosition(viewport_pos)
        d_pos = cursor.position()
        if d_pos > 0 and viewport_pos.x() < self.cursorRect(cursor).x():
            d_pos -= 1
        return self._omap.to_storage(d_pos)

    def _update_hover(self, viewport_pos: Optional[QPoint]):
        """依滑鼠位置更新停留中的標註；改變時 emit annotation_hovered。"""
        ann_id: Optional[str] = None
        if viewport_pos is not None and self._doc is not None and self._omap is not None:
            anns = self._doc.annotations_at(self._char_storage_pos_at(viewport_pos))
            if anns:
                ann_id = anns[-1].id  # 與點擊相同：重疊時取最後一筆
        if ann_id != self._hover_ann_id:
            self._hover_ann_id = ann_id
            self.annotation_hovered.emit(ann_id or "")

    def reset_hover(self):
        """忘記目前停留的標註，下次滑鼠移動會重新 emit（例如點擊小卡關閉、清掉高亮後）。"""
        self._hover_ann_id = None

    def mouseReleaseEvent(self, ev):
        super().mouseReleaseEvent(ev)
        # 只在「左鍵放開」且本輪確實是從左鍵按下開始時觸發；右鍵 / 鍵盤選取都不算。
        if ev.button() == Qt.LeftButton and self._left_drag_active:
            self._left_drag_active = False
            if self.has_selection():
                self.selection_finished.emit(ev.globalPosition().toPoint())
            else:
                cursor = self.cursorForPosition(ev.position().toPoint())
                d_pos = cursor.position()
                if self._omap and self._doc:
                    storage_pos = self._omap.to_storage(d_pos)
                    anns = self._doc.annotations_at(storage_pos)
                    if anns:
                        self.annotation_clicked.emit(anns[-1].id)

    # ------------------------------------------------------ highlight render

    # 解釋段落 / 待確認術語屬於「疊加層」：切換時只重組疊加層，不重建全部標註格式
    # （滑鼠移過標註就會切換解釋段落，數千筆標註時全部重建會明顯卡頓）。

    def highlight_explanation(self, start: int, end: int, color: str | QColor):
        self._expl_highlight = (start, end, color)
        self._apply_selections()
        self.viewport().update()

    def clear_explanation_highlight(self):
        self._expl_highlight = None
        self._apply_selections()
        self.viewport().update()

    def paintEvent(self, ev):
        # 解釋段落以實心色塊畫在文字與標註底色之下：術語維持原本底色，
        # 其餘範圍（含行距空隙）連成一整塊，不會因與術語重疊而斷開
        if self._expl_highlight and self._omap is not None:
            start, end, color = self._expl_highlight
            d_start = self._omap.to_display(start)
            d_end = self._omap.to_display(end)
            fill_color = color if isinstance(color, QColor) else _hex_to_qcolor(color, alpha=255)
            if d_end > d_start and fill_color is not None:
                path = self._explanation_block_path(d_start, d_end)
                if not path.isEmpty():
                    painter = QPainter(self.viewport())
                    try:
                        painter.fillPath(path, fill_color)
                    finally:
                        painter.end()
        super().paintEvent(ev)

    def _explanation_block_path(self, d_start: int, d_end: int) -> QPainterPath:
        """以 display offset 範圍計算解釋段落色塊（viewport 座標），各行矩形合併為單一區塊。

        上下外擴半個行距（落在行距空白，不會碰到任何字）：相鄰行剛好在行距中線接合，
        首行上方與末行下方的色邊厚度也與行間一致；左右只外擴 1px，避免溢到解釋段落
        範圍外的前後鄰字上（中文字之間沒有空隙）。
        座標取整數像素，避免小數行高造成邊緣混色、各行邊界不一。
        """
        doc = self.document()
        doc_layout = doc.documentLayout()
        dx = self.horizontalScrollBar().value()
        dy = self.verticalScrollBar().value()
        rects: list[QRectF] = []
        block = doc.findBlock(d_start)
        while block.isValid() and block.position() < d_end:
            layout = block.layout()
            b_pos = block.position()
            origin = doc_layout.blockBoundingRect(block).topLeft()
            block_fmt = block.blockFormat()
            factor = 1.0
            # lineHeightType() 回傳 int，需與 enum 的 value 比較
            if block_fmt.lineHeightType() == QTextBlockFormat.ProportionalHeight.value:
                factor = block_fmt.lineHeight() / 100.0
            for i in range(layout.lineCount()):
                line = layout.lineAt(i)
                l_start = b_pos + line.textStart()
                l_end = l_start + line.textLength()
                s = max(l_start, d_start)
                e = min(l_end, d_end)
                if e <= s:
                    continue
                x1 = line.cursorToX(s - b_pos)[0]
                x2 = line.cursorToX(e - b_pos)[0]
                half_gap = max(0.0, line.height() * (factor - 1.0) / 2.0)
                left = origin.x() - dx + min(x1, x2) - 1
                right = origin.x() - dx + max(x1, x2) + 1
                top = origin.y() - dy + line.y() - half_gap
                bottom = origin.y() - dy + line.y() + line.height() + half_gap
                rects.append(QRectF(round(left), round(top),
                                    round(right) - round(left), round(bottom) - round(top)))
            block = block.next()

        path = QPainterPath()
        path.setFillRule(Qt.WindingFill)
        for i, rect in enumerate(rects):
            # 中間夾空白行或段落間距時，往下補到下一行頂端，維持連續
            if i + 1 < len(rects) and rect.bottom() < rects[i + 1].top():
                rect.setBottom(rects[i + 1].top())
            path.addRect(rect)
        return path.simplified()

    def highlight_pending_term(self, start: int, end: int, color: str | QColor):
        self._pending_term_highlight = (start, end, color)
        self._apply_selections()

    def clear_pending_term_highlight(self):
        self._pending_term_highlight = None
        self._apply_selections()

    def refresh_highlights(self):
        """標註資料或模式 / 主題改變時呼叫：重建全部標註與衝突標示，再套用。"""
        if self._doc is None or self._mode is None or self._omap is None:
            return
        try:
            self._base_selections = self._build_base_selections()
        except Exception:
            # 高亮渲染失敗時清空顯示，避免整個 UI 崩潰
            log.error("refresh_highlights 發生例外，已清空高亮", exc_info=True)
            self._base_selections = []
            self._conflicts = []
        self._apply_selections()

    def _apply_selections(self):
        """疊加層（解釋段落、待確認術語）放底層，再接上快取的標註與衝突標示。"""
        if self._doc is None or self._mode is None or self._omap is None:
            return
        try:
            self.setExtraSelections(self._overlay_selections() + self._base_selections)
        except Exception:
            log.error("套用高亮發生例外，已清空高亮", exc_info=True)
            self.setExtraSelections([])

    def _range_selection(self, start: int, end: int, fmt: QTextCharFormat):
        """以 storage offset 範圍建立一個 ExtraSelection。"""
        sel = QTextEdit.ExtraSelection()
        cursor = self.textCursor()
        cursor.setPosition(self._omap.to_display(start))
        cursor.setPosition(self._omap.to_display(end), QTextCursor.KeepAnchor)
        sel.cursor = cursor
        sel.format = fmt
        return sel

    def _overlay_selections(self) -> list:
        selections = []
        # 解釋段落：底色由 paintEvent 的實心色塊負責，這裡只設文字前景色 (放底層)
        if self._expl_highlight:
            start, end, color = self._expl_highlight
            fmt = QTextCharFormat()
            bg_color = color if isinstance(color, QColor) else _hex_to_qcolor(color, alpha=255)
            if bg_color:
                fmt.setForeground(_text_color_for_bg(bg_color))
            selections.append(self._range_selection(start, end, fmt))

        # 繪製暫時的待確認術語高亮
        if self._pending_term_highlight:
            start, end, color = self._pending_term_highlight
            fmt = QTextCharFormat()
            bg_color = color if isinstance(color, QColor) else _hex_to_qcolor(color, alpha=255)
            if bg_color:
                fmt.setBackground(bg_color)
                fmt.setForeground(_text_color_for_bg(bg_color))
            selections.append(self._range_selection(start, end, fmt))
        return selections

    def _build_base_selections(self) -> list:
        selections = []
        # 全部 label 都不認得的標註先畫、墊在最底層，避免其灰底蓋過重疊的正常標註
        unknown_only = [a for a in self._doc.annotations if self._is_unknown_only(a)]
        unknown_ids = {a.id for a in unknown_only}
        ordered = unknown_only + [a for a in self._doc.annotations
                                  if a.id not in unknown_ids]
        for ann in ordered:
            fmt = QTextCharFormat()
            self._apply_format_for_labels(fmt, ann)
            selections.append(self._range_selection(ann.start, ann.end, fmt))

        # 同群組衝突段：紅色波浪底線疊在最上層，只改底線、不動底色，
        # 讓人工檢查看得到衝突位置，同時保留底下標註原本的顏色
        self._conflicts = detect_same_group_conflicts(self._doc.annotations)
        conflict_color = QColor("#EF5350") if _is_dark_palette(self) else QColor("#D32F2F")
        for s, e, _gid, _lids in self._conflicts:
            fmt = QTextCharFormat()
            fmt.setUnderlineStyle(QTextCharFormat.WaveUnderline)
            fmt.setUnderlineColor(conflict_color)
            selections.append(self._range_selection(s, e, fmt))
        return selections

    # ------------------------------------------- 未知標籤 / 衝突（資料問題）標示

    def _unknown_labels(self, ann: Annotation) -> list[tuple[str, str]]:
        """標註中目前模式未定義的 (group_id, label_id)，例如他人自訂的 label。"""
        if self._mode is None:
            return list(ann.labels.items())
        return [(gid, lid) for gid, lid in ann.labels.items()
                if self._mode.label(gid, lid) is None]

    def _is_unknown_only(self, ann: Annotation) -> bool:
        """標註有 label，但沒有任何一個是目前模式認得的。"""
        return bool(ann.labels) and len(self._unknown_labels(ann)) == len(ann.labels)

    @staticmethod
    def _unknown_marker_colors(dark: bool) -> tuple[QColor, QColor]:
        """未知標籤標示用的 (灰底, 灰色點線) 顏色。

        依主題調整：深色底疊白、淺色底疊黑，兩種主題都看得出「這裡有東西」，
        但無彩度，不會被誤認為正常的彩色標註。
        """
        if dark:
            return QColor(255, 255, 255, 40), QColor("#9E9E9E")
        return QColor(0, 0, 0, 22), QColor("#757575")

    def _hover_tooltip(self, viewport_pos: QPoint) -> str:
        """滑鼠所在位置的標註說明：各標註的 label，以及資料問題（未知標籤、同群組衝突）。

        不在任何標註上時回傳空字串。
        """
        if self._doc is None or self._omap is None or self._mode is None:
            return ""
        pos = self._char_storage_pos_at(viewport_pos)
        lines: list[str] = []
        for ann in self._doc.annotations_at(pos):
            known = []
            for g in self._mode.groups:
                lb = self._mode.label(g.id, ann.labels.get(g.id, ""))
                if lb is not None:
                    known.append(f"{g.name}：{lb.name}")
            if known:
                lines.append("　|　".join(known))
            unknown = self._unknown_labels(ann)
            if unknown:
                parts = []
                for gid, lid in unknown:
                    grp = self._mode.group(gid)
                    parts.append(f"{grp.name if grp else gid}={lid}")
                lines.append("未知標籤：" + "、".join(parts))
        for s, e, gid, lids in self._conflicts:
            if s <= pos < e:
                grp = self._mode.group(gid)
                names = []
                for lid in lids:
                    lb = self._mode.label(gid, lid)
                    names.append(lb.name if lb else lid)
                lines.append(f"同群組衝突：「{grp.name if grp else gid}」同時標為 "
                             + " / ".join(names))
        return "\n".join(dict.fromkeys(lines))  # 去重並保留順序

    def viewportEvent(self, ev):
        # ExtraSelection 上的 toolTip 不會被 QTextEdit 顯示，標註說明在此自行處理
        if ev.type() == QEvent.ToolTip:
            tip = self._hover_tooltip(ev.pos())
            if tip:
                QToolTip.showText(ev.globalPos(), tip, self.viewport())
                return True
        elif ev.type() == QEvent.Leave:
            self._update_hover(None)
        return super().viewportEvent(ev)

    def _apply_format_for_labels(self, fmt: QTextCharFormat, ann: Annotation):
        """First group with a non-null color drives the background.
        Other group labels are reflected via underline style.

        渲染參數：文字高亮維持 100% 不透明 (Alpha=255) 以對齊按鈕色彩，
        並根據背景明亮度自動切換深色或淺色文字，確保對比度。
        """
        if self._mode is None:
            return
        dark = _is_dark_palette(self)
        bg_alpha = 255
        fallback_alpha = 255
        # 底線色一律取與編輯器背景對比最強的近黑 / 近白，不再從主背景色 darker/lighter 派生
        underline_default = QColor("#ECEFF1") if dark else QColor("#1B1B1B")

        bg_color: Optional[QColor] = None
        underline_style = QTextCharFormat.NoUnderline
        underline_color: Optional[QColor] = None

        for g in self._mode.groups:
            lid = ann.labels.get(g.id)
            if not lid:
                continue
            lb = g.label(lid)
            if lb is None:
                continue
            color = _hex_to_qcolor(lb.color, alpha=bg_alpha)
            if color is not None and bg_color is None:
                bg_color = color
            elif color is None:
                # 輔助群組：依該群組內 label 索引選底線樣式。
                # WaveUnderline / DashDotLine 兩者視覺差異大，在中文字下都不會被誤認為實線。
                idx = g.labels.index(lb)
                styles = [
                    QTextCharFormat.WaveUnderline,    # 第一人稱：波浪線（視覺重量大，主關注點）
                    QTextCharFormat.DashDotLine,      # 非第一人稱：dash-dot（次要層次）
                    QTextCharFormat.SingleUnderline,  # 預留第三類
                    QTextCharFormat.DotLine,          # 預留第四類
                ]
                underline_style = styles[idx % len(styles)]
                underline_color = underline_default

        unknown_bg, unknown_line = self._unknown_marker_colors(dark)
        if self._is_unknown_only(ann):
            # 全部 label 都不認得（如他人自訂的 label）：中性灰底 + 灰色點狀底線、不改文字色
            fmt.setBackground(unknown_bg)
            fmt.setUnderlineStyle(QTextCharFormat.DotLine)
            fmt.setUnderlineColor(unknown_line)
            return
        if underline_style == QTextCharFormat.NoUnderline and self._unknown_labels(ann):
            # 部分 label 不認得：底色照認得的 label 顯示，另加灰色點狀底線提示還有未知標籤
            underline_style = QTextCharFormat.DotLine
            underline_color = unknown_line

        if bg_color is None:
            # 無主背景色時：淡黃後備
            bg_color = _hex_to_qcolor("#FFF59D", alpha=fallback_alpha)

        fmt.setBackground(bg_color)
        if bg_color is not None:
            fmt.setForeground(_text_color_for_bg(bg_color))
            
        if underline_style != QTextCharFormat.NoUnderline:
            fmt.setUnderlineStyle(underline_style)
            if underline_color is not None:
                fmt.setUnderlineColor(underline_color)

    # ----------------------------------------------------------- context menu

    def _on_context_menu(self, pos: QPoint):
        if self._context_menu_builder is None:
            return
        menu = QMenu(self)
        cursor = self.cursorForPosition(pos)
        d_pos = cursor.position()
        if self._omap is None:
            return
        storage_pos = self._omap.to_storage(d_pos)
        sel_start, sel_end = self.storage_selection()
        ann_id = None
        if self._doc is not None:
            anns_at = self._doc.annotations_at(storage_pos)
            if anns_at:
                ann_id = anns_at[-1].id
        self._context_menu_builder(menu, ann_id, sel_start, sel_end)
        if not menu.isEmpty():
            menu.exec(self.mapToGlobal(pos))

    def annotation_at_cursor(self) -> Optional[str]:
        if self._doc is None or self._omap is None:
            return None
        cur = self.textCursor()
        storage_pos = self._omap.to_storage(cur.position())
        anns_at = self._doc.annotations_at(storage_pos)
        return anns_at[-1].id if anns_at else None

    def jump_to_annotation(self, ann_id: str):
        if self._doc is None or self._omap is None:
            return
        ann = self._doc.find_annotation(ann_id)
        if ann is None:
            return
        cur = self.textCursor()
        cur.setPosition(self._omap.to_display(ann.start))
        cur.setPosition(self._omap.to_display(ann.end), QTextCursor.KeepAnchor)
        self.setTextCursor(cur)
        self.ensureCursorVisible()

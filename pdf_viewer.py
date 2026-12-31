"""PDF 阅读面板。

使用 PyMuPDF 渲染页面，支持：
- 字符级鼠标刷选文本（拖拽选择、双击选词、三击选段、Ctrl+C 复制）
- 滚轮翻页 / 滚动
- 缩放
- 页码跳转

性能优化：按需渲染，只渲染当前可见的页面，避免打开大 PDF 时卡顿。
"""

import bisect
import re
import time

import pymupdf  # PyMuPDF

from PyQt6.QtCore import Qt, QRectF, pyqtSignal, QTimer
from PyQt6.QtGui import QPainter, QColor, QPen, QImage, QPixmap, QKeySequence
from PyQt6.QtWidgets import (
    QWidget, QScrollArea, QVBoxLayout, QLabel, QApplication,
)


def _rect_union(a, b):
    """两个 pymupdf.Rect 的外接矩形。"""
    return pymupdf.Rect(
        min(a.x0, b.x0), min(a.y0, b.y0), max(a.x1, b.x1), max(a.y1, b.y1)
    )


def _clean_pdf_text(text: str) -> str:
    """清洗 PDF 提取文本的公共实现。

    - 行末断词：字母 + "-" + 换行 + 字母 → 去掉连字符直接拼接
      （如 "experi-\\nmental" → "experimental"）
    - 其余 "-" + 换行（前后非字母）保留连字符
    - 其余换行替换为空格（英文句子跨行）
    - 合并多余空格
    """
    if not text:
        return ""
    # 行末断词：字母 + 连字符 + 换行 + 字母 → 去掉连字符直接拼
    text = re.sub(r"(?<=[A-Za-z])-\s*\n\s*(?=[A-Za-z])", "", text)
    # 其余断行连字符（前后不是字母，如复合词跨行）保留连字符
    text = re.sub(r"-\s*\n\s*", "-", text)
    # 其余换行替换为空格
    text = re.sub(r"\s*\n\s*", " ", text)
    # 合并多余空格
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def clean_selection_text(text: str) -> str:
    """清洗 PDF 选区文本（用于划词翻译）。"""
    return _clean_pdf_text(text)


def clean_document_text(text: str) -> str:
    """清洗整页/整篇文档提取的文本（用于总结/问答等文档文本）。"""
    return _clean_pdf_text(text)


class PdfPageWidget(QWidget):
    """单个 PDF 页面，支持文本刷选，延迟渲染。"""

    textSelected = pyqtSignal(str)
    textSelectedAt = pyqtSignal(str, object)  # 文本, 全局坐标 QPoint
    linkClicked = pyqtSignal(str)
    internalLinkClicked = pyqtSignal(int, object)  # 目标页索引(0-based), 目标矩形

    def __init__(self, page: pymupdf.Page, zoom: float, theme: str = "light", parent=None):
        super().__init__(parent)
        self.page = page
        self.zoom = zoom
        self.pixmap = None
        self._rendered = False
        self.theme = theme  # 主题：light / dark
        # 先按缩放后的尺寸占位，保证布局正确
        rect = page.rect
        self.setFixedSize(int(rect.width * zoom), int(rect.height * zoom))
        self.setMouseTracking(True)
        # 文本选择光标（I 型）
        self.setCursor(Qt.CursorShape.IBeamCursor)
        # 需要焦点才能接收 Ctrl+C 复制快捷键
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        # 字符级选区状态
        self._sel_anchor = None    # 选区锚点字符索引（拖动时的固定端）
        self._sel_focus = None     # 选区焦点字符索引（跟随鼠标）
        self._sel_range = None     # (start, end) 闭区间，当前选中的字符范围
        self._sel_rects = []       # 高亮矩形（widget 坐标）
        self._press_pos = None     # 本次按下的位置（widget 坐标）
        self._dragged = False      # 本次按下后是否发生过拖动
        # 多击检测（双击选词 / 三击选段）：Qt 第二次点击发 DoubleClick 而不是
        # Press，这里统一按时间和距离计数，两种事件都走 _handle_left_click
        self._click_count = 0
        self._last_click_time = 0.0
        self._last_click_pos = None
        # 字符级文本布局缓存（首次选择时从 rawdict 构建，PDF 坐标）
        self._text_layout_ready = False
        self._flat_chars = []      # [(char, pymupdf.Rect), ...] 按阅读顺序
        self._char_line = []       # 每个字符所属行索引
        self._char_block = []      # 每个字符所属块索引
        self._line_ranges = []     # [(start, end), ...] 每行字符闭区间
        self._line_bboxes = []     # 每行外接矩形
        self._block_ranges = []    # [(start, end), ...] 每块（段落）字符闭区间
        # 搜索高亮矩形（PDF 坐标，绘制时乘 zoom）
        self._search_rects = []
        # 页面链接：uri 链接（外部）与内部链接（跳转到文档内其他位置）
        self._links = []          # (rect, uri) 外部链接
        self._internal_links = []  # (rect, target_page, target_rect) 内部链接
        for link in page.get_links():
            if link.get("uri"):
                self._links.append((pymupdf.Rect(link["from"]), link["uri"]))
            elif link.get("kind") == 1:  # 内部链接（跳转到文档内某页某位置）
                target_page = link.get("page", 0)
                target_rect = link.get("to")
                if target_rect is not None:
                    self._internal_links.append(
                        (pymupdf.Rect(link["from"]), target_page, pymupdf.Rect(target_rect))
                    )
        self._hover_link = None
        # 跨页/追加选区由 PdfViewer 统一管理；page_index 与 _viewer 由 PdfViewer 创建时设置
        self.page_index = -1
        self._viewer = None
        self._sel_mode = None      # None / "extend"（Shift 延伸）/ "append"（Ctrl 追加）

    def _link_at(self, pos) -> str | None:
        """返回位置 pos 处的链接 URI，无则返回 None。"""
        pdf_x = pos.x() / self.zoom
        pdf_y = pos.y() / self.zoom
        point = pymupdf.Point(pdf_x, pdf_y)
        for rect, uri in self._links:
            if rect.contains(point):
                return uri
        return None

    def _internal_link_at(self, pos):
        """返回位置 pos 处的内部链接 (target_page, target_rect)，无则返回 None。"""
        pdf_x = pos.x() / self.zoom
        pdf_y = pos.y() / self.zoom
        point = pymupdf.Point(pdf_x, pdf_y)
        for rect, target_page, target_rect in self._internal_links:
            if rect.contains(point):
                return target_page, target_rect
        return None

    def ensure_rendered(self):
        """确保页面已渲染（首次可见时调用）。"""
        if self._rendered:
            return
        self._render()
        self.update()

    def release_pixmap(self):
        """释放页面位图缓存（保留占位尺寸，再次可见时按需重渲染）。"""
        if self.pixmap is None and not self._rendered:
            return
        self.pixmap = None
        self._rendered = False
        self.update()

    def _render(self):
        mat = pymupdf.Matrix(self.zoom, self.zoom)
        pix = self.page.get_pixmap(matrix=mat, alpha=False)
        img = QImage(
            pix.samples,
            pix.width,
            pix.height,
            pix.stride,
            QImage.Format.Format_RGB888,
        )
        img = img.copy()
        if self.theme == "dark":
            # 夜间模式：对页面像素做颜色反转（白底→黑底，黑字→白字）
            img.invertPixels()
        self.pixmap = QPixmap.fromImage(img)
        self._rendered = True
        self.setFixedSize(self.pixmap.size())

    def set_theme(self, theme: str):
        """设置主题（light/dark），切换后重新渲染页面。"""
        if self.theme == theme:
            return
        self.theme = theme
        self._rendered = False
        self.pixmap = None
        self.update()

    def set_zoom(self, zoom: float):
        self.zoom = zoom
        self._rendered = False
        self.pixmap = None
        self._clear_selection()
        self._press_pos = None
        self._dragged = False
        rect = self.page.rect
        self.setFixedSize(int(rect.width * zoom), int(rect.height * zoom))
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        if self.pixmap:
            painter.drawPixmap(0, 0, self.pixmap)
        else:
            # 未渲染时画浅色占位背景
            painter.fillRect(self.rect(), QColor(245, 245, 245))
        # 绘制选中高亮
        if self._sel_rects:
            painter.setPen(QPen(QColor(0, 120, 215, 0)))
            painter.setBrush(QColor(0, 120, 215, 80))
            for rect in self._sel_rects:
                painter.drawRect(rect)
        # 绘制搜索高亮（黄色）
        if self._search_rects:
            painter.setPen(QPen(QColor(255, 200, 0, 0)))
            painter.setBrush(QColor(255, 220, 0, 120))
            for rect in self._search_rects:
                painter.drawRect(QRectF(
                    rect.x0 * self.zoom,
                    rect.y0 * self.zoom,
                    (rect.x1 - rect.x0) * self.zoom,
                    (rect.y1 - rect.y0) * self.zoom,
                ))

    def set_search_rects(self, rects):
        """设置搜索高亮矩形（PDF 坐标），并重绘。"""
        self._search_rects = list(rects)
        self.update()

    # ---------- 文本选择（字符级） ----------

    def _ensure_text_layout(self):
        """首次选择时从 rawdict 构建字符级布局缓存（PDF 坐标）。

        一次构建后缩放/主题切换都无需重建；避免鼠标拖动时反复调用
        get_text("dict") 造成卡顿。
        """
        if self._text_layout_ready:
            return
        self._text_layout_ready = True
        data = self.page.get_text("rawdict")
        # 先收集原始行（字符 + 行框 + 所属块），重排阅读顺序后再展开
        raw_lines = []
        block_id = 0
        for block in data.get("blocks", []):
            if block.get("type") != 0:  # 只处理文本块
                continue
            has_chars = False
            for line in block.get("lines", []):
                chars = []
                line_rect = None
                for span in line.get("spans", []):
                    for ch in span.get("chars", []):
                        c = ch.get("c", "")
                        bbox = ch.get("bbox")
                        if not c or bbox is None:
                            continue
                        rect = pymupdf.Rect(bbox)
                        chars.append((c, rect))
                        line_rect = (rect if line_rect is None
                                     else _rect_union(line_rect, rect))
                if chars:
                    raw_lines.append({
                        "chars": chars,
                        "bbox": line_rect,
                        "block_id": block_id,
                    })
                    has_chars = True
            if has_chars:
                block_id += 1
        ordered_lines = self._order_lines_for_reading(raw_lines)
        # 展开成按阅读顺序的扁平字符数组，并重新分组块（保证三击选段在
        # 重排后仍按连续字符区间工作）
        flat = []
        char_line = []
        char_block = []
        line_ranges = []
        line_bboxes = []
        block_ranges = []
        group_id = -1
        cur_block_id = None
        group_start = 0
        for line in ordered_lines:
            if line["block_id"] != cur_block_id:
                if group_id >= 0:
                    block_ranges.append((group_start, len(flat) - 1))
                cur_block_id = line["block_id"]
                group_id += 1
                group_start = len(flat)
            line_start = len(flat)
            for c, rect in line["chars"]:
                flat.append((c, rect))
                char_line.append(len(line_ranges))
                char_block.append(group_id)
            line_ranges.append((line_start, len(flat) - 1))
            line_bboxes.append(line["bbox"])
        if group_id >= 0:
            block_ranges.append((group_start, len(flat) - 1))
        self._flat_chars = flat
        self._char_line = char_line
        self._char_block = char_block
        self._line_ranges = line_ranges
        self._line_bboxes = line_bboxes
        self._block_ranges = block_ranges

    def _order_lines_for_reading(self, raw_lines: list) -> list:
        """把原始行按阅读顺序排列。

        单栏页面保持 rawdict 顺序；双栏页面按「左栏从上到下 → 右栏从上到下」
        排列，跨栏的标题/页脚/通栏图注按纵向位置插入，避免内容流逐行交错时
        选右栏把左栏行夹进来。
        """
        if len(raw_lines) < 4:
            return raw_lines
        width = self.page.rect.width
        if width <= 0:
            width = max((l["bbox"].x1 for l in raw_lines), default=0.0)
        if width <= 0:
            return raw_lines
        # 在页面中部找一条被行跨越最少的竖直线作为栏间分界（容错非居中栏距）
        best_split = width / 2.0
        best_key = None
        for step in range(35, 66):
            split = width * step / 100.0
            cross = sum(
                1 for l in raw_lines
                if l["bbox"].x0 < split - 0.5 and l["bbox"].x1 > split + 0.5
            )
            key = (cross, abs(split - width / 2.0))
            if best_key is None or key < best_key:
                best_key = key
                best_split = split
        split = best_split
        left, right, spanning = [], [], []
        for l in raw_lines:
            bx = l["bbox"]
            if bx.x1 <= split + 0.5:
                l["_col"] = 0
                left.append(l)
            elif bx.x0 >= split - 0.5:
                l["_col"] = 1
                right.append(l)
            else:
                l["_col"] = -1
                spanning.append(l)
        # 只有两侧都有多行才认为是双栏，避免误伤单栏居中排版
        if len(left) < 2 or len(right) < 2:
            return raw_lines
        if len(left) + len(right) < 0.6 * len(raw_lines):
            return raw_lines
        col_y_min = min(l["bbox"].y0 for l in left + right)
        col_y_max = max(l["bbox"].y1 for l in left + right)
        top_span, bottom_span, middle_span = [], [], []
        for l in spanning:
            if l["bbox"].y1 <= col_y_min + 1.0:
                top_span.append(l)
            elif l["bbox"].y0 >= col_y_max - 1.0:
                bottom_span.append(l)
            else:
                middle_span.append(l)
        top_span.sort(key=lambda l: (l["bbox"].y0, l["bbox"].x0))
        bottom_span.sort(key=lambda l: (l["bbox"].y0, l["bbox"].x0))
        middle_span.sort(key=lambda l: (l["bbox"].y0, l["bbox"].x0))
        boundaries = [
            (l["bbox"].y0 + l["bbox"].y1) / 2 for l in middle_span
        ]
        bands = [[] for _ in range(len(middle_span) + 1)]
        for l in left + right:
            yc = (l["bbox"].y0 + l["bbox"].y1) / 2
            band = bisect.bisect_left(boundaries, yc)
            bands[band].append(l)
        ordered = list(top_span)
        for i, band_lines in enumerate(bands):
            band_left = sorted(
                (l for l in band_lines if l["_col"] == 0),
                key=lambda l: (l["bbox"].y0, l["bbox"].x0),
            )
            band_right = sorted(
                (l for l in band_lines if l["_col"] == 1),
                key=lambda l: (l["bbox"].y0, l["bbox"].x0),
            )
            ordered.extend(band_left)
            ordered.extend(band_right)
            if i < len(middle_span):
                ordered.append(middle_span[i])
        ordered.extend(bottom_span)
        return ordered

    def _char_index_at(self, pos, clamp: bool = False):
        """返回位置 pos（widget 坐标）附近最近的字符索引，空白太远返回 None。

        clamp=True 时不做距离限制（拖出页面边缘时停在最近字符上）。
        """
        if not self._flat_chars:
            return None
        x = pos.x() / self.zoom
        y = pos.y() / self.zoom
        best_line = -1
        best_key = None
        best_dy = None
        for i, rect in enumerate(self._line_bboxes):
            # 到行框的横向/纵向距离（点在框内则为 0）。必须同时考虑横向：
            # 双栏论文里右栏的行与左栏同一 y 的行纵向距离相同，只看 y
            # 会永远选中排在前面的左栏行，导致右栏怎么点都选不中。
            if x < rect.x0:
                dx = rect.x0 - x
            elif x > rect.x1:
                dx = x - rect.x1
            else:
                dx = 0.0
            if y < rect.y0:
                dy = rect.y0 - y
            elif y > rect.y1:
                dy = y - rect.y1
            else:
                dy = 0.0
            key = (dx + dy, dy)
            if best_key is None or key < best_key:
                best_key = key
                best_line = i
                best_dy = dy
        if best_line < 0:
            return None
        if not clamp:
            line_rect = self._line_bboxes[best_line]
            line_h = max(line_rect.height, 6.0)
            if best_dy > line_h * 1.5:
                return None
        start, end = self._line_ranges[best_line]
        best_idx = start
        best_dx = None
        for idx in range(start, end + 1):
            rect = self._flat_chars[idx][1]
            cx = (rect.x0 + rect.x1) / 2
            dx = abs(x - cx)
            if best_dx is None or dx < best_dx:
                best_dx = dx
                best_idx = idx
        return best_idx

    _WORD_EXTRA = "-_'’"

    def _is_word_char(self, c: str) -> bool:
        return c.isalnum() or c in self._WORD_EXTRA

    def _word_range_at(self, idx: int):
        """返回包含字符 idx 的单词闭区间；行末连字符断词会接到相邻行。"""
        flat = self._flat_chars
        if idx < 0 or idx >= len(flat):
            return idx, idx
        line = self._char_line[idx]
        line_start, line_end = self._line_ranges[line]
        # 先在本行内扩展
        start = idx
        while start > line_start and self._is_word_char(flat[start - 1][0]):
            start -= 1
        end = idx
        while end < line_end and self._is_word_char(flat[end + 1][0]):
            end += 1
        # 去掉首尾连接符（引号/连字符/下划线等）
        while start <= end and not flat[start][0].isalnum():
            start += 1
        while end >= start and not flat[end][0].isalnum():
            end -= 1
        if start > end:
            return idx, idx
        # 行末断词：行尾是 '-' 且下一行以字母/数字开头 → 接上下一行半截词
        while (line + 1 < len(self._line_ranges)
               and line_end >= 1
               and flat[line_end][0] == "-"
               and end >= line_end - 1):
            next_start, next_end = self._line_ranges[line + 1]
            if next_start > next_end or not flat[next_start][0].isalnum():
                break
            new_end = next_start
            while new_end < next_end and self._is_word_char(flat[new_end + 1][0]):
                new_end += 1
            while new_end >= next_start and not flat[new_end][0].isalnum():
                new_end -= 1
            if new_end < next_start:
                break
            end = new_end
            line += 1
            line_end = next_end
        # 行首是断词后半：上一行以 '-' 结尾且前面是单词字符 → 接上上一行半截词
        while True:
            cur_line = self._char_line[start]
            if cur_line <= 0:
                break
            cur_start, _ = self._line_ranges[cur_line]
            if start != cur_start:
                break
            prev_start, prev_end = self._line_ranges[cur_line - 1]
            if prev_end <= prev_start or flat[prev_end][0] != "-":
                break
            if not flat[prev_end - 1][0].isalnum():
                break
            new_start = prev_end - 1
            while new_start > prev_start and self._is_word_char(flat[new_start - 1][0]):
                new_start -= 1
            while new_start <= prev_end and not flat[new_start][0].isalnum():
                new_start += 1
            if new_start > prev_end - 1:
                break
            start = new_start
        return start, end

    def _block_range_at(self, idx: int):
        """返回包含字符 idx 的文本块（段落）闭区间。"""
        if idx < 0 or idx >= len(self._flat_chars):
            return idx, idx
        bi = self._char_block[idx]
        if 0 <= bi < len(self._block_ranges):
            return self._block_ranges[bi]
        return idx, idx

    def _handle_left_click(self, event, force_double: bool = False):
        """左键按下/双击统一入口：单击/双击选词/三击选段，支持 Shift 跨页延伸、Ctrl 追加选区。"""
        pos = event.position()
        now = time.monotonic()
        self.setFocus()
        self._ensure_text_layout()
        idx = self._char_index_at(pos)
        self._press_pos = pos
        self._dragged = False
        self._sel_mode = None
        mods = event.modifiers()
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)

        # Shift+点击/拖动：从已有锚点延伸选区（可跨页）
        if (shift and self._viewer is not None
                and self._viewer.has_anchor() and idx is not None):
            self._sel_mode = "extend"
            self._click_count = 1
            self._last_click_time = now
            self._last_click_pos = None  # 不参与后续双击计数
            self._sel_anchor = None
            self._sel_focus = None
            self._viewer.extend_selection_to(self.page_index, idx)
            return

        if idx is None:
            # 点击空白：清除全部选区
            self._click_count = 1
            self._last_click_time = now
            self._last_click_pos = pos
            self._sel_anchor = None
            self._sel_focus = None
            self._clear_selection()
            if self._viewer is not None:
                self._viewer.clear_selection()
            return

        # 多击检测（双击选词 / 三击选段）
        near = False
        if self._last_click_pos is not None:
            dx = abs(pos.x() - self._last_click_pos.x())
            dy = abs(pos.y() - self._last_click_pos.y())
            near = (dx + dy) <= 5
        if (near and now - self._last_click_time
                <= QApplication.doubleClickInterval() / 1000.0):
            self._click_count += 1
        else:
            self._click_count = 1
        if force_double and self._click_count < 2:
            # Qt 的 DoubleClick 事件本身就是第二次点击（某些合成事件可能没有
            # 前置 Press），保证按双击处理
            self._click_count = 2
        self._last_click_time = now
        self._last_click_pos = pos

        if ctrl:
            # Ctrl：保留已有选区，等待拖动/双击后追加
            self._sel_mode = "append"
            self._sel_anchor = idx
            self._sel_focus = idx
            if self._click_count == 2:
                start, end = self._word_range_at(idx)
                self._sel_anchor, self._sel_focus = start, end
                self._set_selection(start, end)
            elif self._click_count >= 3:
                start, end = self._block_range_at(idx)
                self._sel_anchor, self._sel_focus = start, end
                self._set_selection(start, end)
            # 单击不改变现有高亮，拖动时再形成选区
            self.update()
            return

        # 普通点击：清除旧的跨页/本页选区
        if self._viewer is not None:
            self._viewer.clear_selection()
        if self._click_count == 2:
            start, end = self._word_range_at(idx)
            self._sel_anchor, self._sel_focus = start, end
            self._set_selection(start, end)
            if self._viewer is not None:
                self._viewer.set_anchor(self.page_index, start)
        elif self._click_count >= 3:
            start, end = self._block_range_at(idx)
            self._sel_anchor, self._sel_focus = start, end
            self._set_selection(start, end)
            if self._viewer is not None:
                self._viewer.set_anchor(self.page_index, start)
        else:
            # 单击：先不形成选区，等拖动时再选（单击不应选中单个字符）
            self._sel_anchor = idx
            self._sel_focus = idx
            self._sel_range = None
            self._sel_rects = []
            if self._viewer is not None:
                self._viewer.set_anchor(self.page_index, idx)
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._handle_left_click(event)

    def mouseDoubleClickEvent(self, event):
        # Qt 第二次点击发 DoubleClick 而不是 Press：统一按时间计数处理
        if event.button() == Qt.MouseButton.LeftButton:
            self._handle_left_click(event, force_double=True)
        else:
            super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event):
        dragging = bool(event.buttons() & Qt.MouseButton.LeftButton)
        # 悬停检测：在链接上显示手型光标
        if not dragging:
            uri = self._link_at(event.position())
            internal = self._internal_link_at(event.position())
            if (uri or internal) and not self._hover_link:
                self._hover_link = uri or internal
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            elif not uri and not internal and self._hover_link:
                self._hover_link = None
                self.setCursor(Qt.CursorShape.IBeamCursor)
            return
        if self._sel_mode == "extend":
            # Shift 拖动：按全局坐标映射到任意页的字符，跨页延伸选区
            if self._press_pos is not None and not self._dragged:
                dx = abs(event.position().x() - self._press_pos.x())
                dy = abs(event.position().y() - self._press_pos.y())
                if dx + dy > 3:
                    self._dragged = True
            if self._viewer is not None and self._dragged:
                target = self._viewer.char_at_global_pos(
                    event.globalPosition().toPoint())
                if target is not None:
                    self._viewer.extend_selection_to(*target)
            return
        if self._sel_anchor is None:
            return
        if not self._dragged and self._press_pos is not None:
            dx = abs(event.position().x() - self._press_pos.x())
            dy = abs(event.position().y() - self._press_pos.y())
            if dx + dy > 3:
                self._dragged = True
        if not self._dragged:
            return
        idx = self._char_index_at(event.position(), clamp=True)
        if idx is None:
            return
        self._sel_focus = idx
        self._set_selection(self._sel_anchor, idx)
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or self._press_pos is None:
            return
        pos = event.position()
        mode = self._sel_mode
        viewer = self._viewer

        if mode == "extend":
            # Shift 点击/拖动结束：文本与高亮由 PdfViewer 统一维护
            if self._dragged and viewer is not None:
                target = viewer.char_at_global_pos(event.globalPosition().toPoint())
                if target is not None:
                    viewer.extend_selection_to(*target)
            text = viewer.selection_text() if viewer is not None else ""
            if text:
                self.textSelected.emit(text)
                self.textSelectedAt.emit(text, event.globalPosition().toPoint())
            self._finish_press()
            return

        if mode == "append":
            # Ctrl 追加：把本次选区追加到已有选区
            if self._dragged or self._click_count >= 2:
                if self._dragged:
                    idx = self._char_index_at(pos, clamp=True)
                    if idx is not None:
                        self._sel_focus = idx
                        self._set_selection(self._sel_anchor, idx)
                if viewer is not None and self._sel_range is not None:
                    start, end = self._sel_range
                    viewer.append_selection(self.page_index, start, end)
                    text = viewer.selection_text()
                    if text:
                        self.textSelected.emit(text)
                        self.textSelectedAt.emit(text, event.globalPosition().toPoint())
            self._finish_press()
            return

        # 普通选择：单击（未拖动）优先处理链接点击
        if not self._dragged and self._click_count == 1:
            uri = self._link_at(pos)
            if uri:
                self.linkClicked.emit(uri)
                self._finish_press()
                return
            internal = self._internal_link_at(pos)
            if internal:
                target_page, target_rect = internal
                self.internalLinkClicked.emit(target_page, target_rect)
                self._finish_press()
                return
        if self._dragged:
            idx = self._char_index_at(pos, clamp=True)
            if idx is not None:
                self._sel_focus = idx
                self._set_selection(self._sel_anchor, idx)
        text = ""
        if self._dragged or self._click_count >= 2:
            text = self._selected_text()
        if text:
            if viewer is not None and self._sel_range is not None:
                viewer.register_selection(self.page_index, *self._sel_range)
            self.textSelected.emit(text)
            # 同时发出全局坐标，用于显示浮动翻译按钮
            self.textSelectedAt.emit(text, event.globalPosition().toPoint())
        self._finish_press()

    def _finish_press(self):
        self._press_pos = None
        self._dragged = False
        self._sel_mode = None
        self.update()

    def keyPressEvent(self, event):
        # Ctrl+C 复制当前选中的 PDF 原文
        if event.matches(QKeySequence.StandardKey.Copy):
            text = ""
            if self._viewer is not None and self._viewer.has_selection():
                text = self._viewer.selection_text()
            if not text:
                text = self._selected_text()
            if text:
                QApplication.clipboard().setText(text)
                event.accept()
                return
        super().keyPressEvent(event)

    # ---------- 选区计算 ----------

    def _set_selection(self, start, end):
        if start > end:
            start, end = end, start
        self._sel_range = (start, end)
        self._update_selection_rects()

    def _clear_selection(self):
        self._sel_range = None
        self._sel_rects = []
        self.update()

    def _update_selection_rects(self):
        """把当前字符区间按行合并成高亮矩形（widget 坐标）。"""
        if self._sel_range is None:
            self._sel_rects = []
            return
        self._sel_rects = self._rects_for_ranges([self._sel_range])

    def _rects_for_ranges(self, ranges):
        """把多个字符闭区间按行合并成高亮矩形（widget 坐标）。"""
        rects = []
        for start, end in ranges:
            if start > end:
                start, end = end, start
            n = len(self._flat_chars)
            if n == 0:
                continue
            start = max(0, start)
            end = min(n - 1, end)
            cur = None
            cur_line = None
            for idx in range(start, end + 1):
                rect = self._flat_chars[idx][1]
                line = self._char_line[idx]
                if cur is None:
                    cur, cur_line = pymupdf.Rect(rect), line
                elif line == cur_line:
                    cur = _rect_union(cur, rect)
                else:
                    rects.append(cur)
                    cur, cur_line = pymupdf.Rect(rect), line
            if cur is not None:
                rects.append(cur)
        z = self.zoom
        return [
            QRectF(r.x0 * z, r.y0 * z, (r.x1 - r.x0) * z, (r.y1 - r.y0) * z)
            for r in rects
        ]

    def show_selection_ranges(self, ranges):
        """显示由 PdfViewer 统一管理的选区高亮（跨页/追加，支持同页多区间）。"""
        if ranges:
            self._ensure_text_layout()
        self._sel_range = None
        self._sel_rects = self._rects_for_ranges(ranges)
        self.update()

    def text_for_range(self, start: int, end: int) -> str:
        """返回本页字符闭区间 [start, end] 的清洗文本。"""
        if not self._flat_chars:
            self._ensure_text_layout()
        if not self._flat_chars:
            return ""
        n = len(self._flat_chars)
        start = max(0, min(start, n - 1))
        end = max(0, min(end, n - 1))
        if start > end:
            start, end = end, start
        parts = []
        prev = None
        for idx in range(start, end + 1):
            c, rect = self._flat_chars[idx]
            line = self._char_line[idx]
            if prev is not None:
                pc, prect, pline = prev
                if line != pline:
                    parts.append("\n")
                elif c != " " and pc != " ":
                    # 有些 PDF 不生成空格字符，按字符间几何间隙补空格
                    if rect.x0 - prect.x1 > max(1.0, rect.height * 0.2):
                        parts.append(" ")
            parts.append(c)
            prev = (c, rect, line)
        return clean_selection_text("".join(parts))

    def _selected_text(self) -> str:
        """提取当前字符区间的文本。"""
        if self._sel_range is None:
            return ""
        return self.text_for_range(*self._sel_range)


class PdfViewer(QScrollArea):
    """PDF 阅读器（滚动区域，按需渲染页面）。"""

    pageChanged = pyqtSignal(int, int)  # 当前页, 总页数
    textSelected = pyqtSignal(str)
    textSelectedAt = pyqtSignal(str, object)  # 文本, 全局坐标 QPoint
    linkClicked = pyqtSignal(str)
    internalLinkClicked = pyqtSignal(int, object)  # 目标页索引(0-based), 目标矩形
    zoomChanged = pyqtSignal(float)  # 缩放比例变化（Ctrl+滚轮）

    # 缩放模式
    FIT_NONE = 0      # 固定百分比
    FIT_WIDTH = 1     # 适合宽度
    FIT_PAGE = 2      # 适合页面
    # 页面位图缓存总预算（字节）：超出时优先回收离视口最远的已渲染页面
    MAX_PIXMAP_BYTES = 256 * 1024 * 1024

    def __init__(self, parent=None):
        super().__init__(parent)
        self.doc = None
        self.zoom = 1.5
        self.fit_mode = self.FIT_NONE
        self.theme = "light"  # 当前主题，新建页面时继承
        self.page_widgets = []
        # 查看器级选区：支持跨页延伸与 Ctrl 追加（每个元素为 (page_idx, start, end)）
        self._selection_segments = []
        self._selection_anchor = None  # (page_idx, char_idx)
        self._container = QWidget()
        self._layout = QVBoxLayout(self._container)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(4)
        self._layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.setWidget(self._container)
        self.setWidgetResizable(False)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.verticalScrollBar().valueChanged.connect(self._on_scroll)
        # 空状态提示（未打开 PDF 时显示）
        self._empty_label = QLabel("打开一个 PDF 文件开始阅读")
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setStyleSheet(
            "color: #999999; font-size: 16px; background: transparent;"
        )
        self._layout.addWidget(self._empty_label)
        # 防抖定时器：滚动停止后渲染可见页
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(80)
        self._render_timer.timeout.connect(self._render_visible)
        # 防抖定时器：窗口大小变化后重新适配
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.setInterval(100)
        self._fit_timer.timeout.connect(self._apply_fit)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 适合宽度/页面模式下，窗口大小变化时自动重新适配（防抖）
        if self.fit_mode != self.FIT_NONE and self.page_widgets:
            self._fit_timer.start()

    def wheelEvent(self, event):
        # Ctrl + 滚轮：缩放（前推放大，后推缩小）
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta == 0:
                return
            step = 10
            new_pct = int(round(self.zoom * 100)) + (step if delta > 0 else -step)
            new_pct = max(25, min(new_pct, 400))
            self.set_zoom(new_pct / 100.0)
            self.zoomChanged.emit(self.zoom)
            event.accept()
            return
        super().wheelEvent(event)

    def load_document(self, path: str):
        self.doc = pymupdf.open(path)
        self._clear_pages()
        self._empty_label.hide()
        # 重新启用滚动条
        self.verticalScrollBar().setEnabled(True)
        self.horizontalScrollBar().setEnabled(True)
        # 只创建占位 widget，不渲染位图
        for page in self.doc:
            w = PdfPageWidget(page, self.zoom, self.theme)
            w.page_index = len(self.page_widgets)
            w._viewer = self
            w.textSelected.connect(self.textSelected)
            w.textSelectedAt.connect(self.textSelectedAt)
            w.linkClicked.connect(self.linkClicked)
            w.internalLinkClicked.connect(self.internalLinkClicked)
            self._layout.addWidget(w)
            self.page_widgets.append(w)
        self.pageChanged.emit(1, len(self.page_widgets))
        # 渲染首屏
        QTimer.singleShot(0, self._render_visible)

    def load_document_progress(self, path: str, progress_callback=None) -> int:
        """带进度回调的加载，返回总页数。

        progress_callback(done, total) 在每页创建后调用。
        """
        self.doc = pymupdf.open(path)
        self._clear_pages()
        self._empty_label.hide()
        # 重新启用滚动条
        self.verticalScrollBar().setEnabled(True)
        self.horizontalScrollBar().setEnabled(True)
        total = self.doc.page_count
        for i, page in enumerate(self.doc):
            w = PdfPageWidget(page, self.zoom, self.theme)
            w.page_index = len(self.page_widgets)
            w._viewer = self
            w.textSelected.connect(self.textSelected)
            w.textSelectedAt.connect(self.textSelectedAt)
            w.linkClicked.connect(self.linkClicked)
            w.internalLinkClicked.connect(self.internalLinkClicked)
            self._layout.addWidget(w)
            self.page_widgets.append(w)
            if progress_callback:
                progress_callback(i + 1, total)
        self.pageChanged.emit(1, total)
        # 渲染首屏
        QTimer.singleShot(0, self._render_visible)
        return total

    def _clear_pages(self):
        # 立即从布局中移除旧页面，避免 deleteLater 延迟删除期间
        # 新旧页面混在一起（连续快速打开多个 PDF 时会出现混乱）
        self._selection_segments = []
        self._selection_anchor = None
        for w in self.page_widgets:
            self._layout.removeWidget(w)
            w.deleteLater()
        self.page_widgets = []

    def clear_document(self):
        """清空当前文档。"""
        self._clear_pages()
        if self.doc:
            self.doc.close()
            self.doc = None
        # 重置并禁用滚动条，避免关闭后仍可拖动
        self.verticalScrollBar().setValue(0)
        self.verticalScrollBar().setEnabled(False)
        self.horizontalScrollBar().setValue(0)
        self.horizontalScrollBar().setEnabled(False)
        # 显示空状态提示
        self._empty_label.show()
        self.pageChanged.emit(1, 1)

    def set_empty_style(self, theme: str):
        """设置空状态提示文字颜色（适配日间/夜间主题）。"""
        color = "#666666" if theme == "dark" else "#999999"
        self._empty_label.setStyleSheet(
            f"color: {color}; font-size: 16px; background: transparent;"
        )

    def set_theme(self, theme: str):
        """设置主题（light/dark）：对已加载的 PDF 页面重新渲染。"""
        self.theme = theme
        for w in self.page_widgets:
            w.set_theme(theme)
        # 重新渲染当前可见页
        QTimer.singleShot(0, self._render_visible)

    def _capture_position(self):
        """记录当前页及其在页内的相对位置（0~1），用于缩放后恢复。"""
        if not self.page_widgets:
            return None
        value = self.verticalScrollBar().value()
        # 取滚动位置所在的页；落在页间空隙时归到上一页末尾
        index = 0
        for i, w in enumerate(self.page_widgets):
            if w.y() <= value:
                index = i
            else:
                break
        w = self.page_widgets[index]
        ratio = (value - w.y()) / w.height() if w.height() else 0.0
        ratio = max(0.0, min(ratio, 1.0))
        return index, ratio

    def capture_position(self):
        """返回当前阅读位置 (页索引 0-based, 页内相对位置 0~1)。"""
        return self._capture_position()

    def restore_position(self, pos):
        """恢复到 capture_position() 记录的位置。"""
        if pos is None or not self.page_widgets:
            return
        i, _ratio = pos
        if i < 0 or i >= len(self.page_widgets):
            return
        self._restore_position(pos)
        self.pageChanged.emit(i + 1, len(self.page_widgets))
        self._render_visible()

    def _restore_position(self, pos):
        """根据记录的 (页索引, 页内相对位置) 恢复滚动位置。"""
        if pos is None or not self.page_widgets:
            return
        i, ratio = pos
        if i < 0 or i >= len(self.page_widgets):
            return
        w = self.page_widgets[i]
        self.verticalScrollBar().setValue(int(w.y() + ratio * w.height()))

    def set_zoom(self, zoom: float):
        """设置固定百分比缩放。"""
        self.fit_mode = self.FIT_NONE
        self.zoom = zoom
        pos = self._capture_position()
        self.clear_selection()
        for w in self.page_widgets:
            w.set_zoom(zoom)
        # 强制布局更新，确保 w.y() 正确
        self._container.adjustSize()
        self._layout.activate()
        # 恢复缩放前的阅读位置
        self._restore_position(pos)
        # 延迟到布局更新后再渲染
        QTimer.singleShot(0, self._render_visible)

    def fit_width(self):
        """适合宽度：按视口宽度缩放。"""
        self.fit_mode = self.FIT_WIDTH
        self._apply_fit()

    def fit_page(self):
        """适合页面：整页显示在视口内。"""
        self.fit_mode = self.FIT_PAGE
        self._apply_fit()

    def _apply_fit(self):
        if not self.page_widgets:
            return
        # 计算视口可用尺寸（减去滚动条宽度）
        vw = self.viewport().width()
        vh = self.viewport().height()
        if vw <= 0 or vh <= 0:
            return
        # 取第一页尺寸作为基准
        page_rect = self.page_widgets[0].page.rect
        pw, ph = page_rect.width, page_rect.height
        if self.fit_mode == self.FIT_WIDTH:
            zoom = (vw - 20) / pw
        else:  # FIT_PAGE
            zoom = min((vw - 20) / pw, (vh - 20) / ph)
        zoom = max(0.1, min(zoom, 5.0))
        self.zoom = zoom
        pos = self._capture_position()
        self.clear_selection()
        for w in self.page_widgets:
            w.set_zoom(zoom)
        # 强制布局更新，确保 w.y() 正确
        self._container.adjustSize()
        self._layout.activate()
        # 恢复缩放前的阅读位置
        self._restore_position(pos)
        # 延迟到布局更新后再渲染
        QTimer.singleShot(0, self._render_visible)

    def _on_scroll(self, value):
        if not self.page_widgets:
            return
        # 计算当前可见页
        view_top = value
        view_bottom = value + self.viewport().height()
        for i, w in enumerate(self.page_widgets):
            w_top = w.y()
            w_bottom = w.y() + w.height()
            if w_top <= view_top < w_bottom or w_top <= view_bottom <= w_bottom:
                self.pageChanged.emit(i + 1, len(self.page_widgets))
                break
        # 防抖：滚动停止后渲染
        self._render_timer.start()

    def _render_visible(self):
        """渲染当前可见的页面（含上下各一页缓冲），并回收远处页面的位图缓存。"""
        if not self.page_widgets:
            return
        value = self.verticalScrollBar().value()
        view_top = value
        view_bottom = value + self.viewport().height()
        rendered_any = False
        visible = []
        for i, w in enumerate(self.page_widgets):
            w_top = w.y()
            w_bottom = w_top + w.height()
            if w_bottom >= view_top and w_top <= view_bottom:
                visible.append(i)
            # 可见或接近可见（上下各一页缓冲）
            if w_bottom >= view_top - w.height() and w_top <= view_bottom + w.height():
                w.ensure_rendered()
                rendered_any = True
        # 兜底：如果布局未更新导致没有页面被判定为可见，强制渲染滚动位置附近的页面
        if not rendered_any:
            for i, w in enumerate(self.page_widgets):
                if w.y() + w.height() >= view_top:
                    w.ensure_rendered()
                    visible = [i]
                    break
        # 回收远处页面的位图缓存：保留当前可见页上下各 2 页
        if not visible:
            center = (view_top + view_bottom) / 2
            nearest = min(
                range(len(self.page_widgets)),
                key=lambda idx: abs(
                    self.page_widgets[idx].y()
                    + self.page_widgets[idx].height() / 2 - center
                ),
            )
            visible = [nearest]
        first, last = min(visible), max(visible)
        keep_from = max(0, first - 2)
        keep_to = min(len(self.page_widgets) - 1, last + 2)
        for i, w in enumerate(self.page_widgets):
            if i < keep_from or i > keep_to:
                w.release_pixmap()
        self._enforce_pixmap_budget(view_top, view_bottom)

    def _enforce_pixmap_budget(self, view_top: float, view_bottom: float):
        """已渲染页面的位图总量超过预算时，优先回收离视口最远的页面。"""
        rendered = [
            (i, w) for i, w in enumerate(self.page_widgets)
            if w.pixmap is not None and not w.pixmap.isNull()
        ]
        if not rendered:
            return

        def _pix_bytes(w):
            return w.pixmap.width() * w.pixmap.height() * 4

        total = sum(_pix_bytes(w) for _, w in rendered)
        if total <= self.MAX_PIXMAP_BYTES:
            return
        view_mid = (view_top + view_bottom) / 2
        rendered.sort(
            key=lambda pair: abs(
                pair[1].y() + pair[1].height() / 2 - view_mid
            ),
            reverse=True,
        )
        for _i, w in rendered:
            if total <= self.MAX_PIXMAP_BYTES:
                break
            # 不回收当前视口内正在显示的页面
            w_top = w.y()
            w_bottom = w_top + w.height()
            if w_bottom > view_top and w_top < view_bottom:
                continue
            total -= _pix_bytes(w)
            w.release_pixmap()

    def go_to_page(self, page: int):
        """跳转到指定页（1-based）。"""
        if not self.page_widgets:
            return
        page = max(1, min(page, len(self.page_widgets)))
        w = self.page_widgets[page - 1]
        self.verticalScrollBar().setValue(w.y())
        self.pageChanged.emit(page, len(self.page_widgets))
        self._render_visible()

    def scroll_to_rect(self, page_index: int, rect):
        """滚动到指定页（0-based）的矩形区域，使其在视窗中垂直居中。

        考虑缩放比例（PDF 坐标 × zoom）与视窗高度，保证高亮内容完整可见。
        """
        if not self.page_widgets or page_index < 0 or page_index >= len(self.page_widgets):
            return
        w = self.page_widgets[page_index]
        # 页面在容器中的 y + 矩形在页面内的 y（PDF 坐标 × zoom）
        target_y = w.y() + rect.y0 * self.zoom
        # 视窗高度的一半，让矩形垂直居中
        view_h = self.viewport().height()
        scroll = int(target_y - view_h / 2)
        # 限制在有效滚动范围内
        sb = self.verticalScrollBar()
        scroll = max(sb.minimum(), min(scroll, sb.maximum()))
        sb.setValue(scroll)
        self.pageChanged.emit(page_index + 1, len(self.page_widgets))
        self._render_visible()

    def go_to_internal_link(self, page_index: int, rect):
        """跳转到内部链接指向的文档位置（参考文献跳转）。

        page_index 为目标页索引（0-based），rect 为目标矩形（PDF 坐标）。
        """
        if not self.page_widgets or page_index < 0 or page_index >= len(self.page_widgets):
            return
        # 目标矩形可能为空（仅指定页），此时跳到页面顶部
        if rect is None or rect.is_empty:
            self.go_to_page(page_index + 1)
            return
        self.scroll_to_rect(page_index, rect)

    def current_page(self) -> int:
        if not self.page_widgets:
            return 1
        value = self.verticalScrollBar().value()
        for i, w in enumerate(self.page_widgets):
            if w.y() <= value < w.y() + w.height():
                return i + 1
        return 1

    def current_page_text(self) -> str:
        """返回当前页的文本内容。"""
        if not self.page_widgets:
            return ""
        page = self.current_page()
        w = self.page_widgets[page - 1]
        return clean_document_text(w.page.get_text("text"))

    def document_text(self, max_chars: int = 0) -> str:
        """返回整个文档的文本（按页拼接，页间用换行分隔）。

        max_chars > 0 时截断到该长度，避免超出大模型上下文限制。
        """
        if not self.page_widgets:
            return ""
        parts = []
        total = 0
        for i, w in enumerate(self.page_widgets):
            page_text = clean_document_text(w.page.get_text("text"))
            if not page_text:
                continue
            parts.append(f"【第 {i + 1} 页】\n{page_text}")
            total += len(page_text)
            if max_chars and total >= max_chars:
                break
        return "\n\n".join(parts)

    # ---------- 跨页 / 追加选区 ----------

    def has_selection(self) -> bool:
        return bool(self._selection_segments)

    def has_anchor(self) -> bool:
        return self._selection_anchor is not None

    def set_anchor(self, page_index: int, char_index: int):
        self._selection_anchor = (page_index, char_index)

    def clear_selection(self):
        """清除跨页/追加选区状态与所有页面的选区高亮。"""
        self._selection_segments = []
        self._selection_anchor = None
        for w in self.page_widgets:
            w.show_selection_ranges([])

    def _page_last_index(self, page_index: int) -> int:
        if 0 <= page_index < len(self.page_widgets):
            w = self.page_widgets[page_index]
            w._ensure_text_layout()
            return len(w._flat_chars) - 1
        return -1

    def _segments_between(self, anchor, focus) -> list:
        """计算 anchor → focus 两个字符位置之间覆盖的跨页字符区间列表。"""
        a_page, a_idx = anchor
        f_page, f_idx = focus
        if a_page == f_page:
            return [(a_page, min(a_idx, f_idx), max(a_idx, f_idx))]
        segments = []
        if a_page < f_page:
            last_a = self._page_last_index(a_page)
            if last_a >= a_idx:
                segments.append((a_page, a_idx, last_a))
            for p in range(a_page + 1, f_page):
                last = self._page_last_index(p)
                if last >= 0:
                    segments.append((p, 0, last))
            if f_idx >= 0:
                segments.append((f_page, 0, f_idx))
        else:
            last_f = self._page_last_index(f_page)
            if last_f >= f_idx:
                segments.append((f_page, f_idx, last_f))
            for p in range(f_page + 1, a_page):
                last = self._page_last_index(p)
                if last >= 0:
                    segments.append((p, 0, last))
            if a_idx >= 0:
                segments.append((a_page, 0, a_idx))
        return segments

    def extend_selection_to(self, page_index: int, char_index: int):
        """从当前锚点延伸到 (page_index, char_index)（Shift 跨页选择）。"""
        if self._selection_anchor is None:
            return
        if not (0 <= page_index < len(self.page_widgets)):
            return
        self._selection_segments = self._segments_between(
            self._selection_anchor, (page_index, char_index))
        self._apply_selection_highlights()

    def register_selection(self, page_index: int, start: int, end: int):
        """记录单页本地选区（替换已有跨页/追加选区）。"""
        if start > end:
            start, end = end, start
        self._selection_segments = [(page_index, start, end)]
        self._apply_selection_highlights()

    def append_selection(self, page_index: int, start: int, end: int):
        """把一段选区追加到已有选区（Ctrl 追加选区）。"""
        if start > end:
            start, end = end, start
        self._selection_segments = list(self._selection_segments) + [
            (page_index, start, end)
        ]
        self._selection_anchor = (page_index, start)
        self._apply_selection_highlights()

    def _apply_selection_highlights(self):
        ranges_by_page = {}
        for page_index, start, end in self._selection_segments:
            if 0 <= page_index < len(self.page_widgets):
                ranges_by_page.setdefault(page_index, []).append((start, end))
        for i, w in enumerate(self.page_widgets):
            w.show_selection_ranges(ranges_by_page.get(i, []))

    def selection_text(self) -> str:
        """返回当前跨页/追加选区的完整文本（按选区顺序拼接）。"""
        if not self._selection_segments:
            return ""
        parts = []
        for page_index, start, end in self._selection_segments:
            if 0 <= page_index < len(self.page_widgets):
                part = self.page_widgets[page_index].text_for_range(start, end)
                if part:
                    parts.append(part)
        if not parts:
            return ""
        return clean_selection_text("\n".join(parts))

    def char_at_global_pos(self, global_pos):
        """根据全局屏幕坐标返回所在页面的 (page_index, char_index)，无则 None。"""
        for i, w in enumerate(self.page_widgets):
            if not w.isVisible():
                continue
            local = w.mapFromGlobal(global_pos)
            if 0 <= local.x() < w.width() and 0 <= local.y() < w.height():
                w._ensure_text_layout()
                idx = w._char_index_at(local, clamp=True)
                if idx is not None:
                    return i, idx
        return None

    def search(self, text: str) -> list:
        """全文搜索，返回匹配列表 [(page_index, pymupdf.Rect), ...]（page_index 为 0-based）。"""
        if not self.doc or not text:
            return []
        results = []
        for i, w in enumerate(self.page_widgets):
            rects = w.page.search_for(text)
            for r in rects:
                results.append((i, r))
        return results

    def highlight_search(self, page_index: int, rects: list):
        """在指定页（0-based）高亮搜索匹配矩形，并清除其他页的高亮。"""
        for i, w in enumerate(self.page_widgets):
            if i == page_index:
                w.set_search_rects(rects)
            else:
                w.set_search_rects([])

    def clear_search(self):
        """清除所有搜索高亮。"""
        for w in self.page_widgets:
            w.set_search_rects([])

    def scroll_to(self, offset: int):
        self.verticalScrollBar().setValue(offset)

#!/usr/bin/env python3
import os
import sys
from pathlib import Path
from typing import List, Optional, Tuple

import urwid

from parser import Book, FB2Parser, Paragraph
from state_tts import ReadingTimer, StateManager, TTSController


PALETTE = [
    ("header", "white,bold", "dark blue"),
    ("footer", "black", "light gray"),
    ("footer_key", "white,bold", "dark cyan"),
    ("body", "default", "default"),
    ("title_para", "yellow,bold", "default"),
    ("speaking", "black", "yellow"),
    ("list_item", "default", "default"),
    ("list_focus", "white,bold", "dark blue"),
    ("dir_item", "light cyan,bold", "default"),
    ("dir_focus", "white,bold", "dark blue"),
    ("error", "white,bold", "dark red"),
]


class ParagraphWidget(urwid.WidgetWrap):
    """Виджет одного абзаца с отступом снизу и подсветкой активного чтения."""

    def __init__(self, paragraph: Paragraph, is_speaking: bool = False):
        self.paragraph = paragraph
        attr = "speaking" if is_speaking else ("title_para" if paragraph.is_title else "body")
        self.text_widget = urwid.Text((attr, paragraph.text), wrap="space")
        padded = urwid.Padding(self.text_widget, left=1, right=1)
        pile = urwid.Pile([padded, urwid.Divider(" ")])
        super().__init__(pile)

    def set_speaking(self, is_speaking: bool) -> None:
        attr = "speaking" if is_speaking else ("title_para" if self.paragraph.is_title else "body")
        self.text_widget.set_text((attr, self.paragraph.text))


class SelectableItem(urwid.WidgetWrap):
    """Элемент списка для оглавления и файлового менеджера."""

    def __init__(self, label: str, data, is_dir: bool = False):
        self.data = data
        norm_attr = "dir_item" if is_dir else "list_item"
        focus_attr = "dir_focus" if is_dir else "list_focus"
        text = urwid.Text(label, wrap="clip")
        w = urwid.AttrMap(urwid.Padding(text, left=1, right=1), norm_attr, focus_attr)
        super().__init__(w)

    def selectable(self) -> bool:
        return True

    def keypress(self, size, key):
        return key

class FooterButton(urwid.WidgetWrap):
    """Кликабельная кнопка нижней панели управления (в стиле mc/htop)."""

    def __init__(self, key_label: str, desc: str, key_code: str, on_click):
        self.key_code = key_code
        self.on_click = on_click
        text = urwid.Text([("footer_key", f" {key_label} "), ("footer", f" {desc}  ")])
        super().__init__(text)

    def mouse_event(self, size, event, button, col, row, focus) -> bool:
        if event == "mouse press" and button == 1:
            self.on_click(self.key_code)
            return True
        return False


class ReadFB2App:
    MODE_READ = "read"
    MODE_SPEAK = "speak"
    MODE_TOC = "toc"
    MODE_FILES = "files"

    def __init__(self, initial_book: Optional[Path] = None):
        self.state_mgr = StateManager()
        self.timer = ReadingTimer(self.state_mgr.state.chars_per_sec)
        self.parser = FB2Parser()
        self.tts = TTSController(on_paragraph_finished=self._on_tts_paragraph_done)

        self.book: Optional[Book] = None
        self.para_widgets: List[ParagraphWidget] = []
        self.reader_walker = urwid.SimpleListWalker([])
        self.reader_listbox = urwid.ListBox(self.reader_walker)

        self.mode: str = self.MODE_READ
        self.speaking_index: Optional[int] = None
        self.status_message: Optional[str] = None

        self.current_dir = Path(self.state_mgr.state.last_directory)
        self.sort_by: str = "name"
        self.sort_reverse: bool = False

        self.header_text = urwid.Text("", wrap="clip")
        self.header = urwid.AttrMap(self.header_text, "header")

        self.footer_columns = urwid.Columns([])
        self.footer = urwid.AttrMap(self.footer_columns, "footer")

        self.frame = urwid.Frame(
            body=self.reader_listbox,
            header=self.header,
            footer=self.footer,
        )

        self.loop: Optional[urwid.MainLoop] = None
        self._tts_wakeup_fd: Optional[int] = None

        target_book = initial_book
        if target_book is None and self.state_mgr.state.last_book:
            candidate = Path(self.state_mgr.state.last_book)
            if candidate.is_file():
                target_book = candidate

        if target_book is not None:
            self.load_book(target_book)
        else:
            self._switch_to_files()


    def load_book(self, filepath: Path) -> bool:
        try:
            book = self.parser.parse(filepath)
        except Exception as exc:
            self.status_message = f"Ошибка открытия {filepath.name}: {exc}"
            self._update_header()
            return False

        if not book.paragraphs:
            self.status_message = f"Файл {filepath.name} не содержит текста."
            self._update_header()
            return False

        self.book = book
        self.status_message = None
        self.speaking_index = None

        self.para_widgets = [ParagraphWidget(p) for p in book.paragraphs]
        self.reader_walker[:] = self.para_widgets

        saved_idx = self.state_mgr.get_position(filepath)
        saved_idx = max(0, min(saved_idx, len(book.paragraphs) - 1))
        self.reader_listbox.set_focus(saved_idx)

        self.state_mgr.update_book_progress(filepath, saved_idx)
        self.state_mgr.save()

        self._switch_to_read()
        return True

    def _get_top_visible_index(self) -> int:
        if not self.book or not self.para_widgets:
            return 0
        if self.loop and self.loop.screen:
            cols, rows = self.loop.screen.get_cols_rows()
            body_rows = max(1, rows - 2)
            # calculate_visible возвращает: (middle, top, bottom)
            # middle = (row_offset, widget, pos, focus_rows, cursor)
            # top = (trim_top, [(widget, pos, rows), ...])
            middle, top, _ = self.reader_listbox.calculate_visible((cols, body_rows), focus=False)
            if top and top[1]:
                # Последний элемент в списке top — самый верхний видимый абзац на экране
                return top[1][-1][1]
            if middle and middle[2] is not None:
                return middle[2]
        return self.reader_listbox.focus_position if len(self.reader_walker) else 0

    def _scroll_paragraph_to_top(self, index: int) -> None:
        if not self.book:
            return
        index = max(0, min(index, len(self.book.paragraphs) - 1))
        self.reader_listbox.set_focus(index, coming_from="below")

    def _save_current_position(self) -> None:
        if not self.book:
            return
        idx = self.speaking_index if self.speaking_index is not None else self._get_top_visible_index()
        self.state_mgr.update_book_progress(self.book.filepath, idx)
        self.state_mgr.state.chars_per_sec = self.timer.chars_per_sec
        self.state_mgr.save()

    def _make_progress_bar(self, ratio: float, width: int = 12) -> str:
        ratio = max(0.0, min(1.0, ratio))
        filled = int(round(ratio * width))
        return "[" + "█" * filled + "░" * (width - filled) + "]"

    def _update_header(self) -> None:
        if self.status_message:
            self.header_text.set_text(f" {self.status_message}")
            return

        if not self.book:
            self.header_text.set_text(" readfb2 — выберите книгу (F2)")
            return

        idx = self.speaking_index if self.speaking_index is not None else self._get_top_visible_index()
        idx = max(0, min(idx, len(self.book.paragraphs) - 1))
        para = self.book.paragraphs[idx]

        chars_before = para.cumulative_chars - para.char_len
        total = max(1, self.book.total_chars)
        ratio = chars_before / total
        pct = int(round(ratio * 100))
        bar = self._make_progress_bar(ratio)

        remaining_chars = max(0, self.book.total_chars - chars_before)
        rem_time = self.timer.format_remaining(remaining_chars)

        left_part = f" {self.book.title} │ {para.section_title}"
        right_part = f"{bar} {pct:3d}% │ Осталось: {rem_time} "

        cols = 80
        if self.loop and self.loop.screen:
            cols, _ = self.loop.screen.get_cols_rows()

        avail_left = max(10, cols - len(right_part) - 1)
        if len(left_part) > avail_left:
            left_part = left_part[: avail_left - 1] + "…"

        padding = " " * max(1, cols - len(left_part) - len(right_part))
        self.header_text.set_text(f"{left_part}{padding}{right_part}")

    def _set_footer_hints(self, hints: List[Tuple[str, str, str]]) -> None:
        widgets = [
            FooterButton(key_label, desc, key_code, self.unhandled_input)
            for key_label, desc, key_code in hints
        ]
        self.footer_columns.contents = [
            (w, self.footer_columns.options("pack")) for w in widgets
        ]

    def _switch_to_read(self) -> None:
        self.mode = self.MODE_READ
        self.frame.body = self.reader_listbox
        self._set_footer_hints(
            [
                ("F1", "Оглавление", "f1"),
                ("F2", "Файлы", "f2"),
                ("F5", "Читать вслух", "f5"),
                ("Q", "Выход", "q"),
            ]
        )
        self._update_header()

    def _switch_to_speak(self) -> None:
        if not self.book:
            return
        if not self.tts.connect():
            self.status_message = "Ошибка: speech-dispatcher недоступен (проверьте сервис speechd)"
            self._update_header()
            return

        self.status_message = None
        self.mode = self.MODE_SPEAK
        self.frame.body = self.reader_listbox
        self._set_footer_hints(
            [
                ("F1", "Оглавление", "f1"),
                ("F2", "Файлы", "f2"),
                ("F5 / Esc", "Стоп", "esc"),
                ("Q", "Выход", "q"),
            ]
        )

        start_idx = self._get_top_visible_index()
        self._start_speaking_at(start_idx)

    def _stop_speaking(self, return_to_read: bool = True) -> None:
        self.tts.stop()
        self.timer.cancel_measurement()
        if self.speaking_index is not None and 0 <= self.speaking_index < len(self.para_widgets):
            self.para_widgets[self.speaking_index].set_speaking(False)
            self._scroll_paragraph_to_top(self.speaking_index)
        self.speaking_index = None
        self._save_current_position()
        if return_to_read:
            self._switch_to_read()

    def _switch_to_toc(self) -> None:
        if self.mode == self.MODE_SPEAK:
            self._stop_speaking(return_to_read=False)
        if not self.book or not self.book.toc:
            self.status_message = "Оглавление отсутствует"
            self._update_header()
            return

        self.status_message = None
        self.mode = self.MODE_TOC

        current_idx = self._get_top_visible_index()
        focus_toc_idx = 0
        items = []
        for i, entry in enumerate(self.book.toc):
            indent = "  " * entry.level
            items.append(SelectableItem(f"{indent}{entry.title}", entry.paragraph_index))
            if entry.paragraph_index <= current_idx:
                focus_toc_idx = i

        listbox = urwid.ListBox(urwid.SimpleFocusListWalker(items))
        listbox.set_focus(focus_toc_idx)
        self.frame.body = listbox

        self._set_footer_hints(
            [
                ("Enter", "Перейти", "enter"),
                ("Esc / F1", "Назад", "esc"),
            ]
        )
        self._update_header()

    def _switch_to_files(self) -> None:
        if self.mode == self.MODE_SPEAK:
            self._stop_speaking(return_to_read=False)

        self.status_message = None
        self.mode = self.MODE_FILES
        self._refresh_file_list()

        name_arrow = "↓" if (self.sort_by == "name" and self.sort_reverse) else "↑"
        date_arrow = "↑" if (self.sort_by == "mtime" and not self.sort_reverse) else "↓"
        self._set_footer_hints(
            [
                ("F3", f"Имя {name_arrow}", "f3"),
                ("F4", f"Дата {date_arrow}", "f4"),
                ("Enter", "Открыть", "enter"),
                ("Esc", "Назад", "esc"),
            ]
        )
        self._update_header()

    def _refresh_file_list(self, select_name: Optional[str] = None) -> None:
        if not self.current_dir.is_dir():
            self.current_dir = Path.home()

        self.state_mgr.update_directory(self.current_dir)
        self.state_mgr.save()

        items: List[SelectableItem] = []
        if self.current_dir.parent != self.current_dir:
            items.append(SelectableItem("📁 ..", self.current_dir.parent, is_dir=True))

        dirs: List[Path] = []
        files: List[Path] = []
        try:
            for entry in self.current_dir.iterdir():
                if entry.name.startswith("."):
                    continue
                if entry.is_dir():
                    dirs.append(entry)
                elif entry.is_file():
                    lower = entry.name.lower()
                    if lower.endswith(".fb2") or lower.endswith(".fb2.zip"):
                        files.append(entry)
        except PermissionError:
            self.status_message = f"Нет доступа к каталогу {self.current_dir}"

        if self.sort_by == "name":
            dirs.sort(key=lambda p: p.name.lower(), reverse=self.sort_reverse)
            files.sort(key=lambda p: p.name.lower(), reverse=self.sort_reverse)
        else:
            dirs.sort(key=lambda p: p.stat().st_mtime, reverse=self.sort_reverse)
            files.sort(key=lambda p: p.stat().st_mtime, reverse=self.sort_reverse)

        focus_idx = 0
        for d in dirs:
            if select_name and d.name == select_name:
                focus_idx = len(items)
            items.append(SelectableItem(f"📁 {d.name}/", d, is_dir=True))

        for f in files:
            if select_name and f.name == select_name:
                focus_idx = len(items)
            items.append(SelectableItem(f"📖 {f.name}", f, is_dir=False))

        listbox = urwid.ListBox(urwid.SimpleFocusListWalker(items))
        if items:
            listbox.set_focus(focus_idx)
        self.frame.body = listbox
        self.header_text.set_text(f" Каталог: {self.current_dir}")

    def _start_speaking_at(self, index: int, interrupt: bool = True) -> None:
        if not self.book:
            return

        if self.speaking_index is not None and 0 <= self.speaking_index < len(self.para_widgets):
            self.para_widgets[self.speaking_index].set_speaking(False)

        if index < 0:
            index = 0
        if index >= len(self.book.paragraphs):
            self._stop_speaking(return_to_read=True)
            self.status_message = "Конец книги"
            self._update_header()
            return

        self.speaking_index = index
        self.para_widgets[index].set_speaking(True)
        self._scroll_paragraph_to_top(index)

        para = self.book.paragraphs[index]
        self.timer.start_measurement(para.char_len)
        self._save_current_position()
        self._update_header()

        if not self.tts.speak_paragraph(para.text, interrupt=interrupt):
            self._stop_speaking(return_to_read=True)
            self.status_message = "Ошибка синтеза речи"
            self._update_header()

    def _on_tts_paragraph_done(self) -> None:
        """Вызывается из фонового потока TTSController по завершении абзаца."""
        if self._tts_wakeup_fd is not None:
            try:
                os.write(self._tts_wakeup_fd, b"1")
            except OSError:
                pass

    def _on_tts_wakeup(self, data: bytes) -> bool:
        """Выполняется в главном потоке urwid при получении сигнала из watch_pipe."""
        if self.mode == self.MODE_SPEAK and self.speaking_index is not None:
            self.timer.finish_measurement()
            self._start_speaking_at(self.speaking_index + 1, interrupt=False)
        return True

    def run(self) -> None:
        self.loop = urwid.MainLoop(
            self.frame,
            palette=PALETTE,
            unhandled_input=self.unhandled_input,
            handle_mouse=True,
        )
        self._tts_wakeup_fd = self.loop.watch_pipe(self._on_tts_wakeup)
        self._update_header()
        try:
            self.loop.run()
        finally:
            self.tts.close()


    def _get_screen_size(self) -> Tuple[int, int]:
        if self.loop and self.loop.screen:
            cols, rows = self.loop.screen.get_cols_rows()
            return cols, max(1, rows - 2)
        return 80, 22

    def unhandled_input(self, key) -> Optional[bool]:
        if isinstance(key, tuple):
            if self.mode == self.MODE_READ and len(key) >= 4 and key[0] == "mouse press":
                btn = key[1]
                size = self._get_screen_size()
                if btn == 4:
                    self.reader_listbox.keypress(size, "up")
                elif btn == 5:
                    self.reader_listbox.keypress(size, "down")
            return True

        k_low = key.lower() if isinstance(key, str) else ""

        if k_low in ("q", "й"):
            if self.mode == self.MODE_SPEAK:
                self._stop_speaking(return_to_read=False)
            self._save_current_position()
            self.tts.close()
            raise urwid.ExitMainLoop()

        if key == "f1" or (self.mode != self.MODE_FILES and k_low in ("t", "е")):
            if self.mode == self.MODE_TOC:
                self._switch_to_read()
            else:
                self._switch_to_toc()
            return True

        if key == "f2" or (self.mode != self.MODE_TOC and k_low in ("o", "щ")):
            if self.mode == self.MODE_FILES and self.book is not None:
                self._switch_to_read()
            else:
                self._switch_to_files()
            return True

        if self.mode == self.MODE_READ:
            return self._handle_read_input(key, k_low)
        elif self.mode == self.MODE_SPEAK:
            return self._handle_speak_input(key, k_low)
        elif self.mode == self.MODE_TOC:
            return self._handle_toc_input(key)
        elif self.mode == self.MODE_FILES:
            return self._handle_files_input(key)

        return None

    def _handle_read_input(self, key: str, k_low: str) -> bool:
        if not self.book:
            return True

        if key == "f5" or k_low in ("s", "ы"):
            self._switch_to_speak()
            return True

        size = self._get_screen_size()
        top_idx = self._get_top_visible_index()

        if key in ("right", "page down", " "):
            self.reader_listbox.keypress(size, "page down")
        elif key in ("left", "page up"):
            self.reader_listbox.keypress(size, "page up")
        elif key == "down":
            self._scroll_paragraph_to_top(top_idx + 1)
        elif key == "up":
            self._scroll_paragraph_to_top(top_idx - 1)
        elif key in ("home", "shift home"):
            self._scroll_paragraph_to_top(0)
        elif key in ("end", "shift end"):
            self._scroll_paragraph_to_top(len(self.book.paragraphs) - 1)

        self.status_message = None
        if self.loop:
            self.loop.set_alarm_in(0, lambda *_: (self._save_current_position(), self._update_header()))
        return True


    def _handle_speak_input(self, key: str, k_low: str) -> bool:
        if not self.book or self.speaking_index is None:
            return True

        if key in ("f5", "esc") or k_low in ("s", "ы"):
            self._stop_speaking(return_to_read=True)
            return True

        if key in ("right", "page down", " "):
            self.timer.cancel_measurement()
            self._start_speaking_at(self.speaking_index + 1)
        elif key in ("left", "page up"):
            self.timer.cancel_measurement()
            self._start_speaking_at(max(0, self.speaking_index - 1))

        return True

    def _handle_toc_input(self, key: str) -> bool:
        if key == "esc":
            self._switch_to_read()
            return True

        listbox = self.frame.body
        size = self._get_screen_size()

        if key == "enter":
            widget = listbox.focus
            if isinstance(widget, SelectableItem):
                self._scroll_paragraph_to_top(widget.data)
                self._save_current_position()
                self._switch_to_read()
        elif key in ("up", "down", "page up", "page down", "home", "end"):
            listbox.keypress(size, key)

        return True

    def _handle_files_input(self, key: str) -> bool:
        if key == "esc":
            if self.book is not None:
                self._switch_to_read()
            return True

        if key == "f3":
            if self.sort_by == "name":
                self.sort_reverse = not self.sort_reverse
            else:
                self.sort_by = "name"
                self.sort_reverse = False
            self._switch_to_files()
            return True

        if key == "f4":
            if self.sort_by == "mtime":
                self.sort_reverse = not self.sort_reverse
            else:
                self.sort_by = "mtime"
                self.sort_reverse = True
            self._switch_to_files()
            return True

        listbox = self.frame.body
        size = self._get_screen_size()

        if key == "enter":
            widget = listbox.focus
            if isinstance(widget, SelectableItem):
                target: Path = widget.data
                if target.is_dir():
                    old_name = self.current_dir.name if target == self.current_dir.parent else None
                    self.current_dir = target
                    self._refresh_file_list(select_name=old_name)
                elif target.is_file():
                    self.load_book(target)
        elif key in ("up", "down", "page up", "page down", "home", "end"):
            listbox.keypress(size, key)

        return True

def main() -> None:
    initial_book: Optional[Path] = None
    if len(sys.argv) > 1:
        arg_path = Path(sys.argv[1]).expanduser()
        if not arg_path.is_file():
            print(f"Ошибка: файл не найден: {arg_path}", file=sys.stderr)
            sys.exit(1)
        initial_book = arg_path.resolve()

    app = ReadFB2App(initial_book=initial_book)
    app.run()


if __name__ == "__main__":
    main()

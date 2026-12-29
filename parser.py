import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from lxml import etree


@dataclass
class Paragraph:
    index: int
    text: str
    section_title: str
    is_title: bool = False
    char_len: int = 0
    cumulative_chars: int = 0  # Общее число символов с начала книги до конца этого абзаца


@dataclass
class TocEntry:
    title: str
    paragraph_index: int
    level: int = 0


@dataclass
class Book:
    filepath: Path
    title: str
    author: str
    paragraphs: List[Paragraph]
    toc: List[TocEntry]
    total_chars: int


def _local_name(tag) -> str:
    """Возвращает имя XML-тега без пространства имен (namespace)."""
    if not isinstance(tag, str):
        return ""

    return tag.rsplit("}", 1)[-1]


def _clean_whitespace(text: str) -> str:
    """Убирает лишние переносы строк и двойные пробелы внутри абзаца."""
    return " ".join(text.split())


class FB2Parser:
    def parse(self, filepath: Path) -> Book:
        raw_xml = self._read_raw_bytes(filepath)
        parser = etree.XMLParser(recover=True, remove_comments=True)
        root = etree.fromstring(raw_xml, parser=parser)

        notes = self._extract_notes(root)
        title, author, header_paragraphs = self._extract_metadata(root, filepath, notes)

        paragraphs: List[Paragraph] = []
        toc: List[TocEntry] = []

        # Добавляем шапку из <description> (автор, название, серия, аннотация) в начало текста.
        for text, is_title in header_paragraphs:
            paragraphs.append(
                Paragraph(
                    index=len(paragraphs),
                    text=text,
                    section_title=title,
                    is_title=is_title,
                )
            )

        # Ищем основное тело книги (body без атрибута name или name != "notes").
        bodies = [
            el for el in root.iter()
            if _local_name(el.tag) == "body" and el.get("name") != "notes"
        ]

        if not bodies:
            bodies = [root]

        for body in bodies:
            self._walk_body(body, notes, paragraphs, toc, current_section=title, level=0)

        # Подсчет символов для прогресс-бара и таймера Балаболки.
        total_chars = 0

        for p in paragraphs:
            p.char_len = len(p.text)
            total_chars += p.char_len
            p.cumulative_chars = total_chars

        return Book(
            filepath=filepath,
            title=title,
            author=author,
            paragraphs=paragraphs,
            toc=toc,
            total_chars=total_chars,
        )

    def _read_raw_bytes(self, filepath: Path) -> bytes:
        if zipfile.is_zipfile(filepath):
            with zipfile.ZipFile(filepath, "r") as zf:
                fb2_names = [n for n in zf.namelist() if n.lower().endswith(".fb2")]

                if not fb2_names:
                    raise ValueError(f"В архиве {filepath.name} не найден .fb2 файл")

                return zf.read(fb2_names[0])

        return filepath.read_bytes()

    def _extract_metadata(
        self,
        root: etree._Element,
        filepath: Path,
        notes: Dict[str, str],
    ) -> Tuple[str, str, List[Tuple[str, bool]]]:
        book_title = filepath.stem
        authors: List[str] = []
        sequences: List[str] = []
        annotation_paras: List[str] = []

        for el in root.iter():
            if _local_name(el.tag) == "title-info":
                for child in el:
                    ctag = _local_name(child.tag)

                    if ctag == "book-title":
                        txt = _clean_whitespace("".join(child.itertext()))
                        if txt:
                            book_title = txt

                    elif ctag == "author":
                        parts = []

                        for a_field in child:
                            if _local_name(a_field.tag) in ("first-name", "middle-name", "last-name"):
                                val = _clean_whitespace("".join(a_field.itertext()))
                                if val:
                                    parts.append(val)

                        if parts:
                            authors.append(" ".join(parts))

                    elif ctag == "sequence":
                        seq_name = _clean_whitespace(child.get("name", ""))
                        seq_num = _clean_whitespace(child.get("number", ""))

                        if seq_name:
                            sequences.append(f"{seq_name} №{seq_num}" if seq_num else seq_name)

                    elif ctag == "annotation":
                        for p in child.iter():
                            if _local_name(p.tag) in ("p", "subtitle", "v"):
                                p_txt = self._render_paragraph_with_notes(p, notes)
                                if p_txt:
                                    annotation_paras.append(p_txt)

                break

        author_str = ", ".join(authors) if authors else "Неизвестный автор"

        # Формируем список абзацев для шапки: (текст, выделять_ли_как_заголовок).
        header_paragraphs: List[Tuple[str, bool]] = []

        if authors:
            header_paragraphs.append((author_str, True))

        if book_title:
            header_paragraphs.append((book_title, True))

        if sequences:
            header_paragraphs.append((f"Серия: {', '.join(sequences)}.", False))

        if annotation_paras:
            header_paragraphs.append(("Аннотация.", True))

            for a_para in annotation_paras:
                header_paragraphs.append((a_para, False))

        return book_title, author_str, header_paragraphs

    def _extract_notes(self, root: etree._Element) -> Dict[str, str]:
        """Собирает словарь сносок {id: текст_сноски} из <body name='notes'>."""
        notes: Dict[str, str] = {}

        for el in root.iter():
            if _local_name(el.tag) == "body" and el.get("name") == "notes":
                for section in el.iter():
                    if _local_name(section.tag) == "section":
                        note_id = section.get("id")
                        if not note_id:
                            continue

                        parts = []

                        for p in section:
                            if _local_name(p.tag) == "p":
                                txt = _clean_whitespace("".join(p.itertext()))
                                if txt:
                                    parts.append(txt)

                        if parts:
                            notes[note_id] = " ".join(parts)

        return notes

    def _render_paragraph_with_notes(self, el: etree._Element, notes: Dict[str, str]) -> str:
        """Собирает текст элемента, заменяя <a type='note'> на текст самой сноски."""
        chunks: List[str] = []

        if el.text:
            chunks.append(el.text)

        for child in el:
            tag = _local_name(child.tag)

            if tag == "a" and child.get("type") == "note":
                href = ""

                for attr_name, attr_val in child.attrib.items():
                    if attr_name.endswith("href"):
                        href = attr_val.lstrip("#")
                        break

                note_text = notes.get(href)

                if note_text:
                    chunks.append(f" [Сноска: {note_text}] ")
                else:
                    chunks.append("".join(child.itertext()))
            else:
                chunks.append(self._render_paragraph_with_notes(child, notes))

            if child.tail:
                chunks.append(child.tail)

        return _clean_whitespace("".join(chunks))

    def _extract_section_title(self, section: etree._Element) -> Optional[str]:
        for child in section:
            if _local_name(child.tag) == "title":
                lines = [
                    _clean_whitespace("".join(p.itertext()))
                    for p in child
                    if _local_name(p.tag) in ("p", "subtitle")
                ]

                title = ". ".join(filter(None, lines))
                return title if title else None

        return None

    def _walk_body(
        self,
        node: etree._Element,
        notes: Dict[str, str],
        paragraphs: List[Paragraph],
        toc: List[TocEntry],
        current_section: str,
        level: int,
    ) -> None:
        for child in node:
            tag = _local_name(child.tag)

            if tag == "section":
                sec_title = self._extract_section_title(child)
                active_section = sec_title if sec_title else current_section

                if sec_title:
                    toc.append(
                        TocEntry(
                            title=sec_title,
                            paragraph_index=len(paragraphs),
                            level=level,
                        )
                    )

                    paragraphs.append(
                        Paragraph(
                            index=len(paragraphs),
                            text=sec_title,
                            section_title=active_section,
                            is_title=True,
                        )
                    )

                self._walk_body(child, notes, paragraphs, toc, active_section, level + 1)

            elif tag in ("p", "subtitle", "v", "text-author"):
                text = self._render_paragraph_with_notes(child, notes)

                if text:
                    paragraphs.append(
                        Paragraph(
                            index=len(paragraphs),
                            text=text,
                            section_title=current_section,
                            is_title=(tag == "subtitle"),
                        )
                    )

            elif tag in ("epigraph", "cite", "poem", "stanza", "annotation"):
                self._walk_body(child, notes, paragraphs, toc, current_section, level)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Использование: ./venv/bin/python parser.py /путь/к/книге.fb2[.zip]")
        sys.exit(1)

    book_path = Path(sys.argv[1]).expanduser().resolve()
    book = FB2Parser().parse(book_path)

    print(f"Книга: {book.title} ({book.author})")
    print(f"Всего абзацев: {len(book.paragraphs)}, символов: {book.total_chars}")
    print(f"Глав в оглавлении: {len(book.toc)}")

    for entry in book.toc[:5]:
        print(f"  [{entry.paragraph_index}] {'  ' * entry.level}{entry.title}")

    print("\nПервые 3 абзаца:")

    for p in book.paragraphs[:3]:
        print(f"  #{p.index}: {p.text[:140]}...")import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from lxml import etree


@dataclass
class Paragraph:
    index: int
    text: str
    section_title: str
    is_title: bool = False
    char_len: int = 0
    cumulative_chars: int = 0  # Общее число символов с начала книги до конца этого абзаца


@dataclass
class TocEntry:
    title: str
    paragraph_index: int
    level: int = 0


@dataclass
class Book:
    filepath: Path
    title: str
    author: str
    paragraphs: List[Paragraph]
    toc: List[TocEntry]
    total_chars: int


def _local_name(tag) -> str:
    """Возвращает имя XML-тега без пространства имен (namespace)."""
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _clean_whitespace(text: str) -> str:
    """Убирает лишние переносы строк и двойные пробелы внутри абзаца."""
    return " ".join(text.split())


class FB2Parser:
    def parse(self, filepath: Path) -> Book:
        raw_xml = self._read_raw_bytes(filepath)
        parser = etree.XMLParser(recover=True, remove_comments=True)
        root = etree.fromstring(raw_xml, parser=parser)

        notes = self._extract_notes(root)
        title, author, header_paragraphs = self._extract_metadata(root, filepath, notes)

        paragraphs: List[Paragraph] = []
        toc: List[TocEntry] = []

        # Добавляем шапку из <description> (автор, название, серия, аннотация) в начало текста
        for text, is_title in header_paragraphs:
            paragraphs.append(
                Paragraph(
                    index=len(paragraphs),
                    text=text,
                    section_title=title,
                    is_title=is_title,
                )
            )

        # Ищем основное тело книги (body без атрибута name или name != "notes")
        bodies = [
            el for el in root.iter()
            if _local_name(el.tag) == "body" and el.get("name") != "notes"
        ]
        if not bodies:
            bodies = [root]

        for body in bodies:
            self._walk_body(body, notes, paragraphs, toc, current_section=title, level=0)

        # Подсчет символов для прогресс-бара и таймера Балаболки
        total_chars = 0
        for p in paragraphs:
            p.char_len = len(p.text)
            total_chars += p.char_len
            p.cumulative_chars = total_chars

        return Book(
            filepath=filepath,
            title=title,
            author=author,
            paragraphs=paragraphs,
            toc=toc,
            total_chars=total_chars,
        )

    def _read_raw_bytes(self, filepath: Path) -> bytes:
        if zipfile.is_zipfile(filepath):
            with zipfile.ZipFile(filepath, "r") as zf:
                fb2_names = [n for n in zf.namelist() if n.lower().endswith(".fb2")]
                if not fb2_names:
                    raise ValueError(f"В архиве {filepath.name} не найден .fb2 файл")
                return zf.read(fb2_names[0])
        return filepath.read_bytes()

    def _extract_metadata(
        self, root: etree._Element, filepath: Path, notes: Dict[str, str]
    ) -> Tuple[str, str, List[Tuple[str, bool]]]:
        book_title = filepath.stem
        authors: List[str] = []
        sequences: List[str] = []
        annotation_paras: List[str] = []

        for el in root.iter():
            if _local_name(el.tag) == "title-info":
                for child in el:
                    ctag = _local_name(child.tag)
                    if ctag == "book-title":
                        txt = _clean_whitespace("".join(child.itertext()))
                        if txt:
                            book_title = txt
                    elif ctag == "author":
                        parts = []
                        for a_field in child:
                            if _local_name(a_field.tag) in ("first-name", "middle-name", "last-name"):
                                val = _clean_whitespace("".join(a_field.itertext()))
                                if val:
                                    parts.append(val)
                        if parts:
                            authors.append(" ".join(parts))
                    elif ctag == "sequence":
                        seq_name = _clean_whitespace(child.get("name", ""))
                        seq_num = _clean_whitespace(child.get("number", ""))
                        if seq_name:
                            sequences.append(f"{seq_name} №{seq_num}" if seq_num else seq_name)
                    elif ctag == "annotation":
                        for p in child.iter():
                            if _local_name(p.tag) in ("p", "subtitle", "v"):
                                p_txt = self._render_paragraph_with_notes(p, notes)
                                if p_txt:
                                    annotation_paras.append(p_txt)
                break

        author_str = ", ".join(authors) if authors else "Неизвестный автор"

        # Формируем список абзацев для шапки: (текст, выделять_ли_как_заголовок)
        header_paragraphs: List[Tuple[str, bool]] = []
        if authors:
            header_paragraphs.append((author_str, True))
        if book_title:
            header_paragraphs.append((book_title, True))
        if sequences:
            header_paragraphs.append((f"Серия: {', '.join(sequences)}.", False))
        if annotation_paras:
            header_paragraphs.append(("Аннотация.", True))
            for a_para in annotation_paras:
                header_paragraphs.append((a_para, False))

        return book_title, author_str, header_paragraphs

    def _extract_notes(self, root: etree._Element) -> Dict[str, str]:
        """Собирает словарь сносок {id: текст_сноски} из <body name='notes'>."""
        notes: Dict[str, str] = {}
        for el in root.iter():
            if _local_name(el.tag) == "body" and el.get("name") == "notes":
                for section in el.iter():
                    if _local_name(section.tag) == "section":
                        note_id = section.get("id")
                        if not note_id:
                            continue
                        parts = []
                        for p in section:
                            if _local_name(p.tag) == "p":
                                txt = _clean_whitespace("".join(p.itertext()))
                                if txt:
                                    parts.append(txt)
                        if parts:
                            notes[note_id] = " ".join(parts)
        return notes

    def _render_paragraph_with_notes(self, el: etree._Element, notes: Dict[str, str]) -> str:
        """Собирает текст элемента, заменяя <a type='note'> на текст самой сноски."""
        chunks: List[str] = []
        if el.text:
            chunks.append(el.text)

        for child in el:
            tag = _local_name(child.tag)
            if tag == "a" and child.get("type") == "note":
                href = ""
                for attr_name, attr_val in child.attrib.items():
                    if attr_name.endswith("href"):
                        href = attr_val.lstrip("#")
                        break
                note_text = notes.get(href)
                if note_text:
                    chunks.append(f" [Сноска: {note_text}] ")
                else:
                    chunks.append("".join(child.itertext()))
            else:
                chunks.append(self._render_paragraph_with_notes(child, notes))

            if child.tail:
                chunks.append(child.tail)

        return _clean_whitespace("".join(chunks))

    def _extract_section_title(self, section: etree._Element) -> Optional[str]:
        for child in section:
            if _local_name(child.tag) == "title":
                lines = [
                    _clean_whitespace("".join(p.itertext()))
                    for p in child
                    if _local_name(p.tag) in ("p", "subtitle")
                ]
                title = ". ".join(filter(None, lines))
                return title if title else None
        return None

    def _walk_body(
        self,
        node: etree._Element,
        notes: Dict[str, str],
        paragraphs: List[Paragraph],
        toc: List[TocEntry],
        current_section: str,
        level: int,
    ) -> None:
        for child in node:
            tag = _local_name(child.tag)

            if tag == "section":
                sec_title = self._extract_section_title(child)
                active_section = sec_title if sec_title else current_section
                if sec_title:
                    toc.append(
                        TocEntry(
                            title=sec_title,
                            paragraph_index=len(paragraphs),
                            level=level,
                        )
                    )
                    paragraphs.append(
                        Paragraph(
                            index=len(paragraphs),
                            text=sec_title,
                            section_title=active_section,
                            is_title=True,
                        )
                    )
                self._walk_body(child, notes, paragraphs, toc, active_section, level + 1)

            elif tag in ("p", "subtitle", "v", "text-author"):
                text = self._render_paragraph_with_notes(child, notes)
                if text:
                    paragraphs.append(
                        Paragraph(
                            index=len(paragraphs),
                            text=text,
                            section_title=current_section,
                            is_title=(tag == "subtitle"),
                        )
                    )

            elif tag in ("epigraph", "cite", "poem", "stanza", "annotation"):
                self._walk_body(child, notes, paragraphs, toc, current_section, level)


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Использование: ./venv/bin/python parser.py /путь/к/книге.fb2[.zip]")
        sys.exit(1)

    book_path = Path(sys.argv[1]).expanduser().resolve()
    book = FB2Parser().parse(book_path)

    print(f"Книга: {book.title} ({book.author})")
    print(f"Всего абзацев: {len(book.paragraphs)}, символов: {book.total_chars}")
    print(f"Глав в оглавлении: {len(book.toc)}")
    for entry in book.toc[:5]:
        print(f"  [{entry.paragraph_index}] {'  ' * entry.level}{entry.title}")
    print("\nПервые 3 абзаца:")
    for p in book.paragraphs[:3]:
        print(f"  #{p.index}: {p.text[:140]}...")


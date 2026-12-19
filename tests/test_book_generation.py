"""Behavior tests for the shared PDF engine and the five volume scripts."""

import importlib
import re
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def engine(monkeypatch):
    # The PR documents ReportLab as a local install; the inherited CI job only
    # installs it when a requirements file is present.
    pytest.importorskip("reportlab", reason="Install ReportLab and DejaVu fonts as described in README.md")
    monkeypatch.syspath_prepend(str(ROOT))
    return importlib.import_module("book_engine")


def test_styles_are_independent_between_calls(engine):
    first = engine.make_styles()
    original_font = engine.STYLES["Body"].fontName
    first["Body"].fontName = "Courier"
    del first["Code"]

    second = engine.make_styles()
    assert second["Body"].fontName == engine.STYLES["Body"].fontName == original_font
    assert second["Code"].fontName == "DejaVuMono"


@pytest.mark.parametrize(
    ("markup", "font"),
    [
        ("Текст", "DejaVu"),
        ("<b>Текст</b>", "DejaVu-Bold"),
        ("<i>Текст</i>", "DejaVu-Oblique"),
        ("<b><i>Текст</i></b>", "DejaVu-BoldOblique"),
    ],
)
def test_body_markup_uses_the_matching_cyrillic_font(engine, markup, font):
    paragraph = engine.Paragraph(markup, engine.STYLES["Body"])
    assert [(frag.text, frag.fontName) for frag in paragraph.frags] == [("Текст", font)]
    assert paragraph.wrap(300, 100)[1] > 0


def test_code_preserves_indentation_blank_lines_and_literal_markup(engine):
    paragraph = engine.code_block('  <b>&nbsp;</b>\n\n    x > 0 & y < 2')
    assert paragraph.getPlainText() == '\u00a0\u00a0<b>&nbsp;</b>\u00a0\u00a0\u00a0\u00a0x > 0 & y < 2'
    _, height = paragraph.wrap(400, 200)
    assert height == 3 * paragraph.style.leading
    assert paragraph.style.fontName == "DejaVuMono"


def test_empty_code_accepts_a_custom_style(engine):
    custom_style = engine.make_styles()["Code"]
    paragraph = engine.code_block("", style=custom_style)
    assert paragraph.getPlainText() == ""
    assert paragraph.style is custom_style


def test_wrap_cells_handles_markup_coercion_and_empty_rows(engine):
    rows = [("<i>Имя</i>", "Число"), ("Пример", 0), ()]
    header, body, empty = engine.wrap_cells(rows)

    assert [cell.getPlainText() for cell in header] == ["Имя", "Число"]
    assert [cell.getPlainText() for cell in body] == ["Пример", "0"]
    assert header[0].frags[0].fontName == "DejaVu-BoldOblique"
    assert header[1].style.textColor == engine.colors.white
    assert body[0].style.fontName == "DejaVu"
    assert empty == []
    assert rows == [("<i>Имя</i>", "Число"), ("Пример", 0), ()]
    assert engine.wrap_cells([]) == []


@pytest.mark.parametrize("label", [None, "Совет"])
def test_note_bolds_its_label_and_formats_its_body(engine, label):
    kwargs = {} if label is None else {"label": label}
    note = engine.note_block("<i>Проверьте вывод</i>", **kwargs)

    assert note.getPlainText() == f"{label or 'Примечание'}. Проверьте вывод"
    assert note.frags[0].fontName == "DejaVu-Bold"
    assert note.frags[-1].fontName == "DejaVu-Oblique"


def test_note_rejects_unbalanced_markup(engine):
    with pytest.raises(ValueError):
        engine.note_block("<b>Незакрытый тег")


def test_heading_only_includes_a_badge_when_given_a_color(engine):
    heading = engine.h_section("2.1", "Пример", level_text="Средний")
    assert isinstance(heading, engine.Paragraph)
    assert heading.getPlainText() == "2.1. Пример"

    tagged = engine.h_section("2.1", "Пример", engine.LEVEL_INTER, "Средний")
    assert isinstance(tagged, engine.Table)
    # ReportLab exposes table cell contents through _cellvalues.
    title, badge = tagged._cellvalues[0]
    assert title.getPlainText() == heading.getPlainText()
    assert badge._cellvalues == [["Средний"]]
    assert badge.wrap(200, 100) == pytest.approx((32 * engine.mm, 6.5 * engine.mm))


def test_cover_displays_title_subtitle_and_level_then_breaks_page(engine):
    cover = engine.cover_page(3, "internal", "<b>Заголовок</b>", "Подзаголовок", "Средний", engine.ACCENT)
    text = [item.getPlainText() for item in cover if isinstance(item, engine.Paragraph)]

    assert text[:3] == ["Заголовок", "Подзаголовок", "Уровень: Средний"]
    assert isinstance(cover[-1], engine.PageBreak)


def test_canvas_factory_keeps_book_tags_isolated(engine):
    first_canvas = engine.make_canvas_factory("Книга 1")(BytesIO())
    second_canvas = engine.make_canvas_factory("Книга 2")(BytesIO())

    for canvas, tag in [(first_canvas, "Книга 1"), (second_canvas, "Книга 2")]:
        with patch.object(canvas, "drawString") as left, patch.object(canvas, "drawRightString") as right:
            canvas.draw_footer(1, 3)
            left.assert_not_called()
            right.assert_not_called()

            canvas.draw_footer(2, 3)
            left.assert_called_once_with(20 * engine.mm, 11 * engine.mm, tag)
            right.assert_called_once_with(190 * engine.mm, 11 * engine.mm, "стр. 2")


def pdf_page_count(data):
    # Match page objects, excluding the /Pages tree object.
    return len(re.findall(rb"/Type\s*/Page\b", data))


def test_build_book_writes_all_pages_with_metadata_and_replays_footers(engine, monkeypatch):
    output = BytesIO()
    story = engine.cover_page(1, "K1", "Обложка", "Подзаголовок", "Начинающий", engine.ACCENT)
    for page in (2, 3):
        story.append(engine.Paragraph(f"Глава {page}", engine.STYLES["Body"]))
        if page == 2:
            story.append(engine.PageBreak())
    calls = []
    original = engine.PageNumCanvas.draw_footer

    def record_footer(canvas, page_num, total_pages):
        calls.append((canvas.book_short_tag, page_num, total_pages))
        original(canvas, page_num, total_pages)

    monkeypatch.setattr(engine.PageNumCanvas, "draw_footer", record_footer)
    engine.build_book(output, "Test volume", "", "", story, "Книга тестов")

    data = output.getvalue()
    assert data.startswith(b"%PDF-")
    assert b"/Title (Test volume)" in data
    assert pdf_page_count(data) == 3
    assert calls == [("Книга тестов", page, 3) for page in (1, 2, 3)]
    assert not story


def test_build_book_surfaces_output_write_errors(engine):
    class UnwritableStream(BytesIO):
        def write(self, data):
            raise OSError("output is read-only")

    story = [engine.Paragraph("Глава", engine.STYLES["Body"])]
    with pytest.raises(OSError, match="output is read-only"):
        engine.build_book(UnwritableStream(), "Test volume", "", "", story, "Книга тестов")


@pytest.mark.usefixtures("engine")
@pytest.mark.parametrize(
    ("script", "filename"),
    [
        ("book1_fundamentals.py", "Kniga-1-Osnovy-II.pdf"),
        ("book2_prompting.py", "Kniga-2-Prompt-Inzhiniring.pdf"),
        ("book3_architecture.py", "Kniga-3-Arhitektura-Transformerov.pdf"),
        ("book4_practice.py", "Kniga-4-Prakticheskoe-Primenenie.pdf"),
        ("book5_ethics.py", "Kniga-5-Etika-i-Bezopasnost.pdf"),
    ],
)
def test_volume_script_generates_a_multipage_pdf(script, filename, tmp_path):
    result = subprocess.run(
        [sys.executable, "-B", str(ROOT / script)],
        cwd=tmp_path,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert {path.name for path in tmp_path.iterdir()} == {filename}
    data = (tmp_path / filename).read_bytes()
    assert data.startswith(b"%PDF-")
    assert data.rstrip().endswith(b"%%EOF")
    assert pdf_page_count(data) > 1

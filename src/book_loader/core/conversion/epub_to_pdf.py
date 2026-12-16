"""
EPUB to PDF converter.
"""

import tempfile
import shutil
from html import escape as html_escape
from pathlib import Path
import ebooklib
from ebooklib import epub
from io import BytesIO

# Page presets. The reMarkable presets match each tablet's screen exactly, so
# pages are shown at true size with no scaling and text keeps its point size.
#   paper-pro:   reMarkable Paper Pro, 1620x2160 px at 229 ppi = 179.7 x 239.6 mm
#   remarkable2: reMarkable 2,         1404x1872 px at 226 ppi = 157.8 x 210.4 mm
# Both are 3:4, so either one fills the screen on either tablet (scaled).
PAGE_SIZES = {
    "paper-pro": {"size": "179.7mm 239.6mm", "margin": "10mm 9mm 11mm", "font_size": "12pt"},
    "remarkable2": {"size": "157.8mm 210.4mm", "margin": "9mm 8mm 10mm", "font_size": "11pt"},
    "a4": {"size": "A4", "margin": "2cm", "font_size": "12pt"},
    "letter": {"size": "letter", "margin": "2cm", "font_size": "12pt"},
}
DEFAULT_PAGE_SIZE = "paper-pro"


class EpubToPdfConverter:
    """EPUB to PDF converter (pure Python implementation)."""

    def __init__(self, page_size: str = DEFAULT_PAGE_SIZE):
        """
        Args:
            page_size: One of PAGE_SIZES ("paper-pro", "remarkable2", "a4", "letter")
        """
        if page_size not in PAGE_SIZES:
            raise ValueError(f"Unsupported page size: {page_size}")
        self.page_size = page_size

    def convert(self, epub_path: Path, pdf_path: Path) -> None:
        """
        Convert EPUB to PDF.

        Args:
            epub_path: EPUB file path
            pdf_path: Output PDF path
        """
        # Import weasyprint lazily: it dlopen()s native libraries (Pango/
        # GObject/cairo) at import time, which would otherwise break unrelated
        # CLI commands on systems without those libraries installed.
        from weasyprint import HTML

        # Read EPUB
        book = epub.read_epub(str(epub_path))

        # Extract all documents
        html_content = self._extract_content(book)

        # Process images
        images = self._extract_images(book)

        # Use temporary directory for resources
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)

            # Write images
            for img_name, img_data in images.items():
                img_path = temp_path / img_name
                img_path.parent.mkdir(parents=True, exist_ok=True)
                img_path.write_bytes(img_data)

            # Write HTML
            html_file = temp_path / "book.html"
            html_file.write_text(html_content, encoding="utf-8")

            # Convert to PDF
            HTML(filename=str(html_file), base_url=str(temp_path)).write_pdf(
                str(pdf_path)
            )

    def _extract_content(self, book) -> str:
        """Extract HTML content from EPUB."""
        content_parts = []

        page = PAGE_SIZES[self.page_size]
        language = book.get_metadata("DC", "language")
        lang = html_escape(language[0][0], quote=True) if language else "en"

        # Fonts: sturdy reading faces that ship with macOS. Thin-stroked
        # fallbacks (Times, Songti) look faint on e-ink. PingFang is avoided
        # because WeasyPrint renders it with missing glyphs. Latin text uses the
        # first font; CJK glyphs fall through to the first CJK font.
        content_parts.append(
            f"""
        <!DOCTYPE html>
        <html lang="{lang}">
        <head>
            <meta charset="utf-8">
            <style>
                @page {{
                    size: {page["size"]};
                    margin: {page["margin"]};
                }}
                body {{
                    font-family: "Charter", "Iowan Old Style", "Georgia",
                                 "Hiragino Sans CNS", "Heiti TC", serif;
                    font-size: {page["font_size"]};
                    line-height: 1.45;
                    margin: 0;
                }}
                h1 {{ font-size: 1.6em; margin: 1.2em 0 0.6em; line-height: 1.2; }}
                h2 {{ font-size: 1.35em; margin: 1.1em 0 0.5em; line-height: 1.25; }}
                h3 {{ font-size: 1.15em; margin: 1em 0 0.4em; }}
                p {{
                    text-align: justify;
                    hyphens: auto;
                    hyphenate-character: "-";
                    margin: 0 0 0.35em;
                    text-indent: 1.5em;
                }}
                img {{ max-width: 100%; height: auto; }}
            </style>
        </head>
        <body>
        """
        )

        # Get book title
        title = book.get_metadata("DC", "title")
        if title:
            content_parts.append(f"<h1>{title[0][0]}</h1>")

        # Get author
        creator = book.get_metadata("DC", "creator")
        if creator:
            content_parts.append(f"<p><strong>Author: {creator[0][0]}</strong></p>")

        content_parts.append("<hr/>")

        image_names = {i.get_name() for i in self._image_items(book)}

        # Extract all document content
        for item in book.get_items():
            if item.get_type() == 9:  # EBOOKLIB.ITEM_DOCUMENT
                try:
                    content = item.get_content().decode("utf-8")
                    # Remove HTML and body tags, keep only content
                    content = self._clean_html(content)
                    content = self._rewrite_resource_paths(
                        content, item.get_name(), image_names
                    )
                    content_parts.append(content)
                except Exception as e:
                    print(f"Warning: Failed to extract content from {item.get_name()}: {e}")

        content_parts.append("</body></html>")

        return "\n".join(content_parts)

    def _clean_html(self, html: str) -> str:
        """Clean HTML, remove outer tags."""
        # Simple cleaning: remove <?xml>, <!DOCTYPE>, <html>, <head>, <body> tags
        import re

        # Remove XML declaration
        html = re.sub(r"<\?xml[^>]*\?>", "", html)
        # Remove DOCTYPE
        html = re.sub(r"<!DOCTYPE[^>]*>", "", html)
        # Extract body content
        body_match = re.search(r"<body[^>]*>(.*?)</body>", html, re.DOTALL | re.IGNORECASE)
        if body_match:
            html = body_match.group(1)
        # Remove html tags
        html = re.sub(r"</?html[^>]*>", "", html, flags=re.IGNORECASE)
        # Remove head tags and content
        html = re.sub(r"<head[^>]*>.*?</head>", "", html, flags=re.DOTALL | re.IGNORECASE)

        return html

    def _rewrite_resource_paths(self, html: str, doc_name: str, known: set) -> str:
        """Rewrite relative src/href values to EPUB-root paths.

        Chapters are merged into one HTML file at the temp root, so paths that
        were relative to each chapter's folder must become root-relative, which
        is where _extract_images writes the files.
        """
        import posixpath
        import re
        from urllib.parse import unquote

        base = posixpath.dirname(doc_name)

        def fix(m):
            attr, quote, value = m.group(1), m.group(2), m.group(3)
            if re.match(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|#|/)", value):
                return m.group(0)
            path = posixpath.normpath(posixpath.join(base, unquote(value)))
            if path in known:
                return f"{attr}={quote}{path}{quote}"
            if re.search(r"\.(jpe?g|png|gif|svg|webp)$", path, re.IGNORECASE):
                print(f"Warning: {doc_name} references missing image {value}")
            return m.group(0)

        return re.sub(
            r"""((?:src|xlink:href))=(["'])(.*?)\2""", fix, html, flags=re.IGNORECASE
        )

    @staticmethod
    def _image_items(book):
        """Yield image-like items (ebooklib ITEM_IMAGE=1, ITEM_VECTOR=5, ITEM_COVER=10)."""
        kinds = {ebooklib.ITEM_IMAGE, ebooklib.ITEM_VECTOR, ebooklib.ITEM_COVER}
        return [i for i in book.get_items() if i.get_type() in kinds]

    def _extract_images(self, book) -> dict:
        """Extract images from EPUB."""
        images = {}

        for item in self._image_items(book):
            images[item.get_name()] = item.get_content()

        return images

from html.parser import HTMLParser
from pathlib import Path


class _ModalAncestorParser(HTMLParser):
    _void_elements = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self):
        super().__init__()
        self.stack = []
        self.modal_found = False
        self.modal_inside_container = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "div" and attributes.get("id") == "pdfImportModal":
            self.modal_found = True
            self.modal_inside_container = any(
                ancestor_tag == "div"
                and "container" in ancestor_attrs.get("class", "").split()
                for ancestor_tag, ancestor_attrs in self.stack
            )
        if tag not in self._void_elements:
            self.stack.append((tag, attributes))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                return


def test_pdf_import_modal_is_outside_the_container_stacking_context():
    template = Path(__file__).resolve().parents[1] / "templates" / "admin_panel.html"
    parser = _ModalAncestorParser()
    parser.feed(template.read_text(encoding="utf-8"))

    assert parser.modal_found
    assert not parser.modal_inside_container

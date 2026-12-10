from html.parser import HTMLParser


def page_text(html: str) -> str:
    parser = _TextParser()
    parser.feed(html)
    return "\n".join(line for line in (" ".join(line.split()) for line in "".join(parser.parts).splitlines()) if line)


class _TextParser(HTMLParser):
    skip_tags = {"script", "style", "nav", "footer", "noscript", "svg", "template"}
    break_tags = {"h1", "h2", "h3", "h4", "p", "li", "br", "pre", "section", "div"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.skipped: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.skip_tags:
            self.skipped.append(tag)
        elif tag in self.break_tags and not self.skipped:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self.skipped and tag == self.skipped[-1]:
            self.skipped.pop()
        elif tag in self.break_tags and not self.skipped:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skipped:
            self.parts.append(data)

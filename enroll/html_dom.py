"""轻量级 HTML DOM 解析器（基于标准库 html.parser，替代 beautifulsoup4）。

针对课程列表、详情页、报名表单、学分统计等 HTML 解析场景进行了内存与速度优化，
使用 __slots__ 节点结构，支持 find / find_all / select / select_one / get_text。
"""
from __future__ import annotations

from html.parser import HTMLParser
import re

_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
_TABLE_SCOPES = frozenset({"table", "thead", "tbody", "tfoot"})
_ATTR_RE = re.compile(r"\[([\w-]+)(?:(\*=|=)['\"]?([^'\"\]]*)['\"]?)?\]")
_CLASS_ID_RE = re.compile(r"([.#])([\w-]+)")


class HtmlNode:
    __slots__ = ("name", "attrs", "children", "parent")

    def __init__(self, name: str, attrs: dict[str, str], parent: HtmlNode | None = None):
        self.name = name
        self.attrs = attrs
        self.children: list[HtmlNode | str] = []
        self.parent = parent

    @property
    def title(self) -> HtmlNode | None:
        return self.find("title")

    def get(self, key: str, default: str | None = None) -> str | None:
        return self.attrs.get(key, default)

    def __getitem__(self, key: str) -> str:
        return self.attrs[key]

    def has_attr(self, key: str) -> bool:
        return key in self.attrs

    def decompose(self) -> None:
        if self.parent is not None:
            try:
                self.parent.children.remove(self)
            except ValueError:
                pass
            self.parent = None
        self.children.clear()

    def _iter_texts(self):
        for ch in self.children:
            if isinstance(ch, str):
                if ch:
                    yield ch
            else:
                yield from ch._iter_texts()

    def get_text(self, separator: str = "", strip: bool = False) -> str:
        if strip:
            return separator.join(s for s in (t.strip() for t in self._iter_texts()) if s)
        return separator.join(self._iter_texts())

    def _iter_descendants(self, recursive: bool = True):
        for ch in self.children:
            if isinstance(ch, HtmlNode):
                yield ch
                if recursive:
                    yield from ch._iter_descendants(True)

    def _matches_tag(self, name: str | list[str] | tuple[str, ...] | set[str] | None, kw: dict) -> bool:
        if name is not None:
            if isinstance(name, str):
                if self.name != name:
                    return False
            elif self.name not in name:
                return False
        for k, v in kw.items():
            attr_name = "class" if k == "class_" else k
            if v is True:
                if attr_name not in self.attrs:
                    return False
            elif v is False or v is None:
                if attr_name in self.attrs:
                    return False
            elif self.attrs.get(attr_name) != str(v):
                return False
        return True

    def find_all(self, name=None, recursive: bool = True, **kw) -> list[HtmlNode]:
        return [n for n in self._iter_descendants(recursive) if n._matches_tag(name, kw)]

    def find(self, name=None, recursive: bool = True, **kw) -> HtmlNode | None:
        for n in self._iter_descendants(recursive):
            if n._matches_tag(name, kw):
                return n
        return None

    def __call__(self, name=None, recursive: bool = True, **kw) -> list[HtmlNode]:
        return self.find_all(name, recursive=recursive, **kw)

    def select(self, selector: str) -> list[HtmlNode]:
        groups = [
            [_compile_simple_selector(tok) for tok in grp.strip().split() if tok]
            for grp in selector.split(",") if grp.strip()
        ]
        out: list[HtmlNode] = []
        seen: set[int] = set()
        for chain in groups:
            if not chain:
                continue
            cands = [self]
            for matcher in chain:
                next_cands: list[HtmlNode] = []
                next_seen: set[int] = set()
                for c in cands:
                    for desc in c._iter_descendants(True):
                        did = id(desc)
                        if did not in next_seen and matcher(desc):
                            next_seen.add(did)
                            next_cands.append(desc)
                cands = next_cands
            for n in cands:
                nid = id(n)
                if nid not in seen:
                    seen.add(nid)
                    out.append(n)
        return out

    def select_one(self, selector: str) -> HtmlNode | None:
        res = self.select(selector)
        return res[0] if res else None


def _compile_simple_selector(token: str):
    attr_checks: list[tuple[str, str | None, str | None]] = []
    for m in _ATTR_RE.finditer(token):
        attr_checks.append((m.group(1).lower(), m.group(2), m.group(3)))
    clean = _ATTR_RE.sub("", token)

    req_id: str | None = None
    req_classes: list[str] = []
    for m in _CLASS_ID_RE.finditer(clean):
        if m.group(1) == "#":
            req_id = m.group(2)
        else:
            req_classes.append(m.group(2))
    tag = _CLASS_ID_RE.sub("", clean).strip().lower() or None

    def match(node: HtmlNode) -> bool:
        if tag and node.name != tag:
            return False
        if req_id and node.attrs.get("id") != req_id:
            return False
        if req_classes:
            cls_set = node.attrs.get("class", "").split()
            if any(c not in cls_set for c in req_classes):
                return False
        for attr, op, val in attr_checks:
            actual = node.attrs.get(attr)
            if actual is None:
                return False
            if op == "=" and actual != val:
                return False
            if op == "*=" and (val or "") not in actual:
                return False
        return True

    return match


class _DOMBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = HtmlNode("[document]", {})
        self.stack: list[HtmlNode] = [self.root]

    def _close_to(self, targets: set[str] | frozenset[str], stop_at: set[str] | frozenset[str]) -> None:
        for i in range(len(self.stack) - 1, 0, -1):
            t = self.stack[i].name
            if t in targets:
                del self.stack[i:]
                return
            if t in stop_at:
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in ("td", "th"):
            self._close_to({"td", "th"}, _TABLE_SCOPES | {"tr"})
        elif tag == "tr":
            self._close_to({"tr", "td", "th"}, _TABLE_SCOPES)
        elif tag in ("thead", "tbody", "tfoot"):
            self._close_to({"thead", "tbody", "tfoot", "tr", "td", "th"}, {"table"})
        elif tag == "option":
            self._close_to({"option"}, {"select", "optgroup"})
        elif tag == "p":
            self._close_to({"p"}, {"div", "td", "th", "body", "form", "section", "article"})

        attr_dict = {k.lower(): ("" if v is None else v) for k, v in attrs}
        parent = self.stack[-1]
        node = HtmlNode(tag, attr_dict, parent)
        parent.children.append(node)
        if tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_dict = {k.lower(): ("" if v is None else v) for k, v in attrs}
        parent = self.stack[-1]
        parent.children.append(HtmlNode(tag, attr_dict, parent))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _VOID_TAGS:
            return
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].name == tag:
                del self.stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if data:
            self.stack[-1].children.append(data)


def parse_html(html: str) -> HtmlNode:
    builder = _DOMBuilder()
    builder.feed(html)
    builder.close()
    return builder.root

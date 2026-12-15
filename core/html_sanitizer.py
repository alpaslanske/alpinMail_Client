import html
import re
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

_DROP_CONTENT_TAGS = frozenset({
    "script", "style", "head", "title", "meta", "link", "xml",
    "iframe", "frame", "frameset", "object", "embed", "applet",
    "form", "input", "button", "select", "textarea", "svg", "math",
    "noscript", "template", "base",
})

_ALLOWED_TAGS = frozenset({
    "a", "abbr", "b", "blockquote", "br", "code", "dd", "del", "div", "dl", "dt",
    "em", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "img", "ins", "li", "ol",
    "p", "pre", "q", "s", "small", "span", "strong", "sub", "sup",
    "table", "tbody", "td", "tfoot", "th", "thead", "tr", "u", "ul",
})

_VOID_TAGS = frozenset({"br", "hr", "img"})

_SAFE_LINK_SCHEMES = frozenset({"http", "https", "mailto"})

_SAFE_CSS_PROPS = frozenset({
    "color", "background-color", "font-weight", "font-style", "text-decoration",
    "text-align", "margin", "margin-top", "margin-bottom", "margin-left", "margin-right",
    "padding", "padding-top", "padding-bottom", "padding-left", "padding-right",
    "border", "border-left", "border-right", "border-top", "border-bottom",
    "border-collapse", "font-size", "line-height", "white-space",
})

_SAFE_CSS_VALUE_RE = re.compile(r"^[#a-zA-Z0-9\s.,%()\-]+$")


def _sanitize_css(style_val: str) -> str:
    if not style_val:
        return ""
    safe_decls: List[str] = []
    for part in style_val.split(";"):
        if ":" not in part:
            continue
        prop, val = part.split(":", 1)
        prop_c = prop.strip().lower()
        val_c = val.strip()
        low_val = val_c.lower()
        if prop_c not in _SAFE_CSS_PROPS:
            continue
        if any(bad in low_val for bad in ("url(", "expression(", "javascript:", "import", "@")):
            continue
        if not _SAFE_CSS_VALUE_RE.match(val_c) or len(val_c) > 80:
            continue
        safe_decls.append(f"{prop_c}: {val_c}")
    return "; ".join(safe_decls)


def _is_safe_url(raw_url: str, allowed_schemes: frozenset) -> Optional[str]:
    if not raw_url:
        return None
    cleaned = raw_url.strip().replace("\x00", "").replace("\r", "").replace("\n", "")
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in allowed_schemes:
        return None
    return cleaned


class _AllowlistHTMLSanitizer(HTMLParser):
    def __init__(self, allow_remote_images: bool = False, max_depth: int = 40, flatten_tables: bool = False):
        super().__init__(convert_charrefs=False)
        self.allow_remote_images = allow_remote_images
        self.max_depth = max_depth
        self.flatten_tables = flatten_tables
        self.has_blocked_remote_images = False
        self._out: List[str] = []
        self._skip_depth = 0
        self._table_depth = 0
        self._tag_stack: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]):
        t = tag.lower()
        if t in _DROP_CONTENT_TAGS:
            if t not in ("meta", "link", "input", "embed", "base"):
                self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t not in _ALLOWED_TAGS:
            return

        # Flatten layout tables (or any nested table) into lightweight block/inline wrappers
        # because Qt's QTextDocument has exponential layout time on deeply nested HTML tables.
        if t in ("table", "tbody", "thead", "tfoot", "tr", "td", "th"):
            if t == "table":
                self._table_depth += 1
            if self.flatten_tables or self._table_depth > 1:
                if t == "tr":
                    self._out.append("<div>")
                    self._tag_stack.append("__flat_tr__")
                elif t in ("td", "th"):
                    self._out.append("<span>")
                    self._tag_stack.append("__flat_td__")
                return

        if len(self._tag_stack) >= self.max_depth:
            return

        attr_map: Dict[str, str] = {}
        for k, v in attrs:
            if k:
                attr_map[k.lower()] = v or ""

        emitted_attrs: List[str] = []

        if t == "a":
            href = _is_safe_url(attr_map.get("href", ""), _SAFE_LINK_SCHEMES)
            if not href:
                return
            emitted_attrs.append(f'href="{html.escape(href, quote=True)}"')
        elif t == "img":
            src = attr_map.get("src", "").strip()
            allowed_img_schemes = frozenset({"cid", "http", "https"}) if self.allow_remote_images else frozenset({"cid"})
            safe_src = _is_safe_url(src, allowed_img_schemes)
            if not safe_src:
                if _is_safe_url(src, frozenset({"http", "https"})):
                    self.has_blocked_remote_images = True
                return
            emitted_attrs.append(f'src="{html.escape(safe_src, quote=True)}"')
            alt = attr_map.get("alt", "").strip()
            if alt:
                emitted_attrs.append(f'alt="{html.escape(alt[:120], quote=True)}"')
            for dim in ("width", "height"):
                val = attr_map.get(dim, "").strip()
                if val.isdigit() and 1 <= int(val) <= 2000:
                    emitted_attrs.append(f'{dim}="{val}"')
        elif t in ("table", "td", "th"):
            for k in ("colspan", "rowspan", "cellpadding", "cellspacing", "border"):
                val = attr_map.get(k, "").strip()
                if val.isdigit() and 0 <= int(val) <= 20:
                    emitted_attrs.append(f'{k}="{val}"')
            align = attr_map.get("align", "").strip().lower()
            if align in ("left", "right", "center"):
                emitted_attrs.append(f'align="{align}"')

        if t in ("div", "p", "span", "blockquote", "pre", "table", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6"):
            safe_style = _sanitize_css(attr_map.get("style", ""))
            if safe_style:
                emitted_attrs.append(f'style="{html.escape(safe_style, quote=True)}"')

        attr_str = (" " + " ".join(emitted_attrs)) if emitted_attrs else ""
        self._out.append(f"<{t}{attr_str}>")
        if t not in _VOID_TAGS:
            self._tag_stack.append(t)

    def handle_endtag(self, tag: str):
        t = tag.lower()
        if t in _DROP_CONTENT_TAGS:
            if t not in ("meta", "link", "input", "embed", "base") and self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t in ("table", "tbody", "thead", "tfoot", "tr", "td", "th"):
            was_flattened = self.flatten_tables or self._table_depth > 1
            if t == "table" and self._table_depth > 0:
                self._table_depth -= 1
            if was_flattened:
                if t == "tr" and "__flat_tr__" in self._tag_stack:
                    self._close_until("__flat_tr__", "</div>")
                elif t in ("td", "th") and "__flat_td__" in self._tag_stack:
                    self._close_until("__flat_td__", " </span>")
                return
        if t in _ALLOWED_TAGS and t not in _VOID_TAGS and t in self._tag_stack:
            self._close_until(t, f"</{t}>")

    def _close_until(self, marker: str, close_html: str):
        while self._tag_stack:
            top = self._tag_stack.pop()
            if top == marker:
                self._out.append(close_html)
                break
            if top == "__flat_tr__":
                self._out.append("</div>")
            elif top == "__flat_td__":
                self._out.append(" </span>")
            else:
                self._out.append(f"</{top}>")

    def handle_data(self, data: str):
        if self._skip_depth > 0:
            return
        self._out.append(html.escape(data))

    def handle_entityref(self, name: str):
        if self._skip_depth > 0:
            return
        if re.match(r"^[a-zA-Z][a-zA-Z0-9]{1,20}$", name):
            self._out.append(f"&{name};")

    def handle_charref(self, name: str):
        if self._skip_depth > 0:
            return
        if re.match(r"^(?:[0-9]{1,7}|[xX][0-9a-fA-F]{1,6})$", name):
            self._out.append(f"&#{name};")

    def finish(self) -> str:
        while self._tag_stack:
            top = self._tag_stack.pop()
            if top == "__flat_tr__":
                self._out.append("</div>")
            elif top == "__flat_td__":
                self._out.append("</span>")
            else:
                self._out.append(f"</{top}>")
        return "".join(self._out)


def sanitize_html_for_qt(raw_html: str, allow_remote_images: bool = False,
                         flatten_layout_tables: bool = True) -> Tuple[str, bool]:
    """
    Sanitizes untrusted email HTML using a strict allowlist parser.
    Automatically flattens newsletter/nested layout tables for fast Qt QTextDocument rendering.
    Returns (safe_html, has_blocked_remote_images).
    """
    if not raw_html:
        return "", False
    # If an email uses >4 tables it's almost always a nested newsletter layout; flatten for instant Qt layout
    should_flatten = flatten_layout_tables and (raw_html.lower().count("<table") > 4)
    parser = _AllowlistHTMLSanitizer(
        allow_remote_images=allow_remote_images,
        flatten_tables=should_flatten,
    )
    parser.feed(raw_html)
    parser.close()
    cleaned = parser.finish()
    cleaned = re.sub(r"(?:<br>\s*){3,}", "<br><br>", cleaned)
    wrapped = f"<div style='font-family: sans-serif; font-size: 13px;'>{cleaned}</div>"
    return wrapped, parser.has_blocked_remote_images


def sanitize_html_for_browser(raw_html: str, allow_remote_images: bool = False) -> str:
    """Produces a standalone, script-free HTML document with strict CSP for safe browser preview."""
    safe_body, _ = sanitize_html_for_qt(raw_html, allow_remote_images=allow_remote_images, flatten_layout_tables=False)
    img_src = "https: http: data:" if allow_remote_images else "data:"
    csp = f"default-src 'none'; img-src {img_src}; style-src 'unsafe-inline'; font-src 'none'; script-src 'none';"
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<meta http-equiv='Content-Security-Policy' content=\"{csp}\">"
        "<title>alpinMail Preview</title>"
        "<style>body{font-family:sans-serif;max-width:920px;margin:24px auto;padding:0 16px;line-height:1.5;color:#0f172a;background:#fff;}"
        "img{max-width:100%;height:auto;}table{border-collapse:collapse;}blockquote{border-left:3px solid #cbd5e1;padding-left:12px;color:#475569;}</style>"
        f"</head><body>{safe_body}</body></html>"
    )


def strip_html_to_text(raw_html: str) -> str:
    """Converts HTML to plain text safely without keeping script/style contents."""
    if not raw_html:
        return ""
    safe, _ = sanitize_html_for_qt(raw_html, allow_remote_images=False)
    text = re.sub(r"<br\s*/?>", "\n", safe, flags=re.IGNORECASE)
    text = re.sub(r"</(p|div|tr|li|h[1-6])>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())

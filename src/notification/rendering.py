import re

from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe
from lxml import etree, html

from clist.templatetags.extras import safe_href

INBOX_TAGS = frozenset({"a", "b", "br", "div", "em", "i", "img", "p", "small", "span", "strong"})
INBOX_CLASSES = frozenset({
    "account-avatar",
    "alert-link",
    "fa-address-card",
    "fa-fw",
    "fa-regular",
    "inline-button",
    "nowrap",
})


def format_inbox_link(prefix, label, url):
    label = escape(label)
    if href := safe_href(url):
        label = format_html('<a href="{}" class="alert-link">{}</a>', href, label)
    return format_html("{} {}.", prefix, label)


def render_inbox_text(text):
    parser = html.HTMLParser(no_network=True, remove_comments=True, remove_pis=True)
    try:
        fragment = html.fragment_fromstring(text, create_parent="div", parser=parser)
    except etree.ParserError, ValueError:
        return escape(text)

    # Preserve only the markup and attributes used by inbox text and account rows.
    for element in list(fragment.iterdescendants()):
        tag = element.tag
        if tag in {"script", "style", "svg", "template"}:
            element.drop_tree()
            continue
        if tag not in INBOX_TAGS:
            element.drop_tag()
            continue

        attributes = dict(element.attrib)
        element.attrib.clear()

        if tag == "a":
            href = safe_href(attributes.get("href"))
            if not href:
                element.drop_tag()
                continue
            element.set("href", href)
            if attributes.get("target") == "_blank":
                element.set("target", "_blank")
                element.set("rel", "noopener noreferrer")
        elif tag == "img":
            src = safe_href(attributes.get("src"))
            if not src:
                element.drop_tree()
                continue
            element.set("src", src)
            for name in ("alt", "width", "height"):
                if name in attributes:
                    element.set(name, attributes[name])

        classes = [
            name
            for name in attributes.get("class", "").split()
            if name in INBOX_CLASSES or re.fullmatch(r"coder-[a-z0-9-]+", name)
        ]
        if classes:
            element.set("class", " ".join(classes))
        if "title" in attributes:
            element.set("title", attributes["title"])

    return mark_safe(html.tostring(fragment, encoding="unicode"))

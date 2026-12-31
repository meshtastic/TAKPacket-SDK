"""The guard on the raw-detail passthrough."""

from __future__ import annotations

import re

# Refused anywhere, comments and CDATA included: the declarations CotXmlParser refuses
# a whole document over, and a </detail> at which extract_raw_detail_bytes would stop.
_RAW_DETAIL_FOREIGN_TEXT = re.compile(r"<!doctype|<!entity|</detail(?![a-z0-9_.:\-])")
# Deepest element nesting accepted; libxml2 gives up at 256.
_MAX_DEPTH = 32
_XML_SPACE_VALUES = ("default", "preserve")

_NOT_XML_CHAR = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
# Element, attribute and PI names are ASCII only: XML parsers disagree about the rest.
_NCNAME = r"[A-Za-z_][A-Za-z0-9_.\-]*"
_PI_TARGET = re.compile(_NCNAME)
_QNAME = re.compile(f"{_NCNAME}(?::{_NCNAME})?")
_SPACE = re.compile(r"[ \t\r\n]*")
_REFERENCE = re.compile(r"&(?:amp|lt|gt|quot|apos|#([0-9]+)|#x([0-9a-fA-F]+));")
_RESERVED_NAMESPACES = ("http://www.w3.org/XML/1998/namespace", "http://www.w3.org/2000/xmlns/")


def _raw_detail_is_well_formed(text: str) -> bool:
    """Report whether raw-detail text may be emitted verbatim inside ``<detail>``.

    True only if it is well-formed, namespace-well-formed element content with
    no DTD: balanced elements, terminated attributes, comments, CDATA and PIs,
    and no references beyond the predefined and numeric ones. Names must be
    ASCII, elements nest at most 32 deep and none is named ``event``,
    ``xml:space`` is ``default`` or ``preserve``, and no ``</detail`` end tag or
    DOCTYPE/ENTITY token appears anywhere. The other bindings implement the same
    rules.
    """
    # ASCII case only: full Unicode lowercasing differs between the bindings.
    if _RAW_DETAIL_FOREIGN_TEXT.search(text.encode().lower().decode()):
        return False
    if _NOT_XML_CHAR.search(text):
        return False
    open_elements: list[tuple[str, frozenset[str]]] = []
    i = 0
    while i < len(text):
        if text[i] == "&":
            i = _skip_reference(text, i)
        elif text[i] != "<":
            i = -1 if text.startswith("]]>", i) else i + 1
        elif text.startswith("<!--", i):
            end = text.find("--", i + 4)
            i = end + 3 if end >= 0 and text.startswith("-->", end) else -1
        elif text.startswith("<![CDATA[", i):
            end = text.find("]]>", i + 9)
            i = end + 3 if end >= 0 else -1
        elif text.startswith("<?", i):
            i = _skip_instruction(text, i)
        elif text.startswith("</", i):
            i = _skip_end_tag(text, i, open_elements)
        else:
            i = _skip_start_tag(text, i, open_elements)
        if i < 0:
            return False
    return not open_elements


def _skip_space(text: str, i: int) -> int:
    return _SPACE.match(text, i).end()


def _skip_reference(text: str, i: int) -> int:
    """Index after the reference at ``i``, or -1 if it is not one XML defines."""
    match = _REFERENCE.match(text, i)
    if not match:
        return -1
    decimal, hexadecimal = match.groups()
    digits = (decimal or hexadecimal or "").lstrip("0")
    if decimal is None and hexadecimal is None:
        return match.end()
    if not digits or len(digits) > 7:
        return -1
    code = int(digits, 10 if decimal else 16)
    if code > 0x10FFFF or _NOT_XML_CHAR.match(chr(code)):
        return -1
    return match.end()


def _skip_instruction(text: str, i: int) -> int:
    target = _PI_TARGET.match(text, i + 2)
    if not target or target.group().lower() == "xml":
        return -1
    end = text.find("?>", target.end())
    if end < 0 or (end != target.end() and text[target.end()] not in " \t\r\n"):
        return -1
    return end + 2


def _skip_end_tag(text: str, i: int, open_elements: list) -> int:
    name = _QNAME.match(text, i + 2)
    if not name or not open_elements or open_elements.pop()[0] != name.group():
        return -1
    end = _skip_space(text, name.end())
    return end + 1 if text.startswith(">", end) else -1


def _skip_start_tag(text: str, i: int, open_elements: list) -> int:
    """Index after the start or empty-element tag at ``i``, or -1 if malformed."""
    name = _QNAME.match(text, i + 1)
    # The Kotlin and Swift parsers read an <event> at any depth as the envelope.
    if not name or len(open_elements) >= _MAX_DEPTH or name.group().rpartition(":")[2] == "event":
        return -1
    attributes: dict[str, str] = {}
    end = name.end()
    while True:
        start = _skip_space(text, end)
        if text.startswith((">", "/>"), start):
            break
        attribute = _QNAME.match(text, start)
        if start == end or not attribute or attribute.group() in attributes:
            return -1
        equals = _skip_space(text, attribute.end())
        if not text.startswith("=", equals):
            return -1
        opening = _skip_space(text, equals + 1)
        quote = text[opening : opening + 1]
        if quote not in ('"', "'"):
            return -1
        closing = text.find(quote, opening + 1)
        if closing < 0:
            return -1
        value = text[opening + 1 : closing]
        if "<" in value:
            return -1
        reference = value.find("&")
        while reference >= 0:
            if _skip_reference(value, reference) < 0:
                return -1
            reference = value.find("&", reference + 1)
        attributes[attribute.group()] = value
        end = closing + 1

    prefixes = set(open_elements[-1][1]) if open_elements else {"xml"}
    for key, value in attributes.items():
        if key == "xmlns" or key.startswith("xmlns:"):
            if "&" in value or value in _RESERVED_NAMESPACES:
                return -1
            if key != "xmlns":
                prefix = key[6:]
                if not value or prefix in ("xml", "xmlns"):
                    return -1
                prefixes.add(prefix)
    if attributes.get("xml:space", "default") not in _XML_SPACE_VALUES:
        return -1
    element_prefix, colon, _ = name.group().rpartition(":")
    if colon and element_prefix not in prefixes:
        return -1
    local_names: set[str] = set()
    for key in attributes:
        prefix, colon, local = key.partition(":")
        if colon and prefix != "xmlns":
            # Two prefixes may name one namespace, so a shared local name is refused.
            if prefix not in prefixes or local in local_names:
                return -1
            local_names.add(local)

    if text.startswith("/>", start):
        return start + 2
    open_elements.append((name.group(), frozenset(prefixes)))
    return start + 1

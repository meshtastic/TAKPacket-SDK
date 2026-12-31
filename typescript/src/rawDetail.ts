// The guard on the raw-detail passthrough.

// Refused anywhere, comments and CDATA included: the declarations parseCotXml refuses
// a whole document over, and a </detail> at which extractRawDetailBytes would stop.
const FOREIGN_TEXT = /<!doctype|<!entity|<\/detail(?![a-z0-9_.:\-])/;
// Deepest element nesting accepted; libxml2 gives up at 256.
const MAX_DEPTH = 32;
const XML_SPACE_VALUES = ["default", "preserve"];

const NOT_XML_CHAR = /[^\t\n\r\u0020-\uD7FF\uE000-\uFFFD\u{10000}-\u{10FFFF}]/u;
// Element, attribute and PI names are ASCII only: XML parsers disagree about the rest.
const NCNAME = "[A-Za-z_][A-Za-z0-9_.\\-]*";
const PI_TARGET = new RegExp(NCNAME, "y");
const QNAME = new RegExp(`${NCNAME}(?::${NCNAME})?`, "y");
const SPACE = /[ \t\r\n]*/y;
const REFERENCE = /&(?:amp|lt|gt|quot|apos|#([0-9]+)|#x([0-9a-fA-F]+));/y;
const RESERVED_NAMESPACES = ["http://www.w3.org/XML/1998/namespace", "http://www.w3.org/2000/xmlns/"];

interface OpenElement {
  name: string;
  prefixes: ReadonlySet<string>;
}

/** The raw-detail bytes as text, or "" if they are not UTF-8. */
export function decodeRawDetail(raw: Uint8Array | string): string {
  if (typeof raw === "string") return raw;
  try {
    return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(raw);
  } catch {
    return "";
  }
}

/**
 * True if raw-detail text may be emitted verbatim inside `<detail>`: well-formed,
 * namespace-well-formed element content with no DTD (balanced elements,
 * terminated attributes, comments, CDATA and PIs, and no references beyond the
 * predefined and numeric ones). Names must be ASCII, elements nest at most 32
 * deep and none is named `event`, `xml:space` is `default` or `preserve`, and no
 * `</detail` end tag or DOCTYPE/ENTITY token appears anywhere. The other
 * bindings implement the same rules.
 */
export function isRawDetailWellFormed(text: string): boolean {
  // ASCII case only: full Unicode lowercasing differs between the bindings.
  if (FOREIGN_TEXT.test(text.replace(/[A-Z]/g, (c) => c.toLowerCase()))) return false;
  if (NOT_XML_CHAR.test(text)) return false;
  const open: OpenElement[] = [];
  let i = 0;
  while (i < text.length) {
    if (text[i] === "&") {
      i = skipReference(text, i);
    } else if (text[i] !== "<") {
      i = text.startsWith("]]>", i) ? -1 : i + 1;
    } else if (text.startsWith("<!--", i)) {
      const end = text.indexOf("--", i + 4);
      i = end >= 0 && text.startsWith("-->", end) ? end + 3 : -1;
    } else if (text.startsWith("<![CDATA[", i)) {
      const end = text.indexOf("]]>", i + 9);
      i = end >= 0 ? end + 3 : -1;
    } else if (text.startsWith("<?", i)) {
      i = skipInstruction(text, i);
    } else if (text.startsWith("</", i)) {
      i = skipEndTag(text, i, open);
    } else {
      i = skipStartTag(text, i, open);
    }
    if (i < 0) return false;
  }
  return open.length === 0;
}

function matchAt(pattern: RegExp, text: string, i: number): RegExpExecArray | null {
  pattern.lastIndex = i;
  return pattern.exec(text);
}

function skipSpace(text: string, i: number): number {
  return i + matchAt(SPACE, text, i)![0].length;
}

/** Index after the reference at `i`, or -1 if it is not one XML defines. */
function skipReference(text: string, i: number): number {
  const match = matchAt(REFERENCE, text, i);
  if (!match) return -1;
  const [reference, decimal, hexadecimal] = match;
  const end = i + reference.length;
  if (decimal === undefined && hexadecimal === undefined) return end;
  const code = parseInt(decimal ?? hexadecimal, decimal === undefined ? 16 : 10);
  if (code > 0x10ffff || NOT_XML_CHAR.test(String.fromCodePoint(code))) return -1;
  return end;
}

function skipInstruction(text: string, i: number): number {
  const target = matchAt(PI_TARGET, text, i + 2);
  if (!target || target[0].toLowerCase() === "xml") return -1;
  const nameEnd = i + 2 + target[0].length;
  const end = text.indexOf("?>", nameEnd);
  if (end < 0 || (end !== nameEnd && !" \t\r\n".includes(text[nameEnd]))) return -1;
  return end + 2;
}

function skipEndTag(text: string, i: number, open: OpenElement[]): number {
  const name = matchAt(QNAME, text, i + 2);
  if (!name || open.pop()?.name !== name[0]) return -1;
  const end = skipSpace(text, i + 2 + name[0].length);
  return text.startsWith(">", end) ? end + 1 : -1;
}

/** Index after the start or empty-element tag at `i`, or -1 if malformed. */
function skipStartTag(text: string, i: number, open: OpenElement[]): number {
  const name = matchAt(QNAME, text, i + 1);
  // The Kotlin and Swift parsers read an <event> at any depth as the envelope.
  if (!name || open.length >= MAX_DEPTH || name[0].split(":").pop() === "event") return -1;
  const attributes = new Map<string, string>();
  let end = i + 1 + name[0].length;
  let start: number;
  for (;;) {
    start = skipSpace(text, end);
    if (text.startsWith(">", start) || text.startsWith("/>", start)) break;
    const attribute = matchAt(QNAME, text, start);
    if (start === end || !attribute || attributes.has(attribute[0])) return -1;
    const equals = skipSpace(text, start + attribute[0].length);
    if (!text.startsWith("=", equals)) return -1;
    const opening = skipSpace(text, equals + 1);
    const quote = text[opening];
    if (quote !== '"' && quote !== "'") return -1;
    const closing = text.indexOf(quote, opening + 1);
    if (closing < 0) return -1;
    const value = text.slice(opening + 1, closing);
    if (value.includes("<")) return -1;
    for (let r = value.indexOf("&"); r >= 0; r = value.indexOf("&", r + 1)) {
      if (skipReference(value, r) < 0) return -1;
    }
    attributes.set(attribute[0], value);
    end = closing + 1;
  }

  const prefixes = new Set(open.length > 0 ? open[open.length - 1].prefixes : ["xml"]);
  for (const [key, value] of attributes) {
    if (key === "xmlns" || key.startsWith("xmlns:")) {
      if (value.includes("&") || RESERVED_NAMESPACES.includes(value)) return -1;
      if (key !== "xmlns") {
        const prefix = key.slice(6);
        if (value === "" || prefix === "xml" || prefix === "xmlns") return -1;
        prefixes.add(prefix);
      }
    }
  }
  if (!XML_SPACE_VALUES.includes(attributes.get("xml:space") ?? "default")) return -1;
  const colon = name[0].indexOf(":");
  if (colon >= 0 && !prefixes.has(name[0].slice(0, colon))) return -1;
  const localNames = new Set<string>();
  for (const key of attributes.keys()) {
    const separator = key.indexOf(":");
    if (separator < 0) continue;
    const prefix = key.slice(0, separator);
    if (prefix === "xmlns") continue;
    // Two prefixes may name one namespace, so a shared local name is refused.
    const local = key.slice(separator + 1);
    if (!prefixes.has(prefix) || localNames.has(local)) return -1;
    localNames.add(local);
  }

  if (text.startsWith("/>", start)) return start + 2;
  open.push({ name: name[0], prefixes });
  return start + 1;
}

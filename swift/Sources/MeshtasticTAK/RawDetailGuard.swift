import Foundation

// The guard on the raw-detail passthrough. It scans Unicode scalars, since
// grapheme clusters can hide a delimiter behind a combining mark.

private typealias Scalars = [Unicode.Scalar]

// Refused anywhere, comments and CDATA included: the declarations CotXmlParser
// refuses a whole document over. A </detail> end tag is refused the same way,
// since extractRawDetailBytes would stop at it.
private let foreignDeclarations = ["<!doctype", "<!entity"]
// Deepest element nesting accepted; libxml2 gives up at 256.
private let maxDepth = 32
private let reservedNamespaces = ["http://www.w3.org/XML/1998/namespace", "http://www.w3.org/2000/xmlns/"]
private let predefinedReferences = ["&amp;", "&lt;", "&gt;", "&quot;", "&apos;"]

private struct OpenElement {
    let name: String
    let prefixes: Set<String>
}

/// The raw-detail bytes as text, or nil if they are not UTF-8.
func decodeRawDetail(_ bytes: Data) -> String? {
    // Decoding repairs bad sequences, so only valid input survives the trip back.
    let text = String(decoding: bytes, as: UTF8.self)
    return text.utf8.elementsEqual(bytes) ? text : nil
}

/// Whether raw-detail text may be emitted verbatim inside `<detail>`:
/// well-formed, namespace-well-formed element content with no DTD (balanced
/// elements, terminated attributes, comments, CDATA and PIs, and no references
/// beyond the predefined and numeric ones). Names must be ASCII, elements nest
/// at most 32 deep and none is named `event`, `xml:space` is `default` or
/// `preserve`, and no `</detail` end tag or DOCTYPE/ENTITY token appears
/// anywhere. The other bindings implement the same rules.
func isRawDetailWellFormed(_ text: String) -> Bool {
    let s = Scalars(text.unicodeScalars)
    let lowered = s.map { "A" <= $0 && $0 <= "Z" ? Unicode.Scalar(UInt8($0.value) + 32) : $0 }
    for i in lowered.indices where lowered[i] == "<" {
        if foreignDeclarations.contains(where: { at(lowered, i, $0) }) { return false }
        if at(lowered, i, "</detail") {
            let next = i + 8
            if next == lowered.count || !(isNameChar(lowered[next]) || lowered[next] == ":") { return false }
        }
    }
    if !s.allSatisfy({ isXmlChar($0.value) }) { return false }
    var open: [OpenElement] = []
    var i = 0
    while i < s.count {
        let next: Int?
        if s[i] == "&" {
            next = skipReference(s, i)
        } else if s[i] != "<" {
            next = at(s, i, "]]>") ? nil : i + 1
        } else if at(s, i, "<!--") {
            next = find(s, "--", from: i + 4).flatMap { at(s, $0, "-->") ? $0 + 3 : nil }
        } else if at(s, i, "<![CDATA[") {
            next = find(s, "]]>", from: i + 9).map { $0 + 3 }
        } else if at(s, i, "<?") {
            next = skipInstruction(s, i)
        } else if at(s, i, "</") {
            next = skipEndTag(s, i, &open)
        } else {
            next = skipStartTag(s, i, &open)
        }
        guard let next else { return false }
        i = next
    }
    return open.isEmpty
}

private func isXmlChar(_ c: UInt32) -> Bool {
    c == 0x9 || c == 0xA || c == 0xD || (0x20...0xD7FF).contains(c)
        || (0xE000...0xFFFD).contains(c) || (0x10000...0x10FFFF).contains(c)
}

private func isSpace(_ c: Unicode.Scalar) -> Bool {
    c == " " || c == "\t" || c == "\r" || c == "\n"
}

private func isNameStart(_ c: Unicode.Scalar) -> Bool {
    ("A" <= c && c <= "Z") || ("a" <= c && c <= "z") || c == "_"
}

private func isNameChar(_ c: Unicode.Scalar) -> Bool {
    isNameStart(c) || ("0" <= c && c <= "9") || c == "." || c == "-"
}

private func at(_ s: Scalars, _ i: Int, _ token: String) -> Bool {
    var j = i
    for scalar in token.unicodeScalars {
        if j >= s.count || s[j] != scalar { return false }
        j += 1
    }
    return true
}

private func find(_ s: Scalars, _ token: String, from: Int) -> Int? {
    var i = from
    while i < s.count {
        if at(s, i, token) { return i }
        i += 1
    }
    return nil
}

private func string(_ s: Scalars, _ range: Range<Int>) -> String {
    String(String.UnicodeScalarView(s[range]))
}

// Element, attribute and PI names are ASCII only: XML parsers disagree about the rest.
private func skipNcName(_ s: Scalars, _ i: Int) -> Int? {
    guard i < s.count, isNameStart(s[i]) else { return nil }
    var end = i + 1
    while end < s.count, isNameChar(s[end]) { end += 1 }
    return end
}

private func skipQName(_ s: Scalars, _ i: Int) -> Int? {
    guard let end = skipNcName(s, i) else { return nil }
    guard at(s, end, ":") else { return end }
    return skipNcName(s, end + 1) ?? end
}

private func skipSpace(_ s: Scalars, _ i: Int) -> Int {
    var end = i
    while end < s.count, isSpace(s[end]) { end += 1 }
    return end
}

/// Index after the reference at `i`, or nil if it is not one XML defines.
private func skipReference(_ s: Scalars, _ i: Int) -> Int? {
    if let named = predefinedReferences.first(where: { at(s, i, $0) }) {
        return i + named.unicodeScalars.count
    }
    guard at(s, i, "&#") else { return nil }
    let hex = at(s, i, "&#x")
    let radix: UInt32 = hex ? 16 : 10
    let from = i + (hex ? 3 : 2)
    var end = from
    var code: UInt32 = 0
    while end < s.count, s[end].isASCII, let digit = Character(s[end]).hexDigitValue, UInt32(digit) < radix {
        // Stops growing once out of range, so a long run of digits cannot overflow.
        code = min(code * radix + UInt32(digit), 0x110000)
        end += 1
    }
    return end > from && at(s, end, ";") && isXmlChar(code) ? end + 1 : nil
}

private func skipInstruction(_ s: Scalars, _ i: Int) -> Int? {
    guard let nameEnd = skipNcName(s, i + 2), string(s, (i + 2)..<nameEnd).lowercased() != "xml",
          let end = find(s, "?>", from: nameEnd), end == nameEnd || isSpace(s[nameEnd])
    else { return nil }
    return end + 2
}

private func skipEndTag(_ s: Scalars, _ i: Int, _ open: inout [OpenElement]) -> Int? {
    guard let nameEnd = skipQName(s, i + 2), let element = open.popLast(),
          element.name == string(s, (i + 2)..<nameEnd)
    else { return nil }
    let end = skipSpace(s, nameEnd)
    return at(s, end, ">") ? end + 1 : nil
}

/// Index after the start or empty-element tag at `i`, or nil if malformed.
private func skipStartTag(_ s: Scalars, _ i: Int, _ open: inout [OpenElement]) -> Int? {
    guard let nameEnd = skipQName(s, i + 1), open.count < maxDepth else { return nil }
    let name = string(s, (i + 1)..<nameEnd)
    // The Kotlin and Swift parsers read an <event> at any depth as the envelope.
    if name.split(separator: ":").last == "event" { return nil }
    var attributes: [String: String] = [:]
    var end = nameEnd
    var start = skipSpace(s, end)
    while !at(s, start, ">") && !at(s, start, "/>") {
        guard start != end, let keyEnd = skipQName(s, start) else { return nil }
        let key = string(s, start..<keyEnd)
        let equals = skipSpace(s, keyEnd)
        guard attributes[key] == nil, at(s, equals, "=") else { return nil }
        let opening = skipSpace(s, equals + 1)
        guard opening < s.count, s[opening] == "\"" || s[opening] == "'",
              let closing = find(s, String(s[opening]), from: opening + 1)
        else { return nil }
        for j in (opening + 1)..<closing {
            if s[j] == "<" || (s[j] == "&" && skipReference(s, j) == nil) { return nil }
        }
        attributes[key] = string(s, (opening + 1)..<closing)
        end = closing + 1
        start = skipSpace(s, end)
    }

    var prefixes = open.last?.prefixes ?? ["xml"]
    for (key, value) in attributes where key == "xmlns" || key.hasPrefix("xmlns:") {
        if value.unicodeScalars.contains("&") || reservedNamespaces.contains(value) { return nil }
        if key == "xmlns" { continue }
        let prefix = String(key.dropFirst(6))
        if value.isEmpty || prefix == "xml" || prefix == "xmlns" { return nil }
        prefixes.insert(prefix)
    }
    if let space = attributes["xml:space"], space != "default" && space != "preserve" { return nil }
    let parts = name.split(separator: ":")
    if parts.count == 2 && !prefixes.contains(String(parts[0])) { return nil }
    var localNames: Set<String> = []
    for key in attributes.keys where !key.hasPrefix("xmlns:") {
        let parts = key.split(separator: ":")
        if parts.count != 2 { continue }
        // Two prefixes may name one namespace, so a shared local name is refused.
        if !prefixes.contains(String(parts[0])) || !localNames.insert(String(parts[1])).inserted { return nil }
    }

    if at(s, start, "/>") { return start + 2 }
    open.append(OpenElement(name: name, prefixes: prefixes))
    return start + 1
}

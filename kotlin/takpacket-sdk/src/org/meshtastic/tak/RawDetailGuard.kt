package org.meshtastic.tak

// Refused anywhere, comments and CDATA included: the declarations CotXmlParser refuses
// a whole document over, and a </detail> at which extractRawDetailBytes would stop.
private val FOREIGN_TEXT = Regex("<!doctype|<!entity|</detail(?![a-z0-9_.:-])")

// Element, attribute and PI names are ASCII only: XML parsers disagree about the rest.
internal const val XML_NCNAME: String = "[A-Za-z_][A-Za-z0-9_.-]*"
internal const val XML_SPACE: String = "[ \t\r\n]"

private val PI_TARGET = Regex(XML_NCNAME)
private val REFERENCE = Regex("&(?:amp|lt|gt|quot|apos|#0*([0-9]{1,7})|#x0*([0-9a-fA-F]{1,6}));")
private const val SPACES = " \t\r\n"
private const val HEX_RADIX = 16
private const val MAX_BMP = 0xFFFF
private const val MAX_CODE_POINT = 0x10FFFF
private val SURROGATES = Char.MIN_SURROGATE.code..Char.MAX_SURROGATE.code

private const val COMMENT_OPEN = "<!--"
private const val CDATA_OPEN = "<![CDATA["
private const val CDATA_CLOSE = "]]>"

/** The raw-detail bytes as text, or "" if they are not UTF-8. */
internal fun decodeRawDetail(bytes: ByteArray): String =
    try {
        bytes.decodeToString(throwOnInvalidSequence = true)
    } catch (_: CharacterCodingException) {
        ""
    }

/**
 * True if raw-detail [text] may be appended verbatim inside `<detail>`: well-formed, namespace-well-formed element
 * content with no DTD (balanced elements, terminated attributes, comments, CDATA and PIs, and no references beyond the
 * predefined and numeric ones). Names must be ASCII, elements nest at most 32 deep and none is named `event`,
 * `xml:space` is `default` or `preserve`, and no `</detail` end tag or DOCTYPE/ENTITY token appears anywhere. The other
 * bindings implement the same rules.
 */
internal fun isRawDetailWellFormed(text: String): Boolean {
    // ASCII case only: full Unicode lowercasing differs between the bindings.
    val lower = text.map { if (it in 'A'..'Z') it.lowercaseChar() else it }.joinToString("")
    if (FOREIGN_TEXT.containsMatchIn(lower) || !text.all(::isXmlChar)) return false
    val open = mutableListOf<OpenElement>()
    var i = 0
    while (i in text.indices) {
        i =
            when {
                text[i] == '&' -> skipReference(text, i)
                text[i] != '<' -> if (text.startsWith(CDATA_CLOSE, i)) -1 else i + 1
                text.startsWith(COMMENT_OPEN, i) -> skipComment(text, i)
                text.startsWith(CDATA_OPEN, i) -> skipPast(text, CDATA_CLOSE, i + CDATA_OPEN.length)
                text.startsWith("<?", i) -> skipInstruction(text, i)
                text.startsWith("</", i) -> skipEndTag(text, i, open)
                else -> skipStartTag(text, i, open)
            }
    }
    return i >= 0 && open.isEmpty()
}

// Surrogates pass: text decoded from UTF-8 only holds them in pairs.
private fun isXmlChar(c: Char): Boolean = (c >= ' ' || c in SPACES) && c != '\uFFFE' && c != '\uFFFF'

/** Index after the reference at [i], or -1 if it is not one XML defines. */
internal fun skipReference(
    text: String,
    i: Int,
): Int {
    val match = REFERENCE.matchAt(text, i) ?: return -1
    val (decimal, hexadecimal) = match.destructured
    val code =
        when {
            decimal.isNotEmpty() -> decimal.toInt()
            hexadecimal.isNotEmpty() -> hexadecimal.toInt(HEX_RADIX)
            else -> null
        }
    val isChar =
        code == null ||
            (code <= MAX_CODE_POINT && code !in SURROGATES && (code > MAX_BMP || isXmlChar(code.toChar())))
    return if (isChar) match.range.last + 1 else -1
}

/** Index after the first [close] at or after [from], or -1 if there is none. */
private fun skipPast(
    text: String,
    close: String,
    from: Int,
): Int {
    val end = text.indexOf(close, from)
    return if (end >= 0) end + close.length else -1
}

// A comment's first "--" must be the one that closes it.
private fun skipComment(
    text: String,
    i: Int,
): Int {
    val end = text.indexOf("--", i + COMMENT_OPEN.length)
    return if (end >= 0 && text.startsWith("-->", end)) end + "-->".length else -1
}

private fun skipInstruction(
    text: String,
    i: Int,
): Int {
    val target = PI_TARGET.matchAt(text, i + "<?".length)
    if (target == null || target.value.lowercase() == "xml") return -1
    val nameEnd = target.range.last + 1
    val separated = text.startsWith("?>", nameEnd) || text.getOrElse(nameEnd) { '?' } in SPACES
    return if (separated) skipPast(text, "?>", nameEnd) else -1
}

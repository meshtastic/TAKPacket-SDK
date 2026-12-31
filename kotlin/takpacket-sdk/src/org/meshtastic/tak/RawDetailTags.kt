package org.meshtastic.tak

// The tag and namespace half of the raw-detail guard.

private const val QNAME = "$XML_NCNAME(?::$XML_NCNAME)?"
private val END_TAG = Regex("</($QNAME)$XML_SPACE*>")
private val START_TAG_NAME = Regex("<($QNAME)")
private const val QUOTED_VALUE = """(?:"([^"<]*)"|'([^'<]*)')"""
private val ATTRIBUTE = Regex("$XML_SPACE+($QNAME)$XML_SPACE*=$XML_SPACE*$QUOTED_VALUE")
private val START_TAG_END = Regex("$XML_SPACE*(/?)>")
private val RESERVED_NAMESPACES = listOf("http://www.w3.org/XML/1998/namespace", "http://www.w3.org/2000/xmlns/")
private const val XMLNS_PREFIXED = "xmlns:"

internal class OpenElement(
    val name: String,
    val prefixes: Set<String>,
)

/** Index after the end tag at [i], or -1 if it does not close the innermost open element. */
internal fun skipEndTag(
    text: String,
    i: Int,
    open: MutableList<OpenElement>,
): Int {
    val tag = END_TAG.matchAt(text, i)
    val matches = tag != null && open.removeLastOrNull()?.name == tag.groupValues[1]
    return if (tag != null && matches) tag.range.last + 1 else -1
}

/** Index after the start or empty-element tag at [i], or -1 if malformed. */
internal fun skipStartTag(
    text: String,
    i: Int,
    open: MutableList<OpenElement>,
): Int {
    // With no name, nothing after the end of the text can match below.
    val name = START_TAG_NAME.matchAt(text, i)
    val attributes = mutableMapOf<String, String>()
    var end = name?.range?.last?.plus(1) ?: text.length
    var repeated = false
    var attribute = ATTRIBUTE.matchAt(text, end)
    while (attribute != null) {
        val (key, doubleQuoted, singleQuoted) = attribute.destructured
        // Only one of the two quoted groups takes part in a match.
        repeated = attributes.put(key, doubleQuoted + singleQuoted) != null || repeated
        end = attribute.range.last + 1
        attribute = ATTRIBUTE.matchAt(text, end)
    }
    val close = START_TAG_END.matchAt(text, end)
    val prefixes = declaredPrefixes(attributes, open.lastOrNull()?.prefixes ?: setOf("xml"))
    val valid =
        !repeated &&
            attributes.values.all(::hasOnlyKnownReferences) &&
            prefixes != null &&
            prefixesResolve(name?.groupValues?.get(1).orEmpty(), attributes.keys, prefixes)
    if (!valid || name == null || close == null) return -1
    if (close.groupValues[1].isEmpty()) open.add(OpenElement(name.groupValues[1], prefixes.orEmpty()))
    return close.range.last + 1
}

private fun hasOnlyKnownReferences(value: String): Boolean = value.indices.all { value[it] != '&' || skipReference(value, it) >= 0 }

/** [inherited] plus the prefixes [attributes] declare, or null if a declaration is illegal. */
private fun declaredPrefixes(
    attributes: Map<String, String>,
    inherited: Set<String>,
): Set<String>? {
    val declarations = attributes.filterKeys { it == "xmlns" || it.startsWith(XMLNS_PREFIXED) }
    val prefixed = declarations.filterKeys { it != "xmlns" }.mapKeys { it.key.removePrefix(XMLNS_PREFIXED) }
    val illegal =
        declarations.values.any { '&' in it || it in RESERVED_NAMESPACES } ||
            prefixed.any { (prefix, uri) -> uri.isEmpty() || prefix == "xml" || prefix == "xmlns" }
    return if (illegal) null else inherited + prefixed.keys
}

private fun prefixesResolve(
    element: String,
    attributes: Set<String>,
    prefixes: Set<String>,
): Boolean {
    val prefixed = attributes.filter { ':' in it && !it.startsWith(XMLNS_PREFIXED) }
    // Two prefixes may name one namespace, so a shared local name is refused.
    return (':' !in element || element.substringBefore(':') in prefixes) &&
        prefixed.all { it.substringBefore(':') in prefixes } &&
        prefixed.map { it.substringAfter(':') }.toSet().size == prefixed.size
}

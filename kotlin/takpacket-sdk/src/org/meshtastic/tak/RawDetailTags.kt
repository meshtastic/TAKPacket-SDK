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
private val XML_SPACE_VALUES = listOf("default", "preserve")

// Deepest element nesting accepted; libxml2 gives up at 256.
private const val MAX_DEPTH = 32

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

private class Attributes(
    val values: Map<String, String>,
    val repeated: Boolean,
    val end: Int,
)

private fun readAttributes(
    text: String,
    from: Int,
): Attributes {
    val values = mutableMapOf<String, String>()
    var repeated = false
    var end = from
    var attribute = ATTRIBUTE.matchAt(text, end)
    while (attribute != null) {
        val (key, doubleQuoted, singleQuoted) = attribute.destructured
        // Only one of the two quoted groups takes part in a match.
        repeated = values.put(key, doubleQuoted + singleQuoted) != null || repeated
        end = attribute.range.last + 1
        attribute = ATTRIBUTE.matchAt(text, end)
    }
    return Attributes(values, repeated, end)
}

/** Whether [element] may open inside [depth] open elements with these [attributes]. */
private fun isAllowed(
    element: String,
    depth: Int,
    attributes: Attributes,
): Boolean =
    depth < MAX_DEPTH &&
        // The Kotlin and Swift parsers read an <event> at any depth as the envelope.
        element.substringAfter(':') != "event" &&
        !attributes.repeated &&
        attributes.values["xml:space"].let { it == null || it in XML_SPACE_VALUES } &&
        attributes.values.values.all(::hasOnlyKnownReferences)

/** Index after the start or empty-element tag at [i], or -1 if malformed. */
internal fun skipStartTag(
    text: String,
    i: Int,
    open: MutableList<OpenElement>,
): Int {
    // With no name, nothing after the end of the text can match below.
    val name = START_TAG_NAME.matchAt(text, i)
    val elementName = name?.groupValues?.get(1).orEmpty()
    val attributes = readAttributes(text, name?.range?.last?.plus(1) ?: text.length)
    val close = START_TAG_END.matchAt(text, attributes.end)
    val prefixes = declaredPrefixes(attributes.values, open.lastOrNull()?.prefixes ?: setOf("xml"))
    val valid =
        isAllowed(elementName, open.size, attributes) &&
            prefixes != null &&
            prefixesResolve(elementName, attributes.values.keys, prefixes)
    if (!valid || name == null || close == null) return -1
    if (close.groupValues[1].isEmpty()) open.add(OpenElement(elementName, prefixes.orEmpty()))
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

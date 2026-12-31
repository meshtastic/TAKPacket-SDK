using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;

namespace Meshtastic.TAK;

/// <summary>The guard on the raw-detail passthrough.</summary>
internal static class RawDetailGuard
{
    // Refused anywhere, comments and CDATA included: the declarations CotXmlParser refuses
    // a whole document over, and a </detail> at which ExtractRawDetailBytes would stop.
    private static readonly Regex ForeignText =
        new(@"<!doctype|<!entity|</detail(?![a-z0-9_.:\-])", RegexOptions.CultureInvariant);

    // Deepest element nesting accepted; libxml2 gives up at 256.
    private const int MaxDepth = 32;

    private static readonly string[] ReservedNamespaces =
        { "http://www.w3.org/XML/1998/namespace", "http://www.w3.org/2000/xmlns/" };

    // Element, attribute and PI names are ASCII only: XML parsers disagree about the rest.
    // \G anchors a match at the index it starts from.
    private const string NcName = @"[A-Za-z_][A-Za-z0-9_.\-]*";
    private static readonly Regex PiTarget = new(@"\G" + NcName, RegexOptions.CultureInvariant);
    private static readonly Regex QName = new(@"\G" + NcName + "(?::" + NcName + ")?", RegexOptions.CultureInvariant);
    private static readonly Regex Space = new(@"\G[ \t\r\n]*", RegexOptions.CultureInvariant);
    private static readonly Regex Reference = new(@"\G&(?:amp|lt|gt|quot|apos|#([0-9]+)|#x([0-9a-fA-F]+));", RegexOptions.CultureInvariant);

    private static readonly UTF8Encoding StrictUtf8 = new(false, true);

    private sealed record OpenElement(string Name, HashSet<string> Prefixes);

    /// <summary>The raw-detail bytes as text, or "" if they are not UTF-8.</summary>
    public static string Decode(byte[] bytes)
    {
        try
        {
            return StrictUtf8.GetString(bytes);
        }
        catch (DecoderFallbackException)
        {
            return "";
        }
    }

    /// <summary>
    /// True when raw-detail text may be re-emitted verbatim as the inner content of
    /// the one <c>&lt;detail&gt;</c> element being built.
    /// </summary>
    /// <remarks>
    /// The text must be well-formed, namespace-well-formed element content with no
    /// DTD: balanced elements, terminated attributes, comments, CDATA and PIs, and
    /// no references beyond the predefined and numeric ones. Names must be ASCII,
    /// elements nest at most 32 deep and none is named <c>event</c>,
    /// <c>xml:space</c> is <c>default</c> or <c>preserve</c>, and no
    /// <c>&lt;/detail</c> end tag or DOCTYPE/ENTITY token appears anywhere. The
    /// other bindings implement the same rules.
    /// </remarks>
    public static bool IsWellFormed(string text)
    {
        // ASCII case only: full Unicode lowercasing differs between the bindings.
        var lower = new string(text.Select(c => c is >= 'A' and <= 'Z' ? (char)(c + 32) : c).ToArray());
        if (ForeignText.IsMatch(lower)) return false;
        if (!text.All(IsXmlChar)) return false;
        var open = new Stack<OpenElement>();
        var i = 0;
        while (i < text.Length)
        {
            if (text[i] == '&') i = SkipReference(text, i);
            else if (text[i] != '<') i = At(text, i, "]]>") ? -1 : i + 1;
            else if (At(text, i, "<!--")) i = SkipComment(text, i);
            else if (At(text, i, "<![CDATA[")) i = SkipCdata(text, i);
            else if (At(text, i, "<?")) i = SkipInstruction(text, i);
            else if (At(text, i, "</")) i = SkipEndTag(text, i, open);
            else i = SkipStartTag(text, i, open);
            if (i < 0) return false;
        }
        return open.Count == 0;
    }

    // Surrogates pass: text decoded from UTF-8 only holds them in pairs.
    private static bool IsXmlChar(char c) => (c >= ' ' || c is '\t' or '\n' or '\r') && c is not ('\uFFFE' or '\uFFFF');

    private static bool At(string text, int i, string token) =>
        i <= text.Length - token.Length && string.CompareOrdinal(text, i, token, 0, token.Length) == 0;

    private static int SkipSpace(string text, int i) => i + Space.Match(text, i).Length;

    /// <summary>Index after the reference at <paramref name="i"/>, or -1 if it is not one XML defines.</summary>
    private static int SkipReference(string text, int i)
    {
        var match = Reference.Match(text, i);
        if (!match.Success) return -1;
        var end = i + match.Length;
        var decimalDigits = match.Groups[1];
        var hexDigits = match.Groups[2];
        if (!decimalDigits.Success && !hexDigits.Success) return end;
        var digits = (decimalDigits.Success ? decimalDigits : hexDigits).Value.TrimStart('0');
        if (digits.Length is 0 or > 7) return -1;
        var code = int.Parse(
            digits,
            decimalDigits.Success ? NumberStyles.None : NumberStyles.AllowHexSpecifier,
            CultureInfo.InvariantCulture);
        if (code > 0x10FFFF || code is >= 0xD800 and <= 0xDFFF) return -1;
        return code > 0xFFFF || IsXmlChar((char)code) ? end : -1;
    }

    private static int SkipComment(string text, int i)
    {
        var end = text.IndexOf("--", i + 4, StringComparison.Ordinal);
        return end >= 0 && At(text, end, "-->") ? end + 3 : -1;
    }

    private static int SkipCdata(string text, int i)
    {
        var end = text.IndexOf("]]>", i + 9, StringComparison.Ordinal);
        return end >= 0 ? end + 3 : -1;
    }

    private static int SkipInstruction(string text, int i)
    {
        var target = PiTarget.Match(text, i + 2);
        if (!target.Success || target.Value.Equals("xml", StringComparison.OrdinalIgnoreCase)) return -1;
        var nameEnd = i + 2 + target.Length;
        var end = text.IndexOf("?>", nameEnd, StringComparison.Ordinal);
        if (end < 0 || (end != nameEnd && text[nameEnd] is not (' ' or '\t' or '\r' or '\n'))) return -1;
        return end + 2;
    }

    private static int SkipEndTag(string text, int i, Stack<OpenElement> open)
    {
        var name = QName.Match(text, i + 2);
        if (!name.Success || !open.TryPop(out var element) || element.Name != name.Value) return -1;
        var end = SkipSpace(text, i + 2 + name.Length);
        return At(text, end, ">") ? end + 1 : -1;
    }

    /// <summary>Index after the start or empty-element tag at <paramref name="i"/>, or -1 if malformed.</summary>
    private static int SkipStartTag(string text, int i, Stack<OpenElement> open)
    {
        var name = QName.Match(text, i + 1);
        // The Kotlin and Swift parsers read an <event> at any depth as the envelope.
        if (!name.Success || open.Count >= MaxDepth || name.Value.Split(':')[^1] == "event") return -1;
        var attributes = new Dictionary<string, string>(StringComparer.Ordinal);
        var end = i + 1 + name.Length;
        var start = SkipSpace(text, end);
        while (!At(text, start, ">") && !At(text, start, "/>"))
        {
            var attribute = QName.Match(text, start);
            if (start == end || !attribute.Success || attributes.ContainsKey(attribute.Value)) return -1;
            var equals = SkipSpace(text, start + attribute.Length);
            if (!At(text, equals, "=")) return -1;
            var opening = SkipSpace(text, equals + 1);
            if (opening >= text.Length || text[opening] is not ('"' or '\'')) return -1;
            var closing = text.IndexOf(text[opening], opening + 1);
            if (closing < 0) return -1;
            var value = text[(opening + 1)..closing];
            if (value.Contains('<')) return -1;
            for (var r = value.IndexOf('&'); r >= 0; r = value.IndexOf('&', r + 1))
            {
                if (SkipReference(value, r) < 0) return -1;
            }
            attributes.Add(attribute.Value, value);
            end = closing + 1;
            start = SkipSpace(text, end);
        }

        var prefixes = open.TryPeek(out var parent)
            ? new HashSet<string>(parent.Prefixes, StringComparer.Ordinal)
            : new HashSet<string>(StringComparer.Ordinal) { "xml" };
        foreach (var (key, value) in attributes)
        {
            if (key != "xmlns" && !key.StartsWith("xmlns:", StringComparison.Ordinal)) continue;
            if (value.Contains('&') || ReservedNamespaces.Contains(value)) return -1;
            if (key == "xmlns") continue;
            var prefix = key[6..];
            if (value.Length == 0 || prefix is "xml" or "xmlns") return -1;
            prefixes.Add(prefix);
        }
        if (attributes.TryGetValue("xml:space", out var space) && space is not ("default" or "preserve")) return -1;
        var colon = name.Value.IndexOf(':');
        if (colon >= 0 && !prefixes.Contains(name.Value[..colon])) return -1;
        var localNames = new HashSet<string>(StringComparer.Ordinal);
        foreach (var key in attributes.Keys)
        {
            var separator = key.IndexOf(':');
            if (separator < 0 || key.StartsWith("xmlns:", StringComparison.Ordinal)) continue;
            // Two prefixes may name one namespace, so a shared local name is refused.
            if (!prefixes.Contains(key[..separator]) || !localNames.Add(key[(separator + 1)..])) return -1;
        }

        if (At(text, start, "/>")) return start + 2;
        open.Push(new OpenElement(name.Value, prefixes));
        return start + 1;
    }
}

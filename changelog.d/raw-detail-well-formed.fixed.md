- All five bindings now emit a `raw_detail` fragment only if it is well-formed XML element
  content, so a truncated or unbalanced fragment no longer yields an event that will not parse.
  A fragment that fails is dropped and the rest of the event is built as before. Also dropped:
  bytes that are not UTF-8, undeclared namespace prefixes, undefined entities, non-ASCII element
  or attribute names, an `xmlns` value containing `&`, a redeclared `xml` or `xmlns` prefix, one
  local attribute name under two prefixes, `xml:space` other than `default` or `preserve`,
  nesting past 32 elements, an element named `event`, and any `</detail` end tag or
  `<!DOCTYPE`/`<!ENTITY` text, even in a comment. Elements such as `<details/>` and
  `<eventData/>`, previously dropped, are now kept.

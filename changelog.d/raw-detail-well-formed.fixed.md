- All five bindings now emit a `raw_detail` fragment only if it is well-formed XML element
  content, so a truncated or unbalanced fragment no longer yields an event that will not parse.
  A fragment that fails is dropped and the rest of the event is built as before. Fragments that
  are not UTF-8, use an undeclared namespace prefix or an undefined entity, or use non-ASCII
  element or attribute names are dropped too.

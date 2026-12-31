- Kotlin builds on `org.meshtastic:protobufs` 2.8.4, whose `TAKPacketV2` has
  `detection` (tag 47) as a generated field. `TakPacketV2Serializer.deserialize`
  no longer fails a whole packet whose tag 47, or a field inside it, is in the
  wrong wire type when the consumer's protobufs is 2.8.4 or newer: the field is
  skipped, as the other bindings skip it.

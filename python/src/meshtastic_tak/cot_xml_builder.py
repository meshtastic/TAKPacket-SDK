"""Builds CoT XML event strings from TAKPacketV2 protobuf messages."""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
from . import atak_pb2
from . import atak_palette
from .cot_type_mapper import CotTypeMapper
from . import detection_xml
from . import start_epoch

_TEAM_ENUM_TO_NAME = {
    1: "White", 2: "Yellow", 3: "Orange", 4: "Magenta",
    5: "Red", 6: "Maroon", 7: "Purple", 8: "Dark Blue",
    9: "Blue", 10: "Cyan", 11: "Teal", 12: "Green",
    13: "Dark Green", 14: "Brown",
}

_ROLE_ENUM_TO_NAME = {
    1: "Team Member", 2: "Team Lead", 3: "HQ",
    4: "Sniper", 5: "Medic", 6: "ForwardObserver",
    7: "RTO", 8: "K9",
}

_GEO_SRC_NAME = {1: "GPS", 2: "USER", 3: "NETWORK"}

_ROUTE_METHOD_INT_TO_NAME = {
    1: "Driving", 2: "Walking", 3: "Flying", 4: "Swimming", 5: "Watercraft",
}
_ROUTE_DIRECTION_INT_TO_NAME = {1: "Infil", 2: "Exfil"}
_BEARING_REF_INT_TO_NAME = {1: "M", 2: "T", 3: "G"}

# DrawnShape.Kind
_SHAPE_KIND_CIRCLE = 1
_SHAPE_KIND_RANGING_CIRCLE = 6
_SHAPE_KIND_BULLSEYE = 7
_SHAPE_KIND_ELLIPSE = 8


def _esc(value: str) -> str:
    """Escape ``value`` for an XML attribute value or element body.

    Writes ``& < > " '`` as ``&amp; &lt; &gt; &quot; &apos;``, the same five
    entities as Kotlin's ``CotXmlBuilder.esc``. Every attribute this builder
    writes is double-quoted, so a bare ``"`` in a value would end the attribute
    early and leave the receiver with XML it cannot parse.
    ``xml.sax.saxutils.escape`` alone handles only ``& < >``. Element bodies go
    through the same helper, as they do in Kotlin.
    """
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _argb_to_abgr_hex(argb: int) -> str:
    """Convert ARGB int to ABGR hex string (KML color format)."""
    a = (argb >> 24) & 0xFF
    r = (argb >> 16) & 0xFF
    g = (argb >> 8) & 0xFF
    b = argb & 0xFF
    return f"{a:02x}{b:02x}{g:02x}{r:02x}"

# DrawnShape.StyleMode
_STYLE_UNSPECIFIED = 0
_STYLE_STROKE_ONLY = 1
_STYLE_FILL_ONLY = 2
_STYLE_STROKE_AND_FILL = 3


def _argb_to_signed(argb: int) -> int:
    """Convert unsigned 32-bit ARGB to signed int32 for ATAK XML serialization.

    ATAK writes `<strokeColor value="-1"/>` for white (0xFFFFFFFF), so the
    builder must emit values in signed form. Python ints are arbitrary
    precision; this just reinterprets the low 32 bits as signed.
    """
    argb &= 0xFFFFFFFF
    return argb - 0x100000000 if argb >= 0x80000000 else argb


def _as_int32(value: int) -> int:
    """Read a uint32 field as the signed int32 that Kotlin's ``Int`` prints."""
    value &= 0xFFFFFFFF
    return value - 0x100000000 if value >= 0x80000000 else value


def _detection_token(tokens: dict, value: int) -> str | None:
    """A ``<__detection>`` enum value's token; ``None`` for 0 (Unspecified) or a value without one."""
    return tokens.get(value) if value else None


# Tag tokens that can never appear inside one <detail> element's content.
_RAW_DETAIL_FOREIGN_TOKENS = ("<event", "</event", "<detail", "</detail")


def _raw_detail_is_well_formed(text: str) -> bool:
    """Report whether decoded raw-detail text may be emitted verbatim.

    These bytes are the inner content of ONE ``<detail>`` element. Well-formed
    CoT escapes a literal ``<`` as ``&lt;``, so this inner content can never
    legitimately carry an ``<event>`` or ``<detail>`` tag token. When one is
    present the fragment is malformed: re-emitting it verbatim would unbalance
    the enclosing ``<detail>``/``<event>`` wrapper and yield a document the
    receiver cannot parse as a single event.
    """
    lowered = text.lower()
    return not any(token in lowered for token in _RAW_DETAIL_FOREIGN_TOKENS)


class CotXmlBuilder:
    """Builds a CoT XML event string from a ``TAKPacketV2`` protobuf message.

    The inverse of :class:`~meshtastic_tak.cot_xml_parser.CotXmlParser`:
    reconstructs the ``<event>`` envelope and ``<detail>`` subtree, expanding
    whichever payload variant the packet carries (or emitting a bare PLI event
    when none is set). Units are converted back to ATAK's expectations: speed
    cm/s -> m/s, course degrees * 100 -> degrees, coordinates degrees * 1e7 ->
    degrees, shape radii cm -> meters. The builder is stateless across calls.
    """

    def build(self, packet: atak_pb2.TAKPacketV2) -> str:
        """Render a ``TAKPacketV2`` message as a CoT XML event string.

        Emits the ``<event>`` envelope, ``<point>``, and a ``<detail>`` block
        whose children depend on the packet's payload variant. ``time`` and
        ``start`` carry the sender's own ``start`` when ``start_epoch_lo14`` is
        present and reconstructs plausibly, falling back to "now" otherwise, and
        ``stale`` is derived from "now" plus ``stale_seconds`` (with a 45-second
        floor) regardless, so an honest ``start`` never shortens an event's life. Colors are emitted in
        ATAK's signed-int32 form, resolving the palette ``Team`` enum to its
        canonical ARGB and falling back to the exact ``_argb`` bits for custom
        colors. Default TAK endpoints are reproduced so the output matches real ATAK captures.

        Args:
            packet: The packet to render.

        Returns:
            A multi-line CoT XML ``<event>`` document with an XML declaration.
            Callers targeting the TAK TCP stream typically pass the result
            through
            :func:`~meshtastic_tak.cot_mesh_sanitizer.normalize_cot_xml`.
        """
        now = datetime.now(timezone.utc)
        stale_secs = max(packet.stale_seconds, 45)
        # `stale` stays measured from ARRIVAL, deliberately unaffected by the recovered
        # start. Deriving it from `start` instead would cut an event's visibility by
        # however long it spent in transit, and one that took longer than its own
        # window would arrive nearly expired. Only `time`/`start` become honest here.
        stale = now + timedelta(seconds=stale_secs)
        # Prefer the sender's own `start`. Without it every packet decodes as current,
        # so a report delayed on the mesh outranks a newer one that arrived promptly,
        # and nothing downstream can order two reports for one UID.
        start = now
        if packet.HasField("start_epoch_lo14"):
            recovered = start_epoch.reconstruct(
                packet.start_epoch_lo14, int(now.timestamp())
            )
            if recovered is not None:
                start = datetime.fromtimestamp(recovered, timezone.utc)
        time_str = start.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        stale_str = stale.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

        cot_type = CotTypeMapper.type_to_string(packet.cot_type_id) or packet.cot_type_str or ""
        # Missing/Unspecified how falls back to "m-g".
        how = CotTypeMapper.how_to_string(packet.how) or "m-g"
        lat = packet.latitude_i / 1e7
        lon = packet.longitude_i / 1e7
        if (packet.WhichOneof("payload_variant") == "route"
                and packet.latitude_i == 0 and packet.longitude_i == 0
                and len(packet.route.links) > 0):
            lat = packet.route.links[0].point.lat_delta_i / 1e7
            lon = packet.route.links[0].point.lon_delta_i / 1e7
        # ce carries a detection's horizontal uncertainty; anything else keeps CoT's "unknown".
        ce = detection_xml.UNKNOWN_CE
        if packet.HasField("detection") and _as_int32(packet.detection.cep_m) > 0:
            ce = _as_int32(packet.detection.cep_m)

        lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            f'<event version="2.0" uid="{_esc(packet.uid)}" type="{_esc(cot_type)}" '
            f'how="{_esc(how)}" time="{time_str}" start="{time_str}" stale="{stale_str}">',
            f'  <point lat="{lat}" lon="{lon}" hae="{packet.altitude}" ce="{ce}" le="9999999"/>',
            '  <detail>',
        ]

        variant = packet.WhichOneof("payload_variant")
        is_route = variant == "route"
        # v0.3.2: skip <contact> for TAKTALK m-t-t and y- — real ATAK never
        # emits a top-level <contact> on those shapes. m-t-t carries sender
        # via <callsign>SENDER</callsign> inside <detail>; y- uses
        # <sender-callsign>. Synthesizing a phantom <contact> bloats the
        # wire ~35 bytes and produces XML that doesn't match captures.
        is_taktalk_shape = variant in ("taktalk", "taktalk_room")
        if packet.callsign and not is_route and not is_taktalk_shape:
            # Always "*:-1:stcp" = TAK "reply via this server" — required so ATAK routes
            # directed GeoChat / TAK-Talk back down the server stream. A concrete host
            # breaks it, and packets from older senders may still carry one, so any
            # endpoint on the packet is ignored here. The constant needs no escaping.
            parts = [f'callsign="{_esc(packet.callsign)}"', 'endpoint="*:-1:stcp"']
            if packet.phone: parts.append(f'phone="{_esc(packet.phone)}"')
            lines.append(f'    <contact {" ".join(parts)}/>')

        team_name = _TEAM_ENUM_TO_NAME.get(packet.team)
        role_name = _ROLE_ENUM_TO_NAME.get(packet.role)
        if team_name or role_name:
            parts = []
            if role_name: parts.append(f'role="{role_name}"')
            if team_name: parts.append(f'name="{team_name}"')
            lines.append(f'    <__group {" ".join(parts)}/>')

        if packet.battery > 0:
            lines.append(f'    <status battery="{packet.battery}"/>')

        if packet.speed > 0 or packet.course > 0:
            lines.append(f'    <track speed="{packet.speed / 100.0}" course="{packet.course / 100.0}"/>')

        if packet.tak_version or packet.tak_platform:
            parts = []
            if packet.tak_device: parts.append(f'device="{_esc(packet.tak_device)}"')
            if packet.tak_platform: parts.append(f'platform="{_esc(packet.tak_platform)}"')
            if packet.tak_os: parts.append(f'os="{_esc(packet.tak_os)}"')
            if packet.tak_version: parts.append(f'version="{_esc(packet.tak_version)}"')
            lines.append(f'    <takv {" ".join(parts)}/>')

        if packet.geo_src or packet.alt_src:
            gs = _GEO_SRC_NAME.get(packet.geo_src, "???")
            als = _GEO_SRC_NAME.get(packet.alt_src, "???")
            lines.append(f'    <precisionlocation geopointsrc="{gs}" altsrc="{als}"/>')

        if packet.device_callsign:
            lines.append(f'    <uid Droid="{_esc(packet.device_callsign)}"/>')

        # Weather annotation, for any event type. temperature is always written;
        # a zero wind direction or speed reads as unset.
        if packet.HasField("environment"):
            env = packet.environment
            parts = [f'temperature="{env.temperature_c_x10 / 10.0}"']
            if env.wind_direction_deg:
                parts.append(f'windDirection="{_as_int32(env.wind_direction_deg)}"')
            if env.wind_speed_cm_s:
                parts.append(f'windSpeed="{_as_int32(env.wind_speed_cm_s) / 100.0}"')
            lines.append(f'    <environment {" ".join(parts)}/>')

        # Sensor cone geometry, for any event type. range is written whenever it
        # is present, even as 0; absent, the receiver applies ATAK-CIV's 100 m
        # default. A zero vfov or roll reads as unset. No type attribute: the
        # parser infers the type from model.
        if packet.HasField("sensor_fov"):
            s = packet.sensor_fov
            parts = [f'azimuth="{_as_int32(s.azimuth_deg)}"']
            if s.HasField("range_m"):
                parts.append(f'range="{_as_int32(s.range_m)}"')
            parts.append(f'fov="{_as_int32(s.fov_horizontal_deg)}"')
            if s.fov_vertical_deg:
                parts.append(f'vfov="{_as_int32(s.fov_vertical_deg)}"')
            parts.append(f'elevation="{s.elevation_deg}"')
            if s.roll_deg:
                parts.append(f'roll="{s.roll_deg}"')
            if s.model:
                parts.append(f'model="{_esc(s.model)}"')
            lines.append(f'    <sensor {" ".join(parts)}/>')

        # Passive-sensor detection, for any event type like the two annotations above.
        if packet.HasField("detection"):
            self._emit_detection(lines, packet.detection)

        # Payload-specific
        which = packet.WhichOneof("payload_variant")
        if which == "chat":
            chat = packet.chat
            if chat.receipt_type != 0 and chat.receipt_for_uid:
                lines.append(
                    f'    <link uid="{_esc(chat.receipt_for_uid)}" '
                    f'relation="p-p" type="b-t-f"/>'
                )
            else:
                # Reconstruct the full __chat element that ATAK/iTAK needs
                # for routing and display. GeoChat event UID format:
                # GeoChat.{senderUid}.{chatroom}.{messageId}
                gc_parts = packet.uid.split(".", 3)
                if len(gc_parts) == 4 and gc_parts[0] == "GeoChat":
                    sender_uid = gc_parts[1]
                    chatroom = gc_parts[2]
                    msg_id = gc_parts[3]
                    sender_cs = (chat.to_callsign or packet.callsign or "UNKNOWN")
                    lines.append(
                        f'    <__chat parent="RootContactGroup" groupOwner="false"'
                        f' messageId="{_esc(msg_id)}" chatroom="{_esc(chatroom)}"'
                        f' id="{_esc(chatroom)}" senderCallsign="{_esc(sender_cs)}">'
                    )
                    lines.append(
                        f'      <chatgrp uid0="{_esc(sender_uid)}"'
                        f' uid1="{_esc(chatroom)}" id="{_esc(chatroom)}"/>'
                    )
                    lines.append('    </__chat>')
                    lines.append(
                        f'    <link uid="{_esc(sender_uid)}"'
                        f' type="a-f-G-U-C" relation="p-p"/>'
                    )
                    lines.append(
                        f'    <__serverdestination destinations='
                        f'"0.0.0.0:4242:tcp:{_esc(sender_uid)}"/>'
                    )
                    lines.append(
                        f'    <remarks source="BAO.F.ATAK.{_esc(sender_uid)}"'
                        f' to="{_esc(chatroom)}" time="{time_str}">'
                        f'{_esc(chat.message)}</remarks>'
                    )
                else:
                    lines.append(f'    <remarks>{_esc(chat.message)}</remarks>')
                # TAKTALK-flavored sidecars. proto3-optional means
                # HasField() distinguishes "absent" from "explicit empty".
                # voice_profile_id being present-with-empty-content
                # re-emits as the self-closing <voice_profile_id/> marker.
                has_voice_profile = chat.HasField("voice_profile_id")
                is_taktalk = (
                    has_voice_profile or chat.HasField("lang") or chat.HasField("room_id")
                )
                if is_taktalk:
                    if has_voice_profile:
                        if chat.voice_profile_id:
                            lines.append(
                                f'    <voice_profile_id>'
                                f'{_esc(chat.voice_profile_id)}'
                                f'</voice_profile_id>'
                            )
                        else:
                            lines.append('    <voice_profile_id/>')
                    if packet.callsign:
                        lines.append(
                            f'    <callsign>{_esc(packet.callsign)}</callsign>'
                        )
                    if chat.lang:
                        lines.append(f'    <Ea>{_esc(chat.lang)}</Ea>')
                    if chat.room_id:
                        lines.append(f'    <roomId>{_esc(chat.room_id)}</roomId>')
        elif which == "taktalk":
            # TAKTALK m-t-t voice/text message. Element-body shape matches
            # what ATAK + the TAKTALK plugin emit so the receiver's plugin
            # parses it natively.
            tt = packet.taktalk
            if packet.callsign:
                lines.append(f'    <callsign>{_esc(packet.callsign)}</callsign>')
            if tt.lang:
                lines.append(f'    <lang>{_esc(tt.lang)}</lang>')
            lines.append(f'    <text>{_esc(tt.text)}</text>')
            if tt.chatroom_id:
                lines.append(
                    f'    <chatroom-id>{_esc(tt.chatroom_id)}</chatroom-id>'
                )
            if tt.from_voice:
                lines.append('    <voice/>')
        elif which == "taktalk_room":
            # TAKTALK y- room/membership broadcast.
            # v0.3.2: reconstitute <sender-callsign> from envelope
            # packet.callsign rather than the deprecated payload field —
            # the sender identity is always equal to packet.callsign in
            # valid packets, so the duplicate wire byte was redundant. The
            # parser routes <sender-callsign> into packet.callsign on the
            # way in; here we route it back out.
            room = packet.taktalk_room
            if packet.callsign:
                lines.append(
                    f'    <sender-callsign>'
                    f'{_esc(packet.callsign)}'
                    f'</sender-callsign>'
                )
            if room.room_id:
                lines.append(
                    f'    <chatroom-id>{_esc(room.room_id)}</chatroom-id>'
                )
            if room.room_name:
                lines.append(
                    f'    <chatroom-name>{_esc(room.room_name)}</chatroom-name>'
                )
            if room.participants:
                joined = ",".join(room.participants)
                lines.append(
                    f'    <chatroom-participants>'
                    f'{_esc(joined)}'
                    f'</chatroom-participants>'
                )
        elif which == "aircraft":
            ac = packet.aircraft
            if ac.icao:
                parts = [f'icao="{_esc(ac.icao)}"']
                if ac.registration: parts.append(f'reg="{_esc(ac.registration)}"')
                if ac.flight: parts.append(f'flight="{_esc(ac.flight)}"')
                if ac.category: parts.append(f'cat="{_esc(ac.category)}"')
                if ac.cot_host_id: parts.append(f'cot_host_id="{_esc(ac.cot_host_id)}"')
                lines.append(f'    <_aircot_ {" ".join(parts)}/>')
                if ac.squawk > 0:
                    rparts = []
                    if ac.icao: rparts.append(f'ICAO: {ac.icao}')
                    if ac.registration: rparts.append(f'REG: {ac.registration}')
                    if ac.aircraft_type: rparts.append(f'Type: {ac.aircraft_type}')
                    rparts.append(f'Squawk: {ac.squawk}')
                    if ac.flight: rparts.append(f'Flight: {ac.flight}')
                    lines.append(f'    <remarks>{_esc(" ".join(rparts))}</remarks>')
                if ac.rssi_x10 != 0:
                    rssi_val = ac.rssi_x10 / 10.0
                    gps_attr = ' gps="true"' if ac.gps else ''
                    lines.append(f'    <_radio rssi="{rssi_val}"{gps_attr}/>')
        elif which == "shape":
            self._emit_shape(lines, packet.shape, packet.latitude_i, packet.longitude_i, packet.uid)
        elif which == "marker":
            self._emit_marker(lines, packet.marker)
        elif which == "rab":
            self._emit_rab(lines, packet.rab, packet.latitude_i, packet.longitude_i)
        elif which == "route":
            self._emit_route(lines, packet.route, packet.latitude_i, packet.longitude_i, packet.uid, packet.remarks, packet.callsign)
        elif which == "casevac":
            self._emit_casevac(lines, packet.casevac)
        elif which == "emergency":
            self._emit_emergency(lines, packet.emergency)
        elif which == "task":
            self._emit_task(lines, packet.task)
        elif which == "raw_detail":
            # Raw-detail fallback path: emit the raw bytes verbatim as the
            # inner content of <detail>.  No re-escaping — bytes pass
            # through so the receiver round trip stays byte-exact with the
            # source XML.  A fragment carrying an <event>/<detail> tag token
            # cannot be the content of a single <detail>, so it is dropped
            # rather than re-emitted: keeping it would unbalance the wrapper
            # and leave the receiver unable to parse the document as one
            # event.  Every other part of the event is still built normally.
            if packet.raw_detail:
                text = packet.raw_detail.decode("utf-8", errors="replace")
                if text and _raw_detail_is_well_formed(text):
                    lines.append(text)

        # Emit <remarks> for non-Chat/non-Aircraft/non-Route types that carried remarks text.
        # Chat uses GeoChat.message; Aircraft synthesizes from ICAO fields; Route handles
        # remarks in its own block above. TAKTALK variants own their detail emission too —
        # m-t-t and y- don't carry <remarks>. All other types emit here.
        if packet.remarks and which not in (
            "chat", "aircraft", "route", "taktalk", "taktalk_room",
        ):
            lines.append(f'    <remarks>{_esc(packet.remarks)}</remarks>')

        # Directed-routing recipient list (<marti><dest callsign='X'/>…</marti>).
        # Emit last among <detail> children to match ATAK's element ordering.
        # TAKTALK gates voice TTS playback on this list matching the receiver's
        # callsign, so dropping it silently breaks voice messaging end-to-end.
        if packet.HasField("marti") and packet.marti.dest_callsign:
            dest_tags = "".join(
                f'<dest callsign="{_esc(d)}"/>' for d in packet.marti.dest_callsign
            )
            lines.append(f'    <marti>{dest_tags}</marti>')

        lines.append('  </detail>')
        lines.append('</event>')

        return "\n".join(lines)

    # --- Typed geometry emitters ----------------------------------------

    def _emit_shape(self, lines: list, shape, event_lat_i: int, event_lon_i: int, uid: str = "") -> None:
        """Append a DrawnShape's ``<detail>`` children to ``lines``.

        Circles/ranging-circles/bullseyes/ellipses emit a ``<shape>`` with a
        nested ``<ellipse>`` (radii cm -> meters) and a KML style ``<link>``;
        rectangles/polygons/freeform/telestrations emit one ``<link point>``
        per vertex, rehydrating each vertex from its packed lat/lon delta plus
        the event coordinate. Stroke/fill colors are resolved through the
        palette and emitted in ATAK's signed-int32 form. Mutates ``lines`` in
        place.

        Args:
            lines: The output line list to append to.
            shape: The ``DrawnShape`` payload message.
            event_lat_i: Event latitude in degrees * 1e7 (delta reference).
            event_lon_i: Event longitude in degrees * 1e7 (delta reference).
            uid: The event UID, used to name the KML style link.
        """
        stroke_argb = atak_palette.resolve_color(shape.stroke_color, shape.stroke_argb)
        fill_argb = atak_palette.resolve_color(shape.fill_color, shape.fill_argb)
        stroke_val = _argb_to_signed(stroke_argb)
        fill_val = _argb_to_signed(fill_argb)

        emit_stroke = (
            shape.style == _STYLE_STROKE_ONLY
            or shape.style == _STYLE_STROKE_AND_FILL
            or (shape.style == _STYLE_UNSPECIFIED and stroke_val != 0)
        )
        emit_fill = (
            shape.style == _STYLE_FILL_ONLY
            or shape.style == _STYLE_STROKE_AND_FILL
            or (shape.style == _STYLE_UNSPECIFIED and fill_val != 0)
        )

        kind = shape.kind
        if kind in (_SHAPE_KIND_CIRCLE, _SHAPE_KIND_RANGING_CIRCLE, _SHAPE_KIND_BULLSEYE, _SHAPE_KIND_ELLIPSE):
            if shape.major_cm > 0 or shape.minor_cm > 0:
                major_m = shape.major_cm / 100.0
                minor_m = shape.minor_cm / 100.0
                stroke_w = shape.stroke_weight_x10 / 10.0
                lines.append("    <shape>")
                lines.append(f'      <ellipse major="{major_m}" minor="{minor_m}" angle="{shape.angle_deg}"/>')
                # KML style link — iTAK requires this to render circles/ellipses
                stroke_abgr = _argb_to_abgr_hex(stroke_val)
                kml = f'      <link uid="{_esc(uid)}.Style" type="b-x-KmlStyle" relation="p-c">'
                kml += f'<Style><LineStyle><color>{stroke_abgr}</color><width>{stroke_w}</width></LineStyle>'
                if fill_val != 0:
                    kml += f'<PolyStyle><color>{_argb_to_abgr_hex(fill_val)}</color></PolyStyle>'
                kml += '</Style></link>'
                lines.append(kml)
                lines.append("    </shape>")
        else:
            # Rectangle, polygon, freeform, telestration: vertices as <link point>.
            # Vertices are two PACKED parallel delta columns (see atak.proto);
            # zip them back into pairs (same length by construction).
            for lat_d, lon_d in zip(shape.vertex_lat_deltas, shape.vertex_lon_deltas):
                vlat = (event_lat_i + lat_d) / 1e7
                vlon = (event_lon_i + lon_d) / 1e7
                lines.append(f'    <link point="{vlat},{vlon}"/>')

        if kind == _SHAPE_KIND_BULLSEYE:
            parts = []
            if shape.bullseye_distance_dm > 0:
                dist_m = shape.bullseye_distance_dm / 10.0
                parts.append(f'distance="{dist_m}"')
            ref = _BEARING_REF_INT_TO_NAME.get(shape.bullseye_bearing_ref)
            if ref:
                parts.append(f'bearingRef="{ref}"')
            if shape.bullseye_flags & 0x01:
                parts.append('rangeRingVisible="true"')
            if shape.bullseye_flags & 0x02:
                parts.append('hasRangeRings="true"')
            if shape.bullseye_flags & 0x04:
                parts.append('edgeToCenter="true"')
            if shape.bullseye_flags & 0x08:
                parts.append('mils="true"')
            if shape.bullseye_uid_ref:
                parts.append(f'bullseyeUID="{_esc(shape.bullseye_uid_ref)}"')
            if parts:
                lines.append(f'    <bullseye {" ".join(parts)}/>')
            else:
                lines.append('    <bullseye/>')

        if emit_stroke:
            lines.append(f'    <strokeColor value="{stroke_val}"/>')
            if shape.stroke_weight_x10 > 0:
                w = shape.stroke_weight_x10 / 10.0
                lines.append(f'    <strokeWeight value="{w}"/>')
        if emit_fill:
            lines.append(f'    <fillColor value="{fill_val}"/>')
        labels_str = "true" if shape.labels_on else "false"
        lines.append(f'    <labels_on value="{labels_str}"/>')

    def _emit_marker(self, lines: list, marker) -> None:
        """Append a Marker's ``<detail>`` children to ``lines``.

        Emits the optional ``<status readiness>``, parent ``<link>``,
        ``<color>`` (palette-resolved, signed int32), and ``<usericon>``
        elements. Mutates ``lines`` in place.

        Args:
            lines: The output line list to append to.
            marker: The ``Marker`` payload message.
        """
        if marker.readiness:
            lines.append('    <status readiness="true"/>')
        if marker.parent_uid:
            parts = [f'uid="{_esc(marker.parent_uid)}"']
            if marker.parent_type:
                parts.append(f'type="{_esc(marker.parent_type)}"')
            if marker.parent_callsign:
                parts.append(f'parent_callsign="{_esc(marker.parent_callsign)}"')
            parts.append('relation="p-p"')
            lines.append(f'    <link {" ".join(parts)}/>')
        color_argb = atak_palette.resolve_color(marker.color, marker.color_argb)
        color_val = _argb_to_signed(color_argb)
        if color_val != 0:
            lines.append(f'    <color argb="{color_val}"/>')
        if marker.iconset:
            lines.append(f'    <usericon iconsetpath="{_esc(marker.iconset)}"/>')

    def _emit_rab(self, lines: list, rab, event_lat_i: int, event_lon_i: int) -> None:
        """Append a Range-and-Bearing payload's ``<detail>`` children.

        Rehydrates the anchor coordinate from its lat/lon delta plus the event
        coordinate and emits the anchor ``<link>``, ``<range>`` (cm -> meters),
        ``<bearing>`` (degrees * 100 -> degrees), and stroke color/weight.
        Mutates ``lines`` in place.

        Args:
            lines: The output line list to append to.
            rab: The ``RangeAndBearing`` payload message.
            event_lat_i: Event latitude in degrees * 1e7 (delta reference).
            event_lon_i: Event longitude in degrees * 1e7 (delta reference).
        """
        anchor_lat_i = event_lat_i + rab.anchor.lat_delta_i
        anchor_lon_i = event_lon_i + rab.anchor.lon_delta_i
        if anchor_lat_i != 0 or anchor_lon_i != 0:
            alat = anchor_lat_i / 1e7
            alon = anchor_lon_i / 1e7
            parts = []
            if rab.anchor_uid:
                parts.append(f'uid="{_esc(rab.anchor_uid)}"')
            parts.append('relation="p-p"')
            parts.append('type="b-m-p-w"')
            parts.append(f'point="{alat},{alon}"')
            lines.append(f'    <link {" ".join(parts)}/>')
        if rab.range_cm > 0:
            range_m = rab.range_cm / 100.0
            lines.append(f'    <range value="{range_m}"/>')
        if rab.bearing_cdeg > 0:
            bearing_deg = rab.bearing_cdeg / 100.0
            lines.append(f'    <bearing value="{bearing_deg}"/>')
        stroke_argb = atak_palette.resolve_color(rab.stroke_color, rab.stroke_argb)
        stroke_val = _argb_to_signed(stroke_argb)
        if stroke_val != 0:
            lines.append(f'    <strokeColor value="{stroke_val}"/>')
        if rab.stroke_weight_x10 > 0:
            w = rab.stroke_weight_x10 / 10.0
            lines.append(f'    <strokeWeight value="{w}"/>')

    def _emit_route(self, lines: list, route, event_lat_i: int, event_lon_i: int, event_uid: str = "", remarks: str = "", callsign: str = "") -> None:
        """Append a Route's ``<detail>`` children to ``lines``.

        Emits one waypoint ``<link>`` per route link (rehydrated from lat/lon
        deltas, with a deterministic UID synthesized when absent), then
        ``<link_attr>``, ``<remarks>``, ``<__routeinfo>``, and the route style
        elements — in the element order ATAK expects (waypoints first).
        Mutates ``lines`` in place.

        Args:
            lines: The output line list to append to.
            route: The ``Route`` payload message.
            event_lat_i: Event latitude in degrees * 1e7 (delta reference).
            event_lon_i: Event longitude in degrees * 1e7 (delta reference).
            event_uid: The event UID, used to synthesize missing link UIDs.
            remarks: Top-level remarks text to emit in the route block.
            callsign: Top-level callsign to emit as ``<contact>``.
        """
        # Emit <link> elements BEFORE <link_attr> (ATAK expects waypoints first)
        for idx, link in enumerate(route.links):
            llat = (event_lat_i + link.point.lat_delta_i) / 1e7
            llon = (event_lon_i + link.point.lon_delta_i) / 1e7
            link_type = "b-m-p-c" if link.link_type == 1 else "b-m-p-w"
            # Generate deterministic uid when not present
            uid = link.uid if link.uid else f"{event_uid}-{idx}"
            parts = [f'uid="{_esc(uid)}"']
            parts.append(f'type="{link_type}"')
            if link.callsign:
                parts.append(f'callsign="{_esc(link.callsign)}"')
            # ATAK expects 3-component point: lat,lon,hae
            parts.append(f'point="{llat},{llon},0" relation="c"')
            lines.append(f'    <link {" ".join(parts)}/>')
        parts = []
        method_name = _ROUTE_METHOD_INT_TO_NAME.get(route.method)
        if method_name:
            parts.append(f'method="{method_name}"')
        direction_name = _ROUTE_DIRECTION_INT_TO_NAME.get(route.direction)
        if direction_name:
            parts.append(f'direction="{direction_name}"')
        if route.prefix:
            parts.append(f'prefix="{_esc(route.prefix)}"')
        if route.stroke_weight_x10 > 0:
            sw = route.stroke_weight_x10 / 10.0
            parts.append(f'stroke="{sw}"')
        if parts:
            lines.append(f'    <link_attr {" ".join(parts)}/>')
        else:
            lines.append('    <link_attr/>')
        # Conditional remarks element (route block handles its own remarks)
        if remarks:
            lines.append(f'    <remarks>{_esc(remarks)}</remarks>')
        else:
            lines.append('    <remarks/>')
        # routeinfo with navcues child (after link_attr)
        lines.append('    <__routeinfo><__navcues/></__routeinfo>')
        lines.append('    <strokeColor value="-1"/>')
        sw = route.stroke_weight_x10 / 10.0 if route.stroke_weight_x10 > 0 else 3
        lines.append(f'    <strokeWeight value="{sw}"/>')
        lines.append('    <strokeStyle value="solid"/>')
        if callsign:
            lines.append(f'    <contact callsign="{_esc(callsign)}"/>')
        lines.append('    <labels_on value="false"/>')
        lines.append('    <color value="-1"/>')

    # --- CasevacReport / EmergencyAlert / TaskRequest reverse lookups ----

    _PRECEDENCE_INT_TO_NAME = {
        1: "Urgent", 2: "Urgent Surgical", 3: "Priority",
        4: "Routine", 5: "Convenience",
    }
    # Lines 6 and 7 go out as ATAK's 0-based list position (enum value - 1),
    # the form ATAK's MedLine reads; see _emit_casevac.
    _SECURITY_CHOICES = range(1, 5)
    _HLZ_MARKING_CHOICES = range(1, 6)
    _EMERGENCY_TYPE_INT_TO_NAME = {
        1: "911 Alert", 2: "Ring The Bell", 3: "In Contact",
        4: "Geo-fence Breached", 5: "Custom", 6: "Cancel",
    }
    _TASK_PRIORITY_INT_TO_NAME = {
        1: "Low", 2: "Normal", 3: "High", 4: "Critical",
    }
    _TASK_STATUS_INT_TO_NAME = {
        1: "Pending", 2: "Acknowledged", 3: "In Progress",
        4: "Completed", 5: "Cancelled",
    }

    def _emit_casevac(self, lines: list, c) -> None:
        """Append a CASEVAC report's ``<_medevac_>`` element to ``lines``.

        Reverses the medline parse: emits precedence as its name and
        security/HLZ marking as ATAK's 0-based list position (ATAK's MedLine
        reads them with Integer.parseInt), the equipment/terrain bitflags as boolean
        attributes, patient counts, free-text situational fields, and a
        ``<zMistsMap>`` of per-patient ``<zMist>`` records. Self-closes the
        element when there are no zMist children. Attribute order matches
        ATAK's. Mutates ``lines`` in place.

        Args:
            lines: The output line list to append to.
            c: The ``CasevacReport`` payload message.
        """
        parts = []
        # Metadata (emit first to match ATAK's attribute ordering)
        if c.title: parts.append(f'title="{_esc(c.title)}"')
        if c.medline_remarks:
            parts.append(f'medline_remarks="{_esc(c.medline_remarks)}"')
        if c.frequency: parts.append(f'freq="{_esc(c.frequency)}"')
        name = self._PRECEDENCE_INT_TO_NAME.get(c.precedence)
        if name:
            parts.append(f'precedence="{name}"')
        # Precedence patient counts (newer ATAK format)
        if c.urgent_count > 0: parts.append(f'urgent="{c.urgent_count}"')
        if c.urgent_surgical_count > 0: parts.append(f'urgent_surgical="{c.urgent_surgical_count}"')
        if c.priority_count > 0: parts.append(f'priority="{c.priority_count}"')
        if c.routine_count > 0: parts.append(f'routine="{c.routine_count}"')
        if c.convenience_count > 0: parts.append(f'convenience="{c.convenience_count}"')
        if c.equipment_flags & 0x01: parts.append('equipment_none="true"')
        if c.equipment_flags & 0x02: parts.append('hoist="true"')
        if c.equipment_flags & 0x04: parts.append('extraction_equipment="true"')
        if c.equipment_flags & 0x08: parts.append('ventilator="true"')
        if c.equipment_flags & 0x10: parts.append('blood="true"')
        if c.equipment_flags & 0x20: parts.append('equipment_other="true"')
        if c.equipment_detail:
            parts.append(f'equipment_detail="{_esc(c.equipment_detail)}"')
        if c.litter_patients > 0: parts.append(f'litter="{c.litter_patients}"')
        if c.ambulatory_patients > 0: parts.append(f'ambulatory="{c.ambulatory_patients}"')
        # A letter ("P") or a name ("Smoke") makes ATAK show its default,
        # "N - No enemy troops in area".
        if c.security in self._SECURITY_CHOICES: parts.append(f'security="{c.security - 1}"')
        if c.hlz_marking in self._HLZ_MARKING_CHOICES: parts.append(f'hlz_marking="{c.hlz_marking - 1}"')
        if c.us_military > 0: parts.append(f'us_military="{c.us_military}"')
        if c.us_civilian > 0: parts.append(f'us_civilian="{c.us_civilian}"')
        if c.non_us_military > 0: parts.append(f'nonus_military="{c.non_us_military}"')
        if c.non_us_civilian > 0: parts.append(f'nonus_civilian="{c.non_us_civilian}"')
        if c.epw > 0: parts.append(f'epw="{c.epw}"')
        if c.child > 0: parts.append(f'child="{c.child}"')
        if c.terrain_flags & 0x01: parts.append('terrain_slope="true"')
        if c.terrain_slope_dir:
            parts.append(f'terrain_slope_dir="{_esc(c.terrain_slope_dir)}"')
        if c.terrain_flags & 0x02: parts.append('terrain_rough="true"')
        if c.terrain_flags & 0x04: parts.append('terrain_loose="true"')
        if c.terrain_flags & 0x08: parts.append('terrain_trees="true"')
        if c.terrain_flags & 0x10: parts.append('terrain_wires="true"')
        if c.terrain_flags & 0x20: parts.append('terrain_other="true"')
        if c.terrain_other_detail:
            parts.append(f'terrain_other_detail="{_esc(c.terrain_other_detail)}"')
        if c.zone_protected_coord:
            parts.append(f'zone_protected_coord="{_esc(c.zone_protected_coord)}"')
        if c.zone_marker: parts.append(f'zone_prot_marker="{_esc(c.zone_marker)}"')
        if c.marked_by: parts.append(f'marked_by="{_esc(c.marked_by)}"')
        # Tier-2 situational awareness free-text
        if c.obstacles: parts.append(f'obstacles="{_esc(c.obstacles)}"')
        if c.winds_are_from:
            parts.append(f'winds_are_from="{_esc(c.winds_are_from)}"')
        if c.friendlies: parts.append(f'friendlies="{_esc(c.friendlies)}"')
        if c.enemy: parts.append(f'enemy="{_esc(c.enemy)}"')
        if c.hlz_remarks: parts.append(f'hlz_remarks="{_esc(c.hlz_remarks)}"')

        if len(c.zmist) == 0:
            if parts:
                lines.append(f'    <_medevac_ {" ".join(parts)}/>')
            else:
                lines.append('    <_medevac_/>')
        else:
            if parts:
                lines.append(f'    <_medevac_ {" ".join(parts)}>')
            else:
                lines.append('    <_medevac_>')
            lines.append('      <zMistsMap>')
            for z in c.zmist:
                z_parts = []
                if z.title: z_parts.append(f'title="{_esc(z.title)}"')
                if z.z: z_parts.append(f'z="{_esc(z.z)}"')
                if z.m: z_parts.append(f'm="{_esc(z.m)}"')
                if z.i: z_parts.append(f'i="{_esc(z.i)}"')
                if z.s: z_parts.append(f's="{_esc(z.s)}"')
                if z.t: z_parts.append(f't="{_esc(z.t)}"')
                if z_parts:
                    lines.append(f'        <zMist {" ".join(z_parts)}/>')
                else:
                    lines.append('        <zMist/>')
            lines.append('      </zMistsMap>')
            lines.append('    </_medevac_>')

    def _emit_emergency(self, lines: list, e) -> None:
        """Append an EmergencyAlert's ``<detail>`` children to ``lines``.

        Emits the ``<emergency>`` element (``cancel="true"`` for the Cancel
        type, otherwise the named ``type``) plus optional authoring and
        cancel-reference ``<link>`` elements. Mutates ``lines`` in place.

        Args:
            lines: The output line list to append to.
            e: The ``EmergencyAlert`` payload message.
        """
        parts = []
        if e.type == 6:  # Cancel
            parts.append('cancel="true"')
        else:
            name = self._EMERGENCY_TYPE_INT_TO_NAME.get(e.type)
            if name:
                parts.append(f'type="{name}"')
        if parts:
            lines.append(f'    <emergency {" ".join(parts)}/>')
        else:
            lines.append('    <emergency/>')
        if e.authoring_uid:
            lines.append(
                f'    <link uid="{_esc(e.authoring_uid)}" '
                f'relation="p-p" type="a-f-G-U-C"/>'
            )
        if e.cancel_reference_uid:
            lines.append(
                f'    <link uid="{_esc(e.cancel_reference_uid)}" '
                f'relation="p-p" type="b-a-o-tbl"/>'
            )

    def _emit_task(self, lines: list, t) -> None:
        """Append a TaskRequest's ``<detail>`` children to ``lines``.

        Emits the ``<task>`` element (type, priority/status as their ATAK
        names, assignee, note) plus a target ``<link>`` when a target UID is
        present. Mutates ``lines`` in place.

        Args:
            lines: The output line list to append to.
            t: The ``TaskRequest`` payload message.
        """
        parts = []
        if t.task_type: parts.append(f'type="{_esc(t.task_type)}"')
        pri = self._TASK_PRIORITY_INT_TO_NAME.get(t.priority)
        if pri: parts.append(f'priority="{pri}"')
        stat = self._TASK_STATUS_INT_TO_NAME.get(t.status)
        if stat: parts.append(f'status="{stat}"')
        if t.assignee_uid: parts.append(f'assignee="{_esc(t.assignee_uid)}"')
        if t.note: parts.append(f'note="{_esc(t.note)}"')
        if parts:
            lines.append(f'    <task {" ".join(parts)}/>')
        else:
            lines.append('    <task/>')
        if t.target_uid:
            lines.append(
                f'    <link uid="{_esc(t.target_uid)}" '
                f'relation="p-p" type="a-f-G"/>'
            )

    # --- Detection annotation -------------------------------------------

    def _emit_detection(self, lines: list, d) -> None:
        """Append the ``<__detection>`` line for a ``TAKDetection`` to ``lines``.

        Attributes follow a fixed order, each left out at its default. An enum
        value without a token, and a source bit without one, are left out too;
        they still travel on the wire. ``confidence``, ``count`` and ``cep`` are
        read as signed int32, as the Kotlin binding holds them, so a value that
        arrived out of range is clamped or left out. Mutates ``lines`` in place.

        Args:
            lines: The output line list to append to.
            d: The ``TAKDetection`` annotation message.
        """
        parts = []
        kind = _detection_token(detection_xml.KIND_TOKENS, d.kind)
        if kind:
            parts.append(f'kind="{kind}"')
        sources = " ".join(
            t for bit, t in detection_xml.SOURCE_TOKENS.items() if d.sources & bit
        )
        if sources:
            parts.append(f'sources="{sources}"')
        confidence = min(max(_as_int32(d.confidence), 0), detection_xml.CONFIDENCE_MAX)
        if confidence > 0:
            parts.append(f'confidence="{confidence}"')
        state = _detection_token(detection_xml.STATE_TOKENS, d.state)
        if state:
            parts.append(f'state="{state}"')
        trend = _detection_token(detection_xml.TREND_TOKENS, d.trend)
        if trend:
            parts.append(f'trend="{trend}"')
        count = _as_int32(d.count)
        if count > 0:
            parts.append(f'count="{count}"')
        if d.sensor_anchored:
            parts.append('sensorAnchored="true"')
        cep = _as_int32(d.cep_m)
        if cep > 0:
            parts.append(f'cep="{cep}"')
        if d.rssi_dbm != 0:
            parts.append(f'rssi="{d.rssi_dbm}"')
        uas_id = d.uas_id[:detection_xml.UAS_ID_MAX_BYTES]
        if d.kind == atak_pb2.TAKDetection.Kind_Uas and uas_id:
            parts.append(f'uasId="{detection_xml.uas_id_attribute(uas_id)}"')
        id_type = _detection_token(detection_xml.UAS_ID_TYPE_TOKENS, d.uas_id_type)
        if id_type:
            parts.append(f'uasIdType="{id_type}"')
        status = _detection_token(detection_xml.UAS_STATUS_TOKENS, d.uas_status)
        if status:
            parts.append(f'uasStatus="{status}"')
        if parts:
            lines.append(f'    <{detection_xml.ELEMENT} {" ".join(parts)}/>')
        else:
            lines.append(f'    <{detection_xml.ELEMENT}/>')

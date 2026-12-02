"""Parses CoT XML event strings into TAKPacketV2 protobuf messages."""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from . import atak_pb2
from . import atak_palette
from .cot_type_mapper import CotTypeMapper
from . import detection_xml
from . import start_epoch

_TEAM_NAME_TO_ENUM = {
    "White": 1, "Yellow": 2, "Orange": 3, "Magenta": 4,
    "Red": 5, "Maroon": 6, "Purple": 7, "Dark Blue": 8,
    "Blue": 9, "Cyan": 10, "Teal": 11, "Green": 12,
    "Dark Green": 13, "Brown": 14,
}

_ROLE_NAME_TO_ENUM = {
    "Team Member": 1, "Team Lead": 2, "HQ": 3,
    "Sniper": 4, "Medic": 5, "ForwardObserver": 6,
    "RTO": 7, "K9": 8,
}

_GEO_SRC_MAP = {"GPS": 1, "USER": 2, "NETWORK": 3}

# A trailing Zulu designator, in either case. RFC 3339 section 5.6 permits both,
# and ``datetime.fromisoformat`` accepts neither, so it has to be rewritten to an
# explicit offset before parsing.
_TRAILING_ZULU = re.compile(r"[Zz]$")

_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1


def _round_to_int(d: float) -> int:
    """Round to the nearest integer as Kotlin's ``Double.roundToInt()`` does.

    That is Java's ``Math.round``: a half goes toward positive infinity (2.5
    gives 3, -2.5 gives -2), and the result is clamped to the Int32 range. Not
    ``round()``, which rounds a half to the even neighbor (2.5 gives 2), and not
    ``int()``, which truncates (-29.667 gives -29 where Kotlin gives -30).
    Taken from the fractional part rather than as ``math.floor(d + 0.5)``,
    because that sum rounds the largest double below 0.5 up to 1 where Java
    gives 0. NaN gives 0, as Java's ``Math.round`` does (Kotlin's
    ``roundToInt`` throws instead).
    """
    if math.isnan(d):
        return 0
    if d >= _INT32_MAX:
        return _INT32_MAX
    if d <= _INT32_MIN:
        return _INT32_MIN
    whole = math.floor(d)
    return whole + 1 if d - whole >= 0.5 else whole


def _scale_latitude_i(lat: float) -> int:
    """Scale a latitude degree value into protobuf's ``sfixed32 latitude_i = lat * 1e7``,
    clamping to the legal ±90° range first. Without the clamp, malformed XML
    (``lat="500"``) would multiply to 5e9 and wrap silently through the Int32
    cast, producing a plausible-but-wrong coordinate on the wire.
    """
    clamped = max(-90.0, min(90.0, lat))
    return _round_to_int(clamped * 1e7)


def _scale_longitude_i(lon: float) -> int:
    """Scale a longitude degree value into ``sfixed32 longitude_i``, clamped to ±180°."""
    clamped = max(-180.0, min(180.0, lon))
    return _round_to_int(clamped * 1e7)


# Numeric helpers for <environment> / <sensor>, matching Kotlin's parse of them.
_DECIMAL_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_INTEGER_RE = re.compile(r"[+-]?[0-9]+")


def _parse_double(raw: str | None) -> float | None:
    """Kotlin ``String.toDoubleOrNull()`` for ordinary decimals.

    Accepts optional surrounding ASCII whitespace, an optional sign, and digits
    with an optional fraction and exponent (``"45"``, ``"-5"``, ``".5"``,
    ``"1e3"``). Returns ``None`` for anything else.
    """
    if raw is None:
        return None
    text = raw.strip(" \t\n\r\f\v")
    if not _DECIMAL_RE.fullmatch(text):
        return None
    value = float(text)
    # Kotlin throws on NaN and clamps Infinity; this port treats both as absent.
    return value if math.isfinite(value) else None


def _parse_int(raw: str | None) -> int | None:
    """Kotlin ``String.toIntOrNull()``: one optional sign, then ASCII digits only.

    No whitespace and no fraction (``" 270"`` and ``"270.5"`` give ``None``),
    and the value must fit int32.
    """
    if raw is None or not _INTEGER_RE.fullmatch(raw):
        return None
    significant = raw.lstrip("+-").lstrip("0")
    # Over 10 significant digits cannot fit int32, and could trip int()'s digit limit.
    if len(significant) > 10:
        return None
    value = int(significant or "0")
    if raw[0] == "-":
        value = -value
    return value if _INT32_MIN <= value <= _INT32_MAX else None


def _rounded(raw: str | None) -> int | None:
    """Kotlin ``raw?.toDoubleOrNull()?.roundToInt()``."""
    value = _parse_double(raw)
    return None if value is None else _round_to_int(value)


def _as_uint32(value: int) -> int:
    """The int32's two's-complement bits, which is what Wire writes for a
    negative Kotlin ``Int`` in a uint32 field."""
    return value & 0xFFFFFFFF


def _infer_sensor_type(model: str | None) -> int:
    """Kotlin ``inferSensorType``: the first matching model substring wins."""
    if not model:
        return atak_pb2.SensorFov.SensorType_Unspecified
    m = model.lower()
    if "flir" in m or "thermal" in m or "boson" in m:
        return atak_pb2.SensorFov.SensorType_Thermal
    if "laser" in m or "lrf" in m:
        return atak_pb2.SensorFov.SensorType_Laser
    if "nvg" in m or "night" in m:
        return atak_pb2.SensorFov.SensorType_Nvg
    # Only "rf-": a bare "rf" is not Rf.
    if "radar" in m or "rf-" in m:
        return atak_pb2.SensorFov.SensorType_Rf
    if "cam" in m or "eo-" in m or "optic" in m:
        return atak_pb2.SensorFov.SensorType_Camera
    return atak_pb2.SensorFov.SensorType_Other


# <__detection> reading, matching the Kotlin binding's DetectionXml.parse.
# Kotlin's trim() drops these: what str.strip() drops, except U+0085, which it keeps.
_KOTLIN_WHITESPACE = "".join(map(chr, (
    *range(0x09, 0x0E), *range(0x1C, 0x21), 0xA0, 0x1680, *range(0x2000, 0x200B),
    0x2028, 0x2029, 0x202F, 0x205F, 0x3000,
)))
# Kotlin splits sources on Regex("\\s+"), which matches ASCII whitespace only.
_SOURCES_SEPARATOR_RE = re.compile(r"[ \t\n\x0b\x0c\r]+")

_DETECTION_KINDS = {t: v for v, t in detection_xml.KIND_TOKENS.items()}
_DETECTION_SOURCES = {t: v for v, t in detection_xml.SOURCE_TOKENS.items()}
_DETECTION_STATES = {t: v for v, t in detection_xml.STATE_TOKENS.items()}
_DETECTION_TRENDS = {t: v for v, t in detection_xml.TREND_TOKENS.items()}
_DETECTION_UAS_ID_TYPES = {t: v for v, t in detection_xml.UAS_ID_TYPE_TOKENS.items()}
_DETECTION_UAS_STATUSES = {t: v for v, t in detection_xml.UAS_STATUS_TOKENS.items()}


def _detection_number(raw: str | None) -> int | None:
    """A ``<__detection>`` number, or ``<point ce>``: a plain decimal rounded half up.

    Trimmed the way Kotlin trims, then read as :func:`_rounded` reads it, so
    ``NaN``, ``Infinity``, hex, an ``f`` suffix and anything too large to be
    finite are absent.
    """
    return None if raw is None else _rounded(raw.strip(_KOTLIN_WHITESPACE))


def _detection_enum(raw: str | None, table: dict) -> int:
    """An enum attribute's value: trimmed and lowercased; unknown or absent is 0."""
    return 0 if raw is None else table.get(raw.strip(_KOTLIN_WHITESPACE).lower(), 0)


def _parse_detection(elem: ET.Element, point_ce: str | None) -> atak_pb2.TAKDetection:
    """Read one ``<__detection>`` element; ``point_ce`` stands in for a missing ``cep``."""
    d = atak_pb2.TAKDetection()
    d.kind = _detection_enum(elem.get("kind"), _DETECTION_KINDS)
    sources = elem.get("sources")
    if sources is not None:
        for token in _SOURCES_SEPARATOR_RE.split(sources.strip(_KOTLIN_WHITESPACE)):
            # An unknown token sets no bit.
            d.sources |= _DETECTION_SOURCES.get(token.lower(), 0)
    confidence = _detection_number(elem.get("confidence"))
    if confidence is not None:
        d.confidence = min(max(confidence, 0), detection_xml.CONFIDENCE_MAX)
    d.state = _detection_enum(elem.get("state"), _DETECTION_STATES)
    d.trend = _detection_enum(elem.get("trend"), _DETECTION_TRENDS)
    count = _detection_number(elem.get("count"))
    if count is not None:
        d.count = max(count, 0)
    anchored = elem.get("sensorAnchored")
    d.sensor_anchored = (
        anchored is not None and anchored.strip(_KOTLIN_WHITESPACE).lower() == "true"
    )
    cep = _detection_number(elem.get("cep"))
    if cep is None:
        point_cep = _detection_number(point_ce)
        # 9999999 is CoT's "unknown", not a measurement.
        if point_cep is not None and point_cep < detection_xml.UNKNOWN_CE:
            cep = point_cep
    if cep is not None:
        d.cep_m = max(cep, 0)
    rssi = _detection_number(elem.get("rssi"))
    if rssi is not None:
        d.rssi_dbm = rssi
    if d.kind == atak_pb2.TAKDetection.Kind_Uas:
        d.uas_id = detection_xml.parse_uas_id(elem.get("uasId"))
    d.uas_id_type = _detection_enum(elem.get("uasIdType"), _DETECTION_UAS_ID_TYPES)
    d.uas_status = _detection_enum(elem.get("uasStatus"), _DETECTION_UAS_STATUSES)
    return d


_ROUTE_METHOD_MAP = {
    "Driving": 1, "Walking": 2, "Flying": 3, "Swimming": 4, "Watercraft": 5,
}
_ROUTE_DIRECTION_MAP = {"Infil": 1, "Exfil": 2}
_BEARING_REF_MAP = {"M": 1, "T": 2, "G": 3}

#: Vertex pool cap — matches *DrawnShape.vertices max_count:32 in atak.options.
MAX_VERTICES = 32
#: Route link pool cap — matches *Route.links max_count:16 in atak.options.
MAX_ROUTE_LINKS = 16

# DrawnShape.Kind constants (mirror atak.proto)
_SHAPE_KIND_UNSPECIFIED = 0
_SHAPE_KIND_CIRCLE = 1
_SHAPE_KIND_RECTANGLE = 2
_SHAPE_KIND_FREEFORM = 3
_SHAPE_KIND_TELESTRATION = 4
_SHAPE_KIND_POLYGON = 5
_SHAPE_KIND_RANGING_CIRCLE = 6
_SHAPE_KIND_BULLSEYE = 7
_SHAPE_KIND_ELLIPSE = 8
_SHAPE_KIND_VEHICLE_2D = 9
_SHAPE_KIND_VEHICLE_3D = 10

_SHAPE_KIND_BY_COT_TYPE = {
    "u-d-c-c": _SHAPE_KIND_CIRCLE,
    "u-d-r": _SHAPE_KIND_RECTANGLE,
    "u-d-f": _SHAPE_KIND_FREEFORM,
    "u-d-f-m": _SHAPE_KIND_TELESTRATION,
    "u-d-p": _SHAPE_KIND_POLYGON,
    "u-r-b-c-c": _SHAPE_KIND_RANGING_CIRCLE,
    "u-r-b-bullseye": _SHAPE_KIND_BULLSEYE,
    "u-d-c-e": _SHAPE_KIND_ELLIPSE,
    "u-d-v": _SHAPE_KIND_VEHICLE_2D,
    "u-d-v-m": _SHAPE_KIND_VEHICLE_3D,
}

# DrawnShape.StyleMode constants
_STYLE_UNSPECIFIED = 0
_STYLE_STROKE_ONLY = 1
_STYLE_FILL_ONLY = 2
_STYLE_STROKE_AND_FILL = 3

# Marker.Kind constants
_MARKER_KIND_UNSPECIFIED = 0
_MARKER_KIND_SPOT = 1
_MARKER_KIND_WAYPOINT = 2
_MARKER_KIND_CHECKPOINT = 3
_MARKER_KIND_SELF_POSITION = 4
_MARKER_KIND_SYMBOL_2525 = 5
_MARKER_KIND_SPOT_MAP = 6
_MARKER_KIND_CUSTOM_ICON = 7
_MARKER_KIND_GO_TO_POINT = 8
_MARKER_KIND_INITIAL_POINT = 9
_MARKER_KIND_CONTACT_POINT = 10
_MARKER_KIND_OBSERVATION_POST = 11
_MARKER_KIND_IMAGE_MARKER = 12


def _marker_kind_from_cot_type(cot_type: str, iconset: str) -> int:
    """Derive a Marker.Kind from CoT type + iconset path."""
    if cot_type == "b-m-p-s-m":
        return _MARKER_KIND_SPOT
    if cot_type == "b-m-p-w":
        return _MARKER_KIND_WAYPOINT
    if cot_type == "b-m-p-c":
        return _MARKER_KIND_CHECKPOINT
    if cot_type in ("b-m-p-s-p-i", "b-m-p-s-p-loc"):
        return _MARKER_KIND_SELF_POSITION
    if cot_type == "b-m-p-w-GOTO":
        return _MARKER_KIND_GO_TO_POINT
    if cot_type == "b-m-p-c-ip":
        return _MARKER_KIND_INITIAL_POINT
    if cot_type == "b-m-p-c-cp":
        return _MARKER_KIND_CONTACT_POINT
    if cot_type == "b-m-p-s-p-op":
        return _MARKER_KIND_OBSERVATION_POST
    if cot_type == "b-i-x-i":
        return _MARKER_KIND_IMAGE_MARKER
    if iconset.startswith("COT_MAPPING_2525B"):
        return _MARKER_KIND_SYMBOL_2525
    if iconset.startswith("COT_MAPPING_SPOTMAP"):
        return _MARKER_KIND_SPOT_MAP
    if iconset:
        return _MARKER_KIND_CUSTOM_ICON
    return _MARKER_KIND_UNSPECIFIED


# CasevacReport enum mappings
_PRECEDENCE_MAP = {
    "A": 1, "URGENT": 1, "Urgent": 1,
    "B": 2, "URGENT SURGICAL": 2, "Urgent Surgical": 2,
    "C": 3, "PRIORITY": 3, "Priority": 3,
    "D": 4, "ROUTINE": 4, "Routine": 4,
    "E": 5, "CONVENIENCE": 5, "Convenience": 5,
}
_HLZ_MARKING_MAP = {
    "Panels": 1, "Pyro": 2, "Pyrotechnic": 2,
    "Smoke": 3, "None": 4, "Other": 5,
}
_SECURITY_MAP = {
    "N": 1, "No Enemy": 1,
    "P": 2, "Possible Enemy": 2,
    "E": 3, "Enemy In Area": 3,
    "X": 4, "Enemy In Armed Contact": 4,
}


def _parse_casevac_enum(raw: str, name_map: dict, max_value: int) -> int:
    """Parse an enum-valued CASEVAC attribute that can appear in either string
    form ("N", "Urgent", "Panels") OR numeric enum-index form ("1", "2", "3").
    Newer ATAK / iTAK emits the numeric form; older clients and spec examples
    use the string form. Both must round-trip.
    """
    if not raw:
        return 0
    if raw in name_map:
        return name_map[raw]
    try:
        as_int = int(raw)
    except ValueError:
        return 0
    if 0 <= as_int <= max_value:
        return as_int
    return 0


def _parse_medline_choice(raw: str, name_map: dict, choices: int) -> int:
    """Parse 9-line Line 6 (security) or Line 7 (HLZ marking).

    ATAK's MedLine stores the selected list position, 0-based
    (``"" + getSelectedItemPosition()``), so ``security="1"`` is
    "P - Possible enemy" and ``hlz_marking="2"`` is "C - Smoke" (ATAK-CIV
    5.5.1.8 output). The proto enums are 1-based with 0 = unspecified, so a
    number maps to position + 1. Letters and names ("P", "Smoke") are read
    through ``name_map``.
    """
    if not raw:
        return 0
    if raw in name_map:
        return name_map[raw]
    try:
        position = int(raw)
    except ValueError:
        return 0
    if 0 <= position < choices:
        return position + 1
    return 0

# EmergencyAlert.Type mappings
_EMERGENCY_TYPE_MAP = {
    "911 Alert": 1, "911": 1,
    "Ring The Bell": 2, "Ring the Bell": 2,
    "In Contact": 3, "Troops In Contact": 3,
    "Geo-fence Breached": 4, "Geo Fence Breached": 4,
    "Custom": 5, "Cancel": 6,
}
_EMERGENCY_TYPE_BY_COT = {
    "b-a-o-tbl": 1, "b-a-o-pan": 2, "b-a-o-opn": 3,
    "b-a-g": 4, "b-a-o-c": 5, "b-a-o-can": 6,
}

# TaskRequest mappings
_TASK_PRIORITY_MAP = {
    "Low": 1, "Normal": 2, "Medium": 2, "High": 3, "Critical": 4,
}
_TASK_STATUS_MAP = {
    "Pending": 1, "Acknowledged": 2,
    "InProgress": 3, "In Progress": 3,
    "Completed": 4, "Done": 4,
    "Cancelled": 5, "Canceled": 5,
}

# GeoChat ReceiptType constants
_RECEIPT_TYPE_NONE = 0
_RECEIPT_TYPE_DELIVERED = 1
_RECEIPT_TYPE_READ = 2


class CotXmlParser:
    """Parses a CoT XML event string into a ``TAKPacketV2`` protobuf message.

    Reads the ``<event>`` envelope (uid, type, how, time/stale, ``<point>``)
    and walks ``<detail>`` children to classify the packet into one of the
    payload variants (chat, aircraft, route, range-and-bearing, drawn shape,
    marker, casevac, emergency, task, TAK-Talk, TAK-Talk room) and to fill the
    top-level annotations. The parser is stateless across calls — each
    :meth:`parse` is independent — matching the equivalent class on every other
    binding.
    """

    def parse(self, cot_xml: str) -> atak_pb2.TAKPacketV2:
        """Parse a CoT XML event into a ``TAKPacketV2`` protobuf message.

        Populates the envelope from ``<event>`` and ``<point>``, then inspects
        ``<detail>`` to select at most one payload variant and to capture
        top-level annotations. Units follow the wire conventions: coordinates
        are degrees * 1e7, ``speed`` is cm/s, ``course`` is degrees * 100,
        ``altitude`` is meters HAE (may be negative), shape radii are cm,
        range is cm, and bearing is degrees * 100. ATAK's stationary sentinels
        (negative ``speed`` / ``course``) are clamped to 0 for the uint32
        fields. Every scaled value is rounded to the nearest integer as
        Kotlin's ``roundToInt()`` does, a half going toward positive infinity,
        so each field gets the same integer as in the Kotlin binding's protobuf.

        A bare event with no ``<detail>``, and any event whose detail matches
        no variant, becomes an implicit PLI (no payload variant set) — there is
        no ``pli`` boolean on the wire. TAK-Talk ``<voice>`` and ``<marti>``
        recipients are preserved. Coordinates are clamped to legal lat/lon
        ranges before scaling. ``DOCTYPE`` / ``ENTITY`` declarations are
        rejected to block XXE and entity-expansion attacks.

        Args:
            cot_xml: A single CoT XML ``<event>`` document.

        Returns:
            The parsed ``TAKPacketV2`` message.

        Raises:
            ValueError: If the XML contains a prohibited ``DOCTYPE`` or
                ``ENTITY`` declaration.
            xml.etree.ElementTree.ParseError: If the input is not well-formed
                XML.
        """
        # Reject XML with DOCTYPE or ENTITY declarations to prevent XXE and entity expansion
        lower = cot_xml.lower()
        if "<!doctype" in lower or "<!entity" in lower:
            raise ValueError("XML contains prohibited DOCTYPE or ENTITY declaration")

        root = ET.fromstring(cot_xml)
        pkt = atak_pb2.TAKPacketV2()

        # Event envelope
        pkt.uid = root.get("uid", "")
        cot_type_str = root.get("type", "")
        pkt.cot_type_id = CotTypeMapper.type_to_enum(cot_type_str)
        if pkt.cot_type_id == 0:
            pkt.cot_type_str = cot_type_str
        pkt.how = CotTypeMapper.how_to_enum(root.get("how", ""))

        time_str = root.get("time", "")
        stale_str = root.get("stale", "")
        pkt.stale_seconds = self._compute_stale_seconds(time_str, stale_str)

        # Carry the event's `start` so a receiver can tell how old the report is.
        # Falls back to `time`: ATAK sets the two equal on every event it emits, and
        # a producer that supplies only `time` still means "generated then".
        start_lo14 = self._compute_start_epoch_lo14(root.get("start", "") or time_str)
        if start_lo14 is not None:
            # Assigned only when present, so "the sender did not populate this" stays
            # distinguishable from a legitimate zero. `start` mod 16384 is 0 for one
            # second in every 16384, so that zero does occur.
            pkt.start_epoch_lo14 = start_lo14

        # Point
        point = root.find("point")
        # <__detection> falls back to <point ce> when it has no cep of its own.
        point_ce = None if point is None else point.get("ce")
        if point is not None:
            pkt.latitude_i = _scale_latitude_i(float(point.get("lat", "0")))
            pkt.longitude_i = _scale_longitude_i(float(point.get("lon", "0")))
            pkt.altitude = _round_to_int(float(point.get("hae", "0")))

        # Detail elements
        detail = root.find("detail")
        if detail is None:
            # No <detail> → bare position report. PLI is the implicit payload
            # (no payload_variant set); nothing to assign.
            return pkt

        has_aircraft = False
        has_chat = False
        icao = reg = flight = ac_type = category = cot_host_id = ""
        squawk = 0
        rssi_x10 = 0
        gps_flag = False
        remarks_text = ""
        chat_to = chat_to_cs = None

        # --- TAKTALK m-t-t accumulators ---
        has_taktalk = False
        talk_text = ""
        talk_chatroom_id = ""
        talk_lang = ""
        from_voice = False

        # --- TAKTALK b-t-f sidecar accumulators (decorate Chat) ---
        chat_lang = ""
        chat_room_id = ""
        chat_voice_profile_id = ""
        chat_has_voice_profile = False

        # --- TAKTALK y- room broadcast accumulators ---
        has_room_data = False
        # <sender-callsign>X</sender-callsign> on a y- event routes into the
        # top-level packet.callsign, not a payload-level field — the sender
        # identity is independent of payload type. The deprecated proto
        # field TakTalkRoomData.sender_callsign is no longer written by the
        # builder; receivers reconstitute <sender-callsign> from envelope
        # packet.callsign on emit.
        room_data_id = ""
        room_name = ""
        room_participants: list[str] = []

        # --- Directed-routing recipients (<marti><dest callsign='X'/>…</marti>)
        # Payload-agnostic; captured for any event type. Empty == broadcast,
        # the common case for situational-awareness. TAKTALK gates voice
        # TTS on this list matching the receiver's callsign so dropping it
        # silently breaks voice end-to-end.
        marti_dests: list[str] = []

        # --- Drawn shape accumulators ---
        has_shape_data = False
        shape_major_cm = 0
        shape_minor_cm = 0
        shape_angle_deg = 360
        saw_stroke_color = False
        saw_fill_color = False
        stroke_color_argb = 0
        stroke_weight_x10 = 0
        fill_color_argb = 0
        labels_on = False
        vertices_abs: list[tuple[int, int]] = []  # absolute lat/lon
        vertices_truncated = False

        # --- Bullseye accumulators ---
        bullseye_distance_dm = 0
        bullseye_bearing_ref = 0
        bullseye_flags = 0
        bullseye_uid_ref = ""

        # --- Marker accumulators ---
        has_marker_data = False
        marker_color_argb = 0
        marker_readiness = False
        marker_parent_uid = ""
        marker_parent_type = ""
        marker_parent_callsign = ""
        marker_iconset = ""

        # --- Range and bearing accumulators ---
        has_rab_data = False
        rab_anchor_lat_i = 0
        rab_anchor_lon_i = 0
        rab_anchor_uid = ""
        rab_range_cm = 0
        rab_bearing_cdeg = 0

        # --- Route accumulators ---
        has_route_data = False
        route_links_abs: list[dict] = []
        route_truncated = False
        route_prefix = ""
        route_method = 0
        route_direction = 0

        # --- CasevacReport accumulators ---
        has_casevac_data = False
        casevac_precedence = 0
        casevac_equipment_flags = 0
        casevac_litter_patients = 0
        casevac_ambulatory_patients = 0
        casevac_security = 0
        casevac_hlz_marking = 0
        casevac_zone_marker = ""
        casevac_us_military = 0
        casevac_us_civilian = 0
        casevac_non_us_military = 0
        casevac_non_us_civilian = 0
        casevac_epw = 0
        casevac_child = 0
        casevac_terrain_flags = 0
        casevac_frequency = ""
        # v2.x medline extensions
        casevac_title = ""
        casevac_medline_remarks = ""
        casevac_urgent_count = 0
        casevac_urgent_surgical_count = 0
        casevac_priority_count = 0
        casevac_routine_count = 0
        casevac_convenience_count = 0
        casevac_equipment_detail = ""
        casevac_zone_protected_coord = ""
        casevac_terrain_slope_dir = ""
        casevac_terrain_other_detail = ""
        casevac_marked_by = ""
        casevac_obstacles = ""
        casevac_winds_are_from = ""
        casevac_friendlies = ""
        casevac_enemy = ""
        casevac_hlz_remarks = ""
        casevac_zmist: list = []

        # --- EmergencyAlert accumulators ---
        has_emergency_data = False
        emergency_type_int = 0
        emergency_authoring_uid = ""
        emergency_cancel_reference_uid = ""

        # --- TaskRequest accumulators ---
        has_task_data = False
        task_type_tag = ""
        task_target_uid = ""
        task_assignee_uid = ""
        task_priority = 0
        task_status = 0
        task_note = ""

        # --- GeoChat receipt accumulators ---
        chat_receipt_for_uid = ""
        chat_receipt_type = 0

        def handle_link(elem):
            nonlocal has_rab_data, rab_anchor_lat_i, rab_anchor_lon_i, rab_anchor_uid
            nonlocal has_route_data, route_truncated
            nonlocal has_shape_data, vertices_truncated
            nonlocal has_marker_data, marker_parent_uid, marker_parent_type, marker_parent_callsign
            nonlocal has_chat, chat_receipt_for_uid, chat_receipt_type
            nonlocal has_task_data, task_target_uid
            nonlocal has_emergency_data, emergency_authoring_uid, emergency_cancel_reference_uid
            link_uid = elem.get("uid")
            point_attr = elem.get("point")
            link_type = elem.get("type", "")
            relation = elem.get("relation", "")
            link_callsign = elem.get("callsign", "")
            parent_callsign = elem.get("parent_callsign", "")

            # Ignore style links nested under <shape>
            is_style_link = link_type.startswith("b-x-KmlStyle") or (
                link_uid is not None and link_uid.endswith(".Style")
            )
            if is_style_link:
                return

            if point_attr is not None:
                parts = point_attr.split(",")
                if len(parts) < 2:
                    return
                try:
                    # Strip whitespace — iTAK uses "lat, lon" with space after comma
                    plat = float(parts[0].strip())
                    plon = float(parts[1].strip())
                except ValueError:
                    return
                plati = _scale_latitude_i(plat)
                ploni = _scale_longitude_i(plon)

                # u-rb-a is the ONLY type whose <link> is the range/bearing
                # anchor. Checked first so a ranging-line link never
                # escalates to a one-waypoint "route".
                if cot_type_str == "u-rb-a":
                    if rab_anchor_lat_i == 0 and rab_anchor_lon_i == 0:
                        rab_anchor_lat_i = plati
                        rab_anchor_lon_i = ploni
                        if link_uid is not None:
                            rab_anchor_uid = link_uid
                    has_rab_data = True
                elif link_type in ("b-m-p-w", "b-m-p-c") and cot_type_str == "b-m-r":
                    if len(route_links_abs) < MAX_ROUTE_LINKS:
                        route_links_abs.append({
                            "lat_i": plati,
                            "lon_i": ploni,
                            "uid": link_uid or "",
                            "callsign": link_callsign,
                            "link_type": 1 if link_type == "b-m-p-c" else 0,
                        })
                    else:
                        route_truncated = True
                    has_route_data = True
                else:
                    if len(vertices_abs) < MAX_VERTICES:
                        vertices_abs.append((plati, ploni))
                        has_shape_data = True
                    else:
                        vertices_truncated = True
            elif link_uid is not None and relation == "p-p" and link_type:
                # Chat receipt — b-t-f-d / b-t-f-r reference the original message
                if cot_type_str in ("b-t-f-d", "b-t-f-r"):
                    if not chat_receipt_for_uid:
                        chat_receipt_for_uid = link_uid
                    chat_receipt_type = (
                        _RECEIPT_TYPE_DELIVERED
                        if cot_type_str == "b-t-f-d"
                        else _RECEIPT_TYPE_READ
                    )
                    has_chat = True
                elif cot_type_str == "t-s":
                    if not task_target_uid:
                        task_target_uid = link_uid
                    has_task_data = True
                elif cot_type_str.startswith("b-a-"):
                    if link_type.startswith("b-a-"):
                        if not emergency_cancel_reference_uid:
                            emergency_cancel_reference_uid = link_uid
                    else:
                        if not emergency_authoring_uid:
                            emergency_authoring_uid = link_uid
                    has_emergency_data = True
                elif (
                    cot_type_str.startswith("a-f-G-U-C")
                    or cot_type_str == "t-x-d-d"
                    or cot_type_str == "b-r-f-h-c"
                ):
                    # Skip marker detection when:
                    # - cot_type is a PLI (a-f-G-U-C / a-f-G-U-C-I) — the link is a self-ref, not a parent
                    # - cot_type is a delete event (t-x-d-d) — the link references what to delete
                    # - cot_type is casevac (b-r-f-h-c) — the link is the patient's parent ref, not a marker
                    # Don't set has_marker_data — these types have their own classification.
                    pass
                else:
                    # Marker parent link
                    marker_parent_uid = link_uid
                    marker_parent_type = link_type
                    if parent_callsign:
                        marker_parent_callsign = parent_callsign
                    has_marker_data = True

        for elem in detail:
            tag = elem.tag
            if tag == "contact":
                pkt.callsign = elem.get("callsign", "")
                # Never carry the contact endpoint — over the mesh a contact is
                # always replied to via the server stream, so a peer's concrete
                # endpoint is not reachable by other mesh members. Sending it
                # costs ~20 wire bytes and makes the receiving client dial a
                # socket it cannot open. The builder re-emits "*:-1:stcp".
                ph = elem.get("phone")
                if ph: pkt.phone = ph
            elif tag == "__group":
                name = elem.get("name", "")
                role = elem.get("role", "")
                pkt.team = _TEAM_NAME_TO_ENUM.get(name, 0)
                pkt.role = _ROLE_NAME_TO_ENUM.get(role, 0)
            elif tag == "status":
                battery = elem.get("battery")
                if battery is not None:
                    try:
                        bval = int(battery)
                        if bval > 0:
                            pkt.battery = bval
                    except ValueError:
                        pass
                if elem.get("readiness") == "true":
                    marker_readiness = True
            elif tag == "track":
                # Proto field is uint32 (cm/s for speed, deg*100 for course).
                # ATAK writes speed="-1.0" for stationary / unknown; clamp
                # negatives to 0 so protobuf serialization doesn't blow up
                # with an OverflowError or corrupt the wire as 2^32 - N.
                pkt.speed = max(0, _round_to_int(float(elem.get("speed", "0")) * 100))
                pkt.course = max(0, _round_to_int(float(elem.get("course", "0")) * 100))
            elif tag == "takv":
                pkt.tak_version = elem.get("version", "")
                pkt.tak_device = elem.get("device", "")
                pkt.tak_platform = elem.get("platform", "")
                pkt.tak_os = elem.get("os", "")
            elif tag == "precisionlocation":
                pkt.geo_src = _GEO_SRC_MAP.get(elem.get("geopointsrc", ""), 0)
                pkt.alt_src = _GEO_SRC_MAP.get(elem.get("altsrc", ""), 0)
            elif tag in ("uid", "UID"):
                droid = elem.get("Droid")
                if droid: pkt.device_callsign = droid
            elif tag == "_radio":
                rssi_str = elem.get("rssi")
                if rssi_str:
                    rssi_x10 = _round_to_int(float(rssi_str) * 10)
                    has_aircraft = True
                gps_flag = elem.get("gps") == "true"
            elif tag == "_aircot_":
                has_aircraft = True
                icao = elem.get("icao", "")
                reg = elem.get("reg", "")
                flight = elem.get("flight", "")
                category = elem.get("cat", "")
                cot_host_id = elem.get("cot_host_id", "")
            elif tag == "__chat":
                has_chat = True
                chat_to_cs = elem.get("senderCallsign")
                # "All Chat Rooms" is the broadcast sentinel — omit from proto
                # so the field costs 0 bytes on the wire instead of 16.
                chat_id = elem.get("id")
                chat_to = None if chat_id == "All Chat Rooms" else chat_id
            elif tag == "remarks":
                remarks_text = (elem.text or "").strip()
            # --- TAKTALK m-t-t children ---
            # We dispatch on the LOCAL cot_type_str (which is always populated
            # from the <event type="..."> attribute), NOT pkt.cot_type_str —
            # the proto field is only set when type_to_enum returned 0 (i.e.
            # the type is unknown to the enum). m-t-t / y- ARE known (125 /
            # 126) so pkt.cot_type_str stays empty for them and a check
            # against it would never match.
            elif tag == "text" and cot_type_str == "m-t-t":
                has_taktalk = True
                talk_text = (elem.text or "").strip()
            elif tag == "chatroom-id":
                if cot_type_str == "m-t-t":
                    has_taktalk = True
                    talk_chatroom_id = (elem.text or "").strip()
                elif cot_type_str == "y-":
                    has_room_data = True
                    room_data_id = (elem.text or "").strip()
            elif tag == "lang" and cot_type_str == "m-t-t":
                has_taktalk = True
                talk_lang = (elem.text or "").strip()
            elif tag == "voice" and cot_type_str == "m-t-t":
                # Empty marker — presence alone sets the flag.
                has_taktalk = True
                from_voice = True
            elif tag == "callsign" and cot_type_str == "m-t-t":
                # TAKTALK m-t-t carries the sender callsign as a direct
                # child <callsign>SENDER</callsign> of <detail>, distinct
                # from the <contact callsign=...> attribute used by PLI /
                # chat.  Without this, the rebuild on the receive side
                # emits no <callsign>, and the TAKTALK plugin silently
                # drops the message instead of TTS-playing it.
                has_taktalk = True
                pkt.callsign = (elem.text or "").strip()
            # --- TAKTALK b-t-f sidecars (fire only alongside <__chat>) ---
            elif tag == "Ea" and has_chat:
                chat_lang = (elem.text or "").strip()
            elif tag == "roomId" and has_chat:
                chat_room_id = (elem.text or "").strip()
            elif tag == "voice_profile_id" and has_chat:
                chat_has_voice_profile = True
                chat_voice_profile_id = (elem.text or "").strip()
            # --- TAKTALK y- room broadcast children ---
            elif tag == "sender-callsign" and cot_type_str == "y-":
                # v0.3.2: route sender identity to envelope packet.callsign
                # rather than the deprecated payload field. The builder
                # reconstitutes <sender-callsign> from packet.callsign so
                # the duplicate wire byte is reclaimed.
                has_room_data = True
                pkt.callsign = (elem.text or "").strip()
            elif tag == "chatroom-name" and cot_type_str == "y-":
                has_room_data = True
                room_name = (elem.text or "").strip()
            elif tag == "chatroom-participants" and cot_type_str == "y-":
                has_room_data = True
                raw = (elem.text or "").strip()
                if raw:
                    room_participants = [
                        p.strip() for p in raw.split(",") if p.strip()
                    ]
            # --- Directed-routing (<marti><dest callsign='X'/>…</marti>) ---
            elif tag == "marti":
                # <dest> is a child of <marti>. We walk its children inline
                # rather than gating on a parser state flag — Python's
                # ElementTree gives us the full subtree at handler time.
                for dest in elem.findall("dest"):
                    cs = dest.get("callsign", "")
                    if cs:
                        marti_dests.append(cs)
            # --- Weather / sensor-cone annotations (any event type) ---
            elif tag == "environment":
                temperature = _parse_double(elem.get("temperature"))
                wind_direction = _parse_int(elem.get("windDirection"))
                wind_speed = _parse_double(elem.get("windSpeed"))
                # Set only when an attribute parses; it then replaces any earlier
                # <environment>, while one with nothing parseable leaves it alone.
                if temperature is not None or wind_direction is not None or wind_speed is not None:
                    env = atak_pb2.TAKEnvironment()
                    if temperature is not None:
                        env.temperature_c_x10 = _round_to_int(temperature * 10)
                    if wind_direction is not None:
                        env.wind_direction_deg = _as_uint32(wind_direction)
                    if wind_speed is not None:
                        env.wind_speed_cm_s = _as_uint32(_round_to_int(wind_speed * 100))
                    pkt.environment.CopyFrom(env)
            elif tag == "sensor":
                # Present even with no attributes (azimuth then defaults to 270
                # and fov to 45, as in ATAK-CIV); the last <sensor> wins. The type
                # is inferred from model, never read from a type attribute.
                model = elem.get("model", "")
                azimuth = _rounded(elem.get("azimuth"))
                sensor_range = _rounded(elem.get("range"))
                fov = _rounded(elem.get("fov"))
                vfov = _rounded(elem.get("vfov"))
                elevation = _rounded(elem.get("elevation"))
                roll = _rounded(elem.get("roll"))
                sensor = atak_pb2.SensorFov(
                    type=_infer_sensor_type(model),
                    azimuth_deg=_as_uint32(270 if azimuth is None else azimuth),
                    fov_horizontal_deg=_as_uint32(45 if fov is None else fov),
                    fov_vertical_deg=_as_uint32(0 if vfov is None else vfov),
                    elevation_deg=0 if elevation is None else elevation,
                    roll_deg=0 if roll is None else roll,
                    model=model,
                )
                # optional uint32: no parseable range leaves it absent, while
                # range="0" is present with 0.
                if sensor_range is not None:
                    sensor.range_m = _as_uint32(sensor_range)
                pkt.sensor_fov.CopyFrom(sensor)
            elif tag == detection_xml.ELEMENT:
                # Passive-sensor detection, for any event type. Present even with
                # no attributes; the last one wins.
                pkt.detection.CopyFrom(_parse_detection(elem, point_ce))
            elif tag == "link":
                handle_link(elem)
            elif tag == "shape":
                has_shape_data = True
                # <shape> may contain a nested <ellipse> or <link>s with KmlStyle.
                ellipse = elem.find("ellipse")
                if ellipse is not None:
                    try:
                        major_m = float(ellipse.get("major", "0"))
                        minor_m = float(ellipse.get("minor", "0"))
                        shape_major_cm = max(0, _round_to_int(major_m * 100))
                        shape_minor_cm = max(0, _round_to_int(minor_m * 100))
                        shape_angle_deg = int(ellipse.get("angle", "360"))
                    except ValueError:
                        pass
            elif tag == "strokeColor":
                saw_stroke_color = True
                try:
                    stroke_color_argb = int(elem.get("value", "0")) & 0xFFFFFFFF
                except ValueError:
                    pass
                has_shape_data = True
            elif tag == "strokeWeight":
                try:
                    w = float(elem.get("value", "0"))
                    stroke_weight_x10 = max(0, _round_to_int(w * 10))
                except ValueError:
                    pass
                has_shape_data = True
            elif tag == "fillColor":
                saw_fill_color = True
                try:
                    fill_color_argb = int(elem.get("value", "0")) & 0xFFFFFFFF
                except ValueError:
                    pass
                has_shape_data = True
            elif tag == "labels_on":
                labels_on = elem.get("value") == "true"
            elif tag == "color":
                try:
                    marker_color_argb = int(elem.get("argb", "0")) & 0xFFFFFFFF
                except ValueError:
                    pass
                has_marker_data = True
            elif tag == "usericon":
                marker_iconset = elem.get("iconsetpath", "")
                if marker_iconset:
                    has_marker_data = True
            elif tag == "bullseye":
                has_shape_data = True
                try:
                    dist = float(elem.get("distance", "0"))
                    bullseye_distance_dm = max(0, _round_to_int(dist * 10))
                except ValueError:
                    pass
                bullseye_bearing_ref = _BEARING_REF_MAP.get(elem.get("bearingRef", ""), 0)
                flags = 0
                if elem.get("rangeRingVisible") == "true":
                    flags |= 0x01
                if elem.get("hasRangeRings") == "true":
                    flags |= 0x02
                if elem.get("edgeToCenter") == "true":
                    flags |= 0x04
                if elem.get("mils") == "true":
                    flags |= 0x08
                bullseye_flags = flags
                bullseye_uid_ref = elem.get("bullseyeUID", "")
            elif tag == "range":
                try:
                    v = float(elem.get("value", "0"))
                    rab_range_cm = max(0, _round_to_int(v * 100))
                except ValueError:
                    pass
                has_rab_data = True
            elif tag == "bearing":
                try:
                    v = float(elem.get("value", "0"))
                    rab_bearing_cdeg = max(0, _round_to_int(v * 100))
                except ValueError:
                    pass
                has_rab_data = True
            elif tag == "__routeinfo":
                has_route_data = True
            elif tag == "link_attr":
                has_route_data = True
                route_prefix = elem.get("prefix", "")
                route_method = _ROUTE_METHOD_MAP.get(elem.get("method", ""), 0)
                route_direction = _ROUTE_DIRECTION_MAP.get(elem.get("direction", ""), 0)
                stroke_attr = elem.get("stroke")
                if stroke_attr:
                    try:
                        sw = int(stroke_attr)
                        if sw > 0:
                            stroke_weight_x10 = sw * 10
                    except ValueError:
                        pass
            elif tag == "_medevac_":
                has_casevac_data = True
                casevac_precedence = _parse_casevac_enum(elem.get("precedence", ""), _PRECEDENCE_MAP, 5)
                eq = 0
                # ATAK's MedLine writes "equipment_none"; "none" is still read.
                if elem.get("none") == "true" or elem.get("equipment_none") == "true": eq |= 0x01
                if elem.get("hoist") == "true": eq |= 0x02
                if elem.get("extraction_equipment") == "true": eq |= 0x04
                if elem.get("ventilator") == "true": eq |= 0x08
                if elem.get("blood") == "true": eq |= 0x10
                if elem.get("equipment_other") == "true": eq |= 0x20
                casevac_equipment_flags = eq
                try:
                    casevac_litter_patients = int(elem.get("litter", "0"))
                except ValueError:
                    pass
                try:
                    casevac_ambulatory_patients = int(elem.get("ambulatory", "0"))
                except ValueError:
                    pass
                casevac_security = _parse_medline_choice(elem.get("security", ""), _SECURITY_MAP, 4)
                casevac_hlz_marking = _parse_medline_choice(elem.get("hlz_marking", ""), _HLZ_MARKING_MAP, 5)
                casevac_zone_marker = elem.get("zone_prot_marker", "")
                # Both `non_us_military` (older) and `nonus_military` (newer) spellings exist.
                nationality_keys = {
                    "us_military": "us_military",
                    "us_civilian": "us_civilian",
                    "non_us_military": "non_us_military",
                    "nonus_military": "non_us_military",
                    "non_us_civilian": "non_us_civilian",
                    "nonus_civilian": "non_us_civilian",
                    "epw": "epw",
                    "child": "child",
                }
                for attr_name, canonical in nationality_keys.items():
                    raw = elem.get(attr_name)
                    if raw is None:
                        continue
                    try:
                        val = int(raw)
                    except ValueError:
                        continue
                    if canonical == "us_military": casevac_us_military = val
                    elif canonical == "us_civilian": casevac_us_civilian = val
                    elif canonical == "non_us_military": casevac_non_us_military = val
                    elif canonical == "non_us_civilian": casevac_non_us_civilian = val
                    elif canonical == "epw": casevac_epw = val
                    elif canonical == "child": casevac_child = val
                tf = 0
                if elem.get("terrain_slope") == "true": tf |= 0x01
                if elem.get("terrain_rough") == "true": tf |= 0x02
                if elem.get("terrain_loose") == "true": tf |= 0x04
                if elem.get("terrain_trees") == "true": tf |= 0x08
                if elem.get("terrain_wires") == "true": tf |= 0x10
                if elem.get("terrain_other") == "true": tf |= 0x20
                casevac_terrain_flags = tf
                casevac_frequency = elem.get("freq", "")
                # --- v2.x medline extensions ---------------------------------
                casevac_title = elem.get("title", "")
                casevac_medline_remarks = elem.get("medline_remarks", "")
                for count_attr in ("urgent", "urgent_surgical", "priority", "routine", "convenience"):
                    raw = elem.get(count_attr)
                    if raw is None:
                        continue
                    try:
                        val = int(raw)
                    except ValueError:
                        continue
                    if count_attr == "urgent": casevac_urgent_count = val
                    elif count_attr == "urgent_surgical": casevac_urgent_surgical_count = val
                    elif count_attr == "priority": casevac_priority_count = val
                    elif count_attr == "routine": casevac_routine_count = val
                    elif count_attr == "convenience": casevac_convenience_count = val
                casevac_equipment_detail = elem.get("equipment_detail", "")
                casevac_zone_protected_coord = elem.get("zone_protected_coord", "")
                casevac_terrain_slope_dir = elem.get("terrain_slope_dir", "")
                casevac_terrain_other_detail = elem.get("terrain_other_detail", "")
                casevac_marked_by = elem.get("marked_by", "")
                casevac_obstacles = elem.get("obstacles", "")
                casevac_winds_are_from = elem.get("winds_are_from", "")
                casevac_friendlies = elem.get("friendlies", "")
                casevac_enemy = elem.get("enemy", "")
                casevac_hlz_remarks = elem.get("hlz_remarks", "")
                # <zMistsMap> children — each <zMist> is one patient record
                zmists_map = elem.find("zMistsMap")
                if zmists_map is not None:
                    for z_elem in zmists_map.findall("zMist"):
                        casevac_zmist.append({
                            "title": z_elem.get("title", ""),
                            "z": z_elem.get("z", ""),
                            "m": z_elem.get("m", ""),
                            "i": z_elem.get("i", ""),
                            "s": z_elem.get("s", ""),
                            "t": z_elem.get("t", ""),
                        })
            elif tag == "emergency":
                has_emergency_data = True
                type_attr = elem.get("type", "")
                emergency_type_int = _EMERGENCY_TYPE_MAP.get(
                    type_attr, _EMERGENCY_TYPE_BY_COT.get(cot_type_str, 0)
                )
                if elem.get("cancel") == "true":
                    emergency_type_int = 6
            elif tag in ("task", "_task_"):
                has_task_data = True
                task_type_tag = elem.get("type", "")
                task_priority = _TASK_PRIORITY_MAP.get(elem.get("priority", ""), 0)
                task_status = _TASK_STATUS_MAP.get(elem.get("status", ""), 0)
                note_attr = elem.get("note", "")
                if note_attr:
                    task_note = note_attr
                assignee_attr = elem.get("assignee", "")
                if assignee_attr:
                    task_assignee_uid = assignee_attr

        # Parse aircraft from remarks if ICAO not yet found
        if not icao and remarks_text:
            m = re.search(r"ICAO:\s*([A-Fa-f0-9]{6})", remarks_text)
            if m:
                has_aircraft = True
                icao = m.group(1)
                rm = re.search(r"REG:\s*(\S+)", remarks_text)
                if rm: reg = rm.group(1)
                fm = re.search(r"Flight:\s*(\S+)", remarks_text)
                if fm: flight = fm.group(1)
                tm = re.search(r"Type:\s*(\S+)", remarks_text)
                if tm: ac_type = tm.group(1)
                sm = re.search(r"Squawk:\s*(\d+)", remarks_text)
                if sm: squawk = int(sm.group(1))
                cm = re.search(r"Category:\s*(\S+)", remarks_text)
                if cm and not category: category = cm.group(1)

        # Derive DrawnShape.style from the presence flags we observed.
        if saw_stroke_color and saw_fill_color:
            shape_style = _STYLE_STROKE_AND_FILL
        elif saw_stroke_color:
            shape_style = _STYLE_STROKE_ONLY
        elif saw_fill_color:
            shape_style = _STYLE_FILL_ONLY
        else:
            shape_style = _STYLE_UNSPECIFIED

        # CoT-type-based payload fallback classification for events that
        # don't carry explicit detail elements (e.g. a minimal emergency
        # alert with only <contact> + <remarks>, or a casevac with only
        # <contact> + <remarks> but no <_medevac_> element).
        if not has_emergency_data and cot_type_str.startswith("b-a-"):
            has_emergency_data = True
            if emergency_type_int == 0:
                emergency_type_int = _EMERGENCY_TYPE_BY_COT.get(cot_type_str, 0)
        if not has_casevac_data and cot_type_str == "b-r-f-h-c":
            has_casevac_data = True

        # Delete events (t-x-d-d) short-circuit everything — their <link>
        # references what to delete, not a marker parent.
        is_delete_event = cot_type_str == "t-x-d-d"

        # Payload priority: delete > chat > aircraft > route > rab > shape >
        # marker > casevac > emergency > task > pli.
        if is_delete_event:
            pass  # delete events carry no payload variant — implicit PLI
        elif has_room_data and cot_type_str == "y-":
            # TAKTALK y- room/membership broadcast — checked before chat so a
            # y- event with a UUID <chatroom-id> can't be reinterpreted.
            # v0.3.2: sender_callsign is deprecated — the sender's identity
            # is at envelope level (pkt.callsign), routed from <sender-callsign>
            # on parse and reconstituted on build.
            room = pkt.taktalk_room
            room.room_id = room_data_id
            room.room_name = room_name
            if room_participants:
                room.participants.extend(room_participants)
        elif has_taktalk and cot_type_str == "m-t-t":
            tt = pkt.taktalk
            tt.text = talk_text
            tt.chatroom_id = talk_chatroom_id
            tt.lang = talk_lang
            tt.from_voice = from_voice
        elif has_chat:
            chat = pkt.chat
            chat.message = remarks_text
            if chat_to: chat.to = chat_to
            if chat_to_cs: chat.to_callsign = chat_to_cs
            if chat_receipt_for_uid:
                chat.receipt_for_uid = chat_receipt_for_uid
            if chat_receipt_type:
                chat.receipt_type = chat_receipt_type
            # TAKTALK sidecars — empty / false on regular ATAK GeoChat.
            # The empty `<voice_profile_id/>` marker maps to has_voice_profile
            # via proto3-optional presence on voice_profile_id (set to "").
            if chat_lang: chat.lang = chat_lang
            if chat_room_id: chat.room_id = chat_room_id
            if chat_has_voice_profile: chat.voice_profile_id = chat_voice_profile_id
        elif has_aircraft:
            ac = pkt.aircraft
            ac.icao = icao
            ac.registration = reg
            ac.flight = flight
            ac.aircraft_type = ac_type
            ac.squawk = squawk
            ac.category = category
            ac.rssi_x10 = rssi_x10
            ac.gps = gps_flag
            ac.cot_host_id = cot_host_id
        elif has_route_data and route_links_abs:
            route = pkt.route
            route.method = route_method
            route.direction = route_direction
            route.prefix = route_prefix
            route.stroke_weight_x10 = stroke_weight_x10
            for link in route_links_abs:
                link_msg = route.links.add()
                link_msg.point.lat_delta_i = link["lat_i"] - pkt.latitude_i
                link_msg.point.lon_delta_i = link["lon_i"] - pkt.longitude_i
                link_msg.uid = link["uid"]
                link_msg.callsign = link["callsign"]
                link_msg.link_type = link["link_type"]
            route.truncated = route_truncated
        elif has_rab_data:
            rab = pkt.rab
            rab.anchor.lat_delta_i = rab_anchor_lat_i - pkt.latitude_i
            rab.anchor.lon_delta_i = rab_anchor_lon_i - pkt.longitude_i
            rab.anchor_uid = rab_anchor_uid
            rab.range_cm = rab_range_cm
            rab.bearing_cdeg = rab_bearing_cdeg
            rab.stroke_color = atak_palette.argb_to_team(stroke_color_argb)
            rab.stroke_argb = stroke_color_argb
            rab.stroke_weight_x10 = stroke_weight_x10
        elif has_shape_data:
            shape = pkt.shape
            shape.kind = _SHAPE_KIND_BY_COT_TYPE.get(cot_type_str, _SHAPE_KIND_UNSPECIFIED)
            shape.style = shape_style
            shape.major_cm = shape_major_cm
            shape.minor_cm = shape_minor_cm
            shape.angle_deg = shape_angle_deg
            shape.stroke_color = atak_palette.argb_to_team(stroke_color_argb)
            shape.stroke_argb = stroke_color_argb
            shape.stroke_weight_x10 = stroke_weight_x10
            shape.fill_color = atak_palette.argb_to_team(fill_color_argb)
            shape.fill_argb = fill_color_argb
            shape.labels_on = labels_on
            # Vertices as two PACKED parallel delta columns (see atak.proto).
            for (abs_lat, abs_lon) in vertices_abs:
                shape.vertex_lat_deltas.append(abs_lat - pkt.latitude_i)
                shape.vertex_lon_deltas.append(abs_lon - pkt.longitude_i)
            shape.truncated = vertices_truncated
            shape.bullseye_distance_dm = bullseye_distance_dm
            shape.bullseye_bearing_ref = bullseye_bearing_ref
            shape.bullseye_flags = bullseye_flags
            shape.bullseye_uid_ref = bullseye_uid_ref
        # CASEVAC and emergency events are classified by their CoT type and must win over the
        # generic marker test: ATAK puts a <color> (and a parent <link>) on every CASEVAC, which
        # would otherwise send it as a plain Marker and drop the whole 9-line.
        elif has_casevac_data:
            c = pkt.casevac
            c.precedence = casevac_precedence
            c.equipment_flags = casevac_equipment_flags
            c.litter_patients = casevac_litter_patients
            c.ambulatory_patients = casevac_ambulatory_patients
            c.security = casevac_security
            c.hlz_marking = casevac_hlz_marking
            c.zone_marker = casevac_zone_marker
            c.us_military = casevac_us_military
            c.us_civilian = casevac_us_civilian
            c.non_us_military = casevac_non_us_military
            c.non_us_civilian = casevac_non_us_civilian
            c.epw = casevac_epw
            c.child = casevac_child
            c.terrain_flags = casevac_terrain_flags
            c.frequency = casevac_frequency
            # v2.x medline extensions
            c.title = casevac_title
            c.medline_remarks = casevac_medline_remarks
            c.urgent_count = casevac_urgent_count
            c.urgent_surgical_count = casevac_urgent_surgical_count
            c.priority_count = casevac_priority_count
            c.routine_count = casevac_routine_count
            c.convenience_count = casevac_convenience_count
            c.equipment_detail = casevac_equipment_detail
            c.zone_protected_coord = casevac_zone_protected_coord
            c.terrain_slope_dir = casevac_terrain_slope_dir
            c.terrain_other_detail = casevac_terrain_other_detail
            c.marked_by = casevac_marked_by
            c.obstacles = casevac_obstacles
            c.winds_are_from = casevac_winds_are_from
            c.friendlies = casevac_friendlies
            c.enemy = casevac_enemy
            c.hlz_remarks = casevac_hlz_remarks
            for z in casevac_zmist:
                z_msg = c.zmist.add()
                z_msg.title = z["title"]
                z_msg.z = z["z"]
                z_msg.m = z["m"]
                z_msg.i = z["i"]
                z_msg.s = z["s"]
                z_msg.t = z["t"]
        elif has_emergency_data:
            e = pkt.emergency
            e.type = emergency_type_int or _EMERGENCY_TYPE_BY_COT.get(cot_type_str, 0)
            e.authoring_uid = emergency_authoring_uid
            e.cancel_reference_uid = emergency_cancel_reference_uid
        elif has_marker_data:
            marker = pkt.marker
            marker.kind = _marker_kind_from_cot_type(cot_type_str, marker_iconset)
            marker.color = atak_palette.argb_to_team(marker_color_argb)
            marker.color_argb = marker_color_argb
            marker.readiness = marker_readiness
            marker.parent_uid = marker_parent_uid
            marker.parent_type = marker_parent_type
            marker.parent_callsign = marker_parent_callsign
            marker.iconset = marker_iconset
        elif has_task_data:
            t = pkt.task
            t.task_type = task_type_tag
            t.target_uid = task_target_uid
            t.assignee_uid = task_assignee_uid
            t.priority = task_priority
            t.status = task_status
            t.note = task_note
        else:
            pass  # implicit PLI — no payload variant set

        # For non-chat types, propagate remarks_text as the top-level remarks field.
        # Chat uses GeoChat.message for the text; remarks stays empty.
        if not has_chat and remarks_text:
            pkt.remarks = remarks_text

        # Directed-routing recipients. Only set the optional Marti message
        # when at least one <dest> was captured — an empty marti is the
        # same as no marti (broadcast), and the wrapper costs wire bytes
        # for no benefit.
        if marti_dests:
            pkt.marti.dest_callsign.extend(marti_dests)

        return pkt

    @staticmethod
    def extract_raw_detail_bytes(cot_xml: str) -> bytes:
        """Extract the inner bytes of ``<detail>`` from a CoT XML event.

        Returns the bytes between ``<detail>`` and ``</detail>`` exactly as
        they appear in the source — no XML normalization, no re-escaping.
        Useful for callers that want to build a ``raw_detail`` fallback
        packet alongside the typed packet.

        Returns an empty ``bytes`` object for events with a self-closing
        ``<detail/>`` or no ``<detail>`` element at all.  Receivers
        rehydrate the full event by wrapping these bytes in
        ``<detail>…</detail>``, so a byte-for-byte extraction is required
        to keep the round trip loss-free.
        """
        match = re.search(
            r"<detail\b[^>]*>(.*?)</detail\s*>",
            cot_xml,
            re.DOTALL | re.IGNORECASE,
        )
        if not match:
            return b""
        return match.group(1).encode("utf-8")

    @staticmethod
    def _compute_start_epoch_lo14(instant: str) -> int | None:
        """Compute the low 14 bits of an ISO-8601 instant for ``start_epoch_lo14``.

        Returns ``None`` for an absent or unparseable value rather than a sentinel:
        the field is optional on the wire precisely so "the sender did not supply
        one" is distinguishable from a legitimate zero, and a receiver that gets
        nothing falls back to its decode time.

        Returns ``None`` too when the instant is further from now than
        :data:`~meshtastic_tak.start_epoch.PAST_LIMIT_SECONDS` (or
        :data:`~meshtastic_tak.start_epoch.FUTURE_TOLERANCE_SECONDS` ahead), which is
        an hour, not the width of the window. That gate is what keeps a receiver out
        of the band where reconstruction is wrongly accepted. Sending nothing is the
        honest answer.

        Args:
            instant: The CoT ``start`` (or ``time``) timestamp, ISO-8601.

        Returns:
            The low 14 bits of the instant's epoch seconds, or ``None``.
        """
        if not instant:
            return None
        try:
            # Anchored and case-insensitive. ``replace("Z", ...)`` would substitute a
            # 'Z' anywhere in the string, and would miss the lowercase 'z' that RFC
            # 3339 section 5.6 permits; ``fromisoformat`` rejects that form, so it used
            # to come back as a refusal of a perfectly good UTC stamp.
            parsed = datetime.fromisoformat(_TRAILING_ZULU.sub("+00:00", instant))
            if parsed.tzinfo is None:
                # No designator means we were told nothing trustworthy. ATAK's own
                # parser would read it as GMT; we decline instead, because inventing a
                # zone is how a local-time stamp becomes a silent multi-hour error.
                return None
            seconds = int(parsed.timestamp())
            age = int(datetime.now(timezone.utc).timestamp()) - seconds
            if age < -start_epoch.FUTURE_TOLERANCE_SECONDS or age > start_epoch.PAST_LIMIT_SECONDS:
                return None
            return start_epoch.truncate(seconds)
        except (ValueError, TypeError, OverflowError, OSError):
            return None

    @staticmethod
    def _compute_stale_seconds(time_str: str, stale_str: str) -> int:
        """Compute the stale lifetime in seconds from CoT ``time``/``stale``.

        The wire carries a relative ``stale_seconds`` rather than the absolute
        ``stale`` timestamp; the builder re-derives ``stale`` from "now" plus
        this value. The trailing ``Z`` is treated as UTC.

        Args:
            time_str: The CoT ``time`` (event) timestamp, ISO-8601.
            stale_str: The CoT ``stale`` (expiry) timestamp, ISO-8601.

        Returns:
            Seconds from ``time`` to ``stale``, computed as Kotlin does: each
            timestamp is rounded down to whole epoch seconds before
            subtracting, so 00.900 to 02.100 is 2 seconds, where truncating the
            1.2-second difference gives 1. ``0`` if stale is not after time or
            either timestamp is missing or unparseable. Capped at ``2**31 - 1``
            (about 68 years): the Kotlin binding keeps ``stale_seconds`` in a
            signed Int, so it reads anything larger back as negative.
        """
        if not time_str or not stale_str:
            return 0
        try:
            t = datetime.fromisoformat(time_str.replace("Z", "+00:00"))
            s = datetime.fromisoformat(stale_str.replace("Z", "+00:00"))
            diff = math.floor(s.timestamp()) - math.floor(t.timestamp())
            return min(diff, 2**31 - 1) if diff > 0 else 0
        except (ValueError, TypeError, OverflowError, OSError):
            return 0

import { typeToString, howToString } from "./CotTypeMapper.js";
import { reconstruct } from "./StartEpoch.js";
import { resolveColor } from "./AtakPalette.js";
import type {
  TAKPacketV2, GeoChat, AircraftTrack, DrawnShape, Marker,
  RangeAndBearing, Route, RouteLink, CasevacReport, EmergencyAlert,
  TaskRequest, CotGeoPoint, ZMistEntry, TAKDetection,
} from "./types.js";

const TEAM_NAMES: Record<number, string> = {
  1: "White", 2: "Yellow", 3: "Orange", 4: "Magenta", 5: "Red", 6: "Maroon",
  7: "Purple", 8: "Dark Blue", 9: "Blue", 10: "Cyan", 11: "Teal", 12: "Green",
  13: "Dark Green", 14: "Brown",
};

const ROLE_NAMES: Record<number, string> = {
  1: "Team Member", 2: "Team Lead", 3: "HQ", 4: "Sniper", 5: "Medic",
  6: "ForwardObserver", 7: "RTO", 8: "K9",
};

const GEO_SRC_NAMES: Record<number, string> = { 1: "GPS", 2: "USER", 3: "NETWORK" };

const ROUTE_METHOD_NAMES: Record<number, string> = {
  1: "Driving", 2: "Walking", 3: "Flying", 4: "Swimming", 5: "Watercraft",
};
const ROUTE_DIRECTION_NAMES: Record<number, string> = { 1: "Infil", 2: "Exfil" };
const BEARING_REF_NAMES: Record<number, string> = { 1: "M", 2: "T", 3: "G" };

// DrawnShape.Kind
const SHAPE_KIND_CIRCLE = 1;
const SHAPE_KIND_RANGING_CIRCLE = 6;
const SHAPE_KIND_BULLSEYE = 7;
const SHAPE_KIND_ELLIPSE = 8;

// DrawnShape.StyleMode
const STYLE_UNSPECIFIED = 0;
const STYLE_STROKE_ONLY = 1;
const STYLE_FILL_ONLY = 2;
const STYLE_STROKE_AND_FILL = 3;

// --- CasevacReport reverse lookups (mirror CotXmlParser maps) -----------
const PRECEDENCE_INT_TO_NAME: Record<number, string> = {
  1: "Urgent", 2: "Urgent Surgical", 3: "Priority",
  4: "Routine", 5: "Convenience",
};
// Lines 6 and 7 go out as ATAK's 0-based list position (enum value - 1), the
// form ATAK's MedLine reads; see the casevac builder below.
const SECURITY_CHOICES = 4;
const HLZ_MARKING_CHOICES = 5;

// --- EmergencyAlert reverse lookups ------------------------------------
const EMERGENCY_TYPE_INT_TO_NAME: Record<number, string> = {
  1: "911 Alert", 2: "Ring The Bell", 3: "In Contact",
  4: "Geo-fence Breached", 5: "Custom", 6: "Cancel",
};

// --- TaskRequest reverse lookups ---------------------------------------
const TASK_PRIORITY_INT_TO_NAME: Record<number, string> = {
  1: "Low", 2: "Normal", 3: "High", 4: "Critical",
};
const TASK_STATUS_INT_TO_NAME: Record<number, string> = {
  1: "Pending", 2: "Acknowledged", 3: "In Progress",
  4: "Completed", 5: "Cancelled",
};

// --- TAKDetection tokens, indexed by value (mirror CotXmlParser tables) ---
const DETECTION_KINDS = ["unspecified", "uas", "uas_operator", "uas_home", "person", "vehicle", "other"];
const DETECTION_STATES = ["unspecified", "new", "active", "coasting", "lost"];
const DETECTION_TRENDS = ["unspecified", "closing", "steady", "opening"];
const DETECTION_UAS_ID_TYPES = ["unspecified", "serial_number", "caa_registration", "utm_assigned", "specific_session"];
const DETECTION_UAS_STATUSES = ["unspecified", "ground", "airborne", "emergency", "system_failure"];
/** TAKDetection.Source tokens by bit position: index i names the bit `1 << i`. */
const DETECTION_SOURCES = ["remote_id", "rf", "acoustic", "radar", "optical", "thermal", "seismic", "magnetic"];
const DETECTION_KIND_UAS = 1;
/** CoT's "unknown" circular error, written to `<point ce>` when there is no cep to carry. */
const UNKNOWN_CE = 9999999;
const UAS_ID_MAX_BYTES = 20;
/** A `uasId` of only these bytes is written as text; any other is written as hex. */
const UAS_ID_TEXT = /^[A-Za-z0-9._-]*$/;

/** The `uasId` attribute: the ID's text when every byte is a plain ID character, else `hex:` and lowercase hex. */
function uasIdAttribute(id: Buffer): string {
  const text = id.toString("latin1");
  return UAS_ID_TEXT.test(text) ? text : `hex:${id.toString("hex")}`;
}

// --- GeoChat ReceiptType -----------------------------------------------
const RECEIPT_TYPE_NONE = 0;

function esc(s: string): string {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;").replace(/'/g, "&apos;");
}

/**
 * Well-formedness guard for the raw-detail passthrough. The stored bytes are
 * the inner content of ONE `<detail>` element, and well-formed CoT escapes a
 * literal `<` as `&lt;`, so that content can never legitimately carry an
 * `<event>` or `<detail>` tag token. A fragment that does is malformed:
 * re-emitting it verbatim would unbalance the enclosing `<detail>`/`<event>`
 * wrapper and produce a document the receiver can no longer parse as a single
 * event. Returns false for those so the caller drops the fragment and the
 * rebuilt document stays well-formed.
 */
function isRawDetailWellFormed(text: string): boolean {
  const lower = text.toLowerCase();
  return !lower.includes("<event") && !lower.includes("</event") &&
         !lower.includes("<detail") && !lower.includes("</detail");
}

/** Convert ARGB int to ABGR hex string (KML color format). */
function argbToAbgrHex(argb: number): string {
  const a = (argb >>> 24) & 0xFF;
  const r = (argb >>> 16) & 0xFF;
  const g = (argb >>> 8) & 0xFF;
  const b = argb & 0xFF;
  return [a, b, g, r].map(c => c.toString(16).padStart(2, "0")).join("");
}

/** Convert unsigned 32-bit ARGB back to ATAK's signed Int32 XML form. */
function argbToSigned(argb: number): number {
  return argb | 0;
}

/**
 * Reconstruct a CoT XML event string from a {@link TAKPacketV2} data object.
 *
 * The inverse of {@link parseCotXml}: rebuilds the `<event>` envelope and the
 * `<detail>` children, dispatching on whichever payload variant is set
 * (TAKTALK room/message are checked before chat; otherwise chat, aircraft,
 * shape, marker, range-and-bearing, route, casevac, emergency, task, or raw
 * detail). A packet with no payload variant rebuilds as a plain position
 * report (implicit PLI). Directed-routing recipients (`marti`) are emitted last
 * among the detail children to match ATAK's element ordering.
 *
 * @remarks
 * Wire units are converted back to ATAK's XML units: `latitudeI`/`longitudeI`
 * (degrees×1e7) become decimal degrees, `speed` (cm/s) and `course`
 * (degrees×100) are divided by 100, and shape radii / ranges (cm) by 100.
 * `<point ce>` is a detection's `cepM` when it has one, else CoT's unknown 9999999.
 * Because the wire format does not carry timestamps, `time`/`start` are set to
 * the sender's own `start` when `startEpochLo14` is present and reconstructs
 * plausibly and to "now" otherwise, while `stale` is always now + `staleSeconds`
 * (with a 45-second floor) so an honest `start` never shortens an event's life, so output
 * is not byte-identical to the original XML across a round trip — but the
 * structural content is. Color fields resolve through the `AtakPalette` helpers
 * (palette enum first, exact `_argb` fallback otherwise). The `<contact>`
 * endpoint is always the `*:-1:stcp` default — any endpoint carried on the
 * packet is ignored — so ATAK routes directed GeoChat / TAK-Talk replies back
 * down the server stream. Text content is XML-escaped, and a raw-detail
 * fragment carrying an `<event>` / `<detail>` tag token is dropped so the
 * rebuilt document parses as a single well-formed event.
 *
 * @param packet - The packet to render. `cotTypeId` resolves to a type string,
 *                 falling back to `cotTypeStr` for unknown types.
 * @returns A multi-line CoT XML event string (with `<?xml?>` prologue). Run it
 *          through {@link normalizeCotXml} before writing to a TAK TCP stream.
 *
 * @example
 * ```ts
 * import { buildCotXml, TakCompressor } from "@meshtastic/takpacket-sdk";
 *
 * const codec = new TakCompressor();
 * const packet = await codec.decompress(receivedWireBuffer);
 * const cotXml = buildCotXml(packet);
 * ```
 */
export function buildCotXml(packet: TAKPacketV2): string {
  // Prefer the sender's own `start`. Without it every packet decodes as current, so
  // a report delayed on the mesh outranks a newer one that arrived promptly, and
  // nothing downstream can order two reports for one UID. `now` keeps its name
  // because it is still the fallback and is what the rest of the document uses.
  const nowMs = Date.now();
  const recovered =
    packet.startEpochLo14 === undefined
      ? undefined
      : reconstruct(packet.startEpochLo14, Math.floor(nowMs / 1000));
  const now = new Date(recovered === undefined ? nowMs : recovered * 1000).toISOString();
  const staleSecs = Math.max(packet.staleSeconds ?? 0, 45);
  // `stale` stays measured from ARRIVAL, deliberately unaffected by the recovered
  // start. Deriving it from `start` would cut an event's visibility by however long
  // it spent in transit, and one that took longer than its own window would arrive
  // nearly expired. Only `time`/`start` become honest here.
  const stale = new Date(Date.now() + staleSecs * 1000).toISOString();

  const cotType = typeToString(packet.cotTypeId ?? 0) ?? packet.cotTypeStr ?? "";
  // Missing/Unspecified how falls back to "m-g".
  const how = howToString(packet.how ?? 0) ?? "m-g";
  let lat = (packet.latitudeI ?? 0) / 1e7;
  let lon = (packet.longitudeI ?? 0) / 1e7;
  const routePayload = packet.route;
  if (routePayload && (packet.latitudeI ?? 0) === 0 && (packet.longitudeI ?? 0) === 0) {
    const routeLinks = routePayload.links ?? [];
    if (routeLinks.length > 0) {
      const firstPoint = routeLinks[0].point ?? {};
      lat = (firstPoint.latDeltaI ?? 0) / 1e7;
      lon = (firstPoint.lonDeltaI ?? 0) / 1e7;
    }
  }
  const alt = packet.altitude ?? 0;
  // ce carries a detection's horizontal uncertainty; anything else keeps CoT's "unknown".
  const cepM = (packet.detection?.cepM ?? 0) | 0;
  const ce = cepM > 0 ? cepM : UNKNOWN_CE;

  const lines: string[] = [
    `<?xml version="1.0" encoding="UTF-8"?>`,
    `<event version="2.0" uid="${esc(String(packet.uid ?? ""))}" type="${esc(cotType)}" how="${esc(how)}" time="${now}" start="${now}" stale="${stale}">`,
    `  <point lat="${lat}" lon="${lon}" hae="${alt}" ce="${ce}" le="9999999"/>`,
    `  <detail>`,
  ];

  const callsign = packet.callsign ?? "";
  const isRoute = packet.route != null;
  // v0.3.2: skip <contact> for TAKTALK m-t-t and y- — real ATAK never
  // emits a top-level <contact> on those shapes (m-t-t carries the sender
  // via <callsign>SENDER</callsign> inside <detail>; y- uses
  // <sender-callsign>). Emitting a phantom <contact> bloats the wire ~35
  // bytes and produces XML that doesn't match captures.
  const isTakTalkShape = packet.taktalk != null || packet.taktalkRoom != null;
  if (callsign && !isRoute && !isTakTalkShape) {
    // "*:-1:stcp" = TAK "reply via this server" — required so ATAK routes directed
    // GeoChat / TAK-Talk back down the server stream. A concrete host breaks it,
    // so the constant is emitted unconditionally: packets from older senders may
    // still carry an endpoint field, and that host is not dialable from the mesh.
    let tag = `    <contact callsign="${esc(callsign)}" endpoint="*:-1:stcp"`;
    if (packet.phone) tag += ` phone="${esc(packet.phone)}"`;
    lines.push(tag + "/>");
  }

  const teamName = TEAM_NAMES[packet.team ?? 0];
  const roleName = ROLE_NAMES[packet.role ?? 0];
  if (teamName || roleName) {
    let tag = "    <__group";
    if (roleName) tag += ` role="${roleName}"`;
    if (teamName) tag += ` name="${teamName}"`;
    lines.push(tag + "/>");
  }

  const battery = packet.battery ?? 0;
  if (battery > 0) lines.push(`    <status battery="${battery}"/>`);

  const speed = packet.speed ?? 0;
  const course = packet.course ?? 0;
  if (speed > 0 || course > 0) {
    lines.push(`    <track speed="${speed / 100}" course="${course / 100}"/>`);
  }

  const takVersion = packet.takVersion ?? "";
  const takPlatform = packet.takPlatform ?? "";
  if (takVersion || takPlatform) {
    let tag = "    <takv";
    if (packet.takDevice) tag += ` device="${esc(packet.takDevice)}"`;
    if (takPlatform) tag += ` platform="${esc(takPlatform)}"`;
    if (packet.takOs) tag += ` os="${esc(packet.takOs)}"`;
    if (takVersion) tag += ` version="${esc(takVersion)}"`;
    lines.push(tag + "/>");
  }

  const geoSrc = packet.geoSrc ?? 0;
  const altSrc = packet.altSrc ?? 0;
  if (geoSrc > 0 || altSrc > 0) {
    lines.push(`    <precisionlocation geopointsrc="${GEO_SRC_NAMES[geoSrc] ?? "???"}" altsrc="${GEO_SRC_NAMES[altSrc] ?? "???"}"/>`);
  }

  const deviceCallsign = packet.deviceCallsign ?? "";
  if (deviceCallsign) lines.push(`    <uid Droid="${esc(deviceCallsign)}"/>`);

  // Weather and sensor-cone annotations attach to any payload. `| 0` prints a
  // uint32 as its int32 reading, the way Kotlin's Int prints it.
  const environment = packet.environment;
  if (environment) {
    let tag = `    <environment temperature="${(environment.temperatureCX10 ?? 0) / 10}"`;
    const windDirection = (environment.windDirectionDeg ?? 0) | 0;
    if (windDirection !== 0) tag += ` windDirection="${windDirection}"`;
    const windSpeedCmS = (environment.windSpeedCmS ?? 0) | 0;
    if (windSpeedCmS !== 0) tag += ` windSpeed="${windSpeedCmS / 100}"`;
    lines.push(tag + "/>");
  }

  // Geometry only. No `type` attribute: the parser infers SensorType from `model`.
  const sensor = packet.sensorFov;
  if (sensor) {
    let tag = `    <sensor azimuth="${(sensor.azimuthDeg ?? 0) | 0}"`;
    // range_m has explicit presence: written whenever set, 0 included.
    if (sensor.rangeM != null) tag += ` range="${sensor.rangeM | 0}"`;
    tag += ` fov="${(sensor.fovHorizontalDeg ?? 0) | 0}"`;
    const vfov = (sensor.fovVerticalDeg ?? 0) | 0;
    if (vfov !== 0) tag += ` vfov="${vfov}"`;
    tag += ` elevation="${sensor.elevationDeg ?? 0}"`;
    const roll = sensor.rollDeg ?? 0;
    if (roll !== 0) tag += ` roll="${roll}"`;
    const model = sensor.model ?? "";
    if (model) tag += ` model="${esc(model)}"`;
    lines.push(tag + "/>");
  }

  // Passive-sensor detection, payload-agnostic like the two annotations above.
  if (packet.detection) emitDetection(lines, packet.detection);

  // Payload-specific
  const chat = packet.chat;
  const aircraft = packet.aircraft;
  const shape = packet.shape;
  const marker = packet.marker;
  const rab = packet.rab;
  const route = packet.route;
  const casevac = packet.casevac;
  const emergency = packet.emergency;
  const task = packet.task;
  const taktalk = packet.taktalk;
  const taktalkRoom = packet.taktalkRoom;
  const eventLatI = packet.latitudeI ?? 0;
  const eventLonI = packet.longitudeI ?? 0;

  // TAKTALK variants checked before chat so a y- broadcast can't get
  // misclassified into the chat branch.
  if (taktalkRoom) {
    // TAKTALK y- room/membership broadcast.
    // v0.3.2: reconstitute <sender-callsign> from envelope packet.callsign
    // rather than the deprecated taktalkRoom.senderCallsign field — they
    // always match in valid packets, so the duplicate wire byte was
    // redundant. Parser routes <sender-callsign> into packet.callsign on
    // parse; here we route it back out.
    if (callsign) lines.push(`    <sender-callsign>${esc(callsign)}</sender-callsign>`);
    const roomId = taktalkRoom.roomId ?? "";
    if (roomId) lines.push(`    <chatroom-id>${esc(roomId)}</chatroom-id>`);
    const roomName = taktalkRoom.roomName ?? "";
    if (roomName) lines.push(`    <chatroom-name>${esc(roomName)}</chatroom-name>`);
    const participants = taktalkRoom.participants ?? [];
    if (participants.length > 0) {
      lines.push(`    <chatroom-participants>${esc(participants.join(","))}</chatroom-participants>`);
    }
  } else if (taktalk) {
    // TAKTALK m-t-t voice/text message. Element-body shape matches what
    // ATAK + the TAKTALK plugin emit so the receiver's plugin parses it
    // natively.
    if (callsign) lines.push(`    <callsign>${esc(callsign)}</callsign>`);
    const lang = taktalk.lang ?? "";
    if (lang) lines.push(`    <lang>${esc(lang)}</lang>`);
    lines.push(`    <text>${esc(taktalk.text ?? "")}</text>`);
    const chatroomId = taktalk.chatroomId ?? "";
    if (chatroomId) lines.push(`    <chatroom-id>${esc(chatroomId)}</chatroom-id>`);
    if (taktalk.fromVoice) lines.push(`    <voice/>`);
  } else if (chat) {
    const receiptType = chat.receiptType ?? RECEIPT_TYPE_NONE;
    const receiptForUid = chat.receiptForUid ?? "";
    if (receiptType !== RECEIPT_TYPE_NONE && receiptForUid) {
      // Delivered / read receipt: emit a <link> pointing at the
      // original message UID. The envelope cot_type_id already
      // distinguishes delivered (b-t-f-d) vs read (b-t-f-r).
      lines.push(`    <link uid="${esc(receiptForUid)}" relation="p-p" type="b-t-f"/>`);
    } else {
      // Reconstruct the full __chat element that ATAK/iTAK needs
      // for routing and display. GeoChat event UID format:
      // GeoChat.{senderUid}.{chatroom}.{messageId}
      const uid = packet.uid ?? "";
      const gcParts = uid.split(".");
      // split(".") on "GeoChat.sender.chatroom.msgId" → exactly 4 parts
      // when the chatroom name contains no dots (the standard case).
      if (gcParts.length >= 4 && gcParts[0] === "GeoChat") {
        const senderUid = gcParts[1];
        const msgId = gcParts[gcParts.length - 1];
        const chatroom = gcParts.slice(2, -1).join(".");
        const senderCs = chat.toCallsign || packet.callsign || "UNKNOWN";
        const msg = chat.message ?? "";
        lines.push(`    <__chat parent="RootContactGroup" groupOwner="false" messageId="${esc(msgId)}" chatroom="${esc(chatroom)}" id="${esc(chatroom)}" senderCallsign="${esc(senderCs)}">`);
        lines.push(`      <chatgrp uid0="${esc(senderUid)}" uid1="${esc(chatroom)}" id="${esc(chatroom)}"/>`);
        lines.push(`    </__chat>`);
        lines.push(`    <link uid="${esc(senderUid)}" type="a-f-G-U-C" relation="p-p"/>`);
        lines.push(`    <__serverdestination destinations="0.0.0.0:4242:tcp:${esc(senderUid)}"/>`);
        lines.push(`    <remarks source="BAO.F.ATAK.${esc(senderUid)}" to="${esc(chatroom)}" time="${now}">${esc(msg)}</remarks>`);
      } else {
        lines.push(`    <remarks>${esc(chat.message ?? "")}</remarks>`);
      }
      // TAKTALK-flavored sidecars. `voiceProfileId !== undefined` covers
      // the empty <voice_profile_id/> marker (the field is defined but
      // empty string), while `chat.lang`/`chat.roomId` cover the labeled
      // fields. ATAK source order: voice_profile_id, callsign, Ea, roomId.
      const hasVoiceProfile = chat.voiceProfileId !== undefined;
      const ttLang = chat.lang ?? "";
      const ttRoomId = chat.roomId ?? "";
      const isTaktalk = hasVoiceProfile || ttLang.length > 0 || ttRoomId.length > 0;
      if (isTaktalk) {
        if (hasVoiceProfile) {
          const vpid = chat.voiceProfileId ?? "";
          if (vpid.length === 0) {
            lines.push(`    <voice_profile_id/>`);
          } else {
            lines.push(`    <voice_profile_id>${esc(vpid)}</voice_profile_id>`);
          }
        }
        if (callsign) lines.push(`    <callsign>${esc(callsign)}</callsign>`);
        if (ttLang) lines.push(`    <Ea>${esc(ttLang)}</Ea>`);
        if (ttRoomId) lines.push(`    <roomId>${esc(ttRoomId)}</roomId>`);
      }
    }
  } else if (aircraft) {
    const icao = aircraft.icao ?? "";
    if (icao) {
      let tag = `    <_aircot_ icao="${esc(icao)}"`;
      if (aircraft.registration) tag += ` reg="${esc(aircraft.registration)}"`;
      if (aircraft.flight) tag += ` flight="${esc(aircraft.flight)}"`;
      if (aircraft.category) tag += ` cat="${esc(aircraft.category)}"`;
      if (aircraft.cotHostId) tag += ` cot_host_id="${esc(aircraft.cotHostId)}"`;
      lines.push(tag + "/>");
    }
    // Squawk and aircraft metadata as remarks text (ATAK parses these from remarks)
    const squawk = aircraft.squawk ?? 0;
    if (squawk > 0) {
      const parts: string[] = [];
      if (icao) parts.push(`ICAO: ${icao}`);
      if (aircraft.registration) parts.push(`REG: ${aircraft.registration}`);
      if (aircraft.aircraftType) parts.push(`Type: ${aircraft.aircraftType}`);
      parts.push(`Squawk: ${squawk}`);
      if (aircraft.flight) parts.push(`Flight: ${aircraft.flight}`);
      lines.push(`    <remarks>${esc(parts.join(" "))}</remarks>`);
    }
    // ADS-B receiver metadata
    const rssiX10 = aircraft.rssiX10 ?? 0;
    if (rssiX10 !== 0) {
      const rssi = rssiX10 / 10.0;
      let radioTag = `    <_radio rssi="${rssi}"`;
      if (aircraft.gps) radioTag += ` gps="true"`;
      lines.push(radioTag + "/>");
    }
  } else if (shape) {
    emitShape(lines, shape, eventLatI, eventLonI, packet.uid ?? "");
  } else if (marker) {
    emitMarker(lines, marker);
  } else if (rab) {
    emitRab(lines, rab, eventLatI, eventLonI);
  } else if (route) {
    emitRoute(lines, route, eventLatI, eventLonI, packet.uid ?? "", packet.remarks ?? "", callsign);
  } else if (casevac) {
    emitCasevac(lines, casevac);
  } else if (emergency) {
    emitEmergency(lines, emergency);
  } else if (task) {
    emitTask(lines, task);
  } else if (packet.rawDetail) {
    // Raw-detail fallback path: raw bytes of the original <detail>
    // element are shipped verbatim and re-emitted without any
    // normalization so the receiver round trip stays byte-exact with
    // the source XML. A fragment that fails the well-formedness guard is
    // dropped rather than re-emitted — the rest of the event still builds
    // normally, just without this <detail> body.
    const raw = packet.rawDetail;
    const text = typeof raw === "string"
      ? raw
      : Buffer.from(raw as Uint8Array).toString("utf-8");
    if (text.length > 0 && isRawDetailWellFormed(text)) lines.push(text);
  }

  // Emit <remarks> for non-Chat/non-Aircraft/non-Route types that carried remarks text.
  // Chat uses GeoChat.message; Aircraft synthesizes from ICAO fields; Route handles
  // remarks in its own block above. TAKTALK variants own their detail emission too —
  // m-t-t and y- don't carry <remarks>.
  const remarksStr = packet.remarks ?? "";
  if (remarksStr && !chat && !aircraft && !route && !taktalk && !taktalkRoom) {
    lines.push(`    <remarks>${esc(remarksStr)}</remarks>`);
  }

  // Directed-routing recipient list (<marti><dest callsign='X'/>…</marti>).
  // Emit last among <detail> children to match the element ordering ATAK
  // produces in real captures. TAKTALK gates voice TTS playback on this
  // list matching the receiver's callsign so a regression here silently
  // breaks voice messaging end-to-end.
  const martiDests = packet.marti?.destCallsign ?? [];
  if (martiDests.length > 0) {
    const destTags = martiDests.map((d) => `<dest callsign="${esc(d)}"/>`).join("");
    lines.push(`    <marti>${destTags}</marti>`);
  }

  lines.push("  </detail>");
  lines.push("</event>");
  return lines.join("\n");
}

// --- Typed geometry emitters -------------------------------------------

function emitShape(lines: string[], shape: DrawnShape, eventLatI: number, eventLonI: number, uid: string = ""): void {
  const kind = shape.kind ?? 0;
  const style = shape.style ?? STYLE_UNSPECIFIED;
  const strokeArgb = resolveColor(shape.strokeColor ?? 0, shape.strokeArgb ?? 0);
  const fillArgb = resolveColor(shape.fillColor ?? 0, shape.fillArgb ?? 0);
  const strokeVal = argbToSigned(strokeArgb);
  const fillVal = argbToSigned(fillArgb);
  const strokeWeightX10 = shape.strokeWeightX10 ?? 0;
  const labelsOn = shape.labelsOn ?? false;

  const emitStroke = style === STYLE_STROKE_ONLY || style === STYLE_STROKE_AND_FILL ||
    (style === STYLE_UNSPECIFIED && strokeVal !== 0);
  const emitFill = style === STYLE_FILL_ONLY || style === STYLE_STROKE_AND_FILL ||
    (style === STYLE_UNSPECIFIED && fillVal !== 0);

  const majorCm = shape.majorCm ?? 0;
  const minorCm = shape.minorCm ?? 0;
  const angleDeg = shape.angleDeg ?? 360;

  if (
    kind === SHAPE_KIND_CIRCLE ||
    kind === SHAPE_KIND_RANGING_CIRCLE ||
    kind === SHAPE_KIND_BULLSEYE ||
    kind === SHAPE_KIND_ELLIPSE
  ) {
    if (majorCm > 0 || minorCm > 0) {
      const strokeW = strokeWeightX10 / 10;
      lines.push("    <shape>");
      lines.push(`      <ellipse major="${majorCm / 100}" minor="${minorCm / 100}" angle="${angleDeg}"/>`);
      // KML style link — iTAK requires this to render circles/ellipses
      let kml = `      <link uid="${esc(uid)}.Style" type="b-x-KmlStyle" relation="p-c">`;
      kml += `<Style><LineStyle><color>${argbToAbgrHex(strokeVal)}</color><width>${strokeW}</width></LineStyle>`;
      if (fillVal !== 0) kml += `<PolyStyle><color>${argbToAbgrHex(fillVal)}</color></PolyStyle>`;
      kml += `</Style></link>`;
      lines.push(kml);
      lines.push("    </shape>");
    }
  } else {
    // Vertices are two PACKED parallel delta columns (see atak.proto); zip
    // them back into pairs (same length by construction).
    const latDeltas = shape.vertexLatDeltas ?? [];
    const lonDeltas = shape.vertexLonDeltas ?? [];
    const n = Math.min(latDeltas.length, lonDeltas.length);
    for (let i = 0; i < n; i++) {
      const vlat = (eventLatI + latDeltas[i]) / 1e7;
      const vlon = (eventLonI + lonDeltas[i]) / 1e7;
      lines.push(`    <link point="${vlat},${vlon}"/>`);
    }
  }

  if (kind === SHAPE_KIND_BULLSEYE) {
    const bullseyeDistanceDm = shape.bullseyeDistanceDm ?? 0;
    const bullseyeBearingRef = shape.bullseyeBearingRef ?? 0;
    const bullseyeFlags = shape.bullseyeFlags ?? 0;
    const bullseyeUidRef = shape.bullseyeUidRef ?? "";
    const parts: string[] = [];
    if (bullseyeDistanceDm > 0) parts.push(`distance="${bullseyeDistanceDm / 10}"`);
    const ref = BEARING_REF_NAMES[bullseyeBearingRef];
    if (ref) parts.push(`bearingRef="${ref}"`);
    if (bullseyeFlags & 0x01) parts.push(`rangeRingVisible="true"`);
    if (bullseyeFlags & 0x02) parts.push(`hasRangeRings="true"`);
    if (bullseyeFlags & 0x04) parts.push(`edgeToCenter="true"`);
    if (bullseyeFlags & 0x08) parts.push(`mils="true"`);
    if (bullseyeUidRef) parts.push(`bullseyeUID="${esc(bullseyeUidRef)}"`);
    lines.push(parts.length > 0 ? `    <bullseye ${parts.join(" ")}/>` : "    <bullseye/>");
  }

  if (emitStroke) {
    lines.push(`    <strokeColor value="${strokeVal}"/>`);
    if (strokeWeightX10 > 0) {
      lines.push(`    <strokeWeight value="${strokeWeightX10 / 10}"/>`);
    }
  }
  if (emitFill) {
    lines.push(`    <fillColor value="${fillVal}"/>`);
  }
  lines.push(`    <labels_on value="${labelsOn}"/>`);
}

function emitMarker(lines: string[], marker: Marker): void {
  if (marker.readiness === true) {
    lines.push(`    <status readiness="true"/>`);
  }
  const parentUid = marker.parentUid ?? "";
  if (parentUid) {
    const parts = [`uid="${esc(parentUid)}"`];
    const parentType = marker.parentType ?? "";
    if (parentType) parts.push(`type="${esc(parentType)}"`);
    const parentCallsign = marker.parentCallsign ?? "";
    if (parentCallsign) parts.push(`parent_callsign="${esc(parentCallsign)}"`);
    parts.push(`relation="p-p"`);
    lines.push(`    <link ${parts.join(" ")}/>`);
  }
  const colorArgb = resolveColor(marker.color ?? 0, marker.colorArgb ?? 0);
  const colorVal = argbToSigned(colorArgb);
  if (colorVal !== 0) {
    lines.push(`    <color argb="${colorVal}"/>`);
  }
  const iconset = marker.iconset ?? "";
  if (iconset) {
    lines.push(`    <usericon iconsetpath="${esc(iconset)}"/>`);
  }
}

function emitRab(lines: string[], rab: RangeAndBearing, eventLatI: number, eventLonI: number): void {
  const anchor = rab.anchor ?? {};
  const anchorLatI = eventLatI + (anchor.latDeltaI ?? 0);
  const anchorLonI = eventLonI + (anchor.lonDeltaI ?? 0);
  if (anchorLatI !== 0 || anchorLonI !== 0) {
    const alat = anchorLatI / 1e7;
    const alon = anchorLonI / 1e7;
    const parts: string[] = [];
    const anchorUid = rab.anchorUid ?? "";
    if (anchorUid) parts.push(`uid="${esc(anchorUid)}"`);
    parts.push(`relation="p-p"`, `type="b-m-p-w"`, `point="${alat},${alon}"`);
    lines.push(`    <link ${parts.join(" ")}/>`);
  }
  const rangeCm = rab.rangeCm ?? 0;
  if (rangeCm > 0) lines.push(`    <range value="${rangeCm / 100}"/>`);
  const bearingCdeg = rab.bearingCdeg ?? 0;
  if (bearingCdeg > 0) lines.push(`    <bearing value="${bearingCdeg / 100}"/>`);
  const strokeArgb = resolveColor(rab.strokeColor ?? 0, rab.strokeArgb ?? 0);
  const strokeVal = argbToSigned(strokeArgb);
  if (strokeVal !== 0) lines.push(`    <strokeColor value="${strokeVal}"/>`);
  const strokeWeightX10 = rab.strokeWeightX10 ?? 0;
  if (strokeWeightX10 > 0) lines.push(`    <strokeWeight value="${strokeWeightX10 / 10}"/>`);
}

function emitRoute(lines: string[], route: Route, eventLatI: number, eventLonI: number, eventUid: string = "", remarks: string = "", callsign: string = ""): void {
  // Emit <link> elements BEFORE <link_attr> (ATAK expects waypoints first)
  const links = route.links ?? [];
  for (let idx = 0; idx < links.length; idx++) {
    const link = links[idx];
    const point = link.point ?? {};
    const llat = (eventLatI + (point.latDeltaI ?? 0)) / 1e7;
    const llon = (eventLonI + (point.lonDeltaI ?? 0)) / 1e7;
    const linkType = link.linkType === 1 ? "b-m-p-c" : "b-m-p-w";
    const linkParts: string[] = [];
    // Generate deterministic uid when not present
    const rawUid = link.uid ?? "";
    const uid = rawUid || `${eventUid}-${idx}`;
    linkParts.push(`uid="${esc(uid)}"`);
    linkParts.push(`type="${linkType}"`);
    const linkCallsign = link.callsign ?? "";
    if (linkCallsign) linkParts.push(`callsign="${esc(linkCallsign)}"`);
    // ATAK expects 3-component point: lat,lon,hae
    linkParts.push(`point="${llat},${llon},0" relation="c"`);
    lines.push(`    <link ${linkParts.join(" ")}/>`);
  }
  const parts: string[] = [];
  const method = ROUTE_METHOD_NAMES[route.method ?? 0];
  if (method) parts.push(`method="${method}"`);
  const direction = ROUTE_DIRECTION_NAMES[route.direction ?? 0];
  if (direction) parts.push(`direction="${direction}"`);
  const prefix = route.prefix ?? "";
  if (prefix) parts.push(`prefix="${esc(prefix)}"`);
  const strokeWeightX10 = route.strokeWeightX10 ?? 0;
  if (strokeWeightX10 > 0) parts.push(`stroke="${strokeWeightX10 / 10}"`);
  lines.push(parts.length > 0 ? `    <link_attr ${parts.join(" ")}/>` : "    <link_attr/>");
  // Conditional remarks element (route block handles its own remarks)
  if (remarks) {
    lines.push(`    <remarks>${esc(remarks)}</remarks>`);
  } else {
    lines.push("    <remarks/>");
  }
  // routeinfo with navcues child (after link_attr)
  lines.push("    <__routeinfo><__navcues/></__routeinfo>");
  lines.push(`    <strokeColor value="-1"/>`);
  const routeStrokeW = route.strokeWeightX10 ?? 0;
  lines.push(`    <strokeWeight value="${routeStrokeW > 0 ? routeStrokeW / 10 : 3}"/>`);
  lines.push(`    <strokeStyle value="solid"/>`);
  if (callsign) {
    lines.push(`    <contact callsign="${esc(callsign)}"/>`);
  }
  lines.push(`    <labels_on value="false"/>`);
  lines.push(`    <color value="-1"/>`);
}

function emitCasevac(lines: string[], casevac: CasevacReport): void {
  const parts: string[] = [];

  // Metadata (emit first to match ATAK's attribute ordering)
  const title = casevac.title ?? "";
  if (title) parts.push(`title="${esc(title)}"`);
  const medlineRemarks = casevac.medlineRemarks ?? "";
  if (medlineRemarks) parts.push(`medline_remarks="${esc(medlineRemarks)}"`);
  const frequency = casevac.frequency ?? "";
  if (frequency) parts.push(`freq="${esc(frequency)}"`);

  const precedence = casevac.precedence ?? 0;
  const precedenceName = PRECEDENCE_INT_TO_NAME[precedence];
  if (precedenceName) parts.push(`precedence="${precedenceName}"`);

  // Precedence patient counts (newer ATAK format)
  const urgent = casevac.urgentCount ?? 0;
  if (urgent > 0) parts.push(`urgent="${urgent}"`);
  const urgentSurgical = casevac.urgentSurgicalCount ?? 0;
  if (urgentSurgical > 0) parts.push(`urgent_surgical="${urgentSurgical}"`);
  const priority = casevac.priorityCount ?? 0;
  if (priority > 0) parts.push(`priority="${priority}"`);
  const routine = casevac.routineCount ?? 0;
  if (routine > 0) parts.push(`routine="${routine}"`);
  const convenience = casevac.convenienceCount ?? 0;
  if (convenience > 0) parts.push(`convenience="${convenience}"`);

  // Equipment bitfield flags
  const eq = casevac.equipmentFlags ?? 0;
  if (eq & 0x01) parts.push(`equipment_none="true"`);
  if (eq & 0x02) parts.push(`hoist="true"`);
  if (eq & 0x04) parts.push(`extraction_equipment="true"`);
  if (eq & 0x08) parts.push(`ventilator="true"`);
  if (eq & 0x10) parts.push(`blood="true"`);
  if (eq & 0x20) parts.push(`equipment_other="true"`);
  const equipmentDetail = casevac.equipmentDetail ?? "";
  if (equipmentDetail) parts.push(`equipment_detail="${esc(equipmentDetail)}"`);

  const litter = casevac.litterPatients ?? 0;
  if (litter > 0) parts.push(`litter="${litter}"`);
  const ambulatory = casevac.ambulatoryPatients ?? 0;
  if (ambulatory > 0) parts.push(`ambulatory="${ambulatory}"`);

  // Lines 6 and 7 as ATAK writes and reads them: the 0-based list position.
  // ATAK's MedLine parses these with Integer.parseInt, so a letter ("P") or a
  // name ("Smoke") makes it show its default, "N - No enemy troops in area".
  const security = casevac.security ?? 0;
  if (security >= 1 && security <= SECURITY_CHOICES) parts.push(`security="${security - 1}"`);

  const hlz = casevac.hlzMarking ?? 0;
  if (hlz >= 1 && hlz <= HLZ_MARKING_CHOICES) parts.push(`hlz_marking="${hlz - 1}"`);

  const usMil = casevac.usMilitary ?? 0;
  if (usMil > 0) parts.push(`us_military="${usMil}"`);
  const usCiv = casevac.usCivilian ?? 0;
  if (usCiv > 0) parts.push(`us_civilian="${usCiv}"`);
  const nonUsMil = casevac.nonUsMilitary ?? 0;
  if (nonUsMil > 0) parts.push(`nonus_military="${nonUsMil}"`);
  const nonUsCiv = casevac.nonUsCivilian ?? 0;
  if (nonUsCiv > 0) parts.push(`nonus_civilian="${nonUsCiv}"`);
  const epw = casevac.epw ?? 0;
  if (epw > 0) parts.push(`epw="${epw}"`);
  const child = casevac.child ?? 0;
  if (child > 0) parts.push(`child="${child}"`);

  // Terrain bitfield flags + extended detail
  const tf = casevac.terrainFlags ?? 0;
  if (tf & 0x01) parts.push(`terrain_slope="true"`);
  const terrainSlopeDir = casevac.terrainSlopeDir ?? "";
  if (terrainSlopeDir) parts.push(`terrain_slope_dir="${esc(terrainSlopeDir)}"`);
  if (tf & 0x02) parts.push(`terrain_rough="true"`);
  if (tf & 0x04) parts.push(`terrain_loose="true"`);
  if (tf & 0x08) parts.push(`terrain_trees="true"`);
  if (tf & 0x10) parts.push(`terrain_wires="true"`);
  if (tf & 0x20) parts.push(`terrain_other="true"`);
  const terrainOtherDetail = casevac.terrainOtherDetail ?? "";
  if (terrainOtherDetail) parts.push(`terrain_other_detail="${esc(terrainOtherDetail)}"`);

  // Location / marking
  const zoneProtectedCoord = casevac.zoneProtectedCoord ?? "";
  if (zoneProtectedCoord) parts.push(`zone_protected_coord="${esc(zoneProtectedCoord)}"`);
  const zoneMarker = casevac.zoneMarker ?? "";
  if (zoneMarker) parts.push(`zone_prot_marker="${esc(zoneMarker)}"`);
  const markedBy = casevac.markedBy ?? "";
  if (markedBy) parts.push(`marked_by="${esc(markedBy)}"`);

  // Situational awareness (tier-2 free-text)
  const obstacles = casevac.obstacles ?? "";
  if (obstacles) parts.push(`obstacles="${esc(obstacles)}"`);
  const windsAreFrom = casevac.windsAreFrom ?? "";
  if (windsAreFrom) parts.push(`winds_are_from="${esc(windsAreFrom)}"`);
  const friendlies = casevac.friendlies ?? "";
  if (friendlies) parts.push(`friendlies="${esc(friendlies)}"`);
  const enemy = casevac.enemy ?? "";
  if (enemy) parts.push(`enemy="${esc(enemy)}"`);
  const hlzRemarks = casevac.hlzRemarks ?? "";
  if (hlzRemarks) parts.push(`hlz_remarks="${esc(hlzRemarks)}"`);

  const zmist = casevac.zmist ?? [];
  if (!zmist || zmist.length === 0) {
    lines.push(parts.length > 0 ? `    <_medevac_ ${parts.join(" ")}/>` : "    <_medevac_/>");
  } else {
    lines.push(parts.length > 0 ? `    <_medevac_ ${parts.join(" ")}>` : "    <_medevac_>");
    lines.push(`      <zMistsMap>`);
    for (const z of zmist) {
      const zParts: string[] = [];
      const zt = z.title ?? "";
      if (zt) zParts.push(`title="${esc(zt)}"`);
      const zz = z.z ?? "";
      if (zz) zParts.push(`z="${esc(zz)}"`);
      const zm = z.m ?? "";
      if (zm) zParts.push(`m="${esc(zm)}"`);
      const zi = z.i ?? "";
      if (zi) zParts.push(`i="${esc(zi)}"`);
      const zs = z.s ?? "";
      if (zs) zParts.push(`s="${esc(zs)}"`);
      const zti = z.t ?? "";
      if (zti) zParts.push(`t="${esc(zti)}"`);
      lines.push(zParts.length > 0 ? `        <zMist ${zParts.join(" ")}/>` : `        <zMist/>`);
    }
    lines.push(`      </zMistsMap>`);
    lines.push(`    </_medevac_>`);
  }
}

function emitEmergency(lines: string[], emergency: EmergencyAlert): void {
  const type = emergency.type ?? 0;
  const parts: string[] = [];
  if (type === 6) {
    // Cancel: ATAK writes <emergency cancel="true"/> rather than
    // type="Cancel" so receivers can branch on a boolean.
    parts.push(`cancel="true"`);
  } else {
    const name = EMERGENCY_TYPE_INT_TO_NAME[type];
    if (name) parts.push(`type="${name}"`);
  }
  lines.push(parts.length > 0 ? `    <emergency ${parts.join(" ")}/>` : "    <emergency/>");

  const authoringUid = emergency.authoringUid ?? "";
  if (authoringUid) {
    lines.push(`    <link uid="${esc(authoringUid)}" relation="p-p" type="a-f-G-U-C"/>`);
  }
  const cancelReferenceUid = emergency.cancelReferenceUid ?? "";
  if (cancelReferenceUid) {
    lines.push(`    <link uid="${esc(cancelReferenceUid)}" relation="p-p" type="b-a-o-tbl"/>`);
  }
}

function emitTask(lines: string[], task: TaskRequest): void {
  const parts: string[] = [];
  const taskType = task.taskType ?? "";
  if (taskType) parts.push(`type="${esc(taskType)}"`);

  const priority = task.priority ?? 0;
  const priorityName = TASK_PRIORITY_INT_TO_NAME[priority];
  if (priorityName) parts.push(`priority="${priorityName}"`);

  const status = task.status ?? 0;
  const statusName = TASK_STATUS_INT_TO_NAME[status];
  if (statusName) parts.push(`status="${statusName}"`);

  const assigneeUid = task.assigneeUid ?? "";
  if (assigneeUid) parts.push(`assignee="${esc(assigneeUid)}"`);

  const note = task.note ?? "";
  if (note) parts.push(`note="${esc(note)}"`);

  lines.push(parts.length > 0 ? `    <task ${parts.join(" ")}/>` : "    <task/>");

  // Target link
  const targetUid = task.targetUid ?? "";
  if (targetUid) {
    lines.push(`    <link uid="${esc(targetUid)}" relation="p-p" type="a-f-G"/>`);
  }
}

/**
 * One `<__detection>` line, each attribute left out at its default. Unsigned
 * fields are read as int32. Source bits with no token still travel on the
 * wire but are left out of the XML.
 */
function emitDetection(lines: string[], detection: TAKDetection): void {
  const token = (tokens: readonly string[], value: number | undefined): string | undefined =>
    value ? tokens[value] : undefined;
  const parts: string[] = [];

  const kind = detection.kind ?? 0;
  const kindToken = token(DETECTION_KINDS, kind);
  if (kindToken) parts.push(`kind="${kindToken}"`);

  const sourceBits = detection.sources ?? 0;
  const sources = DETECTION_SOURCES.filter((_, bit) => (sourceBits & (1 << bit)) !== 0);
  if (sources.length > 0) parts.push(`sources="${sources.join(" ")}"`);

  const confidence = Math.min(100, Math.max(0, (detection.confidence ?? 0) | 0));
  if (confidence > 0) parts.push(`confidence="${confidence}"`);

  const state = token(DETECTION_STATES, detection.state);
  if (state) parts.push(`state="${state}"`);
  const trend = token(DETECTION_TRENDS, detection.trend);
  if (trend) parts.push(`trend="${trend}"`);

  const count = (detection.count ?? 0) | 0;
  if (count > 0) parts.push(`count="${count}"`);
  if (detection.sensorAnchored === true) parts.push(`sensorAnchored="true"`);
  const cep = (detection.cepM ?? 0) | 0;
  if (cep > 0) parts.push(`cep="${cep}"`);
  const rssi = detection.rssiDbm ?? 0;
  if (rssi !== 0) parts.push(`rssi="${rssi}"`);

  const uasId = kind === DETECTION_KIND_UAS && detection.uasId
    ? Buffer.from(detection.uasId).subarray(0, UAS_ID_MAX_BYTES)
    : Buffer.alloc(0);
  if (uasId.length > 0) parts.push(`uasId="${uasIdAttribute(uasId)}"`);

  const uasIdType = token(DETECTION_UAS_ID_TYPES, detection.uasIdType);
  if (uasIdType) parts.push(`uasIdType="${uasIdType}"`);
  const uasStatus = token(DETECTION_UAS_STATUSES, detection.uasStatus);
  if (uasStatus) parts.push(`uasStatus="${uasStatus}"`);

  lines.push(parts.length > 0 ? `    <__detection ${parts.join(" ")}/>` : "    <__detection/>");
}

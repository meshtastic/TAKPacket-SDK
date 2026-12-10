import Foundation
#if canImport(FoundationXML)
import FoundationXML
#endif

/// Errors thrown by ``CotXmlParser/parse(_:)``.
public enum CotXmlParserError: Error {
    /// The XML contains a DOCTYPE or ENTITY declaration, which is prohibited
    /// to prevent XXE and entity-expansion attacks.
    case prohibitedXmlConstruct
}

/// Parses a Cursor-on-Target (CoT) XML event string into a ``TAKPacketV2``
/// protobuf message — the send-side inverse of ``CotXmlBuilder``.
///
/// `parse(_:)` is a single-pass SAX parse (backed by `XMLParser`) that maps the
/// `<event>` / `<point>` / `<detail>` tree into the packet envelope plus at most
/// one payload variant. Field values are scaled into their wire units, and the
/// CoT type drives both payload classification and which compression dictionary
/// the compressor later selects.
///
/// ### Wire units
/// | XML source | Wire field | Unit |
/// |---|---|---|
/// | `point@lat` / `point@lon` | `latitude_i` / `longitude_i` | degrees × 1e7 (clamped to ±90° / ±180°) |
/// | `point@hae` | `altitude` | meters HAE (may be negative) |
/// | `track@speed` (m/s) | `speed` | cm/s (× 100; negative sentinels clamp to 0) |
/// | `track@course` (deg) | `course` | degrees × 100 (× 100; negatives clamp to 0) |
/// | shape `major`/`minor` (m) | `major_cm` / `minor_cm` | centimeters (× 100) |
/// | R&B `range` (m) | `range_cm` | centimeters (× 100) |
/// | R&B `bearing` (deg) | `bearing_cdeg` | degrees × 100 |
/// | `environment@temperature` (°C) | `temperature_c_x10` | deci-degrees Celsius (× 10) |
/// | `environment@windSpeed` (m/s) | `wind_speed_cm_s` | cm/s (× 100) |
///
/// Every scaled value is rounded to the nearest integer as Kotlin's `roundToInt()`
/// does, a half going toward positive infinity, and clamped to the Int32 range, so
/// each field gets the same integer as in the Kotlin binding's protobuf.
///
/// ### Classification notes
/// - A position report with no payload-specific `<detail>` produces a packet with
///   no payload variant — an **implicit PLI** (the wire format has no `pli` bool).
/// - Route waypoints, the R&B anchor, and drawn-shape vertices are stored as
///   lat/lon deltas relative to the event anchor.
/// - DOCTYPE / ENTITY declarations are rejected up front (see
///   ``CotXmlParserError/prohibitedXmlConstruct``); all other malformed input
///   degrades gracefully rather than crashing.
///
/// A `CotXmlParser` instance carries mutable parse state, so it is **not**
/// thread-safe; use one instance per parse (or per thread). `parse(_:)` resets
/// all state at entry, so a single instance may be reused serially.
///
/// ## Topics
/// ### Parsing
/// - ``parse(_:)``
/// - ``extractRawDetailBytes(_:)``
/// ### Limits
/// - ``maxVertices``
/// - ``maxRouteLinks``
public class CotXmlParser: NSObject, XMLParserDelegate {

    /// Vertex pool cap — matches `*DrawnShape.vertices max_count:32` in atak.options.
    /// Longer vertex lists are truncated and `truncated = true` is set.
    public static let maxVertices = 32

    /// Route link pool cap — matches `*Route.links max_count:16` in atak.options.
    public static let maxRouteLinks = 16

    // Cached date formatters — ISO8601DateFormatter is expensive to allocate
    private static let isoFmtFrac: ISO8601DateFormatter = {
        let fmt = ISO8601DateFormatter()
        fmt.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return fmt
    }()
    private static let isoFmtNoFrac: ISO8601DateFormatter = {
        let fmt = ISO8601DateFormatter()
        fmt.formatOptions = [.withInternetDateTime]
        return fmt
    }()

    private static let teamNameToEnum: [String: Team] = [
        "White": .white, "Yellow": .yellow, "Orange": .orange, "Magenta": .magenta,
        "Red": .red, "Maroon": .maroon, "Purple": .purple, "Dark Blue": .darkBlue,
        "Blue": .blue, "Cyan": .cyan, "Teal": .teal, "Green": .green,
        "Dark Green": .darkGreen, "Brown": .brown,
    ]

    private static let roleNameToEnum: [String: MemberRole] = [
        "Team Member": .teamMember, "Team Lead": .teamLead, "HQ": .hq,
        "Sniper": .sniper, "Medic": .medic, "ForwardObserver": .forwardObserver,
        "RTO": .rto, "K9": .k9,
    ]

    private static let routeMethodMap: [String: Route.Method] = [
        "Driving": .driving, "Walking": .walking, "Flying": .flying,
        "Swimming": .swimming, "Watercraft": .watercraft,
    ]

    private static let routeDirectionMap: [String: Route.Direction] = [
        "Infil": .infil, "Exfil": .exfil,
    ]

    private static let bearingRefMap: [String: UInt32] = [
        "M": 1, "T": 2, "G": 3,
    ]

    /// Scale a latitude degree value into protobuf's `sfixed32 latitude_i = lat * 1e7`
    /// representation, clamping to the legal ±90° range first. Without the clamp,
    /// malformed XML (`lat="500"`) would multiply to 5e9 and trap on the Int32
    /// cast, producing a crash instead of a graceful degrade.
    private static func scaleLatitudeI(_ lat: Double) -> Int32 {
        let clamped = max(-90.0, min(90.0, lat))
        return roundToInt(clamped * 1e7)
    }

    /// Scale a longitude degree value into `sfixed32 longitude_i`, clamped to ±180°.
    private static func scaleLongitudeI(_ lon: Double) -> Int32 {
        let clamped = max(-180.0, min(180.0, lon))
        return roundToInt(clamped * 1e7)
    }

    /// Kotlin's `Double.roundToInt()`, which is Java's `Math.round`: a half goes toward
    /// positive infinity (2.5 gives 3, -2.5 gives -2), clamped to the Int32 range. Not
    /// `rounded()`, which takes a half away from zero (-2.5 gives -3), and not an
    /// `Int32(_:)` conversion, which truncates (-29.667 gives -29 where Kotlin gives -30)
    /// and traps on NaN, an infinity or anything outside the Int32 range. Taken from the
    /// fractional part rather than as `(d + 0.5).rounded(.down)`, because that sum rounds
    /// the largest double below 0.5 up to 1 where Java gives 0. NaN gives 0, as Java's
    /// `Math.round` does (Kotlin's `roundToInt` throws instead).
    static func roundToInt(_ d: Double) -> Int32 {
        if d.isNaN { return 0 }
        if d >= Double(Int32.max) { return .max }
        if d <= Double(Int32.min) { return .min }
        let whole = d.rounded(.down)
        return Int32(d - whole >= 0.5 ? whole + 1 : whole)
    }

    // State during parsing
    private var packet = TAKPacketV2()
    private var cotTypeStr = ""
    private var currentElement = ""
    private var currentText = ""
    private var hasAircraftData = false
    private var hasChatData = false
    private var remarksText = ""
    private var icao = ""
    private var registration = ""
    private var flight = ""
    private var aircraftType = ""
    private var squawk: UInt32 = 0
    private var category = ""
    private var rssiX10: Int32 = 0
    private var gps = false
    private var cotHostId = ""
    private var chatTo: String?
    private var chatToCallsign: String?
    private var timeStr = ""
    private var staleStr = ""
    private var startStr = ""
    // The event's <point ce>, which backs up a detection's cep.
    private var pointCe: String?
    // The <__detection> element's attributes, read once the event is in, so a <point> that
    // comes after <detail> still backs up a missing cep.
    private var detectionAttributes: [String: String]?
    private var inRemarks = false

    // --- TAKTALK m-t-t accumulators -----------------------------------
    private var hasTakTalkData = false
    private var talkText = ""
    private var talkChatroomId = ""
    private var talkLang = ""
    private var fromVoice = false
    private var inTaktalkText = false
    private var inTaktalkChatroomId = false
    private var inTaktalkLang = false
    // TAKTALK m-t-t direct-child <callsign>SENDER</callsign> capture.
    // Distinct from <contact callsign=...> used by PLI/chat.
    private var inMttCallsign = false
    private var mttCallsignBuffer = ""

    // --- TAKTALK b-t-f sidecar accumulators (decorate Chat) -----------
    private var chatLang = ""
    private var chatRoomId = ""
    private var chatVoiceProfileId = ""
    private var chatHasVoiceProfile = false
    private var inChatEa = false
    private var inChatRoomId = false
    private var inChatVoiceProfileId = false

    // --- TAKTALK y- room broadcast accumulators -----------------------
    private var hasRoomData = false
    // <sender-callsign>X</sender-callsign> on a y- event populates the
    // top-level packet.callsign, NOT a separate payload-level field — the
    // sender callsign is the sender's identity regardless of payload type.
    // The deprecated proto field TakTalkRoomData.sender_callsign is no
    // longer written by the builder. The buffer below accumulates SAX
    // text chunks before being committed to packet.callsign at end-tag.
    private var roomSenderBuffer = ""
    private var roomDataId = ""
    private var roomName = ""
    private var roomParticipants: [String] = []
    private var inRoomSender = false
    private var inRoomDataId = false
    private var inRoomName = false
    private var inRoomParticipants = false

    // --- Directed-routing recipient list (<marti><dest callsign='X'/>…</marti>)
    // Captured for any event type — TAKTALK m-t-t voice/text, directed
    // b-t-f DMs, alerts with named recipients, etc. Empty list ==
    // broadcast, the default for situational-awareness events. <dest> has
    // a `callsign` attribute on START_TAG; there's no text body to route.
    private var inMarti = false
    private var martiDests: [String] = []

    // --- Drawn shape accumulators --------------------------------------
    private var hasShapeData = false
    private var inShape = false
    private var shapeMajorCm: UInt32 = 0
    private var shapeMinorCm: UInt32 = 0
    private var shapeAngleDeg: UInt32 = 360
    private var sawStrokeColor = false
    private var sawFillColor = false
    // ARGB stored as UInt32 to match the proto-generated `fixed32 _argb`
    // field type. Parsed from ATAK's signed decimal via Int32 → UInt32
    // bit-pattern conversion.
    private var strokeColorArgb: UInt32 = 0
    private var strokeWeightX10: UInt32 = 0
    private var fillColorArgb: UInt32 = 0
    private var labelsOn = false
    /// Accumulated absolute vertex coordinates. Converted to delta-from-event
    /// at the end of parse() before being attached to the DrawnShape proto.
    private var verticesAbs: [(Int32, Int32)] = []
    private var verticesTruncated = false

    // --- Bullseye accumulators ------------------------------------------
    private var bullseyeDistanceDm: UInt32 = 0
    private var bullseyeBearingRef: UInt32 = 0
    private var bullseyeFlags: UInt32 = 0
    private var bullseyeUidRef = ""

    // --- Marker accumulators --------------------------------------------
    private var hasMarkerData = false
    private var markerColorArgb: UInt32 = 0
    private var markerReadiness = false
    private var markerParentUid = ""
    private var markerParentType = ""
    private var markerParentCallsign = ""
    private var markerIconset = ""

    // --- Range and bearing accumulators ---------------------------------
    private var hasRabData = false
    private var rabAnchorLatI: Int32 = 0
    private var rabAnchorLonI: Int32 = 0
    private var rabAnchorUid = ""
    private var rabRangeCm: UInt32 = 0
    private var rabBearingCdeg: UInt32 = 0

    // --- Route accumulators ---------------------------------------------
    // Holds ABSOLUTE lat/lon during parsing — converted to deltas relative
    // to the event anchor at the end of parse().
    private struct RouteLinkAbs {
        var latI: Int32
        var lonI: Int32
        var uid: String
        var callsign: String
        var linkType: UInt32
    }
    private var hasRouteData = false
    private var routeLinksAbs: [RouteLinkAbs] = []
    private var routeTruncated = false
    private var routePrefix = ""
    private var routeMethod: Route.Method = .unspecified
    private var routeDirection: Route.Direction = .unspecified

    // --- CasevacReport accumulators ------------------------------------
    private var hasCasevacData = false
    private var casevacPrecedence: CasevacReport.Precedence = .unspecified
    private var casevacEquipmentFlags: UInt32 = 0
    private var casevacLitterPatients: UInt32 = 0
    private var casevacAmbulatoryPatients: UInt32 = 0
    private var casevacSecurity: CasevacReport.Security = .unspecified
    private var casevacHlzMarking: CasevacReport.HlzMarking = .unspecified
    private var casevacZoneMarker = ""
    private var casevacUsMilitary: UInt32 = 0
    private var casevacUsCivilian: UInt32 = 0
    private var casevacNonUsMilitary: UInt32 = 0
    private var casevacNonUsCivilian: UInt32 = 0
    private var casevacEpw: UInt32 = 0
    private var casevacChild: UInt32 = 0
    private var casevacTerrainFlags: UInt32 = 0
    private var casevacFrequency = ""
    // v2.x medline extensions
    private var casevacTitle = ""
    private var casevacMedlineRemarks = ""
    private var casevacUrgentCount: UInt32 = 0
    private var casevacUrgentSurgicalCount: UInt32 = 0
    private var casevacPriorityCount: UInt32 = 0
    private var casevacRoutineCount: UInt32 = 0
    private var casevacConvenienceCount: UInt32 = 0
    private var casevacEquipmentDetail = ""
    private var casevacZoneProtectedCoord = ""
    private var casevacTerrainSlopeDir = ""
    private var casevacTerrainOtherDetail = ""
    private var casevacMarkedBy = ""
    private var casevacObstacles = ""
    private var casevacWindsAreFrom = ""
    private var casevacFriendlies = ""
    private var casevacEnemy = ""
    private var casevacHlzRemarks = ""
    private var casevacZmist: [ZMistEntry] = []

    // --- EmergencyAlert accumulators -----------------------------------
    private var hasEmergencyData = false
    private var emergencyTypeValue: EmergencyAlert.TypeEnum = .unspecified
    private var emergencyAuthoringUid = ""
    private var emergencyCancelReferenceUid = ""

    // --- TaskRequest accumulators --------------------------------------
    private var hasTaskData = false
    private var taskTypeTag = ""
    private var taskTargetUid = ""
    private var taskAssigneeUid = ""
    private var taskPriority: TaskRequest.Priority = .unspecified
    private var taskStatus: TaskRequest.Status = .unspecified
    private var taskNote = ""

    // --- GeoChat receipt accumulators ----------------------------------
    private var chatReceiptForUid = ""
    private var chatReceiptTypeValue: GeoChat.ReceiptType = .none

    /// Parse a CoT XML event string into a ``TAKPacketV2``.
    ///
    /// Resets all internal parse state, runs a single SAX pass, then assembles
    /// the packet envelope and (at most) one payload variant by the priority
    /// delete > chat > aircraft > route > range-and-bearing > shape > marker >
    /// casevac > emergency > task > implicit PLI. Field values are scaled into
    /// their wire units (see the type-level unit table). Malformed numeric or
    /// structural input degrades gracefully — only DOCTYPE/ENTITY declarations
    /// are rejected.
    ///
    /// - Parameter cotXml: The CoT XML event string to parse.
    /// - Returns: The populated packet. A position report with no
    ///   payload-specific detail returns a packet with no payload variant set,
    ///   which is an implicit PLI.
    /// - Throws: ``CotXmlParserError/prohibitedXmlConstruct`` if the input
    ///   contains a `<!DOCTYPE` or `<!ENTITY` declaration.
    public func parse(_ cotXml: String) throws -> TAKPacketV2 {
        // Reject XML with DOCTYPE or ENTITY declarations to prevent XXE and entity expansion attacks
        let lower = cotXml.lowercased()
        if lower.contains("<!doctype") || lower.contains("<!entity") {
            throw CotXmlParserError.prohibitedXmlConstruct
        }

        // Reset state
        packet = TAKPacketV2()
        cotTypeStr = ""
        hasAircraftData = false
        hasChatData = false
        remarksText = ""
        icao = ""; registration = ""; flight = ""; aircraftType = ""
        squawk = 0; category = ""; rssiX10 = 0; gps = false; cotHostId = ""
        chatTo = nil; chatToCallsign = nil
        timeStr = ""; staleStr = ""; startStr = ""
        pointCe = nil
        detectionAttributes = nil
        inRemarks = false
        // --- Reset TAKTALK accumulators ---
        hasTakTalkData = false
        talkText = ""; talkChatroomId = ""; talkLang = ""
        fromVoice = false
        inTaktalkText = false; inTaktalkChatroomId = false; inTaktalkLang = false
        inMttCallsign = false; mttCallsignBuffer = ""
        chatLang = ""; chatRoomId = ""; chatVoiceProfileId = ""
        chatHasVoiceProfile = false
        inChatEa = false; inChatRoomId = false; inChatVoiceProfileId = false
        hasRoomData = false
        roomSenderBuffer = ""
        roomDataId = ""; roomName = ""
        roomParticipants = []
        // Directed-routing
        inMarti = false
        martiDests = []
        inRoomSender = false; inRoomDataId = false
        inRoomName = false; inRoomParticipants = false
        // --- Reset typed geometry accumulators ---
        hasShapeData = false
        inShape = false
        shapeMajorCm = 0; shapeMinorCm = 0; shapeAngleDeg = 360
        sawStrokeColor = false; sawFillColor = false
        strokeColorArgb = 0; strokeWeightX10 = 0; fillColorArgb = 0
        labelsOn = false
        verticesAbs = []; verticesTruncated = false
        bullseyeDistanceDm = 0; bullseyeBearingRef = 0; bullseyeFlags = 0; bullseyeUidRef = ""
        hasMarkerData = false
        markerColorArgb = 0; markerReadiness = false
        markerParentUid = ""; markerParentType = ""; markerParentCallsign = ""; markerIconset = ""
        hasRabData = false
        rabAnchorLatI = 0; rabAnchorLonI = 0; rabAnchorUid = ""
        rabRangeCm = 0; rabBearingCdeg = 0
        hasRouteData = false
        routeLinksAbs = []; routeTruncated = false
        routePrefix = ""
        routeMethod = .unspecified; routeDirection = .unspecified
        // --- Reset expanded variant accumulators ---
        hasCasevacData = false
        casevacPrecedence = .unspecified
        casevacEquipmentFlags = 0
        casevacLitterPatients = 0
        casevacAmbulatoryPatients = 0
        casevacSecurity = .unspecified
        casevacHlzMarking = .unspecified
        casevacZoneMarker = ""
        casevacUsMilitary = 0
        casevacUsCivilian = 0
        casevacNonUsMilitary = 0
        casevacNonUsCivilian = 0
        casevacEpw = 0
        casevacChild = 0
        casevacTerrainFlags = 0
        casevacFrequency = ""
        casevacTitle = ""
        casevacMedlineRemarks = ""
        casevacUrgentCount = 0
        casevacUrgentSurgicalCount = 0
        casevacPriorityCount = 0
        casevacRoutineCount = 0
        casevacConvenienceCount = 0
        casevacEquipmentDetail = ""
        casevacZoneProtectedCoord = ""
        casevacTerrainSlopeDir = ""
        casevacTerrainOtherDetail = ""
        casevacMarkedBy = ""
        casevacObstacles = ""
        casevacWindsAreFrom = ""
        casevacFriendlies = ""
        casevacEnemy = ""
        casevacHlzRemarks = ""
        casevacZmist = []
        hasEmergencyData = false
        emergencyTypeValue = .unspecified
        emergencyAuthoringUid = ""
        emergencyCancelReferenceUid = ""
        hasTaskData = false
        taskTypeTag = ""; taskTargetUid = ""; taskAssigneeUid = ""
        taskPriority = .unspecified; taskStatus = .unspecified; taskNote = ""
        chatReceiptForUid = ""
        chatReceiptTypeValue = .none

        guard let data = cotXml.data(using: .utf8) else { return packet }
        let parser = XMLParser(data: data)
        parser.delegate = self
        parser.parse()

        if let detectionAttributes {
            packet.detection = DetectionXml.parse(detectionAttributes, pointCe: pointCe)
        }

        // Parse aircraft data from remarks if ICAO not yet found
        if icao.isEmpty, !remarksText.isEmpty {
            if let match = remarksText.range(of: #"ICAO:\s*([A-Fa-f0-9]{6})"#, options: .regularExpression) {
                hasAircraftData = true
                let fullMatch = String(remarksText[match])
                icao = String(fullMatch.suffix(6))

                if let regMatch = remarksText.range(of: #"REG:\s*(\S+)"#, options: .regularExpression) {
                    registration = String(remarksText[regMatch]).replacingOccurrences(of: "REG: ", with: "").trimmingCharacters(in: .whitespaces)
                }
                if let fltMatch = remarksText.range(of: #"Flight:\s*(\S+)"#, options: .regularExpression) {
                    flight = String(remarksText[fltMatch]).replacingOccurrences(of: "Flight: ", with: "").trimmingCharacters(in: .whitespaces)
                }
                if let typeMatch = remarksText.range(of: #"Type:\s*(\S+)"#, options: .regularExpression) {
                    aircraftType = String(remarksText[typeMatch]).replacingOccurrences(of: "Type: ", with: "").trimmingCharacters(in: .whitespaces)
                }
                if let sqkMatch = remarksText.range(of: #"Squawk:\s*(\d+)"#, options: .regularExpression) {
                    let sqkStr = String(remarksText[sqkMatch]).replacingOccurrences(of: "Squawk: ", with: "").trimmingCharacters(in: .whitespaces)
                    squawk = UInt32(sqkStr) ?? 0
                }
                if category.isEmpty, let catMatch = remarksText.range(of: #"Category:\s*(\S+)"#, options: .regularExpression) {
                    category = String(remarksText[catMatch]).replacingOccurrences(of: "Category: ", with: "").trimmingCharacters(in: .whitespaces)
                }
            }
        }

        // Compute stale seconds
        packet.staleSeconds = computeStaleSeconds(timeStr, staleStr)

        // Carry the event's `start` so a receiver can tell how old the report is.
        // Falls back to `time`: ATAK sets the two equal on every event it emits, and a
        // producer that supplies only `time` still means "generated then".
        if let lo14 = computeStartEpochLo14(startStr.isEmpty ? timeStr : startStr) {
            // Assigned only when present, so "the sender did not populate this" stays
            // distinguishable from a legitimate zero. `start` mod 16384 is 0 for one
            // second in every 16384, so that zero does occur.
            packet.startEpochLo14 = lo14
        }

        // Derive the stroke/fill/both discriminator from what we observed.
        let shapeStyle: DrawnShape.StyleMode
        if sawStrokeColor && sawFillColor {
            shapeStyle = .strokeAndFill
        } else if sawStrokeColor {
            shapeStyle = .strokeOnly
        } else if sawFillColor {
            shapeStyle = .fillOnly
        } else {
            shapeStyle = .unspecified
        }

        // CoT-type-based payload fallback classification for events that
        // don't carry explicit detail elements (e.g. a minimal emergency
        // alert with only <contact> + <remarks>, or a casevac with only
        // <contact> + <remarks> but no <_medevac_> element).
        if !hasEmergencyData && cotTypeStr.hasPrefix("b-a-") {
            hasEmergencyData = true
            if emergencyTypeValue == .unspecified {
                emergencyTypeValue = Self.emergencyTypeFromCotType(cotTypeStr)
            }
        }
        if !hasCasevacData && cotTypeStr == "b-r-f-h-c" {
            hasCasevacData = true
        }

        // Delete events (t-x-d-d) short-circuit everything — their <link>
        // references what to delete, not a marker parent.
        let isDeleteEvent = cotTypeStr == "t-x-d-d"

        // Payload priority: delete > chat > aircraft > route > rab > shape >
        // marker > casevac > emergency > task > pli.
        if isDeleteEvent {
            // delete events carry no payload variant — implicit PLI
        } else if hasRoomData && cotTypeStr == "y-" {
            // TAKTALK y- room/membership broadcast checked before chat so a
            // y- event with a UUID <chatroom-id> can't be reinterpreted.
            // v0.3.2: sender_callsign is deprecated — the sender's identity
            // lives at envelope level (packet.callsign), routed from
            // <sender-callsign> on parse and reconstituted on build.
            var room = TakTalkRoomData()
            room.roomID = roomDataId
            room.roomName = roomName
            room.participants = roomParticipants
            packet.taktalkRoom = room
        } else if hasTakTalkData && cotTypeStr == "m-t-t" {
            var tt = TakTalkMessage()
            tt.text = talkText
            tt.chatroomID = talkChatroomId
            tt.lang = talkLang
            tt.fromVoice = fromVoice
            packet.taktalk = tt
        } else if hasChatData {
            var chat = GeoChat()
            chat.message = remarksText
            if let to = chatTo { chat.to = to }
            if let toCs = chatToCallsign { chat.toCallsign = toCs }
            if !chatReceiptForUid.isEmpty {
                chat.receiptForUid = chatReceiptForUid
            }
            if chatReceiptTypeValue != .none {
                chat.receiptType = chatReceiptTypeValue
            }
            // TAKTALK sidecars — empty / false on regular ATAK GeoChat.
            // The empty `<voice_profile_id/>` marker maps to hasVoiceProfile
            // = true with voiceProfileID = "" so the builder can re-emit the
            // self-closing form.
            if !chatLang.isEmpty { chat.lang = chatLang }
            if !chatRoomId.isEmpty { chat.roomID = chatRoomId }
            if chatHasVoiceProfile { chat.voiceProfileID = chatVoiceProfileId }
            packet.chat = chat
        } else if hasAircraftData {
            var aircraft = AircraftTrack()
            aircraft.icao = icao
            aircraft.registration = registration
            aircraft.flight = flight
            aircraft.aircraftType = aircraftType
            aircraft.squawk = squawk
            aircraft.category = category
            aircraft.rssiX10 = rssiX10
            aircraft.gps = gps
            aircraft.cotHostID = cotHostId
            packet.aircraft = aircraft
        } else if hasRouteData && !routeLinksAbs.isEmpty {
            var route = Route()
            route.method = routeMethod
            route.direction = routeDirection
            route.prefix = routePrefix
            route.strokeWeightX10 = strokeWeightX10
            route.links = routeLinksAbs.map { abs in
                var link = Route.Link()
                var gp = CotGeoPoint()
                gp.latDeltaI = abs.latI - packet.latitudeI
                gp.lonDeltaI = abs.lonI - packet.longitudeI
                link.point = gp
                link.uid = abs.uid
                link.callsign = abs.callsign
                link.linkType = abs.linkType
                return link
            }
            route.truncated = routeTruncated
            packet.route = route
        } else if hasRabData {
            var rab = RangeAndBearing()
            var anchor = CotGeoPoint()
            anchor.latDeltaI = rabAnchorLatI - packet.latitudeI
            anchor.lonDeltaI = rabAnchorLonI - packet.longitudeI
            rab.anchor = anchor
            rab.anchorUid = rabAnchorUid
            rab.rangeCm = rabRangeCm
            rab.bearingCdeg = rabBearingCdeg
            rab.strokeColor = AtakPalette.argbToTeam(strokeColorArgb)
            rab.strokeArgb = strokeColorArgb
            rab.strokeWeightX10 = strokeWeightX10
            packet.rab = rab
        } else if hasShapeData {
            var shape = DrawnShape()
            shape.kind = shapeKindFromCotType(cotTypeStr)
            shape.style = shapeStyle
            shape.majorCm = shapeMajorCm
            shape.minorCm = shapeMinorCm
            shape.angleDeg = shapeAngleDeg
            shape.strokeColor = AtakPalette.argbToTeam(strokeColorArgb)
            shape.strokeArgb = strokeColorArgb
            shape.strokeWeightX10 = strokeWeightX10
            shape.fillColor = AtakPalette.argbToTeam(fillColorArgb)
            shape.fillArgb = fillColorArgb
            shape.labelsOn = labelsOn
            // Vertices as two PACKED parallel delta columns (see atak.proto),
            // delta-encoded relative to the event anchor.
            shape.vertexLatDeltas = verticesAbs.map { $0.0 - packet.latitudeI }
            shape.vertexLonDeltas = verticesAbs.map { $0.1 - packet.longitudeI }
            shape.truncated = verticesTruncated
            shape.bullseyeDistanceDm = bullseyeDistanceDm
            shape.bullseyeBearingRef = bullseyeBearingRef
            shape.bullseyeFlags = bullseyeFlags
            shape.bullseyeUidRef = bullseyeUidRef
            packet.shape = shape
        } else if hasCasevacData {
            // CASEVAC and emergency events are classified by their CoT type and must win over the
            // generic marker test: ATAK puts a <color> (and a parent <link>) on every CASEVAC, which
            // would otherwise send it as a plain Marker and drop the whole 9-line.
            var c = CasevacReport()
            c.precedence = casevacPrecedence
            c.equipmentFlags = casevacEquipmentFlags
            c.litterPatients = casevacLitterPatients
            c.ambulatoryPatients = casevacAmbulatoryPatients
            c.security = casevacSecurity
            c.hlzMarking = casevacHlzMarking
            c.zoneMarker = casevacZoneMarker
            c.usMilitary = casevacUsMilitary
            c.usCivilian = casevacUsCivilian
            c.nonUsMilitary = casevacNonUsMilitary
            c.nonUsCivilian = casevacNonUsCivilian
            c.epw = casevacEpw
            c.child = casevacChild
            c.terrainFlags = casevacTerrainFlags
            c.frequency = casevacFrequency
            // v2.x medline extensions
            c.title = casevacTitle
            c.medlineRemarks = casevacMedlineRemarks
            c.urgentCount = casevacUrgentCount
            c.urgentSurgicalCount = casevacUrgentSurgicalCount
            c.priorityCount = casevacPriorityCount
            c.routineCount = casevacRoutineCount
            c.convenienceCount = casevacConvenienceCount
            c.equipmentDetail = casevacEquipmentDetail
            c.zoneProtectedCoord = casevacZoneProtectedCoord
            c.terrainSlopeDir = casevacTerrainSlopeDir
            c.terrainOtherDetail = casevacTerrainOtherDetail
            c.markedBy = casevacMarkedBy
            c.obstacles = casevacObstacles
            c.windsAreFrom = casevacWindsAreFrom
            c.friendlies = casevacFriendlies
            c.enemy = casevacEnemy
            c.hlzRemarks = casevacHlzRemarks
            c.zmist = casevacZmist
            packet.casevac = c
        } else if hasEmergencyData {
            var e = EmergencyAlert()
            e.type = (emergencyTypeValue != .unspecified)
                ? emergencyTypeValue
                : Self.emergencyTypeFromCotType(cotTypeStr)
            e.authoringUid = emergencyAuthoringUid
            e.cancelReferenceUid = emergencyCancelReferenceUid
            packet.emergency = e
        } else if hasMarkerData {
            var marker = Marker()
            marker.kind = markerKindFromCotType(cotTypeStr, iconset: markerIconset)
            marker.color = AtakPalette.argbToTeam(markerColorArgb)
            marker.colorArgb = markerColorArgb
            marker.readiness = markerReadiness
            marker.parentUid = markerParentUid
            marker.parentType = markerParentType
            marker.parentCallsign = markerParentCallsign
            marker.iconset = markerIconset
            packet.marker = marker
        } else if hasTaskData {
            var t = TaskRequest()
            t.taskType = taskTypeTag
            t.targetUid = taskTargetUid
            t.assigneeUid = taskAssigneeUid
            t.priority = taskPriority
            t.status = taskStatus
            t.note = taskNote
            packet.task = t
        } else {
            // implicit PLI — no payload variant set
        }

        // Populate top-level remarks for non-chat types
        if !hasChatData && !remarksText.isEmpty {
            packet.remarks = remarksText
        }

        // Directed-routing recipients. Encode an explicit Marti message only
        // when at least one <dest callsign> child was captured — an empty
        // marti is semantically identical to no marti (broadcast), and
        // emitting an empty wrapper costs wire bytes for no benefit.
        if !martiDests.isEmpty {
            var marti = Marti()
            marti.destCallsign = martiDests
            packet.marti = marti
        }

        return packet
    }

    // MARK: - Typed geometry classifiers

    private func shapeKindFromCotType(_ t: String) -> DrawnShape.Kind {
        switch t {
        case "u-d-c-c": return .circle
        case "u-d-r": return .rectangle
        case "u-d-f": return .freeform
        case "u-d-f-m": return .telestration
        case "u-d-p": return .polygon
        case "u-r-b-c-c": return .rangingCircle
        case "u-r-b-bullseye": return .bullseye
        case "u-d-c-e": return .ellipse
        case "u-d-v": return .vehicle2D
        case "u-d-v-m": return .vehicle3D
        default: return .unspecified
        }
    }

    /// Derive a Marker.Kind from CoT type + iconset path. When the CoT
    /// type alone is ambiguous (e.g. `a-u-G` could be 2525 or custom icon),
    /// the iconset path disambiguates.
    private func markerKindFromCotType(_ cotType: String, iconset: String) -> Marker.Kind {
        switch cotType {
        case "b-m-p-s-m": return .spot
        case "b-m-p-w": return .waypoint
        case "b-m-p-c": return .checkpoint
        case "b-m-p-s-p-i", "b-m-p-s-p-loc": return .selfPosition
        case "b-m-p-w-GOTO": return .goToPoint
        case "b-m-p-c-ip": return .initialPoint
        case "b-m-p-c-cp": return .contactPoint
        case "b-m-p-s-p-op": return .observationPost
        case "b-i-x-i": return .imageMarker
        default:
            if iconset.hasPrefix("COT_MAPPING_2525B") { return .symbol2525 }
            if iconset.hasPrefix("COT_MAPPING_SPOTMAP") { return .spotMap }
            if !iconset.isEmpty { return .customIcon }
            return .unspecified
        }
    }

    // MARK: - Expanded variant reverse lookups

    private static let precedenceMap: [String: CasevacReport.Precedence] = [
        "A": .urgent, "URGENT": .urgent, "Urgent": .urgent,
        "B": .urgentSurgical, "URGENT SURGICAL": .urgentSurgical, "Urgent Surgical": .urgentSurgical,
        "C": .priority, "PRIORITY": .priority, "Priority": .priority,
        "D": .routine, "ROUTINE": .routine, "Routine": .routine,
        "E": .convenience, "CONVENIENCE": .convenience, "Convenience": .convenience,
    ]

    private static let hlzMarkingMap: [String: CasevacReport.HlzMarking] = [
        "Panels": .panels, "Pyro": .pyroSignal, "Pyrotechnic": .pyroSignal,
        "Smoke": .smoke, "None": .none, "Other": .other,
    ]

    private static let securityMap: [String: CasevacReport.Security] = [
        "N": .noEnemy, "No Enemy": .noEnemy,
        "P": .possibleEnemy, "Possible Enemy": .possibleEnemy,
        "E": .enemyInArea, "Enemy In Area": .enemyInArea,
        "X": .enemyInArmedContact, "Enemy In Armed Contact": .enemyInArmedContact,
    ]

    /// Parse an enum-valued CASEVAC attribute that can appear in either string
    /// form ("N", "Urgent", "Panels") OR numeric enum-index form ("1", "2", "3").
    /// Newer ATAK / iTAK emits the numeric form; older clients and spec examples
    /// use the string form. Both must round-trip.
    private static func parsePrecedence(_ raw: String?) -> CasevacReport.Precedence {
        guard let raw = raw, !raw.isEmpty else { return .unspecified }
        if let mapped = precedenceMap[raw] { return mapped }
        if let asInt = Int(raw), let fromRaw = CasevacReport.Precedence(rawValue: asInt) { return fromRaw }
        return .unspecified
    }

    /// Lines 6 (security) and 7 (HLZ marking) of a 9-line. ATAK's MedLine stores the selected
    /// list position, 0-based (`"" + getSelectedItemPosition()`), so `security="1"` is
    /// "P - Possible enemy" and `hlz_marking="2"` is "C - Smoke" (ATAK-CIV 5.5.1.8 output).
    /// The proto enums are 1-based with 0 = unspecified, so a number maps to position + 1.
    /// Letters and names ("P", "Smoke") are read through the name maps.
    private static func parseSecurity(_ raw: String?) -> CasevacReport.Security {
        guard let raw = raw, !raw.isEmpty else { return .unspecified }
        if let mapped = securityMap[raw] { return mapped }
        if let position = Int(raw), (0..<4).contains(position),
           let fromPosition = CasevacReport.Security(rawValue: position + 1) { return fromPosition }
        return .unspecified
    }

    private static func parseHlzMarking(_ raw: String?) -> CasevacReport.HlzMarking {
        guard let raw = raw, !raw.isEmpty else { return .unspecified }
        if let mapped = hlzMarkingMap[raw] { return mapped }
        if let position = Int(raw), (0..<5).contains(position),
           let fromPosition = CasevacReport.HlzMarking(rawValue: position + 1) { return fromPosition }
        return .unspecified
    }

    private static let emergencyTypeMap: [String: EmergencyAlert.TypeEnum] = [
        "911 Alert": .alert911, "911": .alert911,
        "Ring The Bell": .ringTheBell, "Ring the Bell": .ringTheBell,
        "In Contact": .inContact, "Troops In Contact": .inContact,
        "Geo-fence Breached": .geoFenceBreached, "Geo Fence Breached": .geoFenceBreached,
        "Custom": .custom, "Cancel": .cancel,
    ]

    private static func emergencyTypeFromCotType(_ cotType: String) -> EmergencyAlert.TypeEnum {
        switch cotType {
        case "b-a-o-tbl": return .alert911
        case "b-a-o-pan": return .ringTheBell
        case "b-a-o-opn": return .inContact
        case "b-a-g": return .geoFenceBreached
        case "b-a-o-c": return .custom
        case "b-a-o-can": return .cancel
        default: return .unspecified
        }
    }

    private static let taskPriorityMap: [String: TaskRequest.Priority] = [
        "Low": .low, "Normal": .normal, "Medium": .normal,
        "High": .high, "Critical": .critical,
    ]

    private static let taskStatusMap: [String: TaskRequest.Status] = [
        "Pending": .pending, "Acknowledged": .acknowledged,
        "InProgress": .inProgress, "In Progress": .inProgress,
        "Completed": .completed, "Done": .completed,
        "Cancelled": .cancelled, "Canceled": .cancelled,
    ]

    // MARK: - XMLParserDelegate

    /// `XMLParserDelegate` callback invoked on each opening tag. Public only to
    /// satisfy the protocol conformance — call ``parse(_:)`` instead; this is not
    /// part of the public API and should not be invoked directly.
    public func parser(_ parser: XMLParser, didStartElement name: String,
                       namespaceURI: String?, qualifiedName: String?,
                       attributes: [String: String] = [:]) {
        currentElement = name
        currentText = ""

        switch name {
        case "event":
            packet.uid = attributes["uid"] ?? ""
            cotTypeStr = attributes["type"] ?? ""
            packet.cotTypeID = CotTypeMapper.typeToEnum(cotTypeStr)
            if packet.cotTypeID == .other { packet.cotTypeStr = cotTypeStr }
            packet.how = CotTypeMapper.howToEnum(attributes["how"] ?? "")
            timeStr = attributes["time"] ?? ""
            staleStr = attributes["stale"] ?? ""
            startStr = attributes["start"] ?? ""

        case "point":
            let lat = Double(attributes["lat"] ?? "0") ?? 0
            let lon = Double(attributes["lon"] ?? "0") ?? 0
            let hae = Double(attributes["hae"] ?? "0") ?? 0
            packet.latitudeI = Self.scaleLatitudeI(lat)
            packet.longitudeI = Self.scaleLongitudeI(lon)
            packet.altitude = Self.roundToInt(hae)
            pointCe = attributes["ce"]

        case "contact":
            packet.callsign = attributes["callsign"] ?? ""
            // The contact endpoint is never carried over the mesh — replies go
            // back via the server stream, so a peer's concrete endpoint isn't
            // reachable by the other mesh members anyway. Dropping it saves
            // ~20 wire bytes and keeps the receiving client from dialing a
            // socket it can't open.
            if let ph = attributes["phone"] { packet.phone = ph }

        case "__group":
            if let teamName = attributes["name"] {
                packet.team = Self.teamNameToEnum[teamName] ?? .unspecifedColor
            }
            if let roleName = attributes["role"] {
                packet.role = Self.roleNameToEnum[roleName] ?? .unspecifed
            }

        case "status":
            let bat = UInt32(attributes["battery"] ?? "0") ?? 0
            if bat > 0 { packet.battery = bat }
            if attributes["readiness"] == "true" { markerReadiness = true }

        case "track":
            // ATAK stationary targets emit speed="-1.0" / course="-1.0" as a
            // sentinel for "unknown / not moving". The proto field is uint32
            // (cm/s for speed, degrees×100 for course), so a naive
            // UInt32(spd * 100) call on a negative Double traps with
            // "value cannot be converted to UInt32". Round as Kotlin does,
            // which also keeps a huge value inside Int32, then clamp to 0.
            let spd = Double(attributes["speed"] ?? "0") ?? 0
            let crs = Double(attributes["course"] ?? "0") ?? 0
            packet.speed = UInt32(max(0, Self.roundToInt(spd * 100)))
            packet.course = UInt32(max(0, Self.roundToInt(crs * 100)))

        case "takv":
            packet.takVersion = attributes["version"] ?? ""
            packet.takDevice = attributes["device"] ?? ""
            packet.takPlatform = attributes["platform"] ?? ""
            packet.takOs = attributes["os"] ?? ""

        case "precisionlocation":
            packet.geoSrc = parseGeoSrc(attributes["geopointsrc"])
            packet.altSrc = parseGeoSrc(attributes["altsrc"])

        case "uid", "UID":
            if let droid = attributes["Droid"] { packet.deviceCallsign = droid }

        case "_radio":
            if let rssiStr = attributes["rssi"], let rssi = Double(rssiStr) {
                rssiX10 = Self.roundToInt(rssi * 10)
                hasAircraftData = true
            }
            gps = attributes["gps"] == "true"

        case "_aircot_":
            hasAircraftData = true
            icao = attributes["icao"] ?? ""
            registration = attributes["reg"] ?? ""
            flight = attributes["flight"] ?? ""
            category = attributes["cat"] ?? ""
            cotHostId = attributes["cot_host_id"] ?? ""

        case "__chat":
            hasChatData = true
            chatToCallsign = attributes["senderCallsign"]
            let chatId = attributes["id"]
            // "All Chat Rooms" is the broadcast sentinel — omit from proto
            // so the field costs 0 bytes on the wire instead of 16.
            chatTo = (chatId == "All Chat Rooms") ? nil : chatId

        // --- TAKTALK elements --------------------------------------------
        // m-t-t carries bare children inside <detail>. Guard each on
        // cotTypeStr so common element names like "text" / "lang" only
        // trigger TAKTALK parsing for actual TAKTALK events.
        case "text":
            if cotTypeStr == "m-t-t" { hasTakTalkData = true; inTaktalkText = true }
        case "chatroom-id":
            if cotTypeStr == "m-t-t" { hasTakTalkData = true; inTaktalkChatroomId = true }
            else if cotTypeStr == "y-" { hasRoomData = true; inRoomDataId = true }
        case "lang":
            if cotTypeStr == "m-t-t" { hasTakTalkData = true; inTaktalkLang = true }
        case "voice":
            // Empty marker — presence alone sets fromVoice.
            if cotTypeStr == "m-t-t" { hasTakTalkData = true; fromVoice = true }
        case "callsign":
            // TAKTALK m-t-t carries the sender callsign as a direct child
            // <callsign>SENDER</callsign>, NOT as a <contact callsign=...>
            // attribute.  Without this, the receive-side builder emits no
            // <callsign>, and the TAKTALK plugin can't attribute the
            // message and silently drops it instead of TTS-playing it.
            if cotTypeStr == "m-t-t" { hasTakTalkData = true; inMttCallsign = true }
        // b-t-f TAKTALK sidecars; only fire alongside <__chat>.
        case "Ea":
            if hasChatData { inChatEa = true }
        case "roomId":
            if hasChatData { inChatRoomId = true }
        case "voice_profile_id":
            if hasChatData { chatHasVoiceProfile = true; inChatVoiceProfileId = true }
        // y- room broadcast children.
        case "sender-callsign":
            if cotTypeStr == "y-" { hasRoomData = true; inRoomSender = true }
        case "chatroom-name":
            if cotTypeStr == "y-" { hasRoomData = true; inRoomName = true }
        case "chatroom-participants":
            if cotTypeStr == "y-" { hasRoomData = true; inRoomParticipants = true }

        // <marti><dest callsign='X'/><dest callsign='Y'/>…</marti>
        // ATAK directed-routing element — payload-agnostic. Captured for
        // any event type that has named recipients. TAKTALK gates voice TTS
        // on the dest list matching the receiver's callsign, so dropping
        // this on round-trip silently breaks voice messaging.
        case "marti":
            inMarti = true
        case "dest":
            if inMarti, let cs = attributes["callsign"], !cs.isEmpty {
                martiDests.append(cs)
            }

        // <environment> and <sensor> annotate any event type. Kotlin converts
        // units in its serializer; here the proto is the model, so the parser
        // writes the wire values directly. Unsigned fields take the Int32's bits,
        // as Wire does with Kotlin's Int, so even negative input encodes the same.
        case "environment":
            // Only an element with a parseable attribute replaces an earlier one.
            let temp = Self.parseDouble(attributes["temperature"])
            let windDir = Self.parseInt(attributes["windDirection"])
            let windSpeed = Self.parseDouble(attributes["windSpeed"])
            if temp != nil || windDir != nil || windSpeed != nil {
                var env = TAKEnvironment()
                env.temperatureCX10 = temp.map { Self.roundToInt($0 * 10) } ?? 0
                env.windDirectionDeg = windDir.map { UInt32(truncatingIfNeeded: $0) } ?? 0
                env.windSpeedCmS = windSpeed.map { UInt32(truncatingIfNeeded: Self.roundToInt($0 * 100)) } ?? 0
                packet.environment = env
            }

        case "sensor":
            // Present even with no attributes. Missing ones take ATAK-CIV's
            // defaults, except range, which stays unset so receivers apply theirs.
            let model = attributes["model"]
            let rounded = { (name: String) in Self.parseDouble(attributes[name]).map(Self.roundToInt) }
            var fov = SensorFov()
            fov.type = Self.inferSensorType(model)
            fov.azimuthDeg = UInt32(truncatingIfNeeded: rounded("azimuth") ?? 270)
            if let range = rounded("range") { fov.rangeM = UInt32(truncatingIfNeeded: range) }
            fov.fovHorizontalDeg = UInt32(truncatingIfNeeded: rounded("fov") ?? 45)
            fov.fovVerticalDeg = UInt32(truncatingIfNeeded: rounded("vfov") ?? 0)
            fov.elevationDeg = rounded("elevation") ?? 0
            fov.rollDeg = rounded("roll") ?? 0
            fov.model = model ?? ""
            packet.sensorFov = fov

        // Passive-sensor detection, payload-agnostic like the two annotations
        // above. Present even with no attributes; the last element wins.
        case DetectionXml.element:
            detectionAttributes = attributes

        case "link":
            handleLink(attributes: attributes)

        case "remarks":
            inRemarks = true

        // --- Drawn shape elements --------------------------------------
        case "shape":
            hasShapeData = true
            inShape = true

        case "ellipse":
            if inShape {
                let majorM = Double(attributes["major"] ?? "0") ?? 0
                let minorM = Double(attributes["minor"] ?? "0") ?? 0
                shapeMajorCm = UInt32(max(0, Self.roundToInt(majorM * 100)))
                shapeMinorCm = UInt32(max(0, Self.roundToInt(minorM * 100)))
                if let a = attributes["angle"], let ai = UInt32(a) {
                    shapeAngleDeg = ai
                }
                hasShapeData = true
            }

        case "strokeColor":
            sawStrokeColor = true
            if let v = Int32(attributes["value"] ?? "0") {
                strokeColorArgb = UInt32(bitPattern: v)
            }
            hasShapeData = true

        case "strokeWeight":
            let w = Double(attributes["value"] ?? "0") ?? 0
            strokeWeightX10 = UInt32(max(0, Self.roundToInt(w * 10)))
            hasShapeData = true

        case "fillColor":
            sawFillColor = true
            if let v = Int32(attributes["value"] ?? "0") {
                fillColorArgb = UInt32(bitPattern: v)
            }
            hasShapeData = true

        case "labels_on":
            labelsOn = attributes["value"] == "true"

        // --- Marker elements -------------------------------------------
        case "color":
            if let v = Int32(attributes["argb"] ?? "0") {
                markerColorArgb = UInt32(bitPattern: v)
            }
            hasMarkerData = true

        case "usericon":
            markerIconset = attributes["iconsetpath"] ?? ""
            if !markerIconset.isEmpty { hasMarkerData = true }

        // --- Bullseye --------------------------------------------------
        case "bullseye":
            hasShapeData = true
            let dist = Double(attributes["distance"] ?? "0") ?? 0
            bullseyeDistanceDm = UInt32(max(0, Self.roundToInt(dist * 10)))
            bullseyeBearingRef = Self.bearingRefMap[attributes["bearingRef"] ?? ""] ?? 0
            var flags: UInt32 = 0
            if attributes["rangeRingVisible"] == "true" { flags |= 0x01 }
            if attributes["hasRangeRings"] == "true" { flags |= 0x02 }
            if attributes["edgeToCenter"] == "true" { flags |= 0x04 }
            if attributes["mils"] == "true" { flags |= 0x08 }
            bullseyeFlags = flags
            bullseyeUidRef = attributes["bullseyeUID"] ?? ""

        // --- Range and bearing -----------------------------------------
        case "range":
            let v = Double(attributes["value"] ?? "0") ?? 0
            rabRangeCm = UInt32(max(0, Self.roundToInt(v * 100)))
            hasRabData = true

        case "bearing":
            let v = Double(attributes["value"] ?? "0") ?? 0
            rabBearingCdeg = UInt32(max(0, Self.roundToInt(v * 100)))
            hasRabData = true

        // --- Route -----------------------------------------------------
        case "__routeinfo":
            hasRouteData = true

        case "link_attr":
            hasRouteData = true
            routePrefix = attributes["prefix"] ?? ""
            routeMethod = Self.routeMethodMap[attributes["method"] ?? ""] ?? .unspecified
            routeDirection = Self.routeDirectionMap[attributes["direction"] ?? ""] ?? .unspecified
            if let sw = attributes["stroke"], let swi = UInt32(sw), swi > 0 {
                strokeWeightX10 = swi * 10
            }

        // --- CasevacReport --------------------------------------------
        case "_medevac_":
            hasCasevacData = true
            casevacPrecedence = Self.parsePrecedence(attributes["precedence"])
            var eq: UInt32 = 0
            // ATAK's MedLine writes "equipment_none"; "none" is still read.
            if attributes["none"] == "true" || attributes["equipment_none"] == "true" { eq |= 0x01 }
            if attributes["hoist"] == "true" { eq |= 0x02 }
            if attributes["extraction_equipment"] == "true" { eq |= 0x04 }
            if attributes["ventilator"] == "true" { eq |= 0x08 }
            if attributes["blood"] == "true" { eq |= 0x10 }
            if attributes["equipment_other"] == "true" { eq |= 0x20 }
            casevacEquipmentFlags = eq
            casevacLitterPatients = UInt32(attributes["litter"] ?? "0") ?? 0
            casevacAmbulatoryPatients = UInt32(attributes["ambulatory"] ?? "0") ?? 0
            casevacSecurity = Self.parseSecurity(attributes["security"])
            casevacHlzMarking = Self.parseHlzMarking(attributes["hlz_marking"])
            casevacZoneMarker = attributes["zone_prot_marker"] ?? ""
            casevacUsMilitary = UInt32(attributes["us_military"] ?? "0") ?? 0
            casevacUsCivilian = UInt32(attributes["us_civilian"] ?? "0") ?? 0
            // Both `non_us_military` (older) and `nonus_military` (newer) spellings exist.
            casevacNonUsMilitary = UInt32(attributes["non_us_military"] ?? attributes["nonus_military"] ?? "0") ?? 0
            casevacNonUsCivilian = UInt32(attributes["non_us_civilian"] ?? attributes["nonus_civilian"] ?? "0") ?? 0
            casevacEpw = UInt32(attributes["epw"] ?? "0") ?? 0
            casevacChild = UInt32(attributes["child"] ?? "0") ?? 0
            var tf: UInt32 = 0
            if attributes["terrain_slope"] == "true" { tf |= 0x01 }
            if attributes["terrain_rough"] == "true" { tf |= 0x02 }
            if attributes["terrain_loose"] == "true" { tf |= 0x04 }
            if attributes["terrain_trees"] == "true" { tf |= 0x08 }
            if attributes["terrain_wires"] == "true" { tf |= 0x10 }
            if attributes["terrain_other"] == "true" { tf |= 0x20 }
            casevacTerrainFlags = tf
            casevacFrequency = attributes["freq"] ?? ""
            // --- v2.x medline extensions ---------------------------------
            casevacTitle = attributes["title"] ?? ""
            casevacMedlineRemarks = attributes["medline_remarks"] ?? ""
            casevacUrgentCount = UInt32(attributes["urgent"] ?? "0") ?? 0
            casevacUrgentSurgicalCount = UInt32(attributes["urgent_surgical"] ?? "0") ?? 0
            casevacPriorityCount = UInt32(attributes["priority"] ?? "0") ?? 0
            casevacRoutineCount = UInt32(attributes["routine"] ?? "0") ?? 0
            casevacConvenienceCount = UInt32(attributes["convenience"] ?? "0") ?? 0
            casevacEquipmentDetail = attributes["equipment_detail"] ?? ""
            casevacZoneProtectedCoord = attributes["zone_protected_coord"] ?? ""
            casevacTerrainSlopeDir = attributes["terrain_slope_dir"] ?? ""
            casevacTerrainOtherDetail = attributes["terrain_other_detail"] ?? ""
            casevacMarkedBy = attributes["marked_by"] ?? ""
            casevacObstacles = attributes["obstacles"] ?? ""
            casevacWindsAreFrom = attributes["winds_are_from"] ?? ""
            casevacFriendlies = attributes["friendlies"] ?? ""
            casevacEnemy = attributes["enemy"] ?? ""
            casevacHlzRemarks = attributes["hlz_remarks"] ?? ""

        // <zMist> inside <zMistsMap> inside <_medevac_> — one entry per patient
        case "zMist":
            if hasCasevacData {
                var entry = ZMistEntry()
                entry.title = attributes["title"] ?? ""
                entry.z = attributes["z"] ?? ""
                entry.m = attributes["m"] ?? ""
                entry.i = attributes["i"] ?? ""
                entry.s = attributes["s"] ?? ""
                entry.t = attributes["t"] ?? ""
                casevacZmist.append(entry)
            }

        // --- EmergencyAlert -------------------------------------------
        case "emergency":
            hasEmergencyData = true
            let typeAttr = attributes["type"] ?? ""
            if let mapped = Self.emergencyTypeMap[typeAttr] {
                emergencyTypeValue = mapped
            } else {
                emergencyTypeValue = Self.emergencyTypeFromCotType(cotTypeStr)
            }
            if attributes["cancel"] == "true" {
                emergencyTypeValue = .cancel
            }

        // --- TaskRequest ----------------------------------------------
        case "task", "_task_":
            hasTaskData = true
            taskTypeTag = attributes["type"] ?? ""
            taskPriority = Self.taskPriorityMap[attributes["priority"] ?? ""] ?? .unspecified
            taskStatus = Self.taskStatusMap[attributes["status"] ?? ""] ?? .unspecified
            if let noteAttr = attributes["note"], !noteAttr.isEmpty {
                taskNote = noteAttr
            }
            if let assigneeAttr = attributes["assignee"], !assigneeAttr.isEmpty {
                taskAssigneeUid = assigneeAttr
            }

        default:
            break
        }
    }

    /// Handle a `<link>` element — the most overloaded tag in CoT XML.
    /// Disambiguates by event cotType and attributes to route to the
    /// appropriate accumulator (route waypoint, RAB anchor, shape vertex,
    /// or marker parent link).
    private func handleLink(attributes: [String: String]) {
        let linkUidAttr = attributes["uid"]
        let pointAttr = attributes["point"]
        let linkType = attributes["type"] ?? ""
        let relation = attributes["relation"] ?? ""
        let linkCallsign = attributes["callsign"] ?? ""
        let parentCallsign = attributes["parent_callsign"] ?? ""

        // Ignore style links nested inside <shape> (type="b-x-KmlStyle").
        // Their uid ends in ".Style" and they carry styling, not geometry.
        let isStyleLink = linkType.hasPrefix("b-x-KmlStyle") ||
            (linkUidAttr?.hasSuffix(".Style") ?? false)
        if isStyleLink { return }

        if let pt = pointAttr {
            let parts = pt.split(separator: ",")
            guard parts.count >= 2 else { return }
            // Trim whitespace — iTAK uses "lat, lon" with a space after comma
            let plat = Double(parts[0].trimmingCharacters(in: .whitespaces)) ?? 0
            let plon = Double(parts[1].trimmingCharacters(in: .whitespaces)) ?? 0
            let plati = Self.scaleLatitudeI(plat)
            let ploni = Self.scaleLongitudeI(plon)

            // u-rb-a is the ONLY type whose <link> is the range/bearing
            // anchor. Check cotType first so a ranging-line link never
            // escalates to a one-waypoint "route".
            if cotTypeStr == "u-rb-a" {
                if rabAnchorLatI == 0 && rabAnchorLonI == 0 {
                    rabAnchorLatI = plati
                    rabAnchorLonI = ploni
                    if let u = linkUidAttr { rabAnchorUid = u }
                }
                hasRabData = true
            } else if (linkType == "b-m-p-w" || linkType == "b-m-p-c") && cotTypeStr == "b-m-r" {
                if routeLinksAbs.count < Self.maxRouteLinks {
                    routeLinksAbs.append(RouteLinkAbs(
                        latI: plati, lonI: ploni,
                        uid: linkUidAttr ?? "",
                        callsign: linkCallsign,
                        linkType: linkType == "b-m-p-c" ? 1 : 0
                    ))
                } else {
                    routeTruncated = true
                }
                hasRouteData = true
            } else {
                // Shape vertex
                if verticesAbs.count < Self.maxVertices {
                    verticesAbs.append((plati, ploni))
                    hasShapeData = true
                } else {
                    verticesTruncated = true
                }
            }
        } else if let u = linkUidAttr, relation == "p-p", !linkType.isEmpty {
            // Chat receipt: the p-p link on a b-t-f-d / b-t-f-r event
            // references the original message UID being acknowledged.
            if cotTypeStr == "b-t-f-d" || cotTypeStr == "b-t-f-r" {
                if chatReceiptForUid.isEmpty {
                    chatReceiptForUid = u
                }
                chatReceiptTypeValue = (cotTypeStr == "b-t-f-d") ? .delivered : .read
                hasChatData = true
            } else if cotTypeStr == "t-s" {
                if taskTargetUid.isEmpty {
                    taskTargetUid = u
                }
                hasTaskData = true
            } else if cotTypeStr.hasPrefix("b-a-") {
                if linkType.hasPrefix("b-a-") {
                    if emergencyCancelReferenceUid.isEmpty {
                        emergencyCancelReferenceUid = u
                    }
                } else {
                    if emergencyAuthoringUid.isEmpty {
                        emergencyAuthoringUid = u
                    }
                }
                hasEmergencyData = true
            } else if cotTypeStr.hasPrefix("a-f-G-U-C") ||
                      cotTypeStr == "t-x-d-d" ||
                      cotTypeStr == "b-r-f-h-c" {
                // Skip marker detection when:
                // - cotType is a PLI (a-f-G-U-C / a-f-G-U-C-I) — the link is a self-ref, not a parent
                // - cotType is a delete event (t-x-d-d) — the link references what to delete
                // - cotType is casevac (b-r-f-h-c) — the link is the patient's parent ref, not a marker
                // Don't set hasMarkerData — these types have their own classification.
            } else {
                // Marker parent link: no point attribute, p-p relation.
                markerParentUid = u
                markerParentType = linkType
                if !parentCallsign.isEmpty {
                    markerParentCallsign = parentCallsign
                }
                hasMarkerData = true
            }
        }
    }

    /// `XMLParserDelegate` callback invoked for element-body character data.
    /// Public only to satisfy the protocol conformance — not part of the public
    /// API; use ``parse(_:)``.
    public func parser(_ parser: XMLParser, foundCharacters string: String) {
        // Route element-body text. Multiple flags can never be true at once
        // (the parser is in exactly one <element> at a time inside <detail>)
        // so this is a clean dispatch. inRemarks stays first to match the
        // pre-TAKTALK behavior and avoid surprise regressions.
        if inRemarks {
            currentText += string
        } else if inTaktalkText {
            talkText += string
        } else if inTaktalkChatroomId {
            talkChatroomId += string
        } else if inTaktalkLang {
            talkLang += string
        } else if inMttCallsign {
            mttCallsignBuffer += string
        } else if inChatEa {
            chatLang += string
        } else if inChatRoomId {
            chatRoomId += string
        } else if inChatVoiceProfileId {
            chatVoiceProfileId += string
        } else if inRoomSender {
            roomSenderBuffer += string
        } else if inRoomDataId {
            roomDataId += string
        } else if inRoomName {
            roomName += string
        } else if inRoomParticipants {
            // Buffer raw text; split-on-comma happens at end-tag time so
            // we can handle the case where SAX delivers participant text
            // in multiple chunks.
            currentText += string
        }
    }

    /// `XMLParserDelegate` callback invoked on each closing tag, where buffered
    /// element-body text is committed. Public only to satisfy the protocol
    /// conformance — not part of the public API; use ``parse(_:)``.
    public func parser(_ parser: XMLParser, didEndElement name: String,
                       namespaceURI: String?, qualifiedName: String?) {
        switch name {
        case "remarks":
            remarksText = currentText.trimmingCharacters(in: .whitespacesAndNewlines)
            inRemarks = false
            currentText = ""
        case "shape":
            inShape = false
        // TAKTALK m-t-t children
        case "text":
            if inTaktalkText {
                talkText = talkText.trimmingCharacters(in: .whitespacesAndNewlines)
                inTaktalkText = false
            }
        case "chatroom-id":
            if inTaktalkChatroomId {
                talkChatroomId = talkChatroomId.trimmingCharacters(in: .whitespacesAndNewlines)
                inTaktalkChatroomId = false
            }
            if inRoomDataId {
                roomDataId = roomDataId.trimmingCharacters(in: .whitespacesAndNewlines)
                inRoomDataId = false
            }
        case "lang":
            if inTaktalkLang {
                talkLang = talkLang.trimmingCharacters(in: .whitespacesAndNewlines)
                inTaktalkLang = false
            }
        case "callsign":
            if inMttCallsign {
                packet.callsign = mttCallsignBuffer.trimmingCharacters(in: .whitespacesAndNewlines)
                inMttCallsign = false
                mttCallsignBuffer = ""
            }
        // TAKTALK b-t-f sidecars
        case "Ea":
            chatLang = chatLang.trimmingCharacters(in: .whitespacesAndNewlines)
            inChatEa = false
        case "roomId":
            chatRoomId = chatRoomId.trimmingCharacters(in: .whitespacesAndNewlines)
            inChatRoomId = false
        case "voice_profile_id":
            chatVoiceProfileId = chatVoiceProfileId.trimmingCharacters(in: .whitespacesAndNewlines)
            inChatVoiceProfileId = false
        // TAKTALK y- room children
        case "sender-callsign":
            // Route into the envelope packet.callsign — the sender's
            // identity is independent of payload type, so the deprecated
            // TakTalkRoomData.sender_callsign field can stay empty on the
            // wire. The builder reconstitutes <sender-callsign> from
            // packet.callsign on emit.
            if inRoomSender {
                packet.callsign = roomSenderBuffer.trimmingCharacters(in: .whitespacesAndNewlines)
                roomSenderBuffer = ""
                inRoomSender = false
            }
        case "chatroom-name":
            roomName = roomName.trimmingCharacters(in: .whitespacesAndNewlines)
            inRoomName = false
        case "chatroom-participants":
            // Split the buffered participant string on commas.
            let joined = currentText.trimmingCharacters(in: .whitespacesAndNewlines)
            if !joined.isEmpty {
                roomParticipants = joined.split(separator: ",")
                    .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                    .filter { !$0.isEmpty }
            }
            currentText = ""
            inRoomParticipants = false
        case "marti":
            inMarti = false
        default:
            break
        }
    }

    // MARK: - Helpers

    private func parseGeoSrc(_ src: String?) -> GeoPointSource {
        switch src {
        case "GPS": return .gps
        case "USER": return .user
        case "NETWORK": return .network
        default: return .unspecified
        }
    }

    /// Extract the inner bytes of the `<detail>` element from a CoT XML
    /// event, exactly as they appear in the source (no XML normalization,
    /// no re-escaping).  Useful for callers that want to build a
    /// `raw_detail` fallback packet alongside the typed packet.
    ///
    /// Returns an empty `Data` for events with a self-closing `<detail/>`
    /// or no `<detail>` at all.  Receivers rehydrate the full event by
    /// wrapping these bytes in `<detail>…</detail>`, so a byte-for-byte
    /// extraction is required to keep the round trip loss-free.
    public func extractRawDetailBytes(_ cotXml: String) -> Data {
        // Regex with dotAll so .* matches across newlines; case-insensitive
        // so <DETAIL> also works.  Uses NSRegularExpression since Swift's
        // native regex literals aren't available on every deployment target.
        let pattern = "<detail\\b[^>]*>(.*?)</detail\\s*>"
        let options: NSRegularExpression.Options = [.dotMatchesLineSeparators, .caseInsensitive]
        guard let regex = try? NSRegularExpression(pattern: pattern, options: options) else {
            return Data()
        }
        let nsRange = NSRange(cotXml.startIndex..., in: cotXml)
        guard let match = regex.firstMatch(in: cotXml, range: nsRange),
              match.numberOfRanges >= 2,
              let innerRange = Range(match.range(at: 1), in: cotXml) else {
            return Data()
        }
        return Data(cotXml[innerRange].utf8)
    }

    /// The low 14 bits of an ISO-8601 instant, for `TAKPacketV2.start_epoch_lo14`.
    ///
    /// Returns `nil` for an absent or unparseable value rather than a sentinel: the
    /// field is optional on the wire precisely so "the sender did not supply one" is
    /// distinguishable from a legitimate zero, and a receiver that gets nothing falls
    /// back to its decode time.
    ///
    /// Returns `nil` too when the instant is further from now than
    /// `StartEpoch.pastLimitSeconds` (or `futureToleranceSeconds` ahead), which is an
    /// hour, not the width of the window. That gate is what keeps a receiver out of the
    /// band where reconstruction is wrongly accepted.
    ///
    /// A timestamp with no zone designator is refused. ATAK's own parser would read it
    /// as GMT; inventing a zone is how a local-time stamp becomes a silent multi-hour
    /// error, so nothing is the honest answer. `ISO8601DateFormatter` rejects such a
    /// string outright with these options, so no extra guard is needed.
    private func computeStartEpochLo14(_ instant: String) -> UInt32? {
        guard !instant.isEmpty else { return nil }
        guard let date = Self.isoFmtFrac.date(from: instant)
                ?? Self.isoFmtNoFrac.date(from: instant) else { return nil }
        let seconds = Int64(date.timeIntervalSince1970.rounded(.down))
        let age = Int64(Date().timeIntervalSince1970.rounded(.down)) - seconds
        if age < -StartEpoch.futureToleranceSeconds || age > StartEpoch.pastLimitSeconds {
            return nil
        }
        return StartEpoch.truncate(seconds)
    }

    /// Seconds from the event's `time` to its `stale`, computed as Kotlin does: each
    /// timestamp is rounded down to whole epoch seconds before subtracting, so 00.900 to
    /// 02.100 is 2 seconds, where truncating the 1.2-second difference gives 1. Zero when
    /// stale is not after time, and capped at `Int32.max` (about 68 years): the Kotlin
    /// binding keeps `stale_seconds` in a signed Int, so it reads anything larger back as
    /// negative.
    private func computeStaleSeconds(_ timeStr: String, _ staleStr: String) -> UInt32 {
        guard !timeStr.isEmpty, !staleStr.isEmpty else { return 0 }

        guard let time = Self.isoFmtFrac.date(from: timeStr) ?? Self.isoFmtNoFrac.date(from: timeStr),
              let stale = Self.isoFmtFrac.date(from: staleStr) ?? Self.isoFmtNoFrac.date(from: staleStr) else { return 0 }

        let diff = Int64(stale.timeIntervalSince1970.rounded(.down))
            - Int64(time.timeIntervalSince1970.rounded(.down))
        return diff > 0 ? UInt32(min(diff, Int64(Int32.max))) : 0
    }

    // MARK: - Environment and sensor helpers

    private static let asciiWhitespace = CharacterSet(charactersIn: " \t\n\r\u{0B}\u{0C}")

    /// Kotlin's `String.toDoubleOrNull()` for plain decimals: optional surrounding
    /// ASCII whitespace, an optional sign, digits with an optional fraction, and an
    /// optional exponent. `Double(_:)` alone rejects the whitespace and accepts hex,
    /// `inf` and `nan`, so the shape is checked first. The fraction is its own group so that
    /// no digit run can be split between two quantifiers, which would make a failed match
    /// backtrack in quadratic time.
    static func parseDouble(_ raw: String?) -> Double? {
        guard let s = raw?.trimmingCharacters(in: asciiWhitespace),
              s.range(of: #"^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?$"#,
                      options: .regularExpression) != nil,
              let d = Double(s) else { return nil }
        // Kotlin throws on NaN and clamps Infinity; reading both as absent is this port's one deliberate deviation.
        return d.isFinite ? d : nil
    }

    /// Kotlin's `String.toIntOrNull()` for ASCII digits: an optional sign, then digits
    /// that fit Int32, with no whitespace. `Int32(_:)` accepts exactly that.
    private static func parseInt(_ raw: String?) -> Int32? {
        raw.flatMap { Int32($0) }
    }

    /// Kotlin's `inferSensorType`: the first keyword group found in the lowercased
    /// model wins, so "FLIR radar" is thermal. A bare "rf" is not a keyword.
    static func inferSensorType(_ model: String?) -> SensorFov.SensorType {
        guard let model = model, !model.isEmpty else { return .unspecified }
        let m = model.lowercased()
        // .literal matches the raw text, as Kotlin's `in` does; contains would compare whole Characters.
        func has(_ keys: String...) -> Bool { keys.contains { m.range(of: $0, options: .literal) != nil } }
        if has("flir", "thermal", "boson") { return .thermal }
        if has("laser", "lrf") { return .laser }
        if has("nvg", "night") { return .nvg }
        if has("radar", "rf-") { return .rf }
        if has("cam", "eo-", "optic") { return .camera }
        return .other
    }
}

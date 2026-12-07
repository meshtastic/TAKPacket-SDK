using System.Globalization;
using System.Text.RegularExpressions;
using System.Xml.Linq;
using Meshtastic.Protobufs;

namespace Meshtastic.TAK;

/// <summary>
/// Parses ATAK Cursor-on-Target (CoT) XML into a <c>TAKPacketV2</c> packet — the
/// inverse of <see cref="CotXmlBuilder"/>.
/// </summary>
/// <remarks>
/// <para>Reads the <c>&lt;event&gt;</c> envelope (type, how, uid, time/stale,
/// point) and walks the <c>&lt;detail&gt;</c> children, accumulating evidence for
/// each possible payload variant. After the walk, a single payload variant is
/// chosen by a fixed priority order (delete &gt; TAK-Talk room &gt; TAK-Talk
/// message &gt; chat &gt; aircraft &gt; route &gt; range &amp; bearing &gt; shape
/// &gt; marker &gt; casevac &gt; emergency &gt; task). An event with no payload
/// evidence and an <c>a-f-*</c> type yields an implicit PLI — no payload variant
/// is set (the <c>pli</c> bool was removed in v0.4.0).</para>
/// <para>Unit scaling matches the wire conventions: latitude/longitude are scaled
/// to degrees×1e7 (clamped to the legal ±90°/±180° range), speed to cm/s, course
/// to degrees×100, shape radii to centimeters, altitude to meters HAE (may be
/// negative). ATAK's stationary sentinels (e.g. <c>speed="-1.0"</c>) are clamped
/// to 0 before the unsigned cast. All numeric parsing uses the invariant culture.
/// Every scaled value is rounded to the nearest integer as Kotlin's
/// <c>roundToInt()</c> does, a half going toward positive infinity, so each field
/// gets the same integer as in the Kotlin binding's protobuf.</para>
/// <para>Security: input containing a <c>&lt;!DOCTYPE&gt;</c> or
/// <c>&lt;!ENTITY&gt;</c> declaration is rejected up front to prevent XXE and
/// entity-expansion attacks.</para>
/// </remarks>
public class CotXmlParser
{
    /// <summary>Vertex pool cap matching *DrawnShape.vertices max_count:32.</summary>
    public const int MaxVertices = 32;

    /// <summary>Route link pool cap matching *Route.links max_count:16.</summary>
    public const int MaxRouteLinks = 16;

    private static readonly Dictionary<string, Team> TeamMap = new()
    {
        ["White"] = Team.White, ["Yellow"] = Team.Yellow,
        ["Orange"] = Team.Orange, ["Magenta"] = Team.Magenta,
        ["Red"] = Team.Red, ["Maroon"] = Team.Maroon,
        ["Purple"] = Team.Purple, ["Dark Blue"] = Team.DarkBlue,
        ["Blue"] = Team.Blue, ["Cyan"] = Team.Cyan,
        ["Teal"] = Team.Teal, ["Green"] = Team.Green,
        ["Dark Green"] = Team.DarkGreen, ["Brown"] = Team.Brown,
    };

    private static readonly Dictionary<string, MemberRole> RoleMap = new()
    {
        ["Team Member"] = MemberRole.TeamMember, ["Team Lead"] = MemberRole.TeamLead,
        ["HQ"] = MemberRole.Hq, ["Sniper"] = MemberRole.Sniper,
        ["Medic"] = MemberRole.Medic, ["ForwardObserver"] = MemberRole.ForwardObserver,
        ["RTO"] = MemberRole.Rto, ["K9"] = MemberRole.K9,
    };

    private static readonly Dictionary<string, Route.Types.Method> RouteMethodMap = new()
    {
        ["Driving"] = Route.Types.Method.Driving,
        ["Walking"] = Route.Types.Method.Walking,
        ["Flying"] = Route.Types.Method.Flying,
        ["Swimming"] = Route.Types.Method.Swimming,
        ["Watercraft"] = Route.Types.Method.Watercraft,
    };

    private static readonly Dictionary<string, Route.Types.Direction> RouteDirectionMap = new()
    {
        ["Infil"] = Route.Types.Direction.Infil,
        ["Exfil"] = Route.Types.Direction.Exfil,
    };

    private static readonly Dictionary<string, uint> BearingRefMap = new()
    {
        ["M"] = 1, ["T"] = 2, ["G"] = 3,
    };

    // Pre-compiled Regex patterns for remarks-based ICAO/aircraft parsing
    private static readonly Regex IcaoRegex = new(@"ICAO:\s*([A-Fa-f0-9]{6})", RegexOptions.Compiled);
    private static readonly Regex RegRegex = new(@"REG:\s*(\S+)", RegexOptions.Compiled);
    private static readonly Regex FlightRegex = new(@"Flight:\s*(\S+)", RegexOptions.Compiled);
    private static readonly Regex AcTypeRegex = new(@"Type:\s*(\S+)", RegexOptions.Compiled);
    private static readonly Regex SquawkRegex = new(@"Squawk:\s*(\d+)", RegexOptions.Compiled);
    private static readonly Regex CategoryRegex = new(@"Category:\s*(\S+)", RegexOptions.Compiled);

    // Pre-compiled Regex for ExtractRawDetailBytes
    private static readonly Regex DetailRegex = new(
        @"<detail\b[^>]*>(.*?)</detail\s*>",
        RegexOptions.Singleline | RegexOptions.IgnoreCase | RegexOptions.Compiled);

    /// <summary>
    /// Scale a latitude degree value into protobuf's <c>sfixed32 latitude_i = lat * 1e7</c>
    /// representation, clamping to the legal ±90° range first. Without the clamp,
    /// malformed XML (<c>lat="500"</c>) would multiply to 5e9 and wrap silently
    /// through the Int32 cast, producing a plausible-but-wrong coordinate.
    /// </summary>
    private static int ScaleLatitudeI(double lat)
    {
        var clamped = Math.Max(-90.0, Math.Min(90.0, lat));
        return RoundToInt(clamped * 1e7);
    }

    /// <summary>
    /// Scale a longitude degree value into <c>sfixed32 longitude_i</c>, clamped to ±180°.
    /// </summary>
    private static int ScaleLongitudeI(double lon)
    {
        var clamped = Math.Max(-180.0, Math.Min(180.0, lon));
        return RoundToInt(clamped * 1e7);
    }

    /// <summary>
    /// Kotlin's <c>Double.roundToInt()</c>, which is Java's <c>Math.round</c>: a half
    /// goes toward positive infinity (2.5 gives 3, -2.5 gives -2), clamped to the Int32
    /// range. Not <c>Math.Round</c>, whose default is banker's rounding (2.5 gives 2), and
    /// not a cast, which truncates (-29.667 gives -29 where Kotlin gives -30). Taken from
    /// the fractional part rather than as <c>floor(d + 0.5)</c>, because that sum rounds
    /// the largest double below 0.5 up to 1 where Java gives 0. NaN gives 0, as Java's
    /// <c>Math.round</c> does (Kotlin's <c>roundToInt</c> throws instead).
    /// </summary>
    internal static int RoundToInt(double d)
    {
        if (double.IsNaN(d)) return 0;
        var whole = Math.Floor(d);
        var r = d - whole >= 0.5 ? whole + 1 : whole;
        if (r >= int.MaxValue) return int.MaxValue;
        if (r <= int.MinValue) return int.MinValue;
        return (int)r;
    }

    // --- CasevacReport / EmergencyAlert / TaskRequest mappings -----------

    private static readonly Dictionary<string, CasevacReport.Types.Precedence> PrecedenceMap = new()
    {
        ["A"] = CasevacReport.Types.Precedence.Urgent,
        ["URGENT"] = CasevacReport.Types.Precedence.Urgent,
        ["Urgent"] = CasevacReport.Types.Precedence.Urgent,
        ["B"] = CasevacReport.Types.Precedence.UrgentSurgical,
        ["URGENT SURGICAL"] = CasevacReport.Types.Precedence.UrgentSurgical,
        ["Urgent Surgical"] = CasevacReport.Types.Precedence.UrgentSurgical,
        ["C"] = CasevacReport.Types.Precedence.Priority,
        ["PRIORITY"] = CasevacReport.Types.Precedence.Priority,
        ["Priority"] = CasevacReport.Types.Precedence.Priority,
        ["D"] = CasevacReport.Types.Precedence.Routine,
        ["ROUTINE"] = CasevacReport.Types.Precedence.Routine,
        ["Routine"] = CasevacReport.Types.Precedence.Routine,
        ["E"] = CasevacReport.Types.Precedence.Convenience,
        ["CONVENIENCE"] = CasevacReport.Types.Precedence.Convenience,
        ["Convenience"] = CasevacReport.Types.Precedence.Convenience,
    };

    private static readonly Dictionary<string, CasevacReport.Types.HlzMarking> HlzMarkingMap = new()
    {
        ["Panels"] = CasevacReport.Types.HlzMarking.Panels,
        ["Pyro"] = CasevacReport.Types.HlzMarking.PyroSignal,
        ["Pyrotechnic"] = CasevacReport.Types.HlzMarking.PyroSignal,
        ["Smoke"] = CasevacReport.Types.HlzMarking.Smoke,
        ["None"] = CasevacReport.Types.HlzMarking.None,
        ["Other"] = CasevacReport.Types.HlzMarking.Other,
    };

    private static readonly Dictionary<string, CasevacReport.Types.Security> SecurityMap = new()
    {
        ["N"] = CasevacReport.Types.Security.NoEnemy,
        ["No Enemy"] = CasevacReport.Types.Security.NoEnemy,
        ["P"] = CasevacReport.Types.Security.PossibleEnemy,
        ["Possible Enemy"] = CasevacReport.Types.Security.PossibleEnemy,
        ["E"] = CasevacReport.Types.Security.EnemyInArea,
        ["Enemy In Area"] = CasevacReport.Types.Security.EnemyInArea,
        ["X"] = CasevacReport.Types.Security.EnemyInArmedContact,
        ["Enemy In Armed Contact"] = CasevacReport.Types.Security.EnemyInArmedContact,
    };

    /// <summary>
    /// Parse an enum-valued CASEVAC attribute that can appear in either string
    /// form ("N", "Urgent", "Panels") OR numeric enum-index form ("1", "2", "3").
    /// Newer ATAK / iTAK emits the numeric form; older clients and spec examples
    /// use the string form. Both must round-trip.
    /// </summary>
    private static TEnum ParseCasevacEnum<TEnum>(
        string? raw,
        Dictionary<string, TEnum> nameMap) where TEnum : struct, Enum
    {
        if (string.IsNullOrEmpty(raw)) return default;
        if (nameMap.TryGetValue(raw, out var mapped)) return mapped;
        if (int.TryParse(raw, NumberStyles.Integer, CultureInfo.InvariantCulture, out var asInt) && Enum.IsDefined(typeof(TEnum), asInt))
            return (TEnum)Enum.ToObject(typeof(TEnum), asInt);
        return default;
    }

    /// <summary>
    /// Lines 6 (security) and 7 (HLZ marking) of a 9-line. ATAK's MedLine stores the
    /// selected list position, 0-based (<c>"" + getSelectedItemPosition()</c>), so
    /// <c>security="1"</c> is "P - Possible enemy" and <c>hlz_marking="2"</c> is "C - Smoke"
    /// (ATAK-CIV 5.5.1.8 output). The proto enums are 1-based with 0 = unspecified, so a
    /// number maps to position + 1. Letters and names ("P", "Smoke") are read through
    /// <paramref name="nameMap"/>.
    /// </summary>
    private static TEnum ParseMedlineChoice<TEnum>(
        string? raw,
        Dictionary<string, TEnum> nameMap,
        int choices) where TEnum : struct, Enum
    {
        if (string.IsNullOrEmpty(raw)) return default;
        if (nameMap.TryGetValue(raw, out var mapped)) return mapped;
        if (int.TryParse(raw, NumberStyles.None, CultureInfo.InvariantCulture, out var position) && position < choices)
            return (TEnum)Enum.ToObject(typeof(TEnum), position + 1);
        return default;
    }

    private static readonly Dictionary<string, EmergencyAlert.Types.Type> EmergencyTypeMap = new()
    {
        ["911 Alert"] = EmergencyAlert.Types.Type.Alert911,
        ["911"] = EmergencyAlert.Types.Type.Alert911,
        ["Ring The Bell"] = EmergencyAlert.Types.Type.RingTheBell,
        ["Ring the Bell"] = EmergencyAlert.Types.Type.RingTheBell,
        ["In Contact"] = EmergencyAlert.Types.Type.InContact,
        ["Troops In Contact"] = EmergencyAlert.Types.Type.InContact,
        ["Geo-fence Breached"] = EmergencyAlert.Types.Type.GeoFenceBreached,
        ["Geo Fence Breached"] = EmergencyAlert.Types.Type.GeoFenceBreached,
        ["Custom"] = EmergencyAlert.Types.Type.Custom,
        ["Cancel"] = EmergencyAlert.Types.Type.Cancel,
    };

    private static EmergencyAlert.Types.Type EmergencyTypeFromCotType(string t) => t switch
    {
        "b-a-o-tbl" => EmergencyAlert.Types.Type.Alert911,
        "b-a-o-pan" => EmergencyAlert.Types.Type.RingTheBell,
        "b-a-o-opn" => EmergencyAlert.Types.Type.InContact,
        "b-a-g" => EmergencyAlert.Types.Type.GeoFenceBreached,
        "b-a-o-c" => EmergencyAlert.Types.Type.Custom,
        "b-a-o-can" => EmergencyAlert.Types.Type.Cancel,
        _ => EmergencyAlert.Types.Type.Unspecified,
    };

    private static readonly Dictionary<string, TaskRequest.Types.Priority> TaskPriorityMap = new()
    {
        ["Low"] = TaskRequest.Types.Priority.Low,
        ["Normal"] = TaskRequest.Types.Priority.Normal,
        ["Medium"] = TaskRequest.Types.Priority.Normal,
        ["High"] = TaskRequest.Types.Priority.High,
        ["Critical"] = TaskRequest.Types.Priority.Critical,
    };

    private static readonly Dictionary<string, TaskRequest.Types.Status> TaskStatusMap = new()
    {
        ["Pending"] = TaskRequest.Types.Status.Pending,
        ["Acknowledged"] = TaskRequest.Types.Status.Acknowledged,
        ["InProgress"] = TaskRequest.Types.Status.InProgress,
        ["In Progress"] = TaskRequest.Types.Status.InProgress,
        ["Completed"] = TaskRequest.Types.Status.Completed,
        ["Done"] = TaskRequest.Types.Status.Completed,
        ["Cancelled"] = TaskRequest.Types.Status.Cancelled,
        ["Canceled"] = TaskRequest.Types.Status.Cancelled,
    };

    private static GeoPointSource ParseGeoSrc(string? s) => s switch
    {
        "GPS" => GeoPointSource.Gps,
        "USER" => GeoPointSource.User,
        "NETWORK" => GeoPointSource.Network,
        _ => GeoPointSource.Unspecified,
    };

    private static DrawnShape.Types.Kind ShapeKindFromCotType(string t) => t switch
    {
        "u-d-c-c" => DrawnShape.Types.Kind.Circle,
        "u-d-r" => DrawnShape.Types.Kind.Rectangle,
        "u-d-f" => DrawnShape.Types.Kind.Freeform,
        "u-d-f-m" => DrawnShape.Types.Kind.Telestration,
        "u-d-p" => DrawnShape.Types.Kind.Polygon,
        "u-r-b-c-c" => DrawnShape.Types.Kind.RangingCircle,
        "u-r-b-bullseye" => DrawnShape.Types.Kind.Bullseye,
        "u-d-c-e" => DrawnShape.Types.Kind.Ellipse,
        "u-d-v" => DrawnShape.Types.Kind.Vehicle2D,
        "u-d-v-m" => DrawnShape.Types.Kind.Vehicle3D,
        _ => DrawnShape.Types.Kind.Unspecified,
    };

    private static Marker.Types.Kind MarkerKindFromCotType(string cotType, string iconset)
    {
        return cotType switch
        {
            "b-m-p-s-m" => Marker.Types.Kind.Spot,
            "b-m-p-w" => Marker.Types.Kind.Waypoint,
            "b-m-p-c" => Marker.Types.Kind.Checkpoint,
            "b-m-p-s-p-i" or "b-m-p-s-p-loc" => Marker.Types.Kind.SelfPosition,
            "b-m-p-w-GOTO" => Marker.Types.Kind.GoToPoint,
            "b-m-p-c-ip" => Marker.Types.Kind.InitialPoint,
            "b-m-p-c-cp" => Marker.Types.Kind.ContactPoint,
            "b-m-p-s-p-op" => Marker.Types.Kind.ObservationPost,
            "b-i-x-i" => Marker.Types.Kind.ImageMarker,
            _ => iconset.StartsWith("COT_MAPPING_2525B") ? Marker.Types.Kind.Symbol2525
                : iconset.StartsWith("COT_MAPPING_SPOTMAP") ? Marker.Types.Kind.SpotMap
                : iconset.Length > 0 ? Marker.Types.Kind.CustomIcon
                : Marker.Types.Kind.Unspecified,
        };
    }

    /// <summary>
    /// Parse a CoT XML <c>&lt;event&gt;</c> document into a <c>TAKPacketV2</c> packet.
    /// </summary>
    /// <remarks>
    /// See the class remarks for the payload-variant priority order, unit scaling,
    /// and the implicit-PLI rule. An event with no <c>&lt;detail&gt;</c> element
    /// returns a bare position report (implicit PLI). Unknown CoT types are preserved
    /// in <c>cot_type_str</c> so they survive the round trip.
    /// </remarks>
    /// <param name="cotXml">The CoT XML document to parse.</param>
    /// <returns>The decoded packet.</returns>
    /// <exception cref="ArgumentException">Thrown if the XML contains a prohibited
    /// <c>&lt;!DOCTYPE&gt;</c> or <c>&lt;!ENTITY&gt;</c> declaration.</exception>
    /// <exception cref="System.Xml.XmlException">Thrown if the input is not well-formed XML.</exception>
    public TAKPacketV2 Parse(string cotXml)
    {
        // Reject XML with DOCTYPE or ENTITY declarations to prevent XXE and entity expansion
        var lower = cotXml.ToLowerInvariant();
        if (lower.Contains("<!doctype") || lower.Contains("<!entity"))
            throw new ArgumentException("XML contains prohibited DOCTYPE or ENTITY declaration");

        var doc = XDocument.Parse(cotXml);
        var evt = doc.Root!;
        var pkt = new TAKPacketV2();

        var typeStr = evt.Attribute("type")?.Value ?? "";
        pkt.CotTypeId = (CotType)CotTypeMapper.TypeToEnum(typeStr);
        if (pkt.CotTypeId == 0) pkt.CotTypeStr = typeStr;
        pkt.How = (CotHow)CotTypeMapper.HowToEnum(evt.Attribute("how")?.Value ?? "");
        pkt.Uid = evt.Attribute("uid")?.Value ?? "";

        var timeStr = evt.Attribute("time")?.Value ?? "";
        var staleStr = evt.Attribute("stale")?.Value ?? "";
        pkt.StaleSeconds = ComputeStaleSeconds(timeStr, staleStr);

        // Carry the event's `start` so a receiver can tell how old the report is.
        // Falls back to `time`: ATAK sets the two equal on every event it emits, and a
        // producer that supplies only `time` still means "generated then".
        var startAttr = evt.Attribute("start")?.Value ?? "";
        var startLo14 = ComputeStartEpochLo14(string.IsNullOrEmpty(startAttr) ? timeStr : startAttr);
        if (startLo14.HasValue)
        {
            // Assigned only when present, so "the sender did not populate this" stays
            // distinguishable from a legitimate zero. `start` mod 16384 is 0 for one
            // second in every 16384, so that zero does occur.
            pkt.StartEpochLo14 = startLo14.Value;
        }

        var point = evt.Element("point");
        if (point != null)
        {
            pkt.LatitudeI = ScaleLatitudeI(double.Parse(point.Attribute("lat")?.Value ?? "0", CultureInfo.InvariantCulture));
            pkt.LongitudeI = ScaleLongitudeI(double.Parse(point.Attribute("lon")?.Value ?? "0", CultureInfo.InvariantCulture));
            pkt.Altitude = RoundToInt(double.Parse(point.Attribute("hae")?.Value ?? "0", CultureInfo.InvariantCulture));
        }

        var detail = evt.Element("detail");
        // No <detail> → bare position report. PLI is the implicit payload
        // (no payload_variant set) since v0.4.0; nothing to assign.
        if (detail == null) { return pkt; }

        bool hasAircraft = false, hasChat = false;
        string icao = "", reg = "", flight = "", acType = "", category = "", cotHostId = "", remarksText = "";
        uint squawk = 0; int rssiX10 = 0; bool gps = false;
        string? chatTo = null, chatToCs = null;

        // --- TAKTALK m-t-t accumulators ---
        bool hasTakTalk = false, fromVoice = false;
        string talkText = "", talkChatroomId = "", talkLang = "";

        // --- TAKTALK b-t-f sidecar accumulators (decorate Chat) ---
        string chatLang = "", chatRoomId = "", chatVoiceProfileId = "";
        bool chatHasVoiceProfile = false;

        // --- TAKTALK y- room broadcast accumulators ---
        // <sender-callsign>X</sender-callsign> on a y- event populates the
        // top-level pkt.Callsign, NOT a separate payload-level field — the
        // sender callsign is the sender's identity regardless of payload
        // type. The deprecated proto field TakTalkRoomData.SenderCallsign
        // is no longer written by the builder; receivers reconstitute
        // <sender-callsign> from envelope pkt.Callsign on emit.
        bool hasRoomData = false;
        string roomDataId = "", roomName = "";
        var roomParticipants = new List<string>();

        // --- Directed-routing recipients (<marti><dest callsign='X'/>…</marti>) ---
        // Payload-agnostic; captured for any event type. Empty list ==
        // broadcast (the default for situational-awareness). TAKTALK
        // gates voice TTS on this list matching the receiver's callsign,
        // so dropping it silently breaks voice messaging end-to-end.
        var martiDests = new List<string>();

        // --- Drawn shape accumulators ---
        bool hasShapeData = false;
        uint shapeMajorCm = 0, shapeMinorCm = 0, shapeAngleDeg = 360;
        bool sawStrokeColor = false, sawFillColor = false;
        uint strokeColorArgb = 0, fillColorArgb = 0, strokeWeightX10 = 0;
        bool labelsOn = false;
        var verticesAbs = new List<(int latI, int lonI)>();
        bool verticesTruncated = false;

        // --- Bullseye accumulators ---
        uint bullseyeDistanceDm = 0, bullseyeBearingRef = 0, bullseyeFlags = 0;
        string bullseyeUidRef = "";

        // --- Marker accumulators ---
        bool hasMarkerData = false;
        uint markerColorArgb = 0;
        bool markerReadiness = false;
        string markerParentUid = "", markerParentType = "", markerParentCallsign = "", markerIconset = "";

        // --- Range and bearing accumulators ---
        bool hasRabData = false;
        int rabAnchorLatI = 0, rabAnchorLonI = 0;
        string rabAnchorUid = "";
        uint rabRangeCm = 0, rabBearingCdeg = 0;

        // --- Route accumulators ---
        bool hasRouteData = false;
        var routeLinksAbs = new List<(int latI, int lonI, string uid, string callsign, uint linkType)>();
        bool routeTruncated = false;
        string routePrefix = "";
        Route.Types.Method routeMethod = Route.Types.Method.Unspecified;
        Route.Types.Direction routeDirection = Route.Types.Direction.Unspecified;

        // --- CasevacReport accumulators ---
        bool hasCasevacData = false;
        var casevacPrecedence = CasevacReport.Types.Precedence.Unspecified;
        uint casevacEquipmentFlags = 0;
        uint casevacLitterPatients = 0, casevacAmbulatoryPatients = 0;
        var casevacSecurity = CasevacReport.Types.Security.Unspecified;
        var casevacHlzMarking = CasevacReport.Types.HlzMarking.Unspecified;
        string casevacZoneMarker = "";
        uint casevacUsMilitary = 0, casevacUsCivilian = 0;
        uint casevacNonUsMilitary = 0, casevacNonUsCivilian = 0;
        uint casevacEpw = 0, casevacChild = 0;
        uint casevacTerrainFlags = 0;
        string casevacFrequency = "";
        // v2.x medline extensions
        string casevacTitle = "", casevacMedlineRemarks = "";
        uint casevacUrgentCount = 0, casevacUrgentSurgicalCount = 0;
        uint casevacPriorityCount = 0, casevacRoutineCount = 0, casevacConvenienceCount = 0;
        string casevacEquipmentDetail = "", casevacZoneProtectedCoord = "";
        string casevacTerrainSlopeDir = "", casevacTerrainOtherDetail = "";
        string casevacMarkedBy = "";
        string casevacObstacles = "", casevacWindsAreFrom = "";
        string casevacFriendlies = "", casevacEnemy = "", casevacHlzRemarks = "";
        var casevacZmist = new List<ZMistEntry>();

        // --- EmergencyAlert accumulators ---
        bool hasEmergencyData = false;
        var emergencyTypeEnum = EmergencyAlert.Types.Type.Unspecified;
        string emergencyAuthoringUid = "";
        string emergencyCancelReferenceUid = "";

        // --- TaskRequest accumulators ---
        bool hasTaskData = false;
        string taskTypeTag = "";
        string taskTargetUid = "";
        string taskAssigneeUid = "";
        var taskPriority = TaskRequest.Types.Priority.Unspecified;
        var taskStatus = TaskRequest.Types.Status.Unspecified;
        string taskNote = "";

        // --- GeoChat receipt accumulators ---
        string chatReceiptForUid = "";
        var chatReceiptType = GeoChat.Types.ReceiptType.None;

        void HandleLink(XElement el)
        {
            var linkUid = el.Attribute("uid")?.Value;
            var pointAttr = el.Attribute("point")?.Value;
            var linkType = el.Attribute("type")?.Value ?? "";
            var relation = el.Attribute("relation")?.Value ?? "";
            var linkCallsign = el.Attribute("callsign")?.Value ?? "";
            var parentCallsign = el.Attribute("parent_callsign")?.Value ?? "";

            var isStyleLink = linkType.StartsWith("b-x-KmlStyle") ||
                (linkUid != null && linkUid.EndsWith(".Style"));
            if (isStyleLink) return;

            if (pointAttr != null)
            {
                var parts = pointAttr.Split(',');
                if (parts.Length < 2) return;
                // Trim whitespace — iTAK uses "lat, lon" with a space after comma
                if (!double.TryParse(parts[0].Trim(), NumberStyles.Float | NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var plat) || !double.TryParse(parts[1].Trim(), NumberStyles.Float | NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var plon)) return;
                var plati = ScaleLatitudeI(plat);
                var ploni = ScaleLongitudeI(plon);

                if (typeStr == "u-rb-a")
                {
                    if (rabAnchorLatI == 0 && rabAnchorLonI == 0)
                    {
                        rabAnchorLatI = plati;
                        rabAnchorLonI = ploni;
                        if (linkUid != null) rabAnchorUid = linkUid;
                    }
                    hasRabData = true;
                }
                else if ((linkType == "b-m-p-w" || linkType == "b-m-p-c") && typeStr == "b-m-r")
                {
                    if (routeLinksAbs.Count < MaxRouteLinks)
                    {
                        routeLinksAbs.Add((plati, ploni, linkUid ?? "", linkCallsign,
                            linkType == "b-m-p-c" ? 1u : 0u));
                    }
                    else
                    {
                        routeTruncated = true;
                    }
                    hasRouteData = true;
                }
                else
                {
                    if (verticesAbs.Count < MaxVertices)
                    {
                        verticesAbs.Add((plati, ploni));
                        hasShapeData = true;
                    }
                    else
                    {
                        verticesTruncated = true;
                    }
                }
            }
            else if (linkUid != null && relation == "p-p" && linkType.Length > 0)
            {
                // Chat receipts: <link uid="…original-message-uid…"
                // relation="p-p" type="b-t-f"/> on a b-t-f-d or b-t-f-r
                // event is a receipt pointing at the acknowledged message.
                if (typeStr == "b-t-f-d" || typeStr == "b-t-f-r")
                {
                    if (chatReceiptForUid.Length == 0) chatReceiptForUid = linkUid;
                    chatReceiptType = typeStr == "b-t-f-d"
                        ? GeoChat.Types.ReceiptType.Delivered
                        : GeoChat.Types.ReceiptType.Read;
                    hasChat = true;
                }
                else if (typeStr == "t-s")
                {
                    // Task target link: first non-self-ref p-p link on
                    // a t-s event is the target being tasked.
                    if (taskTargetUid.Length == 0) taskTargetUid = linkUid;
                    hasTaskData = true;
                }
                else if (typeStr.StartsWith("b-a-"))
                {
                    // Emergency links: a b-a-* event may carry two p-p links:
                    //   1. authoring link (type a-f-*): who raised the alert
                    //   2. cancel-reference link (type b-a-*): the alert being cancelled
                    if (linkType.StartsWith("b-a-"))
                    {
                        if (emergencyCancelReferenceUid.Length == 0) emergencyCancelReferenceUid = linkUid;
                    }
                    else
                    {
                        if (emergencyAuthoringUid.Length == 0) emergencyAuthoringUid = linkUid;
                    }
                    hasEmergencyData = true;
                }
                else if (typeStr.StartsWith("a-f-G-U-C")
                         || typeStr == "t-x-d-d"
                         || typeStr == "b-r-f-h-c")
                {
                    // Skip marker detection when:
                    // - cotType is a PLI (a-f-G-U-C / a-f-G-U-C-I) — the link is a self-ref, not a parent
                    // - cotType is a delete event (t-x-d-d) — the link references what to delete
                    // - cotType is casevac (b-r-f-h-c) — the link is the patient's parent ref, not a marker
                    // Don't set hasMarkerData — these types have their own classification.
                }
                else
                {
                    markerParentUid = linkUid;
                    markerParentType = linkType;
                    if (parentCallsign.Length > 0) markerParentCallsign = parentCallsign;
                    hasMarkerData = true;
                }
            }
        }

        foreach (var el in detail.Elements())
        {
            switch (el.Name.LocalName)
            {
                case "contact":
                    pkt.Callsign = el.Attribute("callsign")?.Value ?? "";
                    // The endpoint attribute is never carried — saves ~20 wire bytes.
                    // Over the mesh a contact is always replied to via the server
                    // stream, so a peer's concrete endpoint isn't reachable by other
                    // mesh members; forwarding it only makes the receiving client
                    // dial a socket it can't open.
                    if (el.Attribute("phone") is { } ph) pkt.Phone = ph.Value;
                    break;
                case "__group":
                    if (el.Attribute("name")?.Value is { } tn && TeamMap.TryGetValue(tn, out var tv)) pkt.Team = tv;
                    if (el.Attribute("role")?.Value is { } rn && RoleMap.TryGetValue(rn, out var rv)) pkt.Role = rv;
                    break;
                case "status":
                    if (el.Attribute("battery")?.Value is { } bat && uint.TryParse(bat, NumberStyles.Integer, CultureInfo.InvariantCulture, out var b))
                        pkt.Battery = b;
                    if (el.Attribute("readiness")?.Value == "true") markerReadiness = true;
                    break;
                case "track":
                    // Proto field is uint32 (cm/s for speed, deg*100 for
                    // course). ATAK emits speed="-1.0" for stationary /
                    // unknown targets; casting a negative double to uint
                    // in C# is undefined behavior (typically wraps to a
                    // huge value). Clamp to 0 first.
                    var spdCs = double.Parse(el.Attribute("speed")?.Value ?? "0", CultureInfo.InvariantCulture) * 100;
                    var crsCs = double.Parse(el.Attribute("course")?.Value ?? "0", CultureInfo.InvariantCulture) * 100;
                    pkt.Speed = (uint)Math.Max(0, RoundToInt(spdCs));
                    pkt.Course = (uint)Math.Max(0, RoundToInt(crsCs));
                    break;
                case "takv":
                    pkt.TakVersion = el.Attribute("version")?.Value ?? "";
                    pkt.TakDevice = el.Attribute("device")?.Value ?? "";
                    pkt.TakPlatform = el.Attribute("platform")?.Value ?? "";
                    pkt.TakOs = el.Attribute("os")?.Value ?? "";
                    break;
                case "precisionlocation":
                    pkt.GeoSrc = ParseGeoSrc(el.Attribute("geopointsrc")?.Value);
                    pkt.AltSrc = ParseGeoSrc(el.Attribute("altsrc")?.Value);
                    break;
                case "uid": case "UID":
                    if (el.Attribute("Droid") is { } d) pkt.DeviceCallsign = d.Value;
                    break;
                case "_radio":
                    if (el.Attribute("rssi")?.Value is { } rssi)
                    { rssiX10 = RoundToInt(double.Parse(rssi, CultureInfo.InvariantCulture) * 10); hasAircraft = true; }
                    gps = el.Attribute("gps")?.Value == "true";
                    break;
                case "_aircot_":
                    hasAircraft = true;
                    icao = el.Attribute("icao")?.Value ?? "";
                    reg = el.Attribute("reg")?.Value ?? "";
                    flight = el.Attribute("flight")?.Value ?? "";
                    category = el.Attribute("cat")?.Value ?? "";
                    cotHostId = el.Attribute("cot_host_id")?.Value ?? "";
                    break;
                case "__chat":
                    hasChat = true;
                    chatToCs = el.Attribute("senderCallsign")?.Value;
                    // "All Chat Rooms" is the broadcast sentinel — omit from proto
                    // so the field costs 0 bytes on the wire instead of 16.
                    var chatId = el.Attribute("id")?.Value;
                    chatTo = chatId == "All Chat Rooms" ? null : chatId;
                    break;
                case "remarks":
                    remarksText = el.Value.Trim();
                    break;
                // --- TAKTALK m-t-t children ---
                case "text" when typeStr == "m-t-t":
                    hasTakTalk = true;
                    talkText = el.Value.Trim();
                    break;
                case "chatroom-id" when typeStr == "m-t-t":
                    hasTakTalk = true;
                    talkChatroomId = el.Value.Trim();
                    break;
                case "chatroom-id" when typeStr == "y-":
                    hasRoomData = true;
                    roomDataId = el.Value.Trim();
                    break;
                case "lang" when typeStr == "m-t-t":
                    hasTakTalk = true;
                    talkLang = el.Value.Trim();
                    break;
                case "voice" when typeStr == "m-t-t":
                    // Empty marker — presence alone sets the flag.
                    hasTakTalk = true;
                    fromVoice = true;
                    break;
                case "callsign" when typeStr == "m-t-t":
                    // TAKTALK m-t-t carries the sender callsign as a direct
                    // child <callsign>SENDER</callsign> of <detail>, distinct
                    // from the <contact callsign=...> attribute used by PLI /
                    // chat.  Without this, the rebuild on the receive side
                    // emits no <callsign>, and the TAKTALK plugin silently
                    // drops the message instead of TTS-playing it.
                    hasTakTalk = true;
                    pkt.Callsign = el.Value.Trim();
                    break;
                // --- TAKTALK b-t-f sidecars (fire only alongside <__chat>) ---
                case "Ea" when hasChat:
                    chatLang = el.Value.Trim();
                    break;
                case "roomId" when hasChat:
                    chatRoomId = el.Value.Trim();
                    break;
                case "voice_profile_id" when hasChat:
                    chatHasVoiceProfile = true;
                    chatVoiceProfileId = el.Value.Trim();
                    break;
                // --- TAKTALK y- room broadcast children ---
                case "sender-callsign" when typeStr == "y-":
                    // v0.3.2: route sender identity to envelope pkt.Callsign
                    // rather than the deprecated payload field. The builder
                    // reconstitutes <sender-callsign> from pkt.Callsign so
                    // the duplicate wire byte is reclaimed.
                    hasRoomData = true;
                    pkt.Callsign = el.Value.Trim();
                    break;
                case "chatroom-name" when typeStr == "y-":
                    hasRoomData = true;
                    roomName = el.Value.Trim();
                    break;
                case "chatroom-participants" when typeStr == "y-":
                    hasRoomData = true;
                    var raw = el.Value.Trim();
                    if (raw.Length > 0)
                    {
                        roomParticipants = raw.Split(',')
                            .Select(p => p.Trim())
                            .Where(p => p.Length > 0)
                            .ToList();
                    }
                    break;
                // <marti><dest callsign='X'/><dest callsign='Y'/>…</marti>
                // ATAK directed-routing element — payload-agnostic. Captured
                // for any event type with named recipients. TAKTALK gates
                // voice TTS on the dest list matching the receiver's
                // callsign so dropping this on round-trip silently breaks
                // voice end-to-end.
                case "marti":
                    foreach (var dest in el.Elements("dest"))
                    {
                        var cs = dest.Attribute("callsign")?.Value;
                        if (!string.IsNullOrEmpty(cs))
                            martiDests.Add(cs);
                    }
                    break;
                // <environment temperature=".." windDirection=".." windSpeed=".."/>
                // Payload-agnostic weather annotation. Set only when at least one
                // attribute parses, so an element with none keeps an earlier one.
                case "environment":
                    var envTemp = ToDoubleOrNull(el.Attribute("temperature")?.Value);
                    var envWindDir = ToIntOrNull(el.Attribute("windDirection")?.Value);
                    var envWindSpeed = ToDoubleOrNull(el.Attribute("windSpeed")?.Value);
                    if (envTemp.HasValue || envWindDir.HasValue || envWindSpeed.HasValue)
                    {
                        // uint32 fields take the Int32's two's-complement bits, which is
                        // what Wire writes for Kotlin's Int, so the bytes match Kotlin's.
                        pkt.Environment = new TAKEnvironment
                        {
                            TemperatureCX10 = envTemp.HasValue ? RoundToInt(envTemp.Value * 10) : 0,
                            WindDirectionDeg = envWindDir.HasValue ? unchecked((uint)envWindDir.Value) : 0,
                            WindSpeedCmS = envWindSpeed.HasValue ? unchecked((uint)RoundToInt(envWindSpeed.Value * 100)) : 0,
                        };
                    }
                    break;
                // <sensor azimuth=".." range=".." fov=".." vfov=".." elevation=".."
                // roll=".." model=".."/> FOV cone, payload-agnostic. Present even with
                // no attributes, and the last one wins. type is never read from the
                // XML: it is always inferred from model.
                case "sensor":
                    var sensorModel = el.Attribute("model")?.Value ?? "";
                    var sensorFov = new SensorFov
                    {
                        Type = InferSensorType(sensorModel),
                        AzimuthDeg = unchecked((uint)(RoundedAttr(el, "azimuth") ?? 270)),
                        FovHorizontalDeg = unchecked((uint)(RoundedAttr(el, "fov") ?? 45)),
                        FovVerticalDeg = unchecked((uint)(RoundedAttr(el, "vfov") ?? 0)),
                        ElevationDeg = RoundedAttr(el, "elevation") ?? 0,
                        RollDeg = RoundedAttr(el, "roll") ?? 0,
                        Model = sensorModel,
                    };
                    // range_m is proto3 optional: left unset unless it parses, so a
                    // range="0" stays present and a missing one stays absent.
                    if (RoundedAttr(el, "range") is { } sensorRange)
                        sensorFov.RangeM = unchecked((uint)sensorRange);
                    pkt.SensorFov = sensorFov;
                    break;
                // <__detection .../> passive-sensor detection, payload-agnostic like the
                // two annotations above. Present even with no attributes, and the last one
                // wins. The event's <point ce> backs up its cep.
                case DetectionXml.Element:
                    pkt.Detection = DetectionXml.Parse(el, point?.Attribute("ce")?.Value);
                    break;
                case "link":
                    HandleLink(el);
                    break;
                case "shape":
                    hasShapeData = true;
                    var ellipse = el.Element("ellipse");
                    if (ellipse != null)
                    {
                        var majorM = double.Parse(ellipse.Attribute("major")?.Value ?? "0", CultureInfo.InvariantCulture);
                        var minorM = double.Parse(ellipse.Attribute("minor")?.Value ?? "0", CultureInfo.InvariantCulture);
                        shapeMajorCm = (uint)Math.Max(0, RoundToInt(majorM * 100));
                        shapeMinorCm = (uint)Math.Max(0, RoundToInt(minorM * 100));
                        if (uint.TryParse(ellipse.Attribute("angle")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var ang))
                            shapeAngleDeg = ang;
                    }
                    break;
                case "strokeColor":
                    sawStrokeColor = true;
                    if (int.TryParse(el.Attribute("value")?.Value, NumberStyles.Integer | NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var sv))
                        strokeColorArgb = unchecked((uint)sv);
                    hasShapeData = true;
                    break;
                case "strokeWeight":
                    if (double.TryParse(el.Attribute("value")?.Value, NumberStyles.Float | NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var sw))
                        strokeWeightX10 = (uint)Math.Max(0, RoundToInt(sw * 10));
                    hasShapeData = true;
                    break;
                case "fillColor":
                    sawFillColor = true;
                    if (int.TryParse(el.Attribute("value")?.Value, NumberStyles.Integer | NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var fv))
                        fillColorArgb = unchecked((uint)fv);
                    hasShapeData = true;
                    break;
                case "labels_on":
                    labelsOn = el.Attribute("value")?.Value == "true";
                    break;
                case "color":
                    if (int.TryParse(el.Attribute("argb")?.Value, NumberStyles.Integer | NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var cv))
                        markerColorArgb = unchecked((uint)cv);
                    hasMarkerData = true;
                    break;
                case "usericon":
                    markerIconset = el.Attribute("iconsetpath")?.Value ?? "";
                    if (markerIconset.Length > 0) hasMarkerData = true;
                    break;
                case "bullseye":
                    hasShapeData = true;
                    if (double.TryParse(el.Attribute("distance")?.Value, NumberStyles.Float | NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var dist))
                        bullseyeDistanceDm = (uint)Math.Max(0, RoundToInt(dist * 10));
                    bullseyeBearingRef = BearingRefMap.GetValueOrDefault(
                        el.Attribute("bearingRef")?.Value ?? "", 0u);
                    uint flags = 0;
                    if (el.Attribute("rangeRingVisible")?.Value == "true") flags |= 0x01;
                    if (el.Attribute("hasRangeRings")?.Value == "true") flags |= 0x02;
                    if (el.Attribute("edgeToCenter")?.Value == "true") flags |= 0x04;
                    if (el.Attribute("mils")?.Value == "true") flags |= 0x08;
                    bullseyeFlags = flags;
                    bullseyeUidRef = el.Attribute("bullseyeUID")?.Value ?? "";
                    break;
                case "range":
                    if (double.TryParse(el.Attribute("value")?.Value, NumberStyles.Float | NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var rangeVal))
                        rabRangeCm = (uint)Math.Max(0, RoundToInt(rangeVal * 100));
                    hasRabData = true;
                    break;
                case "bearing":
                    if (double.TryParse(el.Attribute("value")?.Value, NumberStyles.Float | NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var bearingVal))
                        rabBearingCdeg = (uint)Math.Max(0, RoundToInt(bearingVal * 100));
                    hasRabData = true;
                    break;
                case "__routeinfo":
                    hasRouteData = true;
                    break;
                case "link_attr":
                    hasRouteData = true;
                    routePrefix = el.Attribute("prefix")?.Value ?? "";
                    routeMethod = RouteMethodMap.GetValueOrDefault(
                        el.Attribute("method")?.Value ?? "", Route.Types.Method.Unspecified);
                    routeDirection = RouteDirectionMap.GetValueOrDefault(
                        el.Attribute("direction")?.Value ?? "", Route.Types.Direction.Unspecified);
                    if (el.Attribute("stroke")?.Value is { } swAttr &&
                        uint.TryParse(swAttr, NumberStyles.Integer, CultureInfo.InvariantCulture, out var swVal) && swVal > 0)
                        strokeWeightX10 = swVal * 10;
                    break;
                // --- CasevacReport (9-line MEDEVAC) -----------------------
                // ATAK writes a <_medevac_> element with ~25 attributes for
                // the 9-line fields.  We map the structured ones; the rest
                // are captured by the envelope (contact, location, freq).
                case "_medevac_":
                    hasCasevacData = true;
                    casevacPrecedence = ParseCasevacEnum(el.Attribute("precedence")?.Value, PrecedenceMap);
                    // Equipment bitfield flags
                    uint eqFlags = 0;
                    // ATAK's MedLine writes "equipment_none"; "none" is still read.
                    if (el.Attribute("none")?.Value == "true" || el.Attribute("equipment_none")?.Value == "true") eqFlags |= 0x01;
                    if (el.Attribute("hoist")?.Value == "true") eqFlags |= 0x02;
                    if (el.Attribute("extraction_equipment")?.Value == "true") eqFlags |= 0x04;
                    if (el.Attribute("ventilator")?.Value == "true") eqFlags |= 0x08;
                    if (el.Attribute("blood")?.Value == "true") eqFlags |= 0x10;
                    if (el.Attribute("equipment_other")?.Value == "true") eqFlags |= 0x20;
                    casevacEquipmentFlags = eqFlags;
                    if (uint.TryParse(el.Attribute("litter")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var lit))
                        casevacLitterPatients = lit;
                    if (uint.TryParse(el.Attribute("ambulatory")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var amb))
                        casevacAmbulatoryPatients = amb;
                    casevacSecurity = ParseMedlineChoice(el.Attribute("security")?.Value, SecurityMap, 4);
                    casevacHlzMarking = ParseMedlineChoice(el.Attribute("hlz_marking")?.Value, HlzMarkingMap, 5);
                    casevacZoneMarker = el.Attribute("zone_prot_marker")?.Value ?? "";
                    if (uint.TryParse(el.Attribute("us_military")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var usMil))
                        casevacUsMilitary = usMil;
                    if (uint.TryParse(el.Attribute("us_civilian")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var usCiv))
                        casevacUsCivilian = usCiv;
                    // Both `non_us_military` (older) and `nonus_military` (newer) spellings exist.
                    if (uint.TryParse(el.Attribute("non_us_military")?.Value ?? el.Attribute("nonus_military")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var nonUsMil))
                        casevacNonUsMilitary = nonUsMil;
                    if (uint.TryParse(el.Attribute("non_us_civilian")?.Value ?? el.Attribute("nonus_civilian")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var nonUsCiv))
                        casevacNonUsCivilian = nonUsCiv;
                    if (uint.TryParse(el.Attribute("epw")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var epw))
                        casevacEpw = epw;
                    if (uint.TryParse(el.Attribute("child")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var child))
                        casevacChild = child;
                    // Terrain bitfield flags
                    uint tfFlags = 0;
                    if (el.Attribute("terrain_slope")?.Value == "true") tfFlags |= 0x01;
                    if (el.Attribute("terrain_rough")?.Value == "true") tfFlags |= 0x02;
                    if (el.Attribute("terrain_loose")?.Value == "true") tfFlags |= 0x04;
                    if (el.Attribute("terrain_trees")?.Value == "true") tfFlags |= 0x08;
                    if (el.Attribute("terrain_wires")?.Value == "true") tfFlags |= 0x10;
                    if (el.Attribute("terrain_other")?.Value == "true") tfFlags |= 0x20;
                    casevacTerrainFlags = tfFlags;
                    casevacFrequency = el.Attribute("freq")?.Value ?? "";
                    // --- v2.x medline extensions -----------------------------
                    casevacTitle = el.Attribute("title")?.Value ?? "";
                    casevacMedlineRemarks = el.Attribute("medline_remarks")?.Value ?? "";
                    if (uint.TryParse(el.Attribute("urgent")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var urgentCnt))
                        casevacUrgentCount = urgentCnt;
                    if (uint.TryParse(el.Attribute("urgent_surgical")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var urgentSurgicalCnt))
                        casevacUrgentSurgicalCount = urgentSurgicalCnt;
                    if (uint.TryParse(el.Attribute("priority")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var priorityCnt))
                        casevacPriorityCount = priorityCnt;
                    if (uint.TryParse(el.Attribute("routine")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var routineCnt))
                        casevacRoutineCount = routineCnt;
                    if (uint.TryParse(el.Attribute("convenience")?.Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out var convCnt))
                        casevacConvenienceCount = convCnt;
                    casevacEquipmentDetail = el.Attribute("equipment_detail")?.Value ?? "";
                    casevacZoneProtectedCoord = el.Attribute("zone_protected_coord")?.Value ?? "";
                    casevacTerrainSlopeDir = el.Attribute("terrain_slope_dir")?.Value ?? "";
                    casevacTerrainOtherDetail = el.Attribute("terrain_other_detail")?.Value ?? "";
                    casevacMarkedBy = el.Attribute("marked_by")?.Value ?? "";
                    casevacObstacles = el.Attribute("obstacles")?.Value ?? "";
                    casevacWindsAreFrom = el.Attribute("winds_are_from")?.Value ?? "";
                    casevacFriendlies = el.Attribute("friendlies")?.Value ?? "";
                    casevacEnemy = el.Attribute("enemy")?.Value ?? "";
                    casevacHlzRemarks = el.Attribute("hlz_remarks")?.Value ?? "";
                    // <zMistsMap> children — each <zMist> is one patient record
                    var zmistsMapEl = el.Element("zMistsMap");
                    if (zmistsMapEl is not null)
                    {
                        foreach (var zEl in zmistsMapEl.Elements("zMist"))
                        {
                            casevacZmist.Add(new ZMistEntry
                            {
                                Title = zEl.Attribute("title")?.Value ?? "",
                                Z = zEl.Attribute("z")?.Value ?? "",
                                M = zEl.Attribute("m")?.Value ?? "",
                                I = zEl.Attribute("i")?.Value ?? "",
                                S = zEl.Attribute("s")?.Value ?? "",
                                T = zEl.Attribute("t")?.Value ?? "",
                            });
                        }
                    }
                    break;
                // --- EmergencyAlert ---------------------------------------
                // ATAK writes: <emergency type="911 Alert"/> or
                //              <emergency cancel="true"/>
                case "emergency":
                    hasEmergencyData = true;
                    if (el.Attribute("type")?.Value is { } eTypeAttr &&
                        EmergencyTypeMap.TryGetValue(eTypeAttr, out var eTypeVal))
                        emergencyTypeEnum = eTypeVal;
                    else
                        emergencyTypeEnum = EmergencyTypeFromCotType(typeStr);
                    if (el.Attribute("cancel")?.Value == "true")
                        emergencyTypeEnum = EmergencyAlert.Types.Type.Cancel;
                    break;
                // --- TaskRequest ------------------------------------------
                // ATAK writes: <task type="engage" priority="High"
                //   status="Pending" note="…" assignee="…"/>
                // (Element name varies — also sometimes "_task_".)
                case "task":
                case "_task_":
                    hasTaskData = true;
                    taskTypeTag = el.Attribute("type")?.Value ?? "";
                    if (el.Attribute("priority")?.Value is { } tpStr &&
                        TaskPriorityMap.TryGetValue(tpStr, out var tpVal))
                        taskPriority = tpVal;
                    if (el.Attribute("status")?.Value is { } tsStr &&
                        TaskStatusMap.TryGetValue(tsStr, out var tsVal))
                        taskStatus = tsVal;
                    if (el.Attribute("note")?.Value is { } noteAttr && noteAttr.Length > 0)
                        taskNote = noteAttr;
                    if (el.Attribute("assignee")?.Value is { } assigneeAttr && assigneeAttr.Length > 0)
                        taskAssigneeUid = assigneeAttr;
                    break;
            }
        }

        // Parse ICAO from remarks
        if (string.IsNullOrEmpty(icao) && !string.IsNullOrEmpty(remarksText))
        {
            var m = IcaoRegex.Match(remarksText);
            if (m.Success)
            {
                hasAircraft = true; icao = m.Groups[1].Value;
                reg = RegRegex.Match(remarksText).Groups[1].Value;
                flight = FlightRegex.Match(remarksText).Groups[1].Value;
                acType = AcTypeRegex.Match(remarksText).Groups[1].Value;
                var sq = SquawkRegex.Match(remarksText);
                if (sq.Success) squawk = uint.Parse(sq.Groups[1].Value, CultureInfo.InvariantCulture);
                if (string.IsNullOrEmpty(category))
                    category = CategoryRegex.Match(remarksText).Groups[1].Value;
            }
        }

        // Derive DrawnShape.StyleMode from stroke/fill presence flags.
        DrawnShape.Types.StyleMode shapeStyle;
        if (sawStrokeColor && sawFillColor)
            shapeStyle = DrawnShape.Types.StyleMode.StrokeAndFill;
        else if (sawStrokeColor)
            shapeStyle = DrawnShape.Types.StyleMode.StrokeOnly;
        else if (sawFillColor)
            shapeStyle = DrawnShape.Types.StyleMode.FillOnly;
        else
            shapeStyle = DrawnShape.Types.StyleMode.Unspecified;

        // CoT-type-based payload fallback classification for events that
        // don't carry explicit detail elements (e.g. a minimal emergency
        // alert with only <contact> + <remarks>, or a casevac with only
        // <contact> + <remarks> but no <_medevac_> element).
        if (!hasEmergencyData && typeStr.StartsWith("b-a-"))
        {
            hasEmergencyData = true;
            if (emergencyTypeEnum == EmergencyAlert.Types.Type.Unspecified)
                emergencyTypeEnum = EmergencyTypeFromCotType(typeStr);
        }
        if (!hasCasevacData && typeStr == "b-r-f-h-c")
        {
            hasCasevacData = true;
        }

        // Delete events (t-x-d-d) short-circuit everything — their <link>
        // references what to delete, not a marker parent.
        bool isDeleteEvent = typeStr == "t-x-d-d";

        // Payload priority: delete > chat > aircraft > route > rab > shape >
        // marker > casevac > emergency > task > pli.
        //
        // Chat wins next to keep parity with pre-v2 behavior; chat receipts
        // (b-t-f-d / b-t-f-r) ride on the same Chat variant with receipt
        // fields populated.
        if (isDeleteEvent)
        {
            // delete events carry no payload variant — implicit PLI
        }
        else if (hasRoomData && typeStr == "y-")
        {
            // TAKTALK y- room/membership broadcast checked before chat so a
            // y- event with a UUID <chatroom-id> can't be reinterpreted.
            // v0.3.2: SenderCallsign is deprecated — sender identity lives
            // on envelope pkt.Callsign, routed from <sender-callsign> on
            // parse and reconstituted on build.
            var room = new TakTalkRoomData
            {
                RoomId = roomDataId,
                RoomName = roomName,
            };
            if (roomParticipants.Count > 0) room.Participants.AddRange(roomParticipants);
            pkt.TaktalkRoom = room;
        }
        else if (hasTakTalk && typeStr == "m-t-t")
        {
            pkt.Taktalk = new TakTalkMessage
            {
                Text = talkText,
                ChatroomId = talkChatroomId,
                Lang = talkLang,
                FromVoice = fromVoice,
            };
        }
        else if (hasChat)
        {
            var chat = new GeoChat { Message = remarksText };
            if (chatTo != null) chat.To = chatTo;
            if (chatToCs != null) chat.ToCallsign = chatToCs;
            if (chatReceiptForUid.Length > 0) chat.ReceiptForUid = chatReceiptForUid;
            if (chatReceiptType != GeoChat.Types.ReceiptType.None) chat.ReceiptType = chatReceiptType;
            // TAKTALK sidecars — empty / false on regular ATAK GeoChat.
            // proto3-optional means setting voice_profile_id to "" still
            // marks it as present (the empty <voice_profile_id/> marker).
            if (chatLang.Length > 0) chat.Lang = chatLang;
            if (chatRoomId.Length > 0) chat.RoomId = chatRoomId;
            if (chatHasVoiceProfile) chat.VoiceProfileId = chatVoiceProfileId;
            pkt.Chat = chat;
        }
        else if (hasAircraft)
        {
            pkt.Aircraft = new AircraftTrack
            {
                Icao = icao, Registration = reg, Flight = flight,
                AircraftType = acType, Squawk = squawk, Category = category,
                RssiX10 = rssiX10, Gps = gps, CotHostId = cotHostId,
            };
        }
        else if (hasRouteData && routeLinksAbs.Count > 0)
        {
            var route = new Route
            {
                Method = routeMethod,
                Direction = routeDirection,
                Prefix = routePrefix,
                StrokeWeightX10 = strokeWeightX10,
                Truncated = routeTruncated,
            };
            foreach (var (lat, lon, luid, lcs, lt) in routeLinksAbs)
            {
                route.Links.Add(new Route.Types.Link
                {
                    Point = new CotGeoPoint
                    {
                        LatDeltaI = lat - pkt.LatitudeI,
                        LonDeltaI = lon - pkt.LongitudeI,
                    },
                    Uid = luid,
                    Callsign = lcs,
                    LinkType = lt,
                });
            }
            pkt.Route = route;
        }
        else if (hasRabData)
        {
            pkt.Rab = new RangeAndBearing
            {
                Anchor = new CotGeoPoint
                {
                    LatDeltaI = rabAnchorLatI - pkt.LatitudeI,
                    LonDeltaI = rabAnchorLonI - pkt.LongitudeI,
                },
                AnchorUid = rabAnchorUid,
                RangeCm = rabRangeCm,
                BearingCdeg = rabBearingCdeg,
                StrokeColor = AtakPalette.ArgbToTeam(strokeColorArgb),
                StrokeArgb = strokeColorArgb,
                StrokeWeightX10 = strokeWeightX10,
            };
        }
        else if (hasShapeData)
        {
            var shape = new DrawnShape
            {
                Kind = ShapeKindFromCotType(typeStr),
                Style = shapeStyle,
                MajorCm = shapeMajorCm,
                MinorCm = shapeMinorCm,
                AngleDeg = shapeAngleDeg,
                StrokeColor = AtakPalette.ArgbToTeam(strokeColorArgb),
                StrokeArgb = strokeColorArgb,
                StrokeWeightX10 = strokeWeightX10,
                FillColor = AtakPalette.ArgbToTeam(fillColorArgb),
                FillArgb = fillColorArgb,
                LabelsOn = labelsOn,
                Truncated = verticesTruncated,
                BullseyeDistanceDm = bullseyeDistanceDm,
                BullseyeBearingRef = bullseyeBearingRef,
                BullseyeFlags = bullseyeFlags,
                BullseyeUidRef = bullseyeUidRef,
            };
            // Vertices as two PACKED parallel delta columns (see atak.proto).
            foreach (var (lat, lon) in verticesAbs)
            {
                shape.VertexLatDeltas.Add(lat - pkt.LatitudeI);
                shape.VertexLonDeltas.Add(lon - pkt.LongitudeI);
            }
            pkt.Shape = shape;
        }
        // CASEVAC and emergency events are classified by their CoT type and must win over the
        // generic marker test: ATAK puts a <color> (and a parent <link>) on every CASEVAC, which
        // would otherwise send it as a plain Marker and drop the whole 9-line.
        else if (hasCasevacData)
        {
            var casevac = new CasevacReport
            {
                Precedence = casevacPrecedence,
                EquipmentFlags = casevacEquipmentFlags,
                LitterPatients = casevacLitterPatients,
                AmbulatoryPatients = casevacAmbulatoryPatients,
                Security = casevacSecurity,
                HlzMarking = casevacHlzMarking,
                ZoneMarker = casevacZoneMarker,
                UsMilitary = casevacUsMilitary,
                UsCivilian = casevacUsCivilian,
                NonUsMilitary = casevacNonUsMilitary,
                NonUsCivilian = casevacNonUsCivilian,
                Epw = casevacEpw,
                Child = casevacChild,
                TerrainFlags = casevacTerrainFlags,
                Frequency = casevacFrequency,
                // v2.x medline extensions
                Title = casevacTitle,
                MedlineRemarks = casevacMedlineRemarks,
                UrgentCount = casevacUrgentCount,
                UrgentSurgicalCount = casevacUrgentSurgicalCount,
                PriorityCount = casevacPriorityCount,
                RoutineCount = casevacRoutineCount,
                ConvenienceCount = casevacConvenienceCount,
                EquipmentDetail = casevacEquipmentDetail,
                ZoneProtectedCoord = casevacZoneProtectedCoord,
                TerrainSlopeDir = casevacTerrainSlopeDir,
                TerrainOtherDetail = casevacTerrainOtherDetail,
                MarkedBy = casevacMarkedBy,
                Obstacles = casevacObstacles,
                WindsAreFrom = casevacWindsAreFrom,
                Friendlies = casevacFriendlies,
                Enemy = casevacEnemy,
                HlzRemarks = casevacHlzRemarks,
            };
            casevac.Zmist.AddRange(casevacZmist);
            pkt.Casevac = casevac;
        }
        else if (hasEmergencyData)
        {
            pkt.Emergency = new EmergencyAlert
            {
                Type = emergencyTypeEnum != EmergencyAlert.Types.Type.Unspecified
                    ? emergencyTypeEnum
                    : EmergencyTypeFromCotType(typeStr),
                AuthoringUid = emergencyAuthoringUid,
                CancelReferenceUid = emergencyCancelReferenceUid,
            };
        }
        else if (hasMarkerData)
        {
            pkt.Marker = new Marker
            {
                Kind = MarkerKindFromCotType(typeStr, markerIconset),
                Color = AtakPalette.ArgbToTeam(markerColorArgb),
                ColorArgb = markerColorArgb,
                Readiness = markerReadiness,
                ParentUid = markerParentUid,
                ParentType = markerParentType,
                ParentCallsign = markerParentCallsign,
                Iconset = markerIconset,
            };
        }
        else if (hasTaskData)
        {
            pkt.Task = new TaskRequest
            {
                TaskType = taskTypeTag,
                TargetUid = taskTargetUid,
                AssigneeUid = taskAssigneeUid,
                Priority = taskPriority,
                Status = taskStatus,
                Note = taskNote,
            };
        }
        // else: implicit PLI — no payload variant set

        // For non-chat types, propagate remarksText as the top-level remarks field.
        // Chat uses GeoChat.Message for the text; remarks stays empty.
        if (!hasChat && !string.IsNullOrEmpty(remarksText))
            pkt.Remarks = remarksText;

        // Directed-routing recipients. Only attach the Marti message when
        // there is at least one destination; an empty marti is the same
        // as no marti (broadcast), and the wrapper costs wire bytes for
        // no benefit.
        if (martiDests.Count > 0)
        {
            var marti = new Marti();
            marti.DestCallsign.AddRange(martiDests);
            pkt.Marti = marti;
        }

        return pkt;
    }

    /// <summary>
    /// Extract the inner bytes of the <c>&lt;detail&gt;</c> element from a
    /// CoT XML event, exactly as they appear in the source — no XML
    /// normalization, no re-escaping.  Useful for callers that want to
    /// build a <c>raw_detail</c> fallback packet alongside the typed
    /// packet.
    /// </summary>
    /// <remarks>
    /// Returns an empty <c>byte[]</c> for events with a self-closing
    /// <c>&lt;detail/&gt;</c> or no <c>&lt;detail&gt;</c> at all.
    /// Receivers rehydrate the full event by wrapping these bytes in
    /// <c>&lt;detail&gt;…&lt;/detail&gt;</c>, so a byte-for-byte
    /// extraction is required to keep the round trip loss-free.
    /// </remarks>
    public static byte[] ExtractRawDetailBytes(string cotXml)
    {
        var match = DetailRegex.Match(cotXml);
        if (!match.Success) return Array.Empty<byte>();
        return System.Text.Encoding.UTF8.GetBytes(match.Groups[1].Value);
    }

    /// <summary>
    /// The low 14 bits of an ISO-8601 instant, for <c>TAKPacketV2.start_epoch_lo14</c>.
    /// </summary>
    /// <remarks>
    /// <para>Returns <c>null</c> for an absent or unparseable value rather than a
    /// sentinel: the field is optional on the wire precisely so "the sender did not
    /// supply one" is distinguishable from a legitimate zero, and a receiver that gets
    /// nothing falls back to its decode time.</para>
    /// <para>Returns <c>null</c> too when the instant is further from now than
    /// <see cref="StartEpoch.PastLimitSeconds"/> (or
    /// <see cref="StartEpoch.FutureToleranceSeconds"/> ahead), which is an hour, not the
    /// width of the window. That gate is what keeps a receiver out of the band where
    /// reconstruction is wrongly accepted.</para>
    /// <para>A timestamp with no zone designator is refused. ATAK's own parser would read
    /// it as GMT; inventing a zone is how a local-time stamp becomes a silent multi-hour
    /// error, so nothing is the honest answer.</para>
    /// </remarks>
    private static uint? ComputeStartEpochLo14(string instant)
    {
        if (string.IsNullOrEmpty(instant)) return null;
        // Parsed as DateTime, not DateTimeOffset, so the presence of a designator can be
        // read off Kind instead of guessed from the text. RoundtripKind yields Utc for a
        // Z form, Local for an offset-bearing one, and Unspecified only when there was no
        // designator at all, which is the one case to refuse. DateTimeOffset cannot do
        // this: it has no Kind, RoundtripKind is silently ignored on it, and an unzoned
        // stamp simply comes back carrying the host's offset, indistinguishable from a
        // stamp that really meant that offset.
        if (!DateTime.TryParse(
                instant,
                System.Globalization.CultureInfo.InvariantCulture,
                System.Globalization.DateTimeStyles.RoundtripKind,
                out var parsedDateTime))
        {
            return null;
        }
        if (parsedDateTime.Kind == DateTimeKind.Unspecified)
        {
            // No designator. AssumeUniversal is deliberately NOT set, and inventing the
            // host zone is exactly the silent multi-hour error this refuses.
            return null;
        }
        var parsed = new DateTimeOffset(parsedDateTime.ToUniversalTime(), TimeSpan.Zero);
        var seconds = parsed.ToUnixTimeSeconds();
        var age = DateTimeOffset.UtcNow.ToUnixTimeSeconds() - seconds;
        if (age < -StartEpoch.FutureToleranceSeconds || age > StartEpoch.PastLimitSeconds)
        {
            return null;
        }
        return StartEpoch.Truncate(seconds);
    }

    // --- <environment> / <sensor> number parsing ---------------------------
    // These follow the Kotlin parser's String.toDoubleOrNull(), String.toIntOrNull()
    // and Double.roundToInt(), so ordinary input serializes to Kotlin's bytes.

    // The fraction is its own group so that no digit run can be split between two
    // quantifiers, which would make a failed match backtrack in quadratic time.
    private static readonly Regex PlainDoubleRegex = new(
        @"^[\t\n\v\f\r ]*[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[\t\n\v\f\r ]*\z",
        RegexOptions.Compiled);

    private static readonly Regex PlainIntRegex = new(@"^[+-]?[0-9]+\z", RegexOptions.Compiled);

    /// <summary>
    /// Kotlin's <c>String.toDoubleOrNull()</c> for ordinary decimals: optional
    /// surrounding ASCII whitespace, an optional sign, digits with an optional
    /// fraction, and an optional exponent. Null for anything else, including the
    /// NaN and Infinity spellings (which fail the pattern) and an overflow such as
    /// <c>1e400</c> (which fails the finiteness check).
    /// </summary>
    internal static double? ToDoubleOrNull(string? s)
    {
        // Deliberate deviation: Kotlin keeps NaN and Infinity (roundToInt then throws or clamps); this reads both as absent.
        if (s == null || !PlainDoubleRegex.IsMatch(s)) return null;
        return double.TryParse(s, NumberStyles.Float, CultureInfo.InvariantCulture, out var d) && double.IsFinite(d)
            ? d : null;
    }

    /// <summary>
    /// Kotlin's <c>String.toIntOrNull()</c>, limited to ASCII digits: one optional
    /// leading sign, then digits only, no whitespace, and the value must fit an Int32.
    /// </summary>
    private static int? ToIntOrNull(string? s) =>
        s != null && PlainIntRegex.IsMatch(s)
            && int.TryParse(s, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var v)
            ? v : null;

    /// <summary>The named attribute parsed as a double and rounded, or null.</summary>
    private static int? RoundedAttr(XElement el, string name) =>
        ToDoubleOrNull(el.Attribute(name)?.Value) is { } d ? RoundToInt(d) : null;

    /// <summary>
    /// Coarse sensor category inferred from a free-form model string, matching
    /// Kotlin's <c>inferSensorType</c>. Substrings are tested in order, so
    /// "FLIR radar" is Thermal.
    /// </summary>
    private static SensorFov.Types.SensorType InferSensorType(string? model)
    {
        if (string.IsNullOrEmpty(model)) return SensorFov.Types.SensorType.Unspecified;
        var m = model.ToLowerInvariant();
        if (m.Contains("flir") || m.Contains("thermal") || m.Contains("boson"))
            return SensorFov.Types.SensorType.Thermal;
        if (m.Contains("laser") || m.Contains("lrf"))
            return SensorFov.Types.SensorType.Laser;
        if (m.Contains("nvg") || m.Contains("night"))
            return SensorFov.Types.SensorType.Nvg;
        // Only "radar" and "rf-": a bare "rf" is too common a substring.
        if (m.Contains("radar") || m.Contains("rf-"))
            return SensorFov.Types.SensorType.Rf;
        if (m.Contains("cam") || m.Contains("eo-") || m.Contains("optic"))
            return SensorFov.Types.SensorType.Camera;
        return SensorFov.Types.SensorType.Other;
    }

    /// <summary>
    /// Seconds from the event's <c>time</c> to its <c>stale</c>, computed as Kotlin does: each
    /// timestamp is rounded down to whole epoch seconds before subtracting, so 00.900 to 02.100
    /// is 2 seconds, where truncating the 1.2-second difference gives 1. Zero when stale is not
    /// after time, and capped at <see cref="int.MaxValue"/> (about 68 years): the Kotlin binding
    /// keeps stale_seconds in a signed Int, so it reads anything larger back as negative.
    /// </summary>
    private static uint ComputeStaleSeconds(string timeStr, string staleStr)
    {
        if (string.IsNullOrEmpty(timeStr) || string.IsNullOrEmpty(staleStr)) return 0;
        if (!DateTimeOffset.TryParse(timeStr, out var t) || !DateTimeOffset.TryParse(staleStr, out var s)) return 0;
        var diff = s.ToUnixTimeSeconds() - t.ToUnixTimeSeconds();
        return diff > 0 ? (uint)Math.Min(diff, int.MaxValue) : 0;
    }
}

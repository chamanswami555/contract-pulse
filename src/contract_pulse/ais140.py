"""Location packets in the style of AIS 140 tracking devices.

AIS 140 devices send an ASCII line that starts with `$`, holds comma-separated
fields and ends with `*` and a checksum. This module writes and reads one such
line for a location report. The field order below is this project's own
synthetic layout, built from the field names in public protocol documents. It
is not a certified implementation of any state's AIS 140 backend protocol.

Layout (20 fields between `$` and `*`):

    $<vendor>,<firmware>,<type>,<live>,<imei>,<reg>,<fix>,<date>,<time>,
     <lat>,<N|S>,<lon>,<E|W>,<speed>,<heading>,<sats>,<ignition>,<emergency>,
     <tamper>,<seq>*<checksum>

- type: NR normal, IN ignition on, IF ignition off, EA emergency, HP health
- live: L live, H history (sent late from device memory)
- date: DDMMYYYY, time: HHMMSS, both UTC
- lat, lon: decimal degrees, 6 places, with the hemisphere in the next field
- speed: km/h, 1 place; heading: degrees
- checksum: XOR of every byte between `$` and `*`, two upper-case hex digits
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import reduce

PACKET_TYPES = frozenset({"NR", "IN", "IF", "EA", "HP"})
FIELD_COUNT = 20
MAX_SPEED_KMH = 200.0
MAX_LINE_BYTES = 512


class PacketError(ValueError):
    """A packet that cannot be trusted. `reason` is a short machine-readable code."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True, slots=True)
class LocationPacket:
    vendor: str
    firmware: str
    packet_type: str
    live: bool
    imei: str
    registration: str
    fix: bool
    ts_ms: int
    lat: float
    lon: float
    speed_kmh: float
    heading_deg: float
    satellites: int
    ignition: bool
    emergency: bool
    tamper: bool
    seq: int


def checksum(body: str) -> str:
    """XOR of the bytes of `body`, as two upper-case hex digits."""
    return f"{reduce(lambda acc, b: acc ^ b, body.encode('ascii'), 0):02X}"


def encode(packet: LocationPacket) -> str:
    """Write a packet as one ASCII line (no line ending)."""
    when = datetime.fromtimestamp(packet.ts_ms / 1000, tz=UTC)
    fields = [
        packet.vendor,
        packet.firmware,
        packet.packet_type,
        "L" if packet.live else "H",
        packet.imei,
        packet.registration,
        "1" if packet.fix else "0",
        when.strftime("%d%m%Y"),
        when.strftime("%H%M%S"),
        f"{abs(packet.lat):.6f}",
        "N" if packet.lat >= 0 else "S",
        f"{abs(packet.lon):.6f}",
        "E" if packet.lon >= 0 else "W",
        f"{packet.speed_kmh:.1f}",
        f"{packet.heading_deg:.0f}",
        str(packet.satellites),
        "1" if packet.ignition else "0",
        "1" if packet.emergency else "0",
        "1" if packet.tamper else "0",
        str(packet.seq),
    ]
    body = ",".join(fields)
    return f"${body}*{checksum(body)}"


def _flag(value: str, name: str) -> bool:
    if value not in ("0", "1"):
        raise PacketError("bad_flag", name)
    return value == "1"


def _number(value: str, name: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise PacketError("bad_number", name) from None
    if number != number or number in (float("inf"), float("-inf")):
        raise PacketError("bad_number", name)
    return number


def parse(line: str) -> LocationPacket:
    """Read one line. Raises PacketError with a reason code if anything is wrong.

    The input is untrusted: every field is checked for type and range before a
    packet object is returned.
    """
    if len(line) > MAX_LINE_BYTES:
        raise PacketError("too_long")
    text = line.strip()
    if not text.isascii():
        raise PacketError("not_ascii")
    if not text.startswith("$") or text.count("*") != 1:
        raise PacketError("bad_frame")
    body, _, given = text[1:].partition("*")
    if given != checksum(body):
        raise PacketError("bad_checksum")
    fields = body.split(",")
    if len(fields) != FIELD_COUNT:
        raise PacketError("field_count", str(len(fields)))
    (
        vendor, firmware, packet_type, live, imei, registration, fix, date, time,
        lat, lat_hemisphere, lon, lon_hemisphere, speed, heading, satellites,
        ignition, emergency, tamper, seq,
    ) = fields  # fmt: skip

    if packet_type not in PACKET_TYPES:
        raise PacketError("bad_type", packet_type)
    if live not in ("L", "H"):
        raise PacketError("bad_live_flag")
    if len(imei) != 15 or not imei.isdigit():
        raise PacketError("bad_imei")
    if not registration or len(registration) > 16 or not registration.isalnum():
        raise PacketError("bad_registration")
    if len(date) != 8 or len(time) != 6 or not (date + time).isdigit():
        raise PacketError("bad_time")
    try:
        when = datetime.strptime(date + time, "%d%m%Y%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        raise PacketError("bad_time") from None
    if lat_hemisphere not in ("N", "S") or lon_hemisphere not in ("E", "W"):
        raise PacketError("bad_hemisphere")
    lat_value = _number(lat, "lat")
    lon_value = _number(lon, "lon")
    if not 0.0 <= lat_value <= 90.0 or not 0.0 <= lon_value <= 180.0:
        raise PacketError("bad_coordinate")
    speed_value = _number(speed, "speed")
    if not 0.0 <= speed_value <= MAX_SPEED_KMH:
        raise PacketError("bad_speed")
    heading_value = _number(heading, "heading")
    if not 0.0 <= heading_value <= 360.0:
        raise PacketError("bad_heading")
    if not satellites.isdigit() or not seq.isdigit():
        raise PacketError("bad_number", "satellites or seq")

    return LocationPacket(
        vendor=vendor,
        firmware=firmware,
        packet_type=packet_type,
        live=live == "L",
        imei=imei,
        registration=registration,
        fix=_flag(fix, "fix"),
        ts_ms=int(when.timestamp() * 1000),
        lat=lat_value if lat_hemisphere == "N" else -lat_value,
        lon=lon_value if lon_hemisphere == "E" else -lon_value,
        speed_kmh=speed_value,
        heading_deg=heading_value,
        satellites=int(satellites),
        ignition=_flag(ignition, "ignition"),
        emergency=_flag(emergency, "emergency"),
        tamper=_flag(tamper, "tamper"),
        seq=int(seq),
    )

from __future__ import annotations

import pytest

from contract_pulse.ais140 import LocationPacket, PacketError, checksum, encode, parse

PACKET = LocationPacket(
    vendor="SYNTH",
    firmware="1.0",
    packet_type="NR",
    live=True,
    imei="000000000000001",
    registration="SY01EB0001",
    fix=True,
    ts_ms=1_795_912_245_000,
    lat=12.951234,
    lon=77.601234,
    speed_kmh=22.5,
    heading_deg=87.0,
    satellites=12,
    ignition=True,
    emergency=False,
    tamper=False,
    seq=42,
)


def reason_of(line: str) -> str:
    with pytest.raises(PacketError) as caught:
        parse(line)
    return caught.value.reason


def reframe(fields: list[str]) -> str:
    """A line with a correct checksum for the given fields."""
    body = ",".join(fields)
    return f"${body}*{checksum(body)}"


def fields_of(line: str) -> list[str]:
    return line[1:].partition("*")[0].split(",")


def test_round_trip_keeps_every_field() -> None:
    assert parse(encode(PACKET)) == PACKET


def test_southern_and_western_hemispheres_round_trip() -> None:
    packet = LocationPacket(**{**_as_dict(PACKET), "lat": -33.865143, "lon": -151.2099})
    assert parse(encode(packet)) == packet


def test_one_changed_digit_in_the_speed_fails_the_checksum() -> None:
    line = encode(PACKET)
    assert ",22.5," in line
    assert reason_of(line.replace(",22.5,", ",92.5,")) == "bad_checksum"


def test_a_line_without_a_frame_is_refused() -> None:
    assert reason_of("hello") == "bad_frame"
    assert reason_of(encode(PACKET)[1:]) == "bad_frame"


def test_wrong_field_count_is_refused() -> None:
    assert reason_of(reframe(fields_of(encode(PACKET))[:-1])) == "field_count"


@pytest.mark.parametrize(
    ("index", "value", "reason"),
    [
        (2, "XX", "bad_type"),
        (3, "Q", "bad_live_flag"),
        (4, "12345", "bad_imei"),
        (4, "00000000000000A", "bad_imei"),
        (5, "SY01-EB", "bad_registration"),
        (6, "2", "bad_flag"),
        (7, "32132026", "bad_time"),
        (8, "256199", "bad_time"),
        (9, "91.000000", "bad_coordinate"),
        (9, "nan", "bad_number"),
        (10, "X", "bad_hemisphere"),
        (11, "181.000000", "bad_coordinate"),
        (13, "250.0", "bad_speed"),
        (13, "-1.0", "bad_speed"),
        (14, "400", "bad_heading"),
        (15, "many", "bad_number"),
    ],
)
def test_each_bad_field_is_refused_with_its_reason(index: int, value: str, reason: str) -> None:
    fields = fields_of(encode(PACKET))
    fields[index] = value
    assert reason_of(reframe(fields)) == reason


def test_a_very_long_line_is_refused_before_it_is_read() -> None:
    assert reason_of("$" + "9" * 600) == "too_long"


def test_non_ascii_text_is_refused() -> None:
    assert reason_of("$caf\u00e9*00") == "not_ascii"


def _as_dict(packet: LocationPacket) -> dict[str, object]:
    return {name: getattr(packet, name) for name in packet.__slots__}

"""Decoder edge cases: malformed or truncated protobuf, stray frames in a
reply stream and mesh replies too short to carry a field. Each must decode to
"nothing" rather than raise or invent a value. No hardware or Home Assistant
required."""
from __future__ import annotations

import pytest

from orbit_bhyve.devices import mesh
from orbit_bhyve.devices import protobuf as pb
from orbit_bhyve.devices import status as rx

V, B = pb._pb_field_varint, pb._pb_field_bytes


@pytest.mark.parametrize("data", [
    b"\x80",                       # tag varint never ends
    b"\x08\x80",                   # wire-0 value never ends
    b"\x12\x05ab",                 # wire-2 length past the end
    b"\x15ab",                     # wire-5 needs 4 bytes
    b"\x11abcd",                   # wire-1 needs 8 bytes
    b"\x0b",                       # wire 3 (group): unsupported
])
def test_pb_parse_rejects_malformed(data: bytes) -> None:
    assert rx.pb_parse(data) is None


def test_pb_parse_fixed_width_fields() -> None:
    assert rx.pb_parse(b"\x15abcd\x19abcdefgh") == [(2, 5, b"abcd"), (3, 1, b"abcdefgh")]


@pytest.mark.parametrize("pt", [
    b"\xaa\x77\x5a",                                  # too short
    b"\x00\x00\x00\x00\x02\x00\x08\x01\x00\x00",      # wrong header
    rx.MSG_HEADER + b"\x01\x00\x08\x00\x00",          # payload length < 2
    rx.MSG_HEADER + b"\x09\x00\x08\x01",              # truncated
    pb._build_message(V(1, 1))[:-1] + b"\x00",        # bad CRC
])
def test_decode_inner_rejects(pt: bytes) -> None:
    assert rx.decode_inner(pt) is None


def test_extract_status_malformed_is_empty() -> None:
    status = rx.extract_status(b"\x80")
    assert status.run_state is None and status.is_watering is None


def test_rain_delay_block_without_fields() -> None:
    """An empty #16.#13 while in rain-delay mode: neither on nor off is known."""
    msg = B(rx.RX_F_STATUS, V(rx.RX_F_STATUS_MODE, 3) + B(rx.RX_F_STATUS_RAINDELAY, b""))
    status = rx.extract_status(msg)
    assert status.rain_delay_active is None


def test_rain_sensor_entries_that_are_not_a_rain_sensor() -> None:
    sensors = V(1, 7) + B(2, b"") + B(1, V(1, 3))  # wrong wire, other field, no rain block
    assert rx._rain_sensor_status(sensors) is None


@pytest.mark.parametrize("msg", [
    V(1, 1),                                 # no #23 at all
    B(rx.RX_F_DEVICE_INFO, b"\x80"),         # #23 that doesn't parse
])
def test_extract_device_info_absent(msg: bytes) -> None:
    assert rx.extract_device_info(msg) is None


def test_program_body_edges() -> None:
    assert rx.parse_program_body(b"\x80") is None
    body = (
        V(rx._PRG_SLOT, 2)
        + B(rx._DM_INTERVAL, V(1, 3))           # interval without an anchor
        + B(rx._DM_EVEN, b"")
        + V(rx._PRG_START, 360)                 # start time as a plain varint
        + B(rx._PRG_START, b"\xb4\x80")         # packed list cut short
    )
    summary = rx.parse_program_body(body)
    assert summary is not None
    assert summary.day_mode == "even"
    assert summary.interval_days == 3 and summary.interval_anchor is None
    assert summary.start_mins == (360,)


def test_split_inner_messages_skips_junk_and_stops_at_a_partial() -> None:
    good = pb._build_message(V(1, 1))
    bad_crc = good[:-1] + bytes([good[-1] ^ 0xFF])
    short_len = rx.MSG_HEADER + b"\x01\x00\x00\x00"
    stream = b"\x00\x01" + bad_crc + good + short_len
    assert rx.split_inner_messages(stream) == [V(1, 1)]
    assert rx.split_inner_messages(good + good[:8]) == [V(1, 1)]


def test_sync_dump_ignores_unparseable_and_slotless_programs() -> None:
    stream = (
        pb._build_message(B(rx.RX_F_PROGRAM, B(rx._PRG_NOTSET, b"")))   # no slot
        + pb._build_message(b"\x0b\x00")                               # unparseable
    )
    programs, mask, status = rx.parse_sync_dump(stream)
    assert programs == {} and mask is None and status is None


def test_mesh_short_bodies() -> None:
    assert mesh.parse_device_info(b"\x00\x55") is None
    info = mesh.parse_device_info(b"\x00\x55\x00")
    assert info is not None and info.stations is None
    assert mesh.parse_health_faults(b"\x00" * 6) is None

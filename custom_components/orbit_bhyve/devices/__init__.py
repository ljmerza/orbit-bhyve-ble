"""Device-class registry + dispatcher.

Adding a future model: drop a new module under devices/ exposing a subclass
of BHyveBleDeviceBase with the right frame_magic / trailer_const / actuation
methods, then add a clause to resolve_device_class().
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .base import BHyveBleDeviceBase, DeviceState, UnsupportedModel
from .ht25 import BHyveHT25Device
from .ht25_fw0085 import BHyveHT25Fw0085Device
from .ht25a import BHyveHT25ADevice
from .ht25g2 import BHyveHT25G2Device
from .ht34a import BHyveHT34ADevice
from .wt25g2 import BHyveWT25G2Device

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

__all__ = [
    "BHyveBleDeviceBase",
    "DeviceState",
    "UnsupportedModel",
    "BHyveHT25Device",
    "BHyveHT25Fw0085Device",
    "BHyveHT25ADevice",
    "BHyveHT25G2Device",
    "BHyveHT34ADevice",
    "BHyveWT25G2Device",
    "resolve_device_class",
    "build_device",
]


def resolve_device_class(*, hardware: str, firmware: str, type_: str) -> type[BHyveBleDeviceBase]:
    # Hubs (type "bridge") never get here: cloud.discover() drops them and
    # __init__._configured_records skips any an old entry still holds. One
    # that did would land on UnsupportedModel below and be skipped.
    if (hardware or "").startswith("WT25"):
        # WT is the mains-powered multi-station sprinkler controller line
        # (type=sprinkler_timer), unrelated to the HT hose timers despite the
        # similar model strings. It uses the XD protobuf protocol; see wt25g2.py.
        # WT25-0001 (Gen1) routes here too, untested, as HT32A/HT34 do for XD.
        # WT24 is not matched: an older generation with an unknown protocol.
        return BHyveWT25G2Device
    if (hardware or "").startswith("HT25"):
        # Mesh d7-47 hose timers are the only HT25 devices ever observed
        # reporting the "-0000" hardware suffix — treat that as the
        # authoritative signal rather than pinning to a firmware whitelist,
        # which drifts every time Orbit ships a new build (e.g. a fw0098
        # HT25A-0001 unit, upstream issue #47). Everything else under the
        # HT25 prefix — HT25G2-0001, the bare HT25-0001 variant, or any
        # future firmware on either — speaks the protobuf protocol (frame
        # magic 0x11) like the HT34A XD. The explicit "HT25G2" prefix is
        # checked first since it's the strongest signal and should win over
        # the suffix heuristic even for an (unobserved) "HT25G2-0000".
        if (hardware or "").startswith("HT25G2"):
            return BHyveHT25G2Device
        if (hardware or "").startswith("HT25A"):
            # HT25A-0001 (90205Z, fw0098): protobuf family, but its firmware
            # ignores the requested run time and treats the shared STOP frame
            # as "start a default run" — HW-verified 2026-09-14. Own class so
            # it stops via offMode and enforces durations from the host.
            return BHyveHT25ADevice
        if (hardware or "").endswith("-0000"):
            # fw0085 keeps upstream's thin subclass (no overrides left);
            # fw0041 and any other
            # fw use the parameterized base, which builds frames from the
            # device's own mesh_device_id (not a hardcoded identity).
            if firmware == "0085":
                return BHyveHT25Fw0085Device
            return BHyveHT25Device
        return BHyveHT25G2Device
    if (hardware or "").startswith("HT34"):
        # Both HT34A-0001 and HT34-0001 (fw0058) use the protobuf XD protocol.
        # The older HT34 sharing it is the stuartdenne fork's claim (2026-06-27),
        # not independently verified on hardware here.
        return BHyveHT34ADevice
    if (hardware or "").startswith("HT32"):
        # HT32A-0001 (fw0107) is the 2-port XD sibling of the HT34A: same
        # firmware, same protobuf-over-CRC16 protocol (magic 0x11), fewer
        # stations. Station count flows from the cloud record, so the 4-port
        # class handles a 2-port unit unchanged. Untested on hardware here
        # (issue #13) — same caveat as HT34A.
        return BHyveHT34ADevice
    if (hardware or "").startswith("HT31"):
        # HT31-0001 "Smart Hose Tap Timer" (fw0058): single-port sibling of
        # the XD family — same fw0058 protobuf-over-CRC16 protocol (magic
        # 0x11) as HT34-0001. Hardware-verified end-to-end (status/battery
        # polling + valve actuation with water observed) on five fw0058
        # units, 2026-07-12. Station count flows from the cloud record, so
        # the 4-port class handles the 1-port unit unchanged.
        return BHyveHT34ADevice
    raise UnsupportedModel(hardware or "?", firmware or "?")


def build_device(
    hass: HomeAssistant, record: dict[str, Any], **kwargs: Any
) -> BHyveBleDeviceBase:
    cls = resolve_device_class(
        hardware=record.get("hardware", ""),
        firmware=record.get("firmware", ""),
        type_=record.get("type", ""),
    )
    return cls(hass, record, **kwargs)

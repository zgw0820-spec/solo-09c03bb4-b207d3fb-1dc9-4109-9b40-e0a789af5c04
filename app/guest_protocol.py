"""Shared serial-line protocol for the GSB two-round boot drill.

The x86 guest is the 512-byte MBR boot sector assembled from
``app/guest/boot.asm`` (``app/guest/boot-sector.bin``).  It prints plain ASCII
lines on COM1; the drill engine parses the tokens defined here.  The assembly
source must contain the same literal strings (``scripts/build_guest.py``
verifies the assembled binary carries every token).

Drill flow (two independent QEMU processes on the same temporary drill disk)
---------------------------------------------------------------------------
Round 1 (write phase): a fresh drill overlay has no marker sector.  The guest
writes :data:`MARKER_MAGIC` at :data:`MARKER_LBA`, reads it back and prints
``GSB-WRITE-CONFIRM marker=<MARKER_MAGIC> ...`` before powering off.  The
orchestrator waits for the QEMU process to exit.

Round 2 (read phase): the same drill disk is booted again.  The guest finds
the marker, verifies it and prints
``GSB-READBACK-MARKER marker=<MARKER_MAGIC>`` and ``GSB-READBACK-OK`` before
powering off.  Only a matching round-2 report passes the drill.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

PROTOCOL_VERSION = "gsb-drill-v1"

# Marker location on the guest disk: LBA 61440 == byte offset 30 MiB, which
# is an all-zero gap in the deterministic fixture layout (fixture regions are
# at 1/4/8/10/16/24/32/40/48/56/60 MiB).
MARKER_LBA = 61440
MARKER_BYTE_OFFSET = MARKER_LBA * 512
MARKER_SECTOR_SIZE = 512
MARKER_MAGIC = "GSB-DRILL-MARKER-V1"

# Serial tokens (must match app/guest/boot.asm).
TOKEN_BANNER = "GSB-DRILL-GUEST-V1"
TOKEN_PHASE_WRITE = "GSB-BOOT phase=write"
TOKEN_PHASE_READ = "GSB-BOOT phase=read"
TOKEN_WRITE_CONFIRM = "GSB-WRITE-CONFIRM"
TOKEN_READBACK_MARKER = "GSB-READBACK-MARKER"
TOKEN_READBACK_OK = "GSB-READBACK-OK"
TOKEN_SHUTDOWN = "GSB-GUEST-SHUTDOWN"
TOKEN_ERROR = "GSB-GUEST-ERROR"

# A round is considered to have produced the expected marker report when the
# log contains the action token together with the canonical marker value.
WRITE_CONFIRM_LINE_RE = re.compile(
    r"GSB-WRITE-CONFIRM\s+marker=(?P<marker>GSB-DRILL-MARKER-V1)\b"
)
READBACK_LINE_RE = re.compile(
    r"GSB-READBACK-MARKER\s+marker=(?P<marker>GSB-DRILL-MARKER-V1)\b"
)


@dataclass
class RoundReport:
    """Parsed serial output of one QEMU boot round."""

    round_no: int
    serial_text: str = ""
    saw_banner: bool = False
    phase_reported: str | None = None  # "write" | "read" | None
    write_confirmed: bool = False
    readback_marker: str | None = None  # marker value reported by guest
    readback_ok: bool = False
    shutdown_reported: bool = False
    guest_error: str | None = None
    found_tokens: list[str] = field(default_factory=list)

    @property
    def write_round_ok(self) -> bool:
        """Round 1 acceptance: explicit write confirmation with right marker."""
        return self.write_confirmed and self.write_reported_marker == MARKER_MAGIC

    @property
    def write_reported_marker(self) -> str | None:
        match = WRITE_CONFIRM_LINE_RE.search(self.serial_text)
        return match.group("marker") if match else None

    @property
    def read_round_ok(self) -> bool:
        """Round 2 acceptance: read-back line with the marker + OK line."""
        return (
            self.readback_marker == MARKER_MAGIC
            and self.readback_ok
        )


def parse_serial(round_no: int, serial_text: str) -> RoundReport:
    """Extract the protocol state from a captured COM1 log."""
    report = RoundReport(round_no=round_no, serial_text=serial_text or "")
    text = report.serial_text

    report.saw_banner = TOKEN_BANNER in text
    if TOKEN_PHASE_WRITE in text:
        report.phase_reported = "write"
        report.found_tokens.append(TOKEN_PHASE_WRITE)
    if TOKEN_PHASE_READ in text:
        report.phase_reported = "read"
        report.found_tokens.append(TOKEN_PHASE_READ)

    wm = WRITE_CONFIRM_LINE_RE.search(text)
    if TOKEN_WRITE_CONFIRM in text:
        report.write_confirmed = bool(wm) or TOKEN_WRITE_CONFIRM in text
        report.found_tokens.append(TOKEN_WRITE_CONFIRM)
    rm = READBACK_LINE_RE.search(text)
    if TOKEN_READBACK_MARKER in text:
        report.readback_marker = rm.group("marker") if rm else None
        report.found_tokens.append(TOKEN_READBACK_MARKER)
    if TOKEN_READBACK_OK in text:
        report.readback_ok = True
        report.found_tokens.append(TOKEN_READBACK_OK)
    if TOKEN_SHUTDOWN in text:
        report.shutdown_reported = True
        report.found_tokens.append(TOKEN_SHUTDOWN)
    if TOKEN_ERROR in text:
        for line in text.splitlines():
            if TOKEN_ERROR in line:
                report.guest_error = line.strip()[:200]
                break
    return report


def guest_binary_has_protocol(binary_path: str | "object") -> bool:
    """True if the assembled boot sector contains every protocol token."""
    from pathlib import Path

    data = Path(binary_path).read_bytes()
    required = (
        TOKEN_BANNER.encode(),
        TOKEN_WRITE_CONFIRM.encode(),
        TOKEN_READBACK_MARKER.encode(),
        TOKEN_READBACK_OK.encode(),
        MARKER_MAGIC.encode(),
    )
    return all(token in data for token in required)

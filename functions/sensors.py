"""Start the SSC sensor stack before the HAL and remove its fixed init delay.

``init.rc`` starts ``class hal`` before ``class core``, so the sensor HAL is up
before the SSC daemon. The daemon then spends six seconds in diag init before
it connects to SSC, which leaves almost none of the HAL's 7 s registry window.
Starting the daemon in ``on early-boot`` and cutting the diag sleep puts the
registry in place before the HAL gives up, without ever restarting the HAL.
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import List, Tuple

from . import ext4
from .common import BuildError, log

SENSORS_RC = "/etc/init/init.vendor.sensors.rc"
SLPI_BOOT = "write /sys/kernel/boot_slpi/boot 1"
SENSOR_SERVICES = ("vendor.adsprpcd_sensorspd", "vendor.sensors.qti")

QTI_BIN = "/bin/sensors.qti"
SSC_LIB = "/lib64/sensors.ssc.so"

# sensors.qti sleeps 6 s after Diag_LSM_Init succeeds, before it connects to
# SSC. 1 s is enough for diag and keeps the whole registry read inside the
# HAL's discovery window.
QTI_SLEEP_OLD_US = 6_000_000
QTI_SLEEP_NEW_US = 1_000_000

# get_discovery_timeout_ms() returns 7000 ms while the mandatory list db is
# missing, which is the normal DSU case. Extend it as a safety net; discovery
# still returns as soon as the registry appears.
SSC_TIMEOUT_OLD_MS = 7_000
SSC_TIMEOUT_NEW_MS = 15_000

SECTION_WORDS = ("on ", "service ", "import ")


def _movz(register: int, immediate: int, shift: int = 0) -> int:
    return 0x52800000 | (shift << 21) | ((immediate & 0xFFFF) << 5) | register


def _movk(register: int, immediate: int, shift: int = 0) -> int:
    return 0x72800000 | (shift << 21) | ((immediate & 0xFFFF) << 5) | register


def _sleep_pair(microseconds: int) -> bytes:
    return struct.pack(
        "<II",
        _movz(0, microseconds & 0xFFFF),
        _movk(0, (microseconds >> 16) & 0xFFFF, 1),
    )


def _discovery_site(timeout_ms: int) -> bytes:
    """The whole get_discovery_timeout_ms() body, used as a unique anchor."""
    if timeout_ms > 0xFFFF:
        raise BuildError(f"SSC discovery timeout {timeout_ms} ms does not fit movz")
    return struct.pack(
        "<IIIIII",
        0x39423008,  # ldrb w8, [x0, #0x8c]
        0x52807D09,  # mov  w9, #1000
        0x7100011F,  # cmp  w8, #0
        _movz(8, timeout_ms),  # mov  w8, #timeout
        0x1A890100,  # csel w0, w8, w9, eq
        0xD65F03C0,  # ret
    )


QTI_SLEEP_OLD = _sleep_pair(QTI_SLEEP_OLD_US)
QTI_SLEEP_NEW = _sleep_pair(QTI_SLEEP_NEW_US)
SSC_TIMEOUT_OLD = _discovery_site(SSC_TIMEOUT_OLD_MS)
SSC_TIMEOUT_NEW = _discovery_site(SSC_TIMEOUT_NEW_MS)


def _is_section(line: str) -> bool:
    stripped = line.strip()
    return any(stripped.startswith(word) for word in SECTION_WORDS)


def _early_boot(text: str) -> Tuple[int, int]:
    """Return the line range of the ``on early-boot`` action."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.strip() != "on early-boot":
            continue
        end = index + 1
        while end < len(lines) and not _is_section(lines[end]):
            end += 1
        return index + 1, end
    raise BuildError(f"{SENSORS_RC} has no 'on early-boot' action")


def patch_text(text: str) -> Tuple[str, bool]:
    newline = text.endswith("\n")
    lines = text.splitlines()
    start, end = _early_boot(text)

    body = lines[start:end]
    starts = [f"start {service}" for service in SENSOR_SERVICES]
    missing = [command for command in starts if not any(line.strip() == command for line in body)]
    if not missing:
        return text, False

    indent = "\t"
    for line in body:
        if line.strip():
            indent = line[: len(line) - len(line.lstrip())]
            break

    insert_at = end
    for index in range(start, end):
        if lines[index].strip() == SLPI_BOOT:
            insert_at = index + 1
            break

    lines[insert_at:insert_at] = [f"{indent}{command}" for command in missing]
    return "\n".join(lines) + ("\n" if newline else ""), True


def _patch_site(image: Path, path: str, old: bytes, new: bytes, label: str) -> bool:
    data = ext4.read_file(image, path)
    if data.count(old) == 1:
        ext4.patch_file(image, path, old, new)
        log(f"vendor:{path}: {label}")
        return True
    if data.count(old) == 0 and data.count(new) == 1:
        return False
    raise BuildError(
        f"vendor:{path}: unexpected {label} site "
        f"(old={data.count(old)}, new={data.count(new)})"
    )


def _service_defined(image: Path, name: str) -> bool:
    for path, _mode in ext4.walk_files(image, "/etc/init"):
        if not path.endswith(".rc"):
            continue
        text = ext4.debugfs(image, f"cat {path}").decode("utf-8", "replace")
        if f"service {name} " in text:
            return True
    return False


def patch_image(vendor: Path) -> None:
    if not ext4.debugfs_exists(vendor, SENSORS_RC):
        raise BuildError(f"vendor image has no {SENSORS_RC}")
    for service in SENSOR_SERVICES:
        if not _service_defined(vendor, service):
            raise BuildError(f"vendor image does not define {service}")
    if not ext4.debugfs_exists(vendor, QTI_BIN):
        raise BuildError(f"vendor image has no {QTI_BIN}")
    if not ext4.debugfs_exists(vendor, SSC_LIB):
        raise BuildError(f"vendor image has no {SSC_LIB}")

    original = ext4.debugfs(vendor, f"cat {SENSORS_RC}").decode("utf-8", "replace")
    patched, changed = patch_text(original)
    if changed:
        ext4.debugfs_replace(vendor, SENSORS_RC, patched.encode("utf-8"))
        log(f"vendor:{SENSORS_RC}: sensor stack starts at 'on early-boot'")
    else:
        log(f"vendor:{SENSORS_RC}: sensor stack already starts early")

    _patch_site(
        vendor,
        QTI_BIN,
        QTI_SLEEP_OLD,
        QTI_SLEEP_NEW,
        f"diag sleep {QTI_SLEEP_OLD_US // 1_000_000}s -> {QTI_SLEEP_NEW_US // 1_000_000}s",
    )
    _patch_site(
        vendor,
        SSC_LIB,
        SSC_TIMEOUT_OLD,
        SSC_TIMEOUT_NEW,
        f"discovery window {SSC_TIMEOUT_OLD_MS}ms -> {SSC_TIMEOUT_NEW_MS}ms",
    )


def verify(vendor: Path) -> None:
    text = ext4.debugfs(vendor, f"cat {SENSORS_RC}").decode("utf-8", "replace")
    if "vendor.sensors-hal-gate" in text:
        raise BuildError(f"{SENSORS_RC} still contains the sensor HAL restart gate")
    start, end = _early_boot(text)
    body: List[str] = text.splitlines()[start:end]
    for service in SENSOR_SERVICES:
        if not any(line.strip() == f"start {service}" for line in body):
            raise BuildError(f"{SENSORS_RC} does not start {service} at early-boot")

    qti = ext4.read_file(vendor, QTI_BIN)
    if qti.count(QTI_SLEEP_OLD) != 0 or qti.count(QTI_SLEEP_NEW) != 1:
        raise BuildError(f"vendor:{QTI_BIN}: diag sleep is not patched")

    ssc = ext4.read_file(vendor, SSC_LIB)
    if ssc.count(SSC_TIMEOUT_OLD) != 0 or ssc.count(SSC_TIMEOUT_NEW) != 1:
        raise BuildError(f"vendor:{SSC_LIB}: discovery window is not patched")

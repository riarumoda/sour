"""Start the SSC sensor stack early and let the HAL wait for the registry.

``init.rc`` starts ``class hal`` before ``class core``, so the sensor HAL is up
before the SSC daemon, and ``sensors.qti`` spends six seconds in diag init
before it connects to SSC. The daemon is started in ``on early-boot`` with the
diag sleep cut to one second so it can begin loading the persist registry as
early as possible.

Loading that registry still takes about 35 s. The HAL's ``is_registry_up``
loop only retries 80 times (about 27 s at boot), gives up just before the
registry appears, and then skips ``discover_sensors`` entirely, leaving only
the two non-SSC Xiaomi sensors. Raise the retry budget so the HAL waits for
the registry instead of being restarted later.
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

# The HAL polls the SSC registry for at most 80 iterations. At boot that is
# about 27 s, while adsprpcd needs about 35 s to push the persist registry into
# SSC, so the HAL gives up first and never runs discover_sensors. 300
# iterations give it roughly 100 s, and it still returns as soon as the
# registry answers.
SSC_REGISTRY_RETRIES_OLD = 80
SSC_REGISTRY_RETRIES_NEW = 300

SECTION_WORDS = ("on ", "service ", "import ")


def _movz(register: int, immediate: int, shift: int = 0) -> int:
    return 0x52800000 | (shift << 21) | ((immediate & 0xFFFF) << 5) | register


def _movk(register: int, immediate: int, shift: int = 0) -> int:
    return 0x72800000 | (shift << 21) | ((immediate & 0xFFFF) << 5) | register


def _word(value: int) -> bytes:
    return struct.pack("<I", value)


def _sleep_pair(microseconds: int) -> bytes:
    return struct.pack(
        "<II",
        _movz(0, microseconds & 0xFFFF),
        _movk(0, (microseconds >> 16) & 0xFFFF, 1),
    )


QTI_SLEEP_OLD = _sleep_pair(QTI_SLEEP_OLD_US)
QTI_SLEEP_NEW = _sleep_pair(QTI_SLEEP_NEW_US)

# Three places encode the retry budget: the loop counter and the two copies
# used by the success/failure log messages. The anchors include the
# neighbouring instructions because the bare ``mov`` is not unique.
SSC_REGISTRY_SITES = (
    (
        _word(_movz(20, SSC_REGISTRY_RETRIES_OLD)) + _word(0x913FA318),
        _word(_movz(20, SSC_REGISTRY_RETRIES_NEW)) + _word(0x913FA318),
        "registry retry budget",
    ),
    (
        _word(0x54000F86)
        + _word(_movz(9, SSC_REGISTRY_RETRIES_OLD))
        + _word(0x6B140134),
        _word(0x54000F86)
        + _word(_movz(9, SSC_REGISTRY_RETRIES_NEW))
        + _word(0x6B140134),
        "registry retry log (A)",
    ),
    (
        _word(0x54000B26)
        + _word(_movz(9, SSC_REGISTRY_RETRIES_OLD))
        + _word(0x6B140134),
        _word(0x54000B26)
        + _word(_movz(9, SSC_REGISTRY_RETRIES_NEW))
        + _word(0x6B140134),
        "registry retry log (B)",
    ),
)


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
    for old, new, label in SSC_REGISTRY_SITES:
        _patch_site(
            vendor,
            SSC_LIB,
            old,
            new,
            f"{label} {SSC_REGISTRY_RETRIES_OLD} -> {SSC_REGISTRY_RETRIES_NEW}",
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
    for old, new, label in SSC_REGISTRY_SITES:
        if ssc.count(old) != 0 or ssc.count(new) != 1:
            raise BuildError(f"vendor:{SSC_LIB}: {label} is not patched")

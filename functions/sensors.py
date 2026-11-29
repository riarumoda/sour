"""Start the sensor PD loader and SSC daemon before the sensor HAL."""

from __future__ import annotations

from pathlib import Path
from typing import List, Tuple

from . import ext4
from .common import BuildError, log

SENSORS_RC = "/etc/init/init.vendor.sensors.rc"
SLPI_BOOT = "write /sys/kernel/boot_slpi/boot 1"
SENSOR_SERVICES = ("vendor.adsprpcd_sensorspd", "vendor.sensors.qti")

SECTION_WORDS = ("on ", "service ", "import ")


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
    lines = text.splitlines()
    start, end = _early_boot(text)

    body = lines[start:end]
    if all(
        any(line.strip() == f"start {service}" for line in body)
        for service in SENSOR_SERVICES
    ):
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

    commands = [f"{indent}start {service}" for service in SENSOR_SERVICES]
    lines[insert_at:insert_at] = commands
    return "\n".join(lines) + ("\n" if text.endswith("\n") else ""), True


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

    original = ext4.debugfs(vendor, f"cat {SENSORS_RC}").decode("utf-8", "replace")
    patched, changed = patch_text(original)
    if not changed:
        log(f"vendor:{SENSORS_RC}: sensor stack already starts early")
        return
    ext4.debugfs_replace(vendor, SENSORS_RC, patched.encode("utf-8"))
    log(f"vendor:{SENSORS_RC}: SSC starts before the sensor HAL")


def verify(vendor: Path) -> None:
    text = ext4.debugfs(vendor, f"cat {SENSORS_RC}").decode("utf-8", "replace")
    start, end = _early_boot(text)
    body: List[str] = text.splitlines()[start:end]
    for service in SENSOR_SERVICES:
        if not any(line.strip() == f"start {service}" for line in body):
            raise BuildError(f"{SENSORS_RC} does not start {service} at early-boot")

"""Offline `.ipa` inspection for Pocket-iOS (headless virtual iOS 27).

Answers "will this `.ipa` actually run inside `vphone`?" *before* a VM is booted
or `Disk.img` is touched:

* bundle id / name / version / minimum iOS / supported devices
* arm64, arm64e and x86_64 slices
* FairPlay encryption (`LC_ENCRYPTION_INFO[_64]` -> `cryptid`). Encrypted App
  Store IPAs install but crash at launch, so this is the #1 sideload failure.
* `LC_CODE_SIGNATURE` trailing padding, which `install_ipa.py` can repair.

Works fully offline with the standard library, so it also runs on the machine
that holds the IPAs (Windows, macOS, Linux).

Usage:
    python scripts/ipa_inspect.py Instagram.ipa
    python scripts/ipa_inspect.py --json IPA/*.ipa

Exit codes: 0 = installable, 1 = warnings only, 2 = blocking problem.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import struct
import sys
import zipfile

# --- Mach-O constants -------------------------------------------------------

CPU_ARM = 12
CPU_X86_64 = 0x01000007
CPU_ARM64 = 0x0100000C
CPU_ARM64_32 = 0x0200000C
CPU_SUBTYPE_MASK = 0x00FFFFFF
CPU_SUBTYPE_ARM64E = 2

MH_EXECUTE = 2

LC_CODE_SIGNATURE = 0x1D
LC_ENCRYPTION_INFO = 0x21
LC_ENCRYPTION_INFO_64 = 0x2C

_MACHO_THIN = (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce")
_MACHO_FAT = (
    b"\xca\xfe\xba\xbe",
    b"\xca\xfe\xba\xbf",
    b"\xbe\xba\xfe\xca",
    b"\xbf\xba\xfe\xca",
)

# vphone-windows runs iOS 27, so apps built for a newer OS cannot launch.
IPHONE_OS_MAJOR_MAX = 27

INSTAGRAM_BUNDLE_IDS = ("com.burbn.instagram",)

# Read enough of a Mach-O to cover the header plus all load commands.
_HEAD_LIMIT = 256 * 1024
_MAX_DEEP_SCAN_ENTRIES = 4096


def arch_name(cputype: int, cpusubtype: int) -> str:
    sub = cpusubtype & CPU_SUBTYPE_MASK
    if cputype == CPU_ARM64:
        return "arm64e" if sub == CPU_SUBTYPE_ARM64E else "arm64"
    if cputype == CPU_ARM64_32:
        return "arm64_32"
    if cputype == CPU_X86_64:
        return "x86_64"
    if cputype == CPU_ARM:
        return "armv7"
    return "cpu%d" % cputype


def is_macho(head: bytes) -> bool:
    return len(head) >= 4 and (head[:4] in _MACHO_THIN or head[:4] in _MACHO_FAT)


def _thin_endian(magic: bytes):
    if magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
        return "<", magic == b"\xcf\xfa\xed\xfe"
    return ">", magic == b"\xfe\xed\xfa\xcf"


def _slice_layout(data: bytes):
    """Return [(offset, size, cputype, cpusubtype)] for thin or fat Mach-O."""
    if len(data) < 28:
        return []
    magic = data[:4]
    if magic not in _MACHO_FAT:
        endian, is64 = _thin_endian(magic)
        if magic not in _MACHO_THIN:
            return []
        if len(data) < 32:
            return []
        cputype, cpusubtype = struct.unpack_from(endian + "ii", data, 4)
        return [(0, len(data), cputype, cpusubtype)]
    endian = ">" if magic in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf") else "<"
    is64 = magic in (b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca")
    nfat = struct.unpack_from(endian + "I", data, 4)[0]
    if nfat == 0 or nfat > 32:
        return []
    entry_size = 32 if is64 else 20
    slices = []
    for i in range(nfat):
        off = 8 + i * entry_size
        if off + entry_size > len(data):
            break
        if is64:
            cputype, cpusubtype, slice_off, slice_size, _align, _res = struct.unpack_from(
                endian + "iiQQII", data, off
            )
        else:
            cputype, cpusubtype, slice_off, slice_size, _align = struct.unpack_from(
                endian + "iiIII", data, off
            )
        slices.append((slice_off, slice_size, cputype, cpusubtype))
    return slices


def _signature_state(slice_size: int, dataoff: int, datasize: int) -> str:
    """Classify where the code signature sits relative to the end of the slice.

    iOS requires the signature to end exactly at EOF; several IPA repackaging
    tools leave <=64 bytes of alignment padding after it, which iOS rejects with
    "existing signature does not end the slice". install_ipa.py repairs that.
    """
    if datasize == 0:
        return "none"
    end = dataoff + datasize
    if dataoff <= 0 or end <= 0:
        return "none"
    slack = slice_size - end
    if slack == 0:
        return "ok"
    if 0 < slack <= 64:
        return "padded"
    if slack < 0:
        return "truncated"
    return "oversized"


def _parse_slice(data: bytes, offset: int, size: int, cputype: int, cpusubtype: int) -> dict:
    """Parse one Mach-O slice; returns arch/cryptid/signature info."""
    endian, is64 = _thin_endian(data[offset : offset + 4])
    info = {
        "arch": arch_name(cputype, cpusubtype),
        "filetype": None,
        "encrypted": False,
        "cryptid": 0,
        "signature": "unknown",
    }
    header_size = 32 if is64 else 28
    if offset + header_size > len(data):
        return info
    if is64:
        _magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds = struct.unpack_from(
            endian + "IiiIIII", data, offset
        )[:6]
    else:
        _magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds = struct.unpack_from(
            endian + "IiiIII", data, offset
        )[:6]
    info["filetype"] = filetype
    pos = offset + header_size
    limit = min(offset + size, offset + header_size + sizeofcmds, len(data))
    for _ in range(ncmds):
        if pos + 8 > limit:
            break
        cmd, cmdsize = struct.unpack_from(endian + "II", data, pos)
        if cmdsize < 8 or pos + cmdsize > limit:
            break
        if cmd in (LC_ENCRYPTION_INFO, LC_ENCRYPTION_INFO_64) and cmdsize >= 20:
            cryptid = struct.unpack_from(endian + "I", data, pos + 16)[0]
            info["cryptid"] = cryptid
            info["encrypted"] = cryptid != 0
        elif cmd == LC_CODE_SIGNATURE and cmdsize >= 16:
            dataoff, datasize = struct.unpack_from(endian + "II", data, pos + 8)
            info["signature"] = _signature_state(size, dataoff, datasize)
        pos += cmdsize
    return info


def inspect_macho(data: bytes) -> list:
    """Inspect an in-memory Mach-O (thin or fat); returns one dict per slice."""
    out = []
    for offset, size, cputype, cpusubtype in _slice_layout(data):
        if offset + 4 > len(data):
            continue
        out.append(_parse_slice(data, offset, size, cputype, cpusubtype))
    return out


def _read_entry_head(zf: zipfile.ZipFile, name: str, limit: int = _HEAD_LIMIT) -> bytes:
    with zf.open(name) as fh:
        return fh.read(limit)


def _is_bundled_binary(name: str) -> bool:
    """Cheap pre-filter so the deep scan does not gunzip images or plists."""
    base = name.rsplit("/", 1)[-1]
    if not base:
        return False
    if base.endswith((".dylib", ".appex")):
        return True
    # Mach-O executables and framework binaries carry no extension at all.
    return "." not in base


def _find_app(zf: zipfile.ZipFile, names: list) -> str:
    for name in names:
        if name.startswith("Payload/") and name.count("/") >= 2 and ".app/" in name:
            return name.split(".app/", 1)[0] + ".app/"
    return ""


def _major_version(text: str):
    try:
        return int(str(text).split(".")[0])
    except (TypeError, ValueError):
        return None


def inspect_ipa(path: str, deep: bool = True) -> dict:
    """Inspect an `.ipa` on disk and return an installability report."""
    report = {
        "path": path,
        "file": os.path.basename(path),
        "size_bytes": os.path.getsize(path) if os.path.isfile(path) else 0,
        "bundle_id": "",
        "app_name": "",
        "display_name": "",
        "version": "",
        "build": "",
        "min_os": "",
        "device_family": [],
        "executable": "",
        "app_path": "",
        "is_instagram": False,
        "slices": [],
        "encrypted_binaries": [],
        "problems": [],
        "warnings": [],
    }
    path = report["path"]
    if not os.path.isfile(path):
        report["problems"].append("File not found: %s" % path)
        return report

    if not zipfile.is_zipfile(path):
        report["problems"].append("Not a zip/.ipa archive: %s" % report["file"])
        return report

    try:
        zf = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        report["problems"].append("Cannot open archive: %s" % exc)
        return report

    with zf:
        names = [i.filename for i in zf.infolist()]
        app = _find_app(zf, names)
        if not app:
            report["problems"].append("No Payload/*.app found — this is not an iOS app bundle")
            return report
        report["app_path"] = app

        plist_name = app + "Info.plist"
        info = {}
        if plist_name in names:
            try:
                info = plistlib.loads(zf.read(plist_name))
            except Exception as exc:  # malformed plist must not crash the installer
                report["warnings"].append("Could not parse Info.plist: %s" % exc)
        else:
            report["problems"].append("Missing %s" % plist_name)
            return report

        report["bundle_id"] = str(info.get("CFBundleIdentifier", "") or "")
        report["app_name"] = str(info.get("CFBundleName", "") or "")
        report["display_name"] = str(info.get("CFBundleDisplayName", "") or "")
        report["version"] = str(info.get("CFBundleShortVersionString", "") or "")
        report["build"] = str(info.get("CFBundleVersion", "") or "")
        report["min_os"] = str(info.get("MinimumOSVersion", "") or "")
        family = info.get("UIDeviceFamily", []) or []
        report["device_family"] = [int(x) for x in family if str(x).isdigit()]
        exe = str(info.get("CFBundleExecutable", "") or app.rstrip("/").rsplit("/", 1)[-1][: -len(".app")])
        report["executable"] = exe
        exe_path = app + exe
        report["is_instagram"] = report["bundle_id"] in INSTAGRAM_BUNDLE_IDS

        if exe_path not in names:
            report["problems"].append("Executable %s is missing from the bundle" % exe_path)
        else:
            head = _read_entry_head(zf, exe_path)
            report["slices"] = inspect_macho(head)

        if deep:
            report["encrypted_binaries"] = _deep_scan(zf, names, exe_path)

    _evaluate(report)
    return report


def _deep_scan(zf: zipfile.ZipFile, names: list, skip: str) -> list:
    encrypted = []
    checked = 0
    for name in names:
        if name.endswith("/") or name == skip or not _is_bundled_binary(name):
            continue
        checked += 1
        if checked > _MAX_DEEP_SCAN_ENTRIES:
            break
        try:
            head = _read_entry_head(zf, name, 4096)
        except (OSError, RuntimeError, zipfile.BadZipFile):
            continue
        if not is_macho(head):
            continue
        for sl in inspect_macho(head):
            if sl["encrypted"]:
                encrypted.append(name)
                break
    return encrypted


def _evaluate(report: dict):
    """Turn raw facts into blocking problems and warnings."""
    enc = [s for s in report["slices"] if s["encrypted"]]
    arm = [s for s in report["slices"] if s["arch"] in ("arm64", "arm64e")]
    plain_arm64 = [s for s in report["slices"] if s["arch"] == "arm64"]

    if not report["bundle_id"]:
        report["problems"].append("Info.plist has no CFBundleIdentifier")
    if not report["slices"]:
        report["warnings"].append("Could not parse the Mach-O header; cannot check encryption")
    if enc:
        report["problems"].append(
            "Main executable is still FairPlay-encrypted (cryptid=%d) — decrypt the IPA "
            "(e.g. with a decryption tool on a jailbroken device) before sideloading"
            % enc[0]["cryptid"]
        )
    if report["slices"] and not arm:
        report["problems"].append(
            "No arm64 slice (found: %s) — vphone emulates an arm64 iPhone"
            % ", ".join(sorted({s["arch"] for s in report["slices"]}))
        )
    if report["slices"] and arm and not plain_arm64:
        report["warnings"].append("arm64e-only binary; arm64 slices are what vphone runs best")

    signatures = {s["signature"] for s in arm or report["slices"]}
    if "truncated" in signatures:
        report["problems"].append(
            "Code signature runs past EOF (truncated) — the IPA is damaged; re-download it"
        )
    if "padded" in signatures:
        report["warnings"].append(
            "Code signature has trailing padding — install_ipa.py re-aligns it automatically"
        )

    major = _major_version(report["min_os"])
    if major is not None and major > IPHONE_OS_MAJOR_MAX:
        report["warnings"].append(
            "Requires iOS %s, but vphone runs iOS %d" % (report["min_os"], IPHONE_OS_MAJOR_MAX)
        )
    if report["device_family"] and 1 not in report["device_family"]:
        report["warnings"].append("App is iPad-only (UIDeviceFamily=%s)" % report["device_family"])

    if report["encrypted_binaries"]:
        sample = ", ".join(report["encrypted_binaries"][:3])
        more = "" if len(report["encrypted_binaries"]) <= 3 else " (+%d more)" % (
            len(report["encrypted_binaries"]) - 3
        )
        report["problems"].append(
            "Encrypted binaries inside the bundle: %s%s — dyld will refuse to load them" % (sample, more)
        )


def status_line(report: dict) -> str:
    """One-line human summary used by install_ipa.py."""
    bits = [report["bundle_id"] or "(no bundle id)"]
    if report["version"]:
        bits.append("v%s" % report["version"])
    if report["min_os"]:
        bits.append("iOS %s+" % report["min_os"])
    archs = sorted({s["arch"] for s in report["slices"]})
    if archs:
        bits.append("/".join(archs))
    if any(s["encrypted"] for s in report["slices"]):
        bits.append("ENCRYPTED")
    elif report["slices"]:
        bits.append("decrypted")
    return " • ".join(bits)


def format_report(report: dict, color: bool = True) -> str:
    def paint(text: str, code: str) -> str:
        return "\033[%sm%s\033[0m" % (code, text) if color else text

    lines = ["%s (%s)" % (report["file"] or report["path"], _human_size(report["size_bytes"]))]
    lines.append("  bundle:   %s" % (report["bundle_id"] or "?"))
    if report["version"]:
        version = "v%s" % report["version"]
        if report["build"]:
            version += " (%s)" % report["build"]
        lines.append("  version:  %s" % version)
    if report["min_os"]:
        lines.append("  min iOS:  %s" % report["min_os"])
    if report["slices"]:
        archs = []
        for sl in report["slices"]:
            flag = "encrypted" if sl["encrypted"] else "decrypted"
            archs.append("%s %s/%s" % (sl["arch"], flag, sl["signature"]))
        lines.append("  slices:   %s" % ", ".join(archs))
    for problem in report["problems"]:
        lines.append("  " + paint("ERROR", "31") + ":   " + problem)
    for warning in report["warnings"]:
        lines.append("  " + paint("warn", "33") + ":    " + warning)
    if not report["problems"]:
        lines.append("  " + paint("OK", "32") + ":      installable on virtual iOS %d" % IPHONE_OS_MAJOR_MAX)
    return "\n".join(lines)


def _human_size(num: int) -> str:
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return ("%.1f %s" % (value, unit)) if unit != "B" else ("%d B" % num)
        value /= 1024.0
    return "%d B" % num


def _utf8_console():
    """Keep bullet/dash output readable on legacy Windows code pages (cp936 etc.)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv=None) -> int:
    _utf8_console()
    ap = argparse.ArgumentParser(description="Inspect .ipa files for Pocket-iOS compatibility")
    ap.add_argument("ipas", nargs="+", help="one or more .ipa files")
    ap.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    ap.add_argument("--no-deep", action="store_true", help="skip scanning Frameworks/PlugIns")
    ap.add_argument("--no-color", action="store_true", help="disable ANSI colours")
    args = ap.parse_args(argv)

    reports = [inspect_ipa(p, deep=not args.no_deep) for p in args.ipas]

    if args.json:
        print(json.dumps(reports, indent=2))
    else:
        color = (not args.no_color) and sys.stdout.isatty()
        for i, report in enumerate(reports):
            if i:
                print()
            print(format_report(report, color=color))

    if any(r["problems"] for r in reports):
        return 2
    if any(r["warnings"] for r in reports):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

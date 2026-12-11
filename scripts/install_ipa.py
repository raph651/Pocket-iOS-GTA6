"""Drag-and-drop & first-run preloader IPA installer for Pocket-iOS (headless iOS 27 VM).

- Automatically boots headless iOS 27 if not running, installs all IPAs, and
  gracefully shuts down to flush Disk.img (unless --keep-running is passed).
- Preflights every .ipa with ``ipa_inspect.py`` so encrypted App Store IPAs and
  damaged code signatures fail with a readable reason instead of a crash at
  launch. Instagram gets a full (Frameworks/PlugIns) preflight automatically.
- Automatically fixes LC_CODE_SIGNATURE trailing-padding mismatches on a temp copy
  (eagerly, and only when the preflight actually found padding).
- Automatically applies the verified iOS 27 compatibility fixes:
    * BattleCats_Hacked_By_Buns.ipa: patches _ts_bg_thr SIGBUS crash in RecaptchaInterop
    * PvZ2_Hacked_By_Buns.ipa: bumps CFBundleShortVersionString to 99.9.9 to bypass forced update popup
"""
import argparse
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import ipa_inspect
except ImportError:  # keep the installer usable if scripts/ was copied without it
    ipa_inspect = None

INSTAGRAM_BUNDLE_ID = "com.burbn.instagram"


def fix_macho_slice(buf: bytearray, offset: int, size: int) -> bool:
    if size < 32:
        return False
    if struct.unpack_from("<I", buf, offset)[0] != 0xFEEDFACF:
        return False
    ncmds = struct.unpack_from("<I", buf, offset + 16)[0]
    pos = offset + 32
    changed = False
    for _ in range(ncmds):
        if pos + 8 > offset + size:
            break
        cmd, cmdsize = struct.unpack_from("<II", buf, pos)
        if cmdsize < 8 or pos + cmdsize > offset + size:
            break
        if cmd == 0x1D and cmdsize >= 16:  # LC_CODE_SIGNATURE
            dataoff, datasize = struct.unpack_from("<II", buf, pos + 8)
            end = dataoff + datasize
            if 0 < dataoff < size and end < size and (size - end) <= 64:
                struct.pack_into("<I", buf, pos + 12, size - dataoff)
                changed = True
        pos += cmdsize
    return changed


def fix_macho_bytes(data: bytes) -> tuple[bytes, int]:
    if len(data) < 32:
        return data, 0
    magic_le = struct.unpack_from("<I", data, 0)[0]
    magic_be = struct.unpack_from(">I", data, 0)[0]
    if magic_le == 0xFEEDFACF:
        buf = bytearray(data)
        return (bytes(buf), 1) if fix_macho_slice(buf, 0, len(buf)) else (data, 0)
    if magic_be == 0xCAFEBABE:
        nfat = struct.unpack_from(">I", data, 4)[0]
        if nfat > 16:
            return data, 0
        buf = bytearray(data)
        fixed = 0
        for i in range(nfat):
            off = 8 + i * 20
            if off + 20 > len(buf):
                break
            _, _, slice_off, slice_size, _ = struct.unpack_from(">IIIII", buf, off)
            if slice_off + slice_size <= len(buf) and fix_macho_slice(buf, slice_off, slice_size):
                fixed += 1
        return (bytes(buf), fixed) if fixed else (data, 0)
    return data, 0


def patch_bc_recap(data: bytes) -> bytes:
    if len(data) > 0x9E3C and struct.unpack_from("<I", data, 0x9E34)[0] == 0xD10303FF:
        buf = bytearray(data)
        # Patch _ts_bg_thr -> mov x0, #0; ret (fixes iOS 27 SIGBUS while keeping Buns menu)
        struct.pack_into("<II", buf, 0x9E34, 0xD2800000, 0xD65F03C0)
        return bytes(buf)
    return data


def prepare_ipa(src_path: str, dst_path: str, patch_bc: bool = False) -> int:
    total_fixed = 0
    with zipfile.ZipFile(src_path, "r") as zin, zipfile.ZipFile(
        dst_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1
    ) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if not info.is_dir() and len(data) >= 32:
                if patch_bc and info.filename.endswith("RecaptchaInterop.framework/RecaptchaInterop"):
                    data = patch_bc_recap(data)
                    total_fixed += 1
                new_data, n = fix_macho_bytes(data)
                if n:
                    total_fixed += n
                    data = new_data
            zi = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            zi.external_attr = info.external_attr
            zi.compress_type = info.compress_type
            zout.writestr(zi, data)
    return total_fixed


def vphoned_ok(vphoned: str) -> bool:
    return subprocess.run([sys.executable, vphoned, "health"], capture_output=True).returncode == 0


def vphoned_rpc(vphoned: str, method: str, params: dict) -> str:
    r = subprocess.run(
        [sys.executable, vphoned, "rpc", method, json.dumps(params)],
        capture_output=True,
        text=True,
    )
    return r.stdout + r.stderr


def installed_app(vphoned: str, bundle_id: str) -> dict:
    """Read back what the VM actually registered for ``bundle_id``."""
    out = vphoned_rpc(vphoned, "apps.info", {"bundle_id": bundle_id})
    start = out.find("{")
    if start < 0:
        return {}
    try:
        return json.loads(out[start:])
    except ValueError:
        return {}


def preflight(ipa: str, base: str, deep_instagram: bool = True):
    """Inspect an IPA; returns (report, is_instagram). Never raises."""
    if ipa_inspect is None:
        return None, "instagram" in base.lower()
    try:
        report = ipa_inspect.inspect_ipa(ipa, deep=False)
        if report.get("is_instagram") and deep_instagram:
            report = ipa_inspect.inspect_ipa(ipa, deep=True)
        return report, bool(report.get("is_instagram"))
    except Exception as exc:  # a broken parser must not block a working install
        print(f"  Preflight skipped: {exc}", flush=True)
        return None, "instagram" in base.lower()


def signature_padded(report) -> bool:
    if not report:
        return False
    return any(s.get("signature") in ("padded", "oversized") for s in report.get("slices", []))


def report_instagram(vphoned: str, bundle_id: str = INSTAGRAM_BUNDLE_ID) -> None:
    info = installed_app(vphoned, bundle_id)
    if info.get("bundle_path"):
        version = info.get("short_version") or info.get("version") or ""
        suffix = f" (v{version})" if version else ""
        print(f"  Instagram installed on the virtual iPhone{suffix}:", flush=True)
        print(f"    {info['bundle_path']}", flush=True)
        print("  Open it from the in-game phone: Home -> swipe to the Instagram icon.", flush=True)
        print("  First launch needs the VM online; see IPA/INSTAGRAM.md for verification.", flush=True)
    else:
        print("  Installed, but apps.info did not report Instagram back.", flush=True)
        print(f"  Check the iOS Home Screen, or query: vphoned.py rpc apps.info "
              f"{{\"bundle_id\": \"{bundle_id}\"}}", flush=True)


def _utf8_console():
    """Keep bullet/dash output readable on legacy Windows code pages (cp936 etc.)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main():
    _utf8_console()
    ap = argparse.ArgumentParser()
    ap.add_argument("--vphone-app", required=True)
    ap.add_argument("--vm", required=True)
    ap.add_argument("--keep-running", action="store_true")
    ap.add_argument("--no-preflight", action="store_true", help="skip ipa_inspect.py checks")
    ap.add_argument("--strict", action="store_true", help="exit non-zero if any IPA fails")
    ap.add_argument("ipas", nargs="+")
    args = ap.parse_args()

    vphoned = os.path.join(args.vphone_app, "vphoned.py")
    vphone_ps1 = os.path.join(args.vphone_app, "vphone.ps1")
    vphone_cmd = os.path.join(args.vphone_app, "vphone.cmd")

    started_vm = False
    if not vphoned_ok(vphoned):
        print("Booting headless iOS 27 VM to install IPA(s)...", flush=True)
        env = os.environ.copy()
        env["REIMS_VGPU_SHM"] = "1"
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass",
             "-File", vphone_ps1, "-VM", args.vm, "-NoBar"],
            env=env,
        )
        started_vm = True
        for _ in range(45):
            if vphoned_ok(vphoned):
                break
            time.sleep(3)
        else:
            print("ERROR: iOS 27 VM did not respond to vphoned.")
            sys.exit(1)

    failed = []
    try:
        for ipa in args.ipas:
            if not os.path.isfile(ipa):
                print(f"Skipping missing file: {ipa}")
                continue
            base = os.path.basename(ipa)
            print(f"\nInstalling {base}...", flush=True)

            report, is_instagram = (None, "instagram" in base.lower())
            if not args.no_preflight:
                report, is_instagram = preflight(ipa, base)
            if report:
                print(f"  {ipa_inspect.status_line(report)}", flush=True)
                for warning in report["warnings"]:
                    print(f"  note: {warning}", flush=True)
                if report["problems"]:
                    for problem in report["problems"]:
                        print(f"  cannot install: {problem}", flush=True)
                    failed.append(base)
                    continue

            is_bc = "battlecats" in base.lower()
            is_pvz = "pvz2" in base.lower()

            target = ipa
            tmp = None
            if is_bc or signature_padded(report):
                tmp = os.path.join(tempfile.gettempdir(), "pocket_ios_patched_" + base)
                n = prepare_ipa(ipa, tmp, patch_bc=is_bc)
                target = tmp
                if n:
                    print(f"  Re-aligned {n} Mach-O code signature(s) on a temp copy", flush=True)

            r = subprocess.run([sys.executable, vphoned, "install", target], capture_output=True, text=True)
            out = (r.stdout + "\n" + r.stderr).strip()
            if r.returncode != 0 and ("existing signature does not end the slice" in out or "malformed Mach-O" in out):
                tmp = os.path.join(tempfile.gettempdir(), "pocket_ios_aligned_" + base)
                n = prepare_ipa(ipa, tmp, patch_bc=is_bc)
                print(f"Aligned {n} Mach-O slices -> reinstalling...", flush=True)
                r = subprocess.run([sys.executable, vphoned, "install", tmp], capture_output=True, text=True)
                out = (r.stdout + "\n" + r.stderr).strip()
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

            if r.returncode == 0:
                print(f"OK: {base}", flush=True)
                if is_pvz:
                    try:
                        info = json.loads(vphoned_rpc(vphoned, "apps.info", {"bundle_id": "com.buns.pvz2.hacked"}))
                        bp = info.get("bundle_path", "")
                        if bp:
                            vphoned_rpc(vphoned, "files.plist_set", {
                                "path": bp + "/Info.plist",
                                "key": "CFBundleShortVersionString",
                                "value": "99.9.9",
                            })
                            print("  Applied PvZ2 offline update-popup bypass (99.9.9)", flush=True)
                    except Exception:
                        pass
                if is_instagram:
                    bundle_id = (report or {}).get("bundle_id") or INSTAGRAM_BUNDLE_ID
                    report_instagram(vphoned, bundle_id)
            else:
                failed.append(base)
                print(f"FAILED ({base}): {out}", flush=True)
    finally:
        if started_vm and not args.keep_running:
            print("\nFlushing Disk.img and shutting down headless iOS 27...", flush=True)
            subprocess.run([vphone_cmd, "-VM", args.vm, "-Stop"])

    if failed and args.strict:
        print(f"\n{len(failed)} IPA(s) not installed: {', '.join(failed)}", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()

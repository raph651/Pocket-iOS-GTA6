"""Tests for scripts/ipa_inspect.py — synthetic .ipa fixtures, no real IPAs needed.

Run with:  python3 -m unittest discover -s scripts/tests
"""
import io
import os
import struct
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import install_ipa  # noqa: E402
import ipa_inspect  # noqa: E402

ARM64 = 0x0100000C
X86_64 = 0x01000007
DATAOFF = 0x4000
DATASIZE = 0x100


def _macho(cputype=ARM64, subtype=0, cryptid=0, sig_slack=0):
    lc_enc = struct.pack("<IIIIII", 0x2C, 24, 0x1000, 0x100, cryptid, 0)
    lc_sig = struct.pack("<IIII", 0x1D, 16, DATAOFF, DATASIZE)
    sizeofcmds = len(lc_enc) + len(lc_sig)
    header = struct.pack("<IiiIIIII", 0xFEEDFACF, cputype, subtype, 2, 2, sizeofcmds, 0, 0)
    body = header + lc_enc + lc_sig
    body += b"\x00" * (DATAOFF - len(body))
    body += b"\x00" * (DATASIZE + sig_slack)
    return body


def _fat(slices):
    count = len(slices)
    header_size = 8 + count * 20
    offset = (header_size + 0x3FFF) & ~0x3FFF
    entries, body = [], b""
    for cputype, subtype, data in slices:
        body += b"\x00" * (offset - header_size - len(body))
        entries.append((cputype, subtype, offset, len(data), 14))
        body += data
        offset = (offset + len(data) + 0x3FFF) & ~0x3FFF
    header = struct.pack(">II", 0xCAFEBABE, count)
    for cputype, subtype, off, size, align in entries:
        header += struct.pack(">iiIII", cputype, subtype, off, size, align)
    return header + body


def _info_plist(bundle_id="com.burbn.instagram", min_os="15.0", family=(1,)):
    import plistlib

    return plistlib.dumps(
        {
            "CFBundleIdentifier": bundle_id,
            "CFBundleName": "Instagram",
            "CFBundleDisplayName": "Instagram",
            "CFBundleExecutable": "Instagram",
            "CFBundleShortVersionString": "351.0.0",
            "CFBundleVersion": "351000000",
            "MinimumOSVersion": min_os,
            "UIDeviceFamily": list(family),
        },
        fmt=plistlib.FMT_BINARY,
    )


def build_ipa(path, exe=None, plist=None, extra=None):
    exe = _macho() if exe is None else exe
    plist = _info_plist() if plist is None else plist
    extra = extra or {}
    app = "Payload/Instagram.app/"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(app + "Info.plist", plist)
        zf.writestr(app + "Instagram", exe)
        for name, data in extra.items():
            zf.writestr(app + name, data)
    return path


class InspectTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def ipa(self, name="Instagram.ipa", **kwargs):
        return build_ipa(os.path.join(self._tmp.name, name), **kwargs)

    def test_clean_ipa_is_installable(self):
        report = ipa_inspect.inspect_ipa(self.ipa())
        self.assertEqual(report["problems"], [])
        self.assertEqual(report["bundle_id"], "com.burbn.instagram")
        self.assertTrue(report["is_instagram"])
        self.assertEqual(report["min_os"], "15.0")
        self.assertEqual([s["arch"] for s in report["slices"]], ["arm64"])
        self.assertFalse(report["slices"][0]["encrypted"])
        self.assertEqual(report["slices"][0]["signature"], "ok")

    def test_encrypted_main_executable_is_blocking(self):
        report = ipa_inspect.inspect_ipa(self.ipa(exe=_macho(cryptid=1)))
        self.assertTrue(any("encrypted" in p.lower() for p in report["problems"]))
        self.assertEqual(ipa_inspect.main([report["path"], "--no-color"]), 2)

    def test_padded_signature_is_warning_then_repaired(self):
        path = self.ipa(exe=_macho(sig_slack=16))
        report = ipa_inspect.inspect_ipa(path)
        self.assertIn("padded", report["slices"][0]["signature"])
        self.assertEqual(report["problems"], [])
        self.assertTrue(any("re-aligns" in w for w in report["warnings"]))

        fixed = os.path.join(self._tmp.name, "fixed.ipa")
        install_ipa.prepare_ipa(path, fixed)
        self.assertEqual(ipa_inspect.inspect_ipa(fixed)["slices"][0]["signature"], "ok")

    def test_fat_binary_reports_all_slices(self):
        exe = _fat(
            [
                (ARM64, 0, _macho()),
                (X86_64, 0, _macho(cputype=X86_64)),
            ]
        )
        report = ipa_inspect.inspect_ipa(self.ipa(exe=exe))
        self.assertEqual(sorted(s["arch"] for s in report["slices"]), ["arm64", "x86_64"])
        self.assertEqual(report["problems"], [])

    def test_x86_only_binary_is_blocking(self):
        report = ipa_inspect.inspect_ipa(self.ipa(exe=_macho(cputype=X86_64)))
        self.assertTrue(any("arm64" in p for p in report["problems"]))

    def test_arm64e_only_warns(self):
        report = ipa_inspect.inspect_ipa(self.ipa(exe=_macho(subtype=2)))
        self.assertEqual([s["arch"] for s in report["slices"]], ["arm64e"])
        self.assertTrue(any("arm64e" in w for w in report["warnings"]))

    def test_future_min_os_warns(self):
        report = ipa_inspect.inspect_ipa(self.ipa(plist=_info_plist(min_os="29.0")))
        self.assertTrue(any("vphone runs iOS 27" in w for w in report["warnings"]))

    def test_ipad_only_warns(self):
        report = ipa_inspect.inspect_ipa(self.ipa(plist=_info_plist(family=(2,))))
        self.assertTrue(any("iPad-only" in w for w in report["warnings"]))

    def test_deep_scan_finds_encrypted_framework(self):
        extra = {"Frameworks/IGCore.framework/IGCore": _macho(cryptid=1)}
        report = ipa_inspect.inspect_ipa(self.ipa(extra=extra))
        self.assertEqual(
            report["encrypted_binaries"],
            ["Payload/Instagram.app/Frameworks/IGCore.framework/IGCore"],
        )
        self.assertTrue(any("dyld" in p for p in report["problems"]))
        # --no-deep skips Frameworks, so the same bundle passes the shallow check
        shallow = ipa_inspect.inspect_ipa(self.ipa(name="shallow.ipa", extra=extra), deep=False)
        self.assertEqual(shallow["encrypted_binaries"], [])

    def test_missing_bundle_id_is_blocking(self):
        import plistlib

        report = ipa_inspect.inspect_ipa(
            self.ipa(plist=plistlib.dumps({"CFBundleExecutable": "Instagram"}, fmt=plistlib.FMT_BINARY))
        )
        self.assertTrue(any("CFBundleIdentifier" in p for p in report["problems"]))

    def test_non_ipa_is_rejected(self):
        path = os.path.join(self._tmp.name, "notes.txt")
        with open(path, "w") as fh:
            fh.write("hello")
        report = ipa_inspect.inspect_ipa(path)
        self.assertTrue(report["problems"])

    def test_cli_json(self):
        path = self.ipa()
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = ipa_inspect.main([path, "--json"])
        self.assertEqual(code, 0)
        self.assertIn('"bundle_id": "com.burbn.instagram"', buf.getvalue())

    def test_status_line(self):
        report = ipa_inspect.inspect_ipa(self.ipa())
        line = ipa_inspect.status_line(report)
        self.assertIn("com.burbn.instagram", line)
        self.assertIn("v351.0.0", line)
        self.assertIn("decrypted", line)


    def test_main_survives_legacy_windows_code_page(self):
        # A Chinese-locale console defaults to cp936; the bullet/dash output must not explode.
        stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict")
        old = sys.stdout
        sys.stdout = stream
        try:
            code = ipa_inspect.main([self.ipa(), "--no-color"])
            stream.flush()
        finally:
            sys.stdout = old
        self.assertEqual(code, 0)


class InstallerIntegrationTests(unittest.TestCase):
    """The installer's preflight wrapper, without booting a VM."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _ipa(self, **kwargs):
        return build_ipa(os.path.join(self._tmp.name, "Instagram.ipa"), **kwargs)

    def test_instagram_preflight_goes_deep(self):
        # A clean main executable is not enough: Instagram's frameworks must be clean too.
        extra = {"Frameworks/IGCore.framework/IGCore": _macho(cryptid=1)}
        report, is_instagram = install_ipa.preflight(self._ipa(extra=extra), "Instagram.ipa")
        self.assertTrue(is_instagram)
        self.assertTrue(any("dyld" in p for p in report["problems"]))

    def test_non_instagram_preflight_stays_shallow(self):
        extra = {"Frameworks/IGCore.framework/IGCore": _macho(cryptid=1)}
        path = build_ipa(
            os.path.join(self._tmp.name, "SomeGame.ipa"),
            plist=_info_plist(bundle_id="com.example.somegame"),
            extra=extra,
        )
        report, is_instagram = install_ipa.preflight(path, "SomeGame.ipa")
        self.assertFalse(is_instagram)
        self.assertEqual(report["problems"], [])

    def test_signature_padded_flag(self):
        report, _ = install_ipa.preflight(self._ipa(exe=_macho(sig_slack=8)), "Instagram.ipa")
        self.assertTrue(install_ipa.signature_padded(report))
        clean, _ = install_ipa.preflight(self._ipa(), "Instagram.ipa")
        self.assertFalse(install_ipa.signature_padded(clean))

    def test_preflight_never_raises_on_garbage(self):
        path = os.path.join(self._tmp.name, "broken.ipa")
        with open(path, "wb") as fh:
            fh.write(b"not a zip")
        report, is_instagram = install_ipa.preflight(path, "broken.ipa")
        self.assertFalse(is_instagram)
        self.assertTrue(report["problems"])


if __name__ == "__main__":
    unittest.main()

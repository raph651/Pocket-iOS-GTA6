# Instagram on Pocket-iOS

Instagram runs in Pocket-iOS the same way any other app does: as a **decrypted
`.ipa`** you supply yourself, installed onto your virtual iPhone's `Disk.img`.
Virtual iOS has no working App Store / Apple ID sign-in (see
[Compatibility Notes](../README.md#compatibility-notes)), so a one-click
"download Instagram" button is not possible.

> **What this repository adds:** a preflight + install path for Instagram that
> checks the `.ipa` *before* the VM boots, re-aligns its code signature when
> needed, scans every framework for leftover FairPlay encryption, and confirms
> the app actually registered on the virtual iPhone afterwards.
>
> **What it does not include:** no Instagram binary, no Apple firmware, no iOS
> disk image, no decrypted app bundles. You provide your own legally obtained
> `.ipa`.

---

## 1. What you need

| Requirement | Detail |
|---|---|
| **Decrypted `Instagram.ipa`** | Dumped from a device you own / an app you paid for. App Store IPAs are FairPlay-encrypted and will install but crash on launch — see the preflight check below. |
| **Disk space** | ~350–450 MB inside the VM plus the `.ipa` itself. The installer writes a temporary repaired copy, so keep ~2× free while installing. |
| **iOS 27 VM already created** | `Disk.img` present — see the main [Quick Start](../README.md#quick-start-1-click-pocket-iosexe--drag--drop). |
| **VM online from GTA VI** | Instagram's feed needs network. QEMU's slirp networking works (that is how Safari works in-game). |

---

## 2. Check the `.ipa` first (10 seconds, no VM boot)

```bash
python scripts/ipa_inspect.py Instagram.ipa
```

A good file looks like this:

```
Instagram.ipa (412.3 MiB)
  bundle:   com.burbn.instagram
  version:  v351.0.0 (351000000)
  min iOS:  15.0
  slices:   arm64 decrypted/ok
  OK:      installable on virtual iOS 27
```

| Result | Meaning |
|---|---|
| `OK` | Ready to install. |
| `warn: ... padding` | Installer re-aligns the signature automatically — no action needed. |
| `ERROR: ... FairPlay-encrypted` | The binary is still encrypted. Install will "succeed" but the app dies at launch; decrypt the IPA first. |
| `ERROR: Encrypted binaries inside the bundle` | Same problem inside a framework/dylib — the whole bundle must be decrypted, not just the main executable. |
| `ERROR: No arm64 slice` | x86-only or armv7-only build; vphone emulates an arm64 iPhone. |

Exit codes: `0` installable, `1` warnings only, `2` blocking problem. Add
`--json` for scripts, `--no-deep` to skip the Frameworks scan (faster, less
thorough).

The same preflight runs inside `install_ipa.py`: Instagram gets the **deep**
scan (all frameworks and plug-ins), every other `.ipa` gets the fast shallow
check. Use `--no-preflight` to bypass it if you know your file is good.

---

## 3. Install it

Pick whichever route you prefer — all three end up in the same `Disk.img`.

**A. Drag & drop (anytime, VM closed or live):**
Drag `Instagram.ipa` onto `Pocket-iOS.exe` or onto `IPA\Install-IPA.bat`.

**B. First-run auto-preload:**
Drop `Instagram.ipa` into the `IPA\` folder next to `Pocket-iOS.exe` *before*
your first launch. It installs once, then a marker file prevents repeats. If you
already have a marker, use route A for later apps.

**C. Command line:**

```powershell
python scripts\install_ipa.py --vphone-app <vphone-runtime\app> --vm <vphone-ios27> Instagram.ipa
```

The installer boots headless iOS 27 if needed, prints the preflight summary,
repairs signature padding on a temp copy, installs, verifies with `apps.info`,
then flushes `Disk.img`. Instagram's extra output looks like:

```
Installing Instagram.ipa...
  com.burbn.instagram • v351.0.0 • iOS 15.0+ • arm64 • decrypted
  Re-aligned 1 Mach-O code signature(s) on a temp copy
OK: Instagram.ipa
  Instagram installed on the virtual iPhone (v351.0.0):
    /private/var/containers/Bundle/Application/.../Instagram.app
  Open it from the in-game phone: Home -> swipe to the Instagram icon.
```

---

## 4. Open it in GTA VI

1. Pull out the in-game phone (**Up Arrow / B / D-Pad Up**).
2. Hover **Row 4, Col 3 (`POCKET-iOS`)** and press **A / Space**.
3. The iOS 27 Home Screen is the mirror of your virtual iPhone — swipe to the
   Instagram icon and tap it.
4. Instagram is portrait-first; rotate the phone to landscape and the 3D phone
   in Jason/Lucia's hand follows automatically (same rotation pipeline that
   drives Bloons TD 6).
5. **Right-click / Home key** returns to the Home Screen, **Esc / B** exits back
   to GTA VI's native phone.

Typing in Instagram's search or login fields uses the normal keyboard passthrough
(`A–Z`, `0–9`, `Enter`, `Backspace`, punctuation).

---

## 5. Verification checklist

Run through this after the first launch — it separates "the install path worked"
from "Instagram on virtual iOS is usable":

- [ ] Instagram icon appears on the iOS 27 Home Screen.
- [ ] App launches past the splash screen without a dyld/encryption crash.
- [ ] Home feed or login screen renders (no black screen).
- [ ] Portrait → landscape rotation moves the 3D phone in-hand.
- [ ] Tapping/typing works in a text field.
- [ ] Network: Safari in the same VM can load a page (if not, the VM has no
      network — unrelated to Instagram).

If any step fails, capture the output of
`vphoned.py rpc apps.info {"bundle_id": "com.burbn.instagram"}` and the
installer console log before reporting.

---

## 6. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `cannot install: Main executable is still FairPlay-encrypted` | App Store IPA, never decrypted | Decrypt the bundle on your device, then re-export the `.ipa`. |
| `cannot install: ... dyld will refuse to load them` | Encrypted framework/dylib inside the bundle | Decrypt the whole `Payload/Instagram.app`, not just the main binary. |
| Installs, then crashes immediately at launch | Still-encrypted slice, or a slice iOS 27 rejects | Re-run `ipa_inspect.py --no-deep` (fast) and then without it; both must be clean. |
| `existing signature does not end the slice` | Signature alignment padding | Installer repairs it on a temp copy; if it still fails, re-download the `.ipa` — the signature block is truncated. |
| Icon appears but tapping does nothing | SpringBoard still finishing registration | Wait a few seconds, or reboot the VM (`vphone.cmd -VM <vm> -Stop` then relaunch). |
| Black screen inside the app | Metal path / GPU emulation | Confirm other Metal apps (Subway Surfers) render; legacy OpenGL ES 2.0 apps cannot run on vphone at all. |
| Account login loops or asks for verification | Instagram account flows expect Apple services that vphone cannot provide | Not something this repo can patch — the sideload path itself is working. |

---

## 7. Removing it

Delete the icon from the Home Screen (long-press), or reinstall a clean
`Disk.img` snapshot. Nothing in the repository changes.

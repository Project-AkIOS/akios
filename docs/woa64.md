# woa64: Windows 10 Mobile on ARM64

The `woa64` target builds Windows 10 Mobile (build 14901, ARM64) for a phone: the device's woa64 firmware (an EDK2
package next to the iOS one), our Windows drivers, and a Windows image with them. `ak --target woa64 CMD` (or
`AKIOS_TARGET=woa64`) picks it; its output goes to `out/<device>-woa64/`. ("woa64", not "woa": "woa" also names 32-bit
ARM Windows.)

It is a bring-up target: the image boots to the kernel and services on the Pixel 8a, with the firmware's boot logo
on the panel; it does not reach the lock screen yet.

## What builds what

| Command | Runs on | Makes |
|---|---|---|
| `ak firmware [--no-wdat]` | WSL (Mu-Silicium) | `firmware.img`, the woa64 firmware package (`--no-wdat`: without the WDAT table, a bring-up experiment) |
| `ak drivers [NAME..]` | Windows: VS 2017 MSBuild, through WSL's interop; signed in WSL | `drivers/*.sys` (+ INF), signed with the kit's OEM test certificate |
| `ak ffu [--keep]` | Windows Sandbox: PkgGen, FeatureMerger, ImageApp | `<device>.ffu` |
| `ak images [--ffu F]` | WSL | `EFIESP`, `MainOS`, `Data` `.img` and `.simg` (EFIESP with our BCD) |
| `ak flash [--data]` | fastboot | writes `EFIESP.simg` and `MainOS.simg` (and `Data.simg`) to the partitions of those names |
| `ak fwboot NAME` | fastboot | RAM-boots `firmware.img`, which starts Windows from MainOS; keeps the firmware's log |
| `ak doctor` | both | checks everything below |

So a whole build is:

```
./ak --target woa64 firmware
./ak --target woa64 drivers
./ak --target woa64 ffu          # about 10 minutes; a Sandbox window opens and closes by itself
./ak --target woa64 images
./ak --target woa64 flash
./ak --target woa64 fwboot first-try
```

The sources: the firmware in `firmware/` (`Platforms/<vendor>/<device>woa64Pkg`), the drivers, OEM package
definitions, feature manifest, ImageApp input and BCD in the [woa64](../woa64) submodule, the settings in
`devices/<device>/device.toml` (`[target.woa64.*]`) and akios.toml's `[woa64]`.

## Requirements

Windows 10/11 (x64, Pro or better for Windows Sandbox) with WSL 2. These are the versions akios is built and tested
with (contemporary with build 14901's ARM64 support); newer Visual Studio, SDK or WDK releases are untested.

### Windows side

| What | Version | Notes |
|---|---|---|
| Visual Studio 2017 | 15.9 (any edition) | workload "Desktop development with C++", component "Visual C++ compilers and libraries for ARM64" |
| Windows SDK | 10.0.16299.91 | the Fall Creators Update SDK |
| Windows Driver Kit | 10.0.16299.15 | with its Visual Studio extension and the ARM/ARM64 additions; brings PkgGen, FeatureMerger and the kit's OEM test certificates (`Windows Kits\10\Tools`) |
| Windows Phone imaging tools | 10.0.15063 | ImageApp and its libraries (`Tools\bin\i386`) from the 15063 Windows Driver Kit's phone tools; `[woa64] kits15063` points at the `Windows Kits\10` directory holding them |
| Windows 10 Mobile adaptation kit | 14901, ARM64 | Microsoft's packages (`MSPackages`) and feature manifests (`FMFiles`); not redistributable, never committed. Only this kit's binaries go into the image |
| Windows Sandbox | the Windows feature | PkgGen (driver packages) and ImageApp need it: they load registry hives and stage drivers into an offline driver store, which the host refuses |
| A code-signing certificate | in CurrentUser\My, with its key | signs package catalogs and the FFU (the kit's own OEM test certificates have expired) |

Several Visual Studio, SDK and WDK versions may sit side by side; akios uses only the ones named in `[woa64]`.

### WSL side

```
sudo apt install osslsigncode openssl cabextract mtools ntfs-3g android-sdk-libsparse-utils python3
```

(`ntfs-3g` provides `ntfsfix`, `android-sdk-libsparse-utils` `img2simg`.) The firmware build needs what the ios
target's does ([getting-started.md](getting-started.md)). `adb` and `fastboot` come from Android's platform-tools: in
WSL's PATH, or, where WSL has no USB, Windows' own through `[tools]` in local.toml (below).

### Settings: local.toml

akios.toml's `[woa64]` has default paths; put yours in `local.toml` next to it (merged over akios.toml, ignored by git):

```toml
[woa64]
work      = 'C:\akios-woa64'                          # no spaces; on the same drive as the kit
kits15063 = 'D:\kits\cptt15063\Windows Kits\10'
kit       = 'D:\kits\14901'
sign      = "THUMBPRINT"                              # your test-signing certificate

[tools]                                                # only if WSL cannot see the phone
adb      = "/mnt/c/platform-tools/adb.exe"
fastboot = "/mnt/c/platform-tools/fastboot.exe"
```

`work` must be on the kit's drive: ImageApp's package root (`work\msroot`) is the kit's `MSPackages` as hard links,
made once, with `Microsoft.PhoneFM.cab` replaced (the link is removed first; the kit itself is never written).

### Signing certificate

Any code-signing certificate with an exportable key will do; for example, in PowerShell:

```powershell
New-SelfSignedCertificate -Type CodeSigningCert -Subject "CN=My Test Signing" -CertStoreLocation Cert:\CurrentUser\My -KeyExportPolicy Exportable -HashAlgorithm SHA256
```

Its thumbprint goes into `[woa64] sign`. `ak ffu` exports it with a random password for the Sandbox run only (the
Sandbox imports it, the files are deleted as soon as it has). The image is built with `CODEINTEGRITY_TEST` and the
BCD turns test signing on, so the certificate need not be trusted anywhere.

Drivers are signed differently: with the kit's "Windows Phone OEM Test Cert 2013", which the image's test policy
trusts. It expired; `osslsigncode` signs with it anyway (signtool refuses) and kernel code integrity does not check
the date.

## How the image is made

`ak ffu` prepares `[woa64] work\ffu` in WSL and runs the rest in Windows Sandbox (the WDK, the 15063 tools and the
work directory mapped in):

1. **Packages** (PkgGen, owner AkiWP, version 10.0.14901.0): DeviceLayout (partitions, 4096-byte sectors),
   OEMDevicePlatform, Woa64Wdt (a boot-start service) and Woa64Display (a driver package, its INF staged).
2. **PhoneFM**: the kit's feature manifests list the ARM32 guest packages for every image; the Cortex-A715 and X3
   cores have no AArch32, so `woa64/tools/fm-noguest.py` drops them. MicrosoftPhoneFM.xml is repacked as
   Microsoft.PhoneFM.cab into msroot (ImageApp reads it from the package root); MSOptionalFeatures.xml is passed as
   an extra feature manifest.
3. **FeatureMerger** (`+ConvertToCBS`) merges `woa64/<device>/oem/akitaFM.xml`.
4. **ImageApp** (the WDK's tools with the 15063 imaging tools over them and the OS's own wimgapi) builds the FFU
   from `OEMInput.xml`: features PRODUCTION, CODEINTEGRITY_TEST, en-US.

`ak images` splits the FFU by its GPT (`woa64/tools/ffu2parts.py`), puts `woa64/<device>/oem/BCD` into the EFIESP
(test signing, no debugger, no failed-boot counting: [woa64/akita/oem/README.md](../woa64/akita/oem/README.md)),
clears the dirty flag ImageApp leaves on MainOS, and makes the sparse images fastboot wants (4096-byte blocks). It
checks that the FFU's partition GUIDs match those DeviceLayout.xml pins: only partition contents are flashed, so the
image must name the phone's partitions by their GUIDs ([woa64/akita/oem/README.md](../woa64/akita/oem/README.md#partition-guids)).

Logs: every run's in `[paths] logs/woa64-<command>-<time>/` (for `ffu`: PkgGen, FeatureMerger and ImageApp's own).
`ak ffu --keep` leaves the Sandbox running at the end, to look around in it.

## The phone

The firmware is RAM-booted (`ak fwboot`): the phone's own boot slots and Android stay as they are. Windows needs
partitions named `EFIESP`, `MainOS` and `Data` on the phone's UFS, which `ak flash` writes by name. Making them is a
one-time step done by hand (ak never writes partition tables): for akita, see
[woa64/akita/README.md](../woa64/akita/README.md#partitions). On akita they replace the ios target's partitions.

`ak flash` writes Data only with `--data`: Windows keeps its user data and first-boot state there.

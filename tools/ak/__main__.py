"""ak: AkIOS's build, boot and flash tool.

  ak toolchain              (re)make .cache/toolchain from tools/toolchain (slow the first time)
  ak kernel                 configure and build the kernel from xnu/ (out/kernel, out/kernel.full)
  ak firmware               build our EDK2 firmware (firmware/ inside .cache/mu-silicium) into out/firmware.img
  ak fwboot NAME            RAM-boot out/firmware.img, wait for the phone to come back to Android, keep its log
  ak userland [--oslog L,..] build out/akios.apfs, the RAM disk the kernel starts from, out of userland/ (its
                            userland.toml; --oslog: those launchd jobs log to the console)
  ak loader                 build the UEFI loader from loader/ (out/loader: UniXNU.efi, DarwinBoot.efi, Fat.efi)
  ak esp [--quiet] [--flash] [ARGS]
                            out/esp.img + esp.simg: the ESP our firmware boots from (UniXNU, DarwinBoot, the kernel,
                            its device tree, out/akios.apfs); `fastboot flash esp out/esp.simg` writes it
  ak log [--kernel]         the phone's console log (or kernel log) over the cable
  ak status                 where the phone is: fastboot, Android (adb) or iOS (usbmux)

  ak devices                the devices ak knows (devices/*/device.toml) and their targets; * the one it works for

ak --device NAME CMD works for another device (or AKIOS_DEVICE=NAME); what it makes goes to out/<device>/.
ak --target TARGET CMD picks what is built for the phone (or AKIOS_TARGET=TARGET; default: akios.toml's target, ios):
  ios     iOS (XNU, the RAM disk, the ESP with UniXNU/DarwinBoot, the akitaPkg firmware): every command
  woa64   Windows 10 Mobile (15254, ARM64): the device's [target.woa64] tables over its own (its firmware package,
          drivers, image); firmware, fwboot, status, devices and these (docs/woa64.md):
            ak firmware --no-wdat     the firmware without the WDAT table (a bring-up experiment)
            ak drivers [NAME..]       build woa64/<device>'s drivers with VS 2017 and sign them with the kit's OEM test
                                      certificate (out/<device>-woa64/drivers)
            ak ffu [--keep]           OEM packages, feature manifest, ImageApp, in Windows Sandbox (<device>.ffu)
            ak images [--ffu F]       EFIESP (with our BCD), MainOS, Data images from the FFU, and their .simg
            ak flash [--data]         fastboot flash the EFIESP and MainOS partitions (and Data) by name
            ak doctor                 check Visual Studio, the SDK, WDK, kits, signing certificate and WSL tools
          Its output goes to out/<device>-woa64/. (woa64, not woa: woa is the 32-bit ARM Windows.)
Every run's output goes to [paths] logs/<command>-<time>/ (logs/<target>-<command>-<time>/ for a target other than ios).
Settings that are a developer's own (paths on their Windows side) go in local.toml, merged over akios.toml (not in git).
"""
import argparse, datetime, os, re, shutil, struct, subprocess, sys, time

from . import adt, bootimg, fat, userland, woa64

try:
    import tomllib
except ImportError:          # Python < 3.11
    import tomli as tomllib

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # tools/ak/ -> the repository


def merged(base, over):
    """BASE with OVER's keys over it, tables merged key by key (a device's file over akios.toml)"""
    out = dict(base)
    for k, v in over.items():
        out[k] = merged(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


# akios.toml, and over it local.toml when there is one: a developer's own settings (not in git)
BASE = tomllib.load(open(os.path.join(ROOT, 'akios.toml'), 'rb'))
if os.path.isfile(os.path.join(ROOT, 'local.toml')):
    BASE = merged(BASE, tomllib.load(open(os.path.join(ROOT, 'local.toml'), 'rb')))


def devices():
    d = os.path.join(ROOT, 'devices')
    return sorted(n for n in os.listdir(d) if os.path.isfile(os.path.join(d, n, 'device.toml')))


# what ak builds for a phone. ios: the whole AkIOS stack. woa64: Windows 10 Mobile on ARM64 (tools/ak/woa64.py); a
# device describes it in [target.woa64] tables, merged over its own when that target is chosen. (woa64, not woa: "woa"
# is also used for 32-bit ARM Windows.)
TARGETS = ('ios', 'woa64')
# the commands only the ios target has, and those only woa64 has
IOS_ONLY = ('toolchain', 'kernel', 'loader', 'userland', 'esp', 'log')
WOA64_ONLY = woa64.COMMANDS


def device_targets(conf):
    return ['ios'] + [t for t in TARGETS[1:] if t in conf.get('target', {})]


def load_device(name, target='ios'):
    """akios.toml with devices/NAME/device.toml merged over it; for a target other than ios, the device's
    [target.<target>] tables merged over that"""
    f = os.path.join(ROOT, 'devices', name, 'device.toml')
    if not os.path.isfile(f):
        sys.exit('ak: no device %r (devices/: %s)' % (name, ', '.join(devices())))
    conf = merged(BASE, tomllib.load(open(f, 'rb')))
    if conf.get('device', {}).get('name') != name:
        sys.exit('ak: %s says [device] name = %r' % (f, conf.get('device', {}).get('name')))
    if target not in TARGETS:
        sys.exit('ak: no target %r (targets: %s)' % (target, ', '.join(TARGETS)))
    if target != 'ios':
        over = conf.get('target', {}).get(target)
        if over is None:
            sys.exit('ak: device %s has no target %s (its targets: %s)' % (name, target, ', '.join(device_targets(conf))))
        conf = merged(conf, over)
    return conf


# the device: ak --device NAME, else AKIOS_DEVICE, else akios.toml's device; the target likewise (--target,
# AKIOS_TARGET, akios.toml's target, ios). main() reloads after parsing.
DEVICE = os.environ.get('AKIOS_DEVICE') or BASE['device']
TARGET = os.environ.get('AKIOS_TARGET') or BASE.get('target', 'ios')
CONF = load_device(DEVICE, TARGET)


def path(key):
    """a [paths] entry; out is the device's own (out/<device>, out/<device>-<target> for a target other than ios): two
    devices' or two targets' builds never mix"""
    p = os.path.expanduser(CONF['paths'][key])
    p = p if os.path.isabs(p) else os.path.join(ROOT, p)
    return os.path.join(p, DEVICE if TARGET == 'ios' else '%s-%s' % (DEVICE, TARGET)) if key == 'out' else p


def device_data(*parts):
    """the device's own data (never in git): [device] data"""
    return os.path.join(os.path.expanduser(CONF['device']['data']), *parts)


def usb_serial():
    return open(device_data('usb_serial')).readline().strip()




def rundir(cmd):
    name = cmd if TARGET == 'ios' else '%s-%s' % (TARGET, cmd)
    d = os.path.join(path('logs'), '%s-%s' % (name, datetime.datetime.now().strftime('%m%d-%H%M%S')))
    os.makedirs(d, exist_ok=True)
    return d


def sh(args, log=None, env=None, cwd=None, check=True, timeout=None):
    """run ARGS (a list); with LOG its output goes there, else to the terminal"""
    out = open(log, 'a') if log else None
    r = subprocess.run(args, stdout=out, stderr=subprocess.STDOUT if out else None, env=env, cwd=cwd, timeout=timeout)
    if out:
        out.close()
    if check and r.returncode != 0:
        sys.exit('ak: %s failed (%d)%s' % (args[0], r.returncode, ', see ' + log if log else ''))
    return r.returncode


def say(*a):
    print('ak:', *a, flush=True)


# ---- kernel -----------------------------------------------------------------------------------------------------------
TOOLCHAIN = os.path.join(ROOT, '.cache', 'toolchain')    # tools/toolchain's sources + what its setup.sh built


def kernel_env():
    """the environment XNU's make wants on Linux: the cctools and Darwin SDK of theos, our toolchain (wrappers, mig,
    the kernel's SDK) first in PATH"""
    t = TOOLCHAIN
    e = dict(os.environ)
    e.update(XNU_SRC=path('xnu'), XNU_HOST_OS='Linux', THEOS=os.environ.get('THEOS', os.path.expanduser('~/theos')),
             XNUDEPS=t, PATH=os.path.join(t, 'host', 'bin') + ':' + os.environ['PATH'],
             XNU_SDK_PATH=os.path.join(t, 'sdk', 'iPhoneOS16.5.xnu.sdk'), XNU_SDK_VERSION='16.5',
             XNU_PLATFORM_PATH=os.path.join(t, 'sdk', 'Platforms', 'iPhoneOS.platform'),
             RC_DARWIN_KERNEL_VERSION=CONF['kernel']['version'], XNU_IIG_SDK='MacOSX26.1.sdk',
             XNU_IIG_OVERRIDE=os.path.join(t, 'compat-12377', 'iig'),
             XNU_COMPAT_INC=os.path.join(t, 'compat-12377', 'include'))
    return e


def sync_toolchain():
    """our toolchain sources (tools/toolchain) into the built tree: what changed there takes effect"""
    if not os.path.exists(os.path.join(TOOLCHAIN, 'host', 'bin', 'mig')):
        sys.exit('ak: no toolchain in %s: run `ak toolchain`' % TOOLCHAIN)
    sh(['rsync', '-a', os.path.join(ROOT, 'tools', 'toolchain') + '/', TOOLCHAIN + '/'])


# the make targets that may fail: XNU's last steps make the kernel extensions' symbol sets and check their exports,
# and fail ("exported name not in import list") for names this machine configuration leaves out (DriverKit's IOService
# methods, Apple silicon's DART). Nothing here loads a kext. Any other failed target (a compile, a link) fails the build.
ACCEPTED_FAILURE = re.compile(r'\.symbolset\]|check_all_exports|config_all|_recurse_into_config|\[(Makefile:[0-9]+: )?all\] Error')


def unexpected_failures(log):
    bad = re.compile(r'^make(\[[0-9]+\])?: \*\*\* ')
    return [l.rstrip() for l in open(log, errors='replace') if bad.match(l) and not ACCEPTED_FAILURE.search(l)]


def cmd_toolchain(a):
    """(re)make .cache/toolchain: our sources, then tools/toolchain/setup.sh there (fetches and builds Apple's open
    sources, lays out the kernel's SDK; slow the first time)"""
    log = os.path.join(rundir('toolchain'), 'setup.log')
    os.makedirs(TOOLCHAIN, exist_ok=True)
    sh(['rsync', '-a', os.path.join(ROOT, 'tools', 'toolchain') + '/', TOOLCHAIN + '/'])
    say('setting up the toolchain in', TOOLCHAIN, '(log:', log + ')')
    sh(['bash', os.path.join(TOOLCHAIN, 'setup.sh')], log=log, env=kernel_env(), cwd=TOOLCHAIN)
    say('toolchain ready')


def kernel_config():
    """the kernel's driver configuration, from akios.toml [kernel]: config/MASTER.hakios (one build option a driver,
    which the conf/files lists name) and bsd/dev/hakios.drivers.h (the list and the built-in default arguments)"""
    k, x = CONF['kernel'], path('xnu')
    drivers, defaults = k['drivers'], ' '.join(k['default_args'])
    master = ['# made by ak from akios.toml [kernel] drivers: the drivers built in (not committed)', '#',
              '#  HAKIOS_DRIVERS = [ %s ]' % ' '.join('hakios_' + d for d in drivers), '#']
    master += ['options\t\tHAKIOS_%s\t# <hakios_%s>' % (d.upper(), d) for d in drivers]
    header = ['/* made by ak from akios.toml [kernel] (not committed) */',
              '#define HAKIOS_DRIVERS_LIST     "%s"' % ' '.join(drivers),
              '#define HAKIOS_DRIVERS_COUNT    %d' % len(drivers),
              '#define HAKIOS_DRIVERS_CONFIG   "akios.toml"',
              '#define HAKIOS_DEFAULT_BOOTARGS "%s"' % defaults]
    for f, lines in ((os.path.join(x, 'config', 'MASTER.hakios'), master), (os.path.join(x, 'bsd', 'dev', 'hakios.drivers.h'), header)):
        text = '\n'.join(lines) + '\n'
        if not os.path.exists(f) or open(f).read() != text:      # unchanged files keep their time: no needless rebuild
            open(f, 'w').write(text)
    say('drivers: %d built in (akios.toml)' % len(drivers))


def cmd_kernel(a):
    log = os.path.join(rundir('kernel'), 'build.log')
    os.umask(0o022)
    kernel_config()
    sync_toolchain()
    say('building XNU from', path('xnu'), '(log:', log + ')')
    m = CONF['kernel']['machine']
    k = os.path.join(path('xnu'), 'BUILD/obj/%s_ARM64_%s/mach.%s.%s' % (CONF['kernel']['config'], m,
                                                                     CONF['kernel']['config'].lower(), m.lower()))
    hostinc = os.path.join(TOOLCHAIN, 'hostinc')
    # the build tools of SETUP/ are Apple's: on Linux they build with a compatibility header
    host_cc = ('clang -include %s/hostcompat.h -I%s -Wno-unused-command-line-argument '
               '-Wno-error=implicit-function-declaration' % (hostinc, hostinc))
    rc = sh(['make', '-k', '-j%d' % os.cpu_count(), 'SDKROOT=iphoneos', 'ARCH_CONFIGS=ARM64', 'MACHINE_CONFIGS=' + m,
             'KERNEL_CONFIGS=' + CONF['kernel']['config'], 'ARCH_STRING_FOR_CURRENT_MACHINE_CONFIG=arm64', 'BUILD_WERROR=0',
             'BUILD_LTO=0', 'DO_CTFMERGE=0', 'HOST_CC=' + host_cc, 'HOST_FLEX=flex', 'HOST_BISON=bison', 'HOST_GM4=m4',
             'CC=xnu-clang', 'CXX=xnu-clang++', 'LOGCOLORS=n'], log=log, env=kernel_env(), cwd=path('xnu'), check=False)
    if rc != 0:
        bad = unexpected_failures(log)
        if bad:
            sys.exit('ak: the kernel build failed (status %d): %s; see %s' % (rc, bad[0][:200], log))
    if not os.path.exists(k):
        sys.exit('ak: no kernel was produced (%s); see %s' % (k, log))
    os.makedirs(path('out'), exist_ok=True)
    full, stripped = os.path.join(path('out'), 'kernel.full'), os.path.join(path('out'), 'kernel')
    sh(['cp', '-p', k, full])
    sh(['cp', '-p', k, stripped])
    sh([os.path.join(TOOLCHAIN, 'host', 'bin', 'strip'), '-x', stripped])
    say('kernel:', stripped, '(%d bytes)' % os.path.getsize(stripped))


# ---- userland ---------------------------------------------------------------------------------------------------------
def cmd_userland(a):
    userland.run(ROOT, CONF, path, rundir, say, a)


# ---- firmware ---------------------------------------------------------------------------------------------------------
def cmd_firmware(a):
    mu, fw = os.path.join(ROOT, '.cache', 'mu-silicium'), os.path.join(ROOT, 'firmware')
    venv = os.path.join(ROOT, '.cache', 'mu-venv', 'bin', 'python3')
    if not os.path.exists(os.path.join(mu, 'build_uefi.py')) or not os.path.exists(venv):
        sys.exit('ak: no Mu-Silicium in .cache/mu-silicium (with its submodules) or no .cache/mu-venv')
    f, vendor = CONF['firmware'], CONF['device']['vendor']
    for link in ('Platforms/' + vendor, 'Silicon/' + vendor, 'Resources/Configs/' + f['config']):
        target = link
        dst = os.path.join(mu, link)
        if not os.path.islink(dst):
            os.symlink(os.path.join(fw, target), dst)
    log = os.path.join(rundir('firmware'), 'build.log')
    say('building the firmware (log:', log + ')')
    # build_uefi.py's device is the package's name without "Pkg" (akitaPkg: akita, akitawoa64Pkg: akitawoa64)
    fw_device = f['package'][:-3] if f['package'].endswith('Pkg') else f['package']
    sh([venv, 'build_uefi.py', '-d', fw_device, '-r', 'DEBUG'], log=log, cwd=mu)
    kernel = bytearray(open(os.path.join(mu, 'Build', f['package'], f['kernel']), 'rb').read())
    # ABL places an arm64 Image at the start of RAM + text_offset (Linux's rule); BootShim's header has the FD's
    # address there: 0, the size, and flags 0xa (little endian, 4K pages, anywhere). The shim copies the FD itself.
    struct.pack_into('<QQQ', kernel, 8, 0, (len(kernel) + 0xfff) & ~0xfff, 0xa)
    out = path('out')
    os.makedirs(out, exist_ok=True)
    open(os.path.join(out, 'firmware-kernel'), 'wb').write(kernel)
    img = os.path.join(out, 'firmware.img')
    open(img, 'wb').write(bootimg.firmware_image(bytes(kernel), CONF['boot_image']))
    say('firmware image:', img)


def cmd_fwboot(a):
    img = os.path.join(path('out'), 'firmware.img')
    d = rundir('fwboot-' + a.name)
    to_bootloader()
    r = fastboot('boot', img, timeout=120)
    if r.returncode != 0:
        sys.exit('ak: fastboot boot failed: ' + r.stderr.strip()[-200:])
    t0 = time.time()
    say('started; waiting for the phone to come back to Android (the firmware log is read from pstore there)')
    time.sleep(10)
    while time.time() - t0 < a.wait and not in_android():
        # a test boot restarts into the bootloader when it is quiet (restart_fastboot=1): from there, a warm restart
        # into Android, which keeps pstore (the boot's log)
        if time.time() - t0 > 30 and in_fastboot():
            say('in the bootloader after %d s: restarting into Android to read pstore' % (time.time() - t0))
            fastboot('reboot', timeout=30)
            time.sleep(10)
        time.sleep(4)
    if not in_android():
        sys.exit('ak: not back in Android after %d s (the phone may sit in the firmware or the bootloader)' % a.wait)
    time.sleep(5)
    for f in ('pmsg-ramoops-0', 'console-ramoops-0'):
        with open(os.path.join(d, f + '.txt'), 'w') as o:
            subprocess.run([tool('adb'), 'shell', 'su', '-c', 'cat /sys/fs/pstore/' + f], stdout=o, stderr=subprocess.STDOUT)
    say('back after %d s; logs in %s' % (time.time() - t0, d))


# ---- loader -----------------------------------------------------------------------------------------------------------
def cmd_loader(a):
    log = os.path.join(rundir('loader'), 'build.log')
    edk2 = os.path.join(ROOT, '.cache', 'mu_basecore')
    if not os.path.exists(os.path.join(edk2, 'MdePkg', 'MdePkg.dec')):
        sys.exit('ak: no %s: git clone --depth 1 -b release/202608 https://github.com/microsoft/mu_basecore there, then\n'
                 '    git submodule update --init --depth 1 MdePkg/Library/BaseFdtLib/libfdt MdePkg/Library/MipiSysTLib/mipisyst '
                 'BaseTools/Source/C/BrotliCompress/brotli' % edk2)
    if not os.path.exists(os.path.join(edk2, 'BaseTools', 'Source', 'C', 'bin', 'GenFw')):
        sh(['make', '-C', os.path.join(edk2, 'BaseTools', 'Source', 'C'), '-j%d' % os.cpu_count()], log=log)
    work = os.path.join(path('out'), 'loader-build')
    os.makedirs(os.path.join(work, 'Build', 'Conf'), exist_ok=True)
    for f in ('target', 'tools_def', 'build_rule'):
        dst = os.path.join(work, 'Build', 'Conf', f + '.txt')
        if not os.path.exists(dst):
            sh(['cp', os.path.join(edk2, 'BaseTools', 'Conf', f + '.template'), dst])
    lo = os.path.join(ROOT, 'loader')
    e = dict(os.environ, WORKSPACE=work, EDK_TOOLS_PATH=os.path.join(edk2, 'BaseTools'), PYTHON_COMMAND='python3',
             CONF_PATH=os.path.join(work, 'Build', 'Conf'), CLANG_BIN='/usr/bin/',
             PACKAGES_PATH=':'.join([lo, lo + '/DarwinBoot', lo + '/UniXNU', edk2]))
    e['PATH'] = ':'.join([edk2 + '/BaseTools/BinWrappers/PosixLike', edk2 + '/BaseTools/Source/C/bin', e['PATH']])
    say('building the loader (log:', log + ')')
    sh(['build', '-p', 'AkiosPkg/AkiosPkg.dsc', '-a', 'AARCH64', '-b', 'DEBUG', '-t', 'CLANGPDB', '-n', str(os.cpu_count())],
       log=log, env=e, cwd=lo)
    out = os.path.join(path('out'), 'loader')
    os.makedirs(out, exist_ok=True)
    for f in ('DarwinBoot.efi', 'Fat.efi', 'UniXNU.efi'):
        sh(['cp', os.path.join(work, 'Build', 'Akios', 'DEBUG_CLANGPDB', 'AARCH64', f), out])
    say('loader:', out)


def akios_toml(line, failsafe, initrd=None):
    q = lambda v: '"%s"' % v.replace('\\', '\\\\').replace('"', '\\"')
    return '\n'.join([
        '# made by ak: the boot manager\'s config on the ESP', 'version = 1', '',
        '[boot]', 'timeout = 3', 'default = "akios"', '',
        '[ui]', 'title = "AkIOS"', '',
        '[[driver]]', 'path = "DarwinBoot.efi"', '',
        '[[entry]]', 'id = "akios"', 'title = "AkIOS"', 'type = "xnu"', 'path = "kernel"', 'args = ' + q(line)] +
        (['initrd = ' + q(initrd)] if initrd else []) + ['',
        '[[entry]]', 'id = "reset"', 'title = "Restart"', 'type = "action"', 'action = "reset"', ''])


# ---- the ESP (our firmware's boot volume, the phone's "esp" partition) --------------------------------------------
ESP_BYTES = 512 << 20


# the RAM disk the entry hands DarwinBoot (its initrd, md0, the root): out/akios.apfs when `ak userland` has made it,
# else the old tree's root.apfs (xnuloader had two: flashboot.apfs as md0, whose /sbin/launchd mounts the system
# volume, and root.apfs as md1; DarwinBoot places one); --initrd picks another
def esp_ramdisk():
    new = os.path.join(path('out'), 'akios.apfs')
    if not os.path.exists(new):
        sys.exit('ak: no out/akios.apfs: run `ak userland` first')
    return new


def iphone_tree():
    return os.path.join(os.path.expanduser(CONF['userland']['ipsw']), CONF['device']['iphone_tree'])



def cmd_esp(a):
    """out/esp.img (and esp.simg for fastboot): UniXNU as the removable-media loader, its config, DarwinBoot, the
    kernel, its device tree (kernel.adt, tools/ak/adt.py) and the RAM disk"""
    out, lo = path('out'), os.path.join(path('out'), 'loader')
    for f in ('UniXNU.efi', 'DarwinBoot.efi'):
        if not os.path.exists(os.path.join(lo, f)):
            sys.exit('ak: no out/loader/%s: run `ak loader` first' % f)
    rd = lambda f: open(f, 'rb').read()
    # --flash: the image the owner uses unplugged ([flash] in akios.toml: no kill switches, no test arguments)
    line = cmdline(a.flash, a.args, a.quiet or (not a.flash and quiet_now()), a.speaker)
    # the RAM disk is the root (md0) unless the line names one, as xnuloader had it
    if not adt.word(line, 'rd='):
        line += ' rd=md0'
    serial = usb_serial()
    ramdisk = os.path.expanduser(a.initrd or esp_ramdisk())
    tree = adt.build(line, iphone_tree(), serial, ramdisk=True, plat=adt.platform(CONF), defaults=' '.join(CONF['kernel']['default_args']))
    open(os.path.join(out, 'kernel.adt'), 'wb').write(tree)
    files = {
        'EFI/BOOT/BOOTAA64.EFI': rd(os.path.join(lo, 'UniXNU.efi')),
        'EFI/UniXNU/akios.toml': akios_toml(line, 0, initrd=os.path.basename(ramdisk)).encode(),
        'EFI/UniXNU/DarwinBoot.efi': rd(os.path.join(lo, 'DarwinBoot.efi')),
        'EFI/UniXNU/kernel': rd(os.path.join(out, 'kernel')),
        'EFI/UniXNU/kernel.adt': tree,
        'EFI/UniXNU/' + os.path.basename(ramdisk): rd(ramdisk),
    }
    img = os.path.join(out, 'esp.img')
    open(img, 'wb').write(fat.make_fat(files, label='AKIOS ESP', size=ESP_BYTES))
    sh(['img2simg', img, os.path.join(out, 'esp.simg')])
    say('ESP:', img, '(and esp.simg); `fastboot flash esp %s` writes it' % os.path.join(out, 'esp.simg'))


# ---- images -----------------------------------------------------------------------------------------------------------
def quiet_now():
    a, b = CONF['test']['quiet_hours']
    h = datetime.datetime.now().hour
    return h >= a or h < b


def cmdline(flash, extra, quiet, speaker=False):
    serial = usb_serial()
    k = CONF['flash'] if flash else CONF['test']
    args = list(CONF['phone']['cmdline'])
    args[1:1] = ['usb_lost_reboot=%d' % k['usb_lost_reboot'], 'test_reboot_after=%d' % k['test_reboot_after'],
                 'usb_serial=' + serial]
    # (speaker=0 by default as in liveboot.sh; a flashed image gets the owner's sound)
    args.append('speaker=1' if (speaker or flash) and not quiet else 'speaker=0')
    if not flash:
        args.append('halt_restarts=1')   # a test boot never powers the phone off (the kernel restarts instead)
    if quiet and not flash:
        args.append('restart_fastboot=1')
    args += extra
    line = ' '.join(args)
    if len(line) > CONF['phone']['cmdline_max']:
        sys.exit('ak: the boot line is %d characters, over %d: the phone would cut it (metal_plugin= went once)' %
                 (len(line), CONF['phone']['cmdline_max']))
    return line


def tool(name):
    """adb or fastboot: [tools] NAME when set (local.toml; e.g. Windows' platform-tools/fastboot.exe through WSL's
    interop, where WSL has no USB), else the one in PATH"""
    return os.path.expanduser(CONF.get('tools', {}).get(name, name))


def fastboot(*args, timeout=60):
    return subprocess.run([tool('fastboot')] + list(args), capture_output=True, text=True, timeout=timeout)


def in_fastboot():
    try:
        # (any listed device: some fastboot builds print a junk state instead of "fastboot")
        return any(l.strip() for l in fastboot('devices', timeout=5).stdout.splitlines())
    except subprocess.TimeoutExpired:
        return False


def in_ios():
    if not shutil.which('idevice_id'):            # no libimobiledevice: no iOS phone to see
        return False
    r = subprocess.run(['idevice_id', '-l'], capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.strip() != ''


def in_android():
    r = subprocess.run([tool('adb'), 'devices'], capture_output=True, text=True)
    return any(l.endswith('\tdevice') for l in r.stdout.splitlines())


def to_bootloader():
    if in_fastboot():
        return
    if in_android():
        subprocess.run([tool('adb'), 'reboot', 'bootloader'])
    elif in_ios():
        subprocess.run(['python3', os.path.join(ROOT, 'tools', 'phone', 'usbmux-reboot.py'), 'bootloader'])
    for _ in range(40):
        if in_fastboot():
            return
        time.sleep(3)
    sys.exit('ak: the phone did not reach the bootloader')


def cmd_devices(a):
    for n in devices():
        c = load_device(n)
        d = c['device']
        ts = ', '.join(('[%s]' if n == DEVICE and t == TARGET else '%s') % t for t in device_targets(c))
        print('%s%-10s %s (%s)  targets: %s' % ('*' if n == DEVICE else ' ', n, d.get('model', '?'), d.get('soc', '?'), ts))


def cmd_status(a):
    say('fastboot' if in_fastboot() else 'iOS (usbmux)' if in_ios() else 'Android (adb)' if in_android() else 'not seen')
    if in_fastboot():
        print(fastboot('getvar', 'current-slot').stderr.strip().splitlines()[0])


def usbmux_log(dest, kernel=False, secs=15):
    with open(dest, 'w') as f:
        subprocess.run(['timeout', str(secs), 'python3', os.path.join(ROOT, 'tools', 'phone', 'usbmux-log.py')] + (['-k'] if kernel else []),
                       stdout=f, stderr=subprocess.STDOUT)


def cmd_log(a):
    d = rundir('log')
    dest = os.path.join(d, 'klog.txt' if a.kernel else 'console.txt')
    usbmux_log(dest, kernel=a.kernel, secs=a.secs)
    say(dest)


def main():
    p = argparse.ArgumentParser(prog='ak', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--device', help='the device (devices/NAME/device.toml; default: AKIOS_DEVICE, else akios.toml\'s)')
    p.add_argument('--target', choices=TARGETS,
                   help='what to build for the phone: ios or woa64 (default: AKIOS_TARGET, else akios.toml\'s, else ios)')
    s = p.add_subparsers(dest='cmd', required=True)
    s.add_parser('devices').set_defaults(f=cmd_devices)
    s.add_parser('kernel').set_defaults(f=cmd_kernel)
    s.add_parser('toolchain').set_defaults(f=cmd_toolchain)
    s.add_parser('loader').set_defaults(f=cmd_loader)
    u = s.add_parser('userland'); u.add_argument('--oslog', help='launchd labels (comma-separated) whose logs go to the console')
    u.set_defaults(f=cmd_userland)
    fw = s.add_parser('firmware')
    fw.add_argument('--no-wdat', action='store_true', help='woa64: build without the WDAT table (bring-up experiment)')
    fw.set_defaults(f=cmd_firmware)
    # woa64 (tools/ak/woa64.py)
    run_woa64 = lambda a: woa64.run(sys.modules[__name__], a)
    dr = s.add_parser('drivers'); dr.add_argument('names', nargs='*', help='only these drivers (default: all)')
    dr.set_defaults(f=run_woa64)
    ff = s.add_parser('ffu'); ff.add_argument('--keep', action='store_true', help='leave the Sandbox running at the end')
    ff.add_argument('--timeout', type=int, default=3600); ff.set_defaults(f=run_woa64)
    im = s.add_parser('images'); im.add_argument('--ffu', help='the FFU (default: out/<device>-woa64/<device>.ffu)')
    im.set_defaults(f=run_woa64)
    fl = s.add_parser('flash'); fl.add_argument('--data', action='store_true', help='also write Data (erases user data)')
    fl.set_defaults(f=run_woa64)
    s.add_parser('doctor').set_defaults(f=run_woa64)
    e = s.add_parser('esp'); e.add_argument('--quiet', action='store_true'); e.add_argument('--speaker', action='store_true')
    e.add_argument('--flash', action='store_true', help='the unplugged image: no kill switches, no test arguments')
    e.add_argument('--initrd', help='the RAM disk (default: out/akios.apfs)')
    e.add_argument('args', nargs='*'); e.set_defaults(f=cmd_esp)
    w = s.add_parser('fwboot'); w.add_argument('name'); w.add_argument('--wait', type=int, default=300)
    w.set_defaults(f=cmd_fwboot)
    l = s.add_parser('log'); l.add_argument('--kernel', action='store_true'); l.add_argument('--secs', type=int, default=15)
    l.set_defaults(f=cmd_log)
    s.add_parser('status').set_defaults(f=cmd_status)
    a = p.parse_args()
    global DEVICE, TARGET, CONF
    if (a.device and a.device != DEVICE) or (a.target and a.target != TARGET):
        DEVICE, TARGET = a.device or DEVICE, a.target or TARGET
        CONF = load_device(DEVICE, TARGET)
    if TARGET != 'ios' and a.cmd in IOS_ONLY:
        sys.exit('ak: %s is an ios command; target %s has: firmware, fwboot, status, devices, %s'
                 % (a.cmd, TARGET, ', '.join(WOA64_ONLY)))
    if TARGET != 'woa64' and (a.cmd in WOA64_ONLY or getattr(a, 'no_wdat', False)):
        sys.exit('ak: %s is a woa64 command: ak --target woa64 %s' % (a.cmd, a.cmd))
    if TARGET == 'woa64' and a.cmd == 'firmware':
        woa64.acpi_current(sys.modules[__name__])
    if getattr(a, 'no_wdat', False):
        with woa64.without_wdat(sys.modules[__name__]):
            a.f(a)
    else:
        a.f(a)


if __name__ == '__main__':
    main()

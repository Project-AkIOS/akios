"""ak's woa64 commands: Windows 10 Mobile (build 15254, ARM64) for the phone, on the akitawoa64 firmware.

  drivers   build the device's drivers (woa64/<dir>/) with Visual Studio 2017's MSBuild and sign them with the
            adaptation kit's OEM test certificate: out/<device>-woa64/drivers/
  ffu       build the OEM packages, merge the feature manifest and run ImageApp, all in Windows Sandbox:
            out/<device>-woa64/<device>.ffu
  images    split the FFU into partition images (EFIESP with our BCD, MainOS, Data) and their sparse forms (.simg)
  flash     write the sparse images to the phone's partitions of the same names (fastboot flash by GPT label)
  doctor    check the Windows-side tools, kits and certificates ([woa64] in akios.toml / local.toml)

The Windows tools run through WSL's interop; their inputs and outputs are under [woa64] work, a Windows directory on
the same drive as the kit (msroot is a hard-link copy of the kit's MSPackages). docs/woa64.md has the versions.
"""
import struct
import concurrent.futures, contextlib, hashlib, os, secrets, shutil, subprocess, sys, tempfile, time, uuid

ak = None          # the ak module (tools/ak/__main__.py), set by run()

COMMANDS = ('drivers', 'ffu', 'images', 'flash', 'doctor')
OEM_VERSION = '10.0.15254.0'        # our packages
PHONEFM_VERSION = '10.0.15254.1000'  # the kit's Microsoft.PhoneFM, repacked (without KIT_DROP, and the guest
                                    # packages unless [image] guest)
# kit packages left out of the image: SELFHOST's boot log packages do not install (the bootstat.dat they carry does
# not have the hash its manifest states: ERROR_SXS_FILE_HASH_MISMATCH); it only turns boot logging on in the BCD
KIT_DROP = ['microsoft.bcd.bootlog.winload.cab', 'microsoft.bcd.bootlog.bootmgr.cab']


def run(module, a):
    global ak
    ak = module
    {'drivers': drivers, 'ffu': ffu, 'images': images, 'flash': flash, 'doctor': doctor}[a.cmd](a)


# ---- configuration ----------------------------------------------------------------------------------------------------
def conf():
    return ak.CONF['woa64']


def repo(*parts):
    return os.path.join(ak.ROOT, conf()['repo'], *parts)


def wsl(winpath):
    """a Windows path (C:\\...) as WSL sees it"""
    return subprocess.run(['wslpath', '-u', winpath], capture_output=True, text=True, check=True).stdout.strip()


def win(path):
    return subprocess.run(['wslpath', '-w', path], capture_output=True, text=True, check=True).stdout.strip()


def work(*parts):
    w = conf()['work']
    if ' ' in w:
        sys.exit('ak: [woa64] work must not contain spaces (%s): MSBuild and the Sandbox script get it unquoted' % w)
    return os.path.join(wsl(w), *parts)


def kits(*parts):
    return os.path.join(wsl(conf()['kits']), *parts)


def fill(text, **values):
    """a template from woa64/: @NAME@ replaced by values[NAME]"""
    for k, v in values.items():
        text = text.replace('@%s@' % k, v)
    return text


def fresh(d):
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return d


# ---- firmware ---------------------------------------------------------------------------------------------------------
def acpi_current(module):
    """stop when an ACPI source is newer than its table: the .aml files are committed and only AcpiTables/build.sh
    makes them, so an edited DSDT.asl would otherwise go unnoticed into the firmware (boot r9: the old UFS ID)"""
    f = module.CONF['firmware']
    d = os.path.join(module.ROOT, 'firmware', 'Platforms', module.CONF['device']['vendor'], f['package'], 'AcpiTables')
    srcs = [('DSDT.asl', 'DSDT.aml')] + [('mkacpi.py', t) for t in ('FACP.aml', 'APIC.aml', 'GTDT.aml', 'PPTT.aml', 'WDAT.aml')]
    stale = [aml for src, aml in srcs if os.path.exists(os.path.join(d, src)) and os.path.exists(os.path.join(d, aml))
             and os.path.getmtime(os.path.join(d, src)) > os.path.getmtime(os.path.join(d, aml))]
    if stale:
        sys.exit('ak: %s older than its source: run %s first' % (', '.join(stale), os.path.join(d, 'build.sh')))


@contextlib.contextmanager
def without_wdat(module):
    """the firmware's ACPI tables without WDAT, for one build (`ak --target woa64 firmware --no-wdat`, a bring-up
    experiment): Windows' HAL then has no watchdog to run, so a running but silent kernel gets the bootloader watchdog's
    warm reset about 60 s after ExitBootServices, which keeps RAM and pstore. The INF is put back afterwards."""
    global ak
    ak = module
    f = ak.CONF['firmware']
    inf = os.path.join(ak.ROOT, 'firmware', 'Platforms', ak.CONF['device']['vendor'], f['package'], 'AcpiTables',
                       'AcpiTables.inf')
    text, line = open(inf).read(), '\n  ASL|WDAT.aml'
    if line not in text:
        sys.exit('ak: %s lists no WDAT.aml' % inf)
    open(inf, 'w').write(text.replace(line, '\n#  ASL|WDAT.aml    (ak firmware --no-wdat: put back after the build)'))
    try:
        yield
    finally:
        open(inf, 'w').write(text)


# ---- drivers ----------------------------------------------------------------------------------------------------------
def kitsign(src, dst, log):
    """sign SRC with the kit's OEM test certificate (chains to "Windows Phone OEM Root 2013 (TEST ONLY)", which the
    image's CODEINTEGRITY_TEST policy trusts). The certificate expired; osslsigncode does not check dates and neither
    does kernel code integrity, signtool refuses."""
    certs = kits('Tools', 'certificates')
    with tempfile.TemporaryDirectory() as t:
        bare, pem = os.path.join(t, 'unsigned.sys'), os.path.join(t, 'intermediate.pem')
        if ak.sh(['osslsigncode', 'remove-signature', '-in', src, '-out', bare], log=log, check=False) != 0:
            shutil.copy(src, bare)
        ak.sh(['openssl', 'x509', '-inform', 'DER', '-in', os.path.join(certs, 'OEM_Intermediate_Cert.cer'), '-out', pem],
              log=log)
        if os.path.exists(dst):
            os.remove(dst)
        ak.sh(['osslsigncode', 'sign', '-pkcs12', os.path.join(certs, 'OEM_Test_Cert_2013.pfx'), '-pass', '', '-ac', pem,
               '-h', 'sha256', '-in', bare, '-out', dst], log=log)


def drivers(a):
    d, dev = ak.rundir('drivers'), ak.CONF['drivers']
    names = a.names or dev['build']
    src = work('drivers')
    # MSBuild wants its sources on a Windows drive: a fresh copy each time
    shutil.rmtree(src, ignore_errors=True)
    shutil.copytree(repo(dev['dir']), src, ignore=shutil.ignore_patterns('build', 'oem', '*.md'))
    out = os.path.join(ak.path('out'), 'drivers')
    os.makedirs(out, exist_ok=True)
    built = os.path.join(src, 'build', 'ARM64', 'Release')
    for n in names:
        if n not in dev['build']:
            sys.exit('ak: no driver %s (%s: %s)' % (n, dev['dir'], ', '.join(dev['build'])))
        log = os.path.join(d, n + '.log')
        ak.say('building', n, '(log:', log + ')')
        if os.path.exists(repo(dev['dir'], n, 'build.sh')):
            # a project built with LLVM in WSL (Woa64Arm32: ARM64 and ARM32 binaries): every file it leaves is signed
            # into out/drivers/<name>/, which the package names as <name>\...
            built_n, dst = os.path.join(d, n), os.path.join(out, n)
            ak.sh(['bash', repo(dev['dir'], n, 'build.sh'), built_n], log=log)
            shutil.rmtree(dst, ignore_errors=True)
            for root, _, files in os.walk(built_n):
                for f in files:
                    rel = os.path.relpath(os.path.join(root, f), built_n)
                    os.makedirs(os.path.dirname(os.path.join(dst, rel)), exist_ok=True)
                    kitsign(os.path.join(root, f), os.path.join(dst, rel), log)
            continue
        ak.sh([wsl(conf()['msbuild']), win(os.path.join(src, n, n + '.vcxproj')), '-nologo', '-v:minimal',
               '-p:Configuration=Release', '-p:Platform=ARM64', '-p:SolutionDir=' + win(src) + '\\'], log=log, cwd=src)
        # a project builds a kernel driver (.sys) or, like the RIL driver, a user-mode DLL, or a program
        ext = next((e for e in ('.sys', '.dll', '.exe') if os.path.exists(os.path.join(built, n + e))), '.sys')
        kitsign(os.path.join(built, n + ext), os.path.join(out, n + ext), log)
        if os.path.exists(os.path.join(built, n + '.inf')):
            shutil.copy(os.path.join(built, n + '.inf'), out)
    ak.say('drivers (kit-signed):', out)


# ---- the FFU (Windows Sandbox) ----------------------------------------------------------------------------------------
def sandbox_running():
    r = subprocess.run(['tasklist.exe', '/FO', 'CSV', '/NH'], capture_output=True, text=True, errors='replace')
    return 'windowssandbox' in r.stdout.lower()


def export_signing_cert(pfx, pwfile):
    """the test-signing certificate (CurrentUser\\My, [woa64] sign) with its key, for this run only: PkgGen, FeatureMerger
    and ImageApp sign catalogs with it inside the Sandbox. A random password; both files are deleted afterwards."""
    if not conf()['sign']:
        sys.exit('ak: no [woa64] sign (your test-signing certificate\'s thumbprint) in local.toml: docs/woa64.md')
    pw = secrets.token_hex(16)
    ps = ("$p = ConvertTo-SecureString -String '%s' -Force -AsPlainText; "
          "Export-PfxCertificate -Cert Cert:\\CurrentUser\\My\\%s -FilePath '%s' -Password $p | Out-Null"
          % (pw, conf()['sign'], win(pfx)))
    if subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps]).returncode != 0:
        sys.exit('ak: could not export the signing certificate %s from CurrentUser\\My (ak --target woa64 doctor)'
                 % conf()['sign'])
    with open(pwfile, 'w') as f:
        f.write(pw)


def sandbox_script(F, M, packages, fm, keep):
    """the batch file the Sandbox runs at logon (Windows paths: the work directory is mapped to the same path)"""
    img, oem = ak.CONF['image'], 'C:\\wdk\\Tools\\bin\\i386'
    L = ['@echo off', 'setlocal',
         'set F=' + F, 'set M=' + M, 'set S=%F%\\status.txt', 'set L=%F%\\logs\\sandbox.log', 'set W=' + oem,
         '> "%S%" echo certs',
         'set /p PW=<"%F%\\sign.pw"',
         'certutil -f -p %PW% -user -importpfx "%F%\\sign.pfx" NoRoot >> "%L%" 2>&1',
         'set PW=',
         # PkgGen and FeatureMerger sign with SIGNTOOL_SIGN; the kit's own OEM test certificates have expired
         'set SIGN_WITH_TIMESTAMP=0',
         'set SIGNTOOL_SIGN=/s my /sha1 %s /fd SHA256' % conf()['sign'],
         'set SIGNTOOL_OEM_SIGN=%SIGNTOOL_SIGN%',
         'set PATH=%W%;C:\\wdk\\bin\\10.0.16299.0\\x86;%PATH%',
         '> "%S%" echo pkggen', 'cd /d "%F%\\src"']
    for p in packages:
        L += ['"%%W%%\\pkggen.exe" %s.pkg.xml /output:"%%F%%\\pkgs" /cpu:arm64 /version:%s /config:"%%W%%\\pkggen.cfg.xml" '
              '/onecore:true >> "%%L%%" 2>&1' % (p, OEM_VERSION),
              'if errorlevel 1 (> "%%S%%" echo done pkggen-%s & goto end)' % p]
    L += ['cd /d "%F%\\phonefm"',
          '"%%W%%\\pkggen.exe" Microsoft.PhoneFM.pkg.xml /output:"%%F%%\\phonefm\\out" /cpu:arm64 /version:%s '
          '/config:"%%W%%\\pkggen.cfg.xml" /onecore:true >> "%%L%%" 2>&1' % PHONEFM_VERSION,
          'if errorlevel 1 (> "%S%" echo done pkggen-phonefm & goto end)',
          # msroot's files are hard links to the kit's: delete before copying, never write through one
          'del /f "%M%\\Merged\\arm64\\fre\\Microsoft.PhoneFM.cab" 2>nul',
          'copy /y "%F%\\phonefm\\out\\Microsoft.PhoneFM.cab" "%M%\\Merged\\arm64\\fre\\Microsoft.PhoneFM.cab" >> "%L%"',
          '> "%S%" echo featuremerger', 'cd /d "%F%"',
          '"%%W%%\\FeatureMerger.exe" "%%F%%\\%s" "%%F%%\\merged" %s "%%F%%\\mergedfm" /FMID:%s /Languages:en-us '
          '/Resolutions:%s /variables:_cputype=arm64;buildtype=fre;releasetype=production /OwnerType:OEM '
          '/OwnerName:AkiWP +ConvertToCBS >> "%%L%%" 2>&1' % (fm, OEM_VERSION, img['fmid'], img['resolution']),
          'if errorlevel 1 (> "%S%" echo done featuremerger & goto end)',
          # ImageApp: the WDK's tools with the 15063 imaging tools over them, and the OS's own wimgapi
          '> "%S%" echo copying',
          'xcopy /e /i /y /q C:\\wdk\\Tools\\bin\\i386 C:\\tools >nul',
          'xcopy /e /i /y /q C:\\wdk15\\Tools\\bin\\i386 C:\\tools >nul',
          'del /f C:\\tools\\wimgapi.dll 2>nul',
          'set PATH=C:\\tools;C:\\wdk\\bin\\10.0.16299.0\\x86;%PATH%',
          '> "%S%" echo imageapp',
          # with the OEM customization answer file when the device has one (ImageApp builds a package from it)
          'set CUST=',
          'if exist "%%F%%\\%s" set CUST=/OEMCustomizationXML:"%%F%%\\%s" /OEMVersion:%s' % (CUSTOMIZATIONS, CUSTOMIZATIONS, OEM_VERSION),
          'C:\\tools\\ImageApp.exe "%%F%%\\%s.ffu" "%%F%%\\OEMInput.xml" "%%M%%" /CPUType:ARM64 %%CUST%% > "%%F%%\\logs\\imageapp.log" 2>&1'
          % ak.DEVICE,
          'set RC=%ERRORLEVEL%',
          'xcopy /e /i /y /q C:\\Windows\\Logs "%F%\\logs\\WinLogs" >nul 2>&1',
          '> "%S%" echo done %RC%',
          ':end']
    if not keep:
        L.append('shutdown /s /t 5')
    return '\r\n'.join(L) + '\r\n'


def convert_secpolicy(sp, log):
    """ConvertDSM (the 15063 imaging tools' SPKG converter) on every package source directory that tools/secpolicy.py
    wrote under sp/src; the converted manifests land in sp/conv/<package>. Run here, not in the Sandbox: it needs no
    registry hive, and eight at a time take about six minutes (one big policy file takes most of that)."""
    exe = os.path.join(wsl(conf()['kits15063']), 'Tools', 'bin', 'i386', 'ConvertDSM.exe')
    conv, logs = os.path.join(sp, 'conv'), os.path.join(sp, 'logs')
    os.makedirs(conv)
    os.makedirs(logs)

    def one(name):
        d = os.path.join(sp, 'src', name)
        with open(os.path.join(logs, name + '.log'), 'wb') as f:
            r = subprocess.run([exe, win(os.path.join(d, 'man.dsm.xml')), win(d), win(conv)],
                               stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, cwd=sp)
        return name, r.returncode

    names = sorted(os.listdir(os.path.join(sp, 'src')))
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        failed = [n for n, rc in pool.map(one, names) if rc != 0]
    if failed:
        sys.exit('ak: ConvertDSM failed for %s (logs in %s)' % (', '.join(failed), logs))
    if len(os.listdir(conv)) != len(names):
        sys.exit('ak: ConvertDSM made %d packages from %d policy files (logs in %s)'
                 % (len(os.listdir(conv)), len(names), logs))
    open(log, 'a').write('security policy: %d policy files converted in %s\n' % (len(names), conv))


def sandbox_config(F):
    c = conf()

    def mapped(host, sandbox, ro):
        return ('    <MappedFolder><HostFolder>%s</HostFolder><SandboxFolder>%s</SandboxFolder><ReadOnly>%s</ReadOnly>'
                '</MappedFolder>' % (host, sandbox, 'true' if ro else 'false'))
    return '\r\n'.join([
        '<Configuration>', '  <Networking>Disable</Networking>', '  <MemoryInMB>%d</MemoryInMB>' % c.get('sandbox_mb', 8192),
        '  <MappedFolders>', mapped(c['kits'], 'C:\\wdk', True), mapped(c['kits15063'], 'C:\\wdk15', True),
        mapped(c['work'], c['work'], False), '  </MappedFolders>',
        '  <LogonCommand><Command>cmd /c %s\\sandbox.cmd</Command></LogonCommand>' % F, '</Configuration>', ''])


# Kit members whose content does not match their package's manifest (the 15254 kit was assembled from a phone that had
# booted): (cab under MSPackages, member path suffix). msroot gets a repacked cab; the kit itself is never changed.
KIT_RESTORE = [(os.path.join('Merged', 'arm64', 'fre', 'Microsoft.RELEASE_TEST.MSN.EFIESP.cab'),
                'windows/system32/chargelog.txt')]


def msroot():
    """[woa64] work/msroot: the kit's MSPackages as hard links (made once), ImageApp's package root"""
    M, kit = work('msroot'), os.path.join(wsl(conf()['kit']), 'MSPackages')
    if not os.path.isdir(M):
        ak.say('linking the kit\'s MSPackages into', M)
        tmp = M + '.tmp'
        shutil.rmtree(tmp, ignore_errors=True)
        if subprocess.run(['cp', '-al', kit, tmp]).returncode != 0:
            sys.exit('ak: could not hard-link %s into %s: [woa64] work must be on the kit\'s drive' % (kit, tmp))
        for cab, member in KIT_RESTORE:
            if os.path.exists(os.path.join(tmp, cab)):
                ak.sh(['python3', repo('tools', 'kit-restore.py'), os.path.join(tmp, cab), member])
        os.rename(tmp, M)
    cab = os.path.join(M, 'Merged', 'arm64', 'fre', 'Microsoft.PhoneFM.cab')
    if os.path.lexists(cab):
        os.remove(cab)               # unlink: the Sandbox puts the repacked one there
    return M


def ffu(a):
    d, dev, img = ak.rundir('ffu'), ak.CONF['drivers'], ak.CONF['image']
    if sandbox_running():
        sys.exit('ak: Windows Sandbox is already running (only one may run): close it first')
    drv = os.path.join(ak.path('out'), 'drivers')
    missing = [n for n in dev['build'] if not any(os.path.exists(os.path.join(drv, n + e)) for e in ('.sys', '.dll', '.exe', ''))]
    if missing:
        sys.exit('ak: no %s in %s: run `ak --target woa64 drivers` first' % (', '.join(missing), drv))
    F = fresh(work('ffu'))
    for sub in ('src', 'pkgs', 'merged', 'mergedfm', 'fm', 'phonefm', 'logs'):
        os.makedirs(os.path.join(F, sub))
    Fw, oem = win(F), repo(img['oem'])
    # the package sources and the signed drivers (each in its own directory, as the package files name them)
    for f in os.listdir(oem):
        if f.endswith('.xml') and f not in (img['fm'], 'OEMInput.xml', CUSTOMIZATIONS):
            shutil.copy(os.path.join(oem, f), os.path.join(F, 'src'))
    for n in dev['build']:
        if os.path.isdir(os.path.join(drv, n)):
            shutil.copytree(os.path.join(drv, n), os.path.join(F, 'src', n))
            continue
        os.makedirs(os.path.join(F, 'src', n))
        for ext in ('.sys', '.dll', '.exe', '.inf'):
            if os.path.exists(os.path.join(drv, n + ext)):
                shutil.copy(os.path.join(drv, n + ext), os.path.join(F, 'src', n))
    if os.path.exists(os.path.join(oem, CUSTOMIZATIONS)):
        shutil.copy(os.path.join(oem, CUSTOMIZATIONS), F)
    open(os.path.join(F, img['fm']), 'w').write(fill(open(os.path.join(oem, img['fm'])).read(), PKGS=Fw + '\\pkgs'))
    # the kit's feature manifests without the ARM32 guest packages: MSOptionalFeatures as an extra FM, MicrosoftPhoneFM
    # repacked into Microsoft.PhoneFM.cab (ImageApp reads that one from the package root)
    kit, log = wsl(conf()['kit']), os.path.join(d, 'prepare.log')
    guest = bool(img.get('guest'))
    keepguest = ['--keep-guest'] if guest else []
    noguest = os.path.join(F, 'fm', 'MSNonProductionPartnerShareFM.xml')
    ak.sh(['python3', repo('tools', 'fm-noguest.py'), os.path.join(kit, 'FMFiles', 'arm64', 'MSOptionalFeatures.xml'),
           noguest] + keepguest + ['--drop'] + KIT_DROP, log=log)
    with tempfile.TemporaryDirectory() as t:
        ak.sh(['cabextract', '-q', '-d', t, '-F', '*MicrosoftPhoneFM.xml',
               os.path.join(kit, 'MSPackages', 'Merged', 'arm64', 'fre', 'Microsoft.PhoneFM.cab')], log=log)
        found = [os.path.join(r, f) for r, _, fs in os.walk(t) for f in fs if f.lower() == 'microsoftphonefm.xml']
        if not found:
            sys.exit('ak: no MicrosoftPhoneFM.xml in the kit\'s Microsoft.PhoneFM.cab')
        ak.sh(['python3', repo('tools', 'fm-noguest.py'), found[0], os.path.join(F, 'phonefm', 'MicrosoftPhoneFM.xml')]
               + keepguest + ['--drop'] + KIT_DROP, log=log)
        # what the ARM64 system needs out of the guest packages, as one generated package (tools/guestdata.py):
        # only when the image is built without them
        if not guest:
            ak.sh(['python3', repo('tools', 'guestdata.py'), kit, os.path.join(oem, 'OEMInput.xml'),
                   os.path.join(F, 'src'), os.path.join(F, 'src', '%s.Woa64GuestData.pkg.xml' % ak.DEVICE), found[0],
                   os.path.join(kit, 'FMFiles', 'arm64', 'MSOptionalFeatures.xml')], log=log)
        os.makedirs(os.path.join(F, 'kitfm'), exist_ok=True)
        kitfm = shutil.copy(found[0], os.path.join(F, 'kitfm', 'MicrosoftPhoneFM.xml'))
    shutil.copy(repo('tools', 'phonefm', 'Microsoft.PhoneFM.pkg.xml'), os.path.join(F, 'phonefm'))
    open(os.path.join(F, 'OEMInput.xml'), 'w').write(fill(open(os.path.join(oem, 'OEMInput.xml')).read(),
                                                         NOGUEST_FM=win(noguest), BSP_FM=Fw + '\\mergedfm\\' + img['fm']))
    # the kit's security policy: its provisioning metadata as one generated package (tools/secpolicy.py says why)
    sp = os.path.join(F, 'secpol')
    ak.sh(['python3', repo('tools', 'secpolicy.py'), 'dsm', kit, os.path.join(F, 'OEMInput.xml'), sp,
           os.path.join(F, 'phonefm', 'MicrosoftPhoneFM.xml'), noguest,
           '--guest', kitfm, os.path.join(kit, 'FMFiles', 'arm64', 'MSOptionalFeatures.xml')], log=log)
    # the 14901 kit's packages carry their policy as plain files; the 15254 kit's have it compiled in their manifests
    # (no policy files): nothing to convert then, and no Woa64SecPolicy package
    packages = img['packages']
    if guest:
        packages = [n for n in packages if not n.endswith('.Woa64GuestData')]
        fmp = os.path.join(F, img['fm'])
        kept = ''.join(l for l in open(fmp).read().splitlines(True) if 'Woa64GuestData.spkg' not in l)
        open(fmp, 'w').write(kept)
    if any(fs for _, _, fs in os.walk(os.path.join(sp, 'src'))):
        # the conversion depends on the policy files alone: kept from one build to the next
        digest = hashlib.sha256()
        for r, ds, fs in os.walk(os.path.join(sp, 'src')):
            ds.sort()
            for f in sorted(fs):
                digest.update(os.path.relpath(os.path.join(r, f), sp).encode())
                digest.update(open(os.path.join(r, f), 'rb').read())
        cache = os.path.join(work('secpol-cache'), digest.hexdigest()[:16])
        if os.path.isdir(cache):
            shutil.copytree(cache, os.path.join(sp, 'conv'))
            open(log, 'a').write('security policy: converted manifests from %s\n' % cache)
        else:
            ak.say('converting the kit\'s security policy (about 6 minutes)')
            convert_secpolicy(sp, log)
            shutil.rmtree(work('secpol-cache'), ignore_errors=True)
            shutil.copytree(os.path.join(sp, 'conv'), cache)
        ak.sh(['python3', repo('tools', 'secpolicy.py'), 'pkg', sp,
               os.path.join(F, 'src', '%s.Woa64SecPolicy.pkg.xml' % ak.DEVICE)], log=log)
    else:
        ak.say('the kit has no plain policy files: no %s.Woa64SecPolicy package' % ak.DEVICE)
        packages = [n for n in packages if not n.endswith('.Woa64SecPolicy')]
        fmp = os.path.join(F, img['fm'])
        kept = ''.join(l for l in open(fmp).read().splitlines(True) if 'Woa64SecPolicy.spkg' not in l)
        open(fmp, 'w').write(kept)
    M = msroot()
    open(os.path.join(F, 'sandbox.cmd'), 'w', newline='').write(sandbox_script(Fw, win(M), packages, img['fm'], a.keep))
    open(os.path.join(F, 'ffu.wsb'), 'w', newline='').write(sandbox_config(Fw))
    pfx, pw, status = os.path.join(F, 'sign.pfx'), os.path.join(F, 'sign.pw'), os.path.join(F, 'status.txt')
    try:
        export_signing_cert(pfx, pw)
        ak.say('starting Windows Sandbox (packages, feature manifest, ImageApp; about 10 minutes)')
        # opened by the desktop's shell: started as a child of WSL (powershell.exe Start-Process), the Sandbox's VM
        # never boots
        subprocess.run(['explorer.exe', win(os.path.join(F, 'ffu.wsb'))])     # (explorer's exit status means nothing)
        t0, last = time.time(), None
        while True:
            s = open(status, errors='replace').read().strip() if os.path.exists(status) else ''
            if s and s != 'certs' and os.path.exists(pfx):
                os.remove(pfx)                  # imported: not needed on disk any more
                os.remove(pw)
            if s != last:
                ak.say('sandbox: %s (%d s)' % (s or 'starting', time.time() - t0))
                last = s
            if s.startswith('done'):
                break
            if time.time() - t0 > a.timeout:
                sys.exit('ak: the Sandbox did not finish in %d s (status %r); logs in %s' % (a.timeout, s, F + '/logs'))
            time.sleep(10)
    finally:
        for f in (pfx, pw):
            if os.path.exists(f):
                os.remove(f)
    for f in os.listdir(F):
        if f.endswith(('.log', '.xml', '.txt', '.cmd')):
            shutil.copy(os.path.join(F, f), d)
    shutil.copytree(os.path.join(F, 'logs'), os.path.join(d, 'logs'), dirs_exist_ok=True)
    if last != 'done 0':
        sys.exit('ak: the image build failed (%s); logs in %s' % (last, d))
    out = os.path.join(ak.path('out'), ak.DEVICE + '.ffu')
    shutil.copy(os.path.join(F, ak.DEVICE + '.ffu'), out)
    os.remove(os.path.join(F, ak.DEVICE + '.ffu'))       # 2 GB: the copy in out/ is the one ak uses
    ak.say('FFU:', out, '(logs:', d + ')')


# ---- partition images ---------------------------------------------------------------------------------------------
def images(a):
    d, out = ak.rundir('images'), ak.path('out')
    src = a.ffu or os.path.join(out, ak.DEVICE + '.ffu')
    if not os.path.exists(src):
        sys.exit('ak: no %s: run `ak --target woa64 ffu` first' % src)
    log = os.path.join(d, 'images.log')
    ak.say('splitting', src)
    ak.sh(['python3', repo('tools', 'ffu2parts.py'), src, out], log=log)
    # partitions DeviceLayout.xml gives an Id (Data: MainOS mounts it by GUID) must have it in the FFU: the phone's GPT
    # has the same GUIDs
    guids = partition_guids(log)
    for name, want in pinned_guids().items():
        if guids.get(name) != want:
            sys.exit("ak: the FFU's %s partition has GUID %s, DeviceLayout.xml says %s" % (name, guids.get(name), want))
    # EFIESP: our BCD (test signing, no debugger, no failed-boot counting, and the phone's MainOS and EFIESP partition
    # GUIDs: woa64/<device>/oem/README.md)
    bcd = repo(ak.CONF['image']['oem'], 'BCD')
    esp = os.path.join(out, 'EFIESP.img')
    ak.sh(['mcopy', '-o', '-i', esp, bcd, '::/EFI/Microsoft/boot/BCD'], log=log,
          env=dict(os.environ, MTOOLS_SKIP_CHECK='1'))
    # MainOS: ImageApp leaves the NTFS volume marked dirty
    ak.sh(['ntfsfix', '-d', os.path.join(out, 'MainOS.img')], log=log)
    # MainOS: registry values no package can set (PkgGen takes no empty value name), see HIVE_VALUES
    n = set_hive_values(os.path.join(out, 'MainOS.img'), log)
    ak.say('MainOS  %d hive value(s) set' % n)
    # MainOS: byte patches to Microsoft files, re-signed (FILE_PATCHES)
    n = patch_files(os.path.join(out, 'MainOS.img'), log)
    ak.say('MainOS  %d file(s) patched' % n)
    # MainOS mounts EFIESP at C:\\EFIESP by partition GUID, and ImageApp gives EFIESP (a protected partition, no Id
    # allowed in DeviceLayout.xml) a new one in every build: put the phone's in the mount point
    n = replace_guid(os.path.join(out, 'MainOS.img'), guids['EFIESP'], uuid.UUID(ak.CONF['image']['efiesp']))
    open(log, 'a').write('MainOS: EFIESP GUID %s -> %s in %d places\n' % (guids['EFIESP'], ak.CONF['image']['efiesp'], n))
    if n == 0:
        sys.exit("ak: MainOS.img does not name the FFU's EFIESP partition (%s): no C:\\EFIESP mount point?"
                 % guids['EFIESP'])
    # Data: AccountProvSvc copies the security of three MainOS directory trees to their Data counterparts, directory
    # by directory, and fails (and restarts Windows) on one that Data does not have
    ak.sh(['ntfsfix', '-d', os.path.join(out, 'Data.img')], log=log)
    n = mirror_dirs(os.path.join(out, 'MainOS.img'), os.path.join(out, 'Data.img'), log)
    ak.say('Data    %d directories added' % n)
    # DPP: ImageApp leaves it empty and no smaller than 8 MiB; Windows wants a (FAT) volume there, of the size of
    # the phone's partition
    dpp = os.path.join(out, 'DPP.img')
    with open(dpp, 'wb') as f:
        f.truncate(ak.CONF['image']['dpp_sectors'] * 4096)
    ak.sh(['mkfs.fat', '-S', '4096', '-n', 'DPP', dpp], log=log)
    for p in ('EFIESP', 'DPP', 'MainOS', 'Data'):
        ak.sh(['img2simg', os.path.join(out, p + '.img'), os.path.join(out, p + '.simg'), '4096'], log=log)
        ak.say('%-7s %s.simg (%d MiB)' % (p, os.path.join(out, p), os.path.getsize(os.path.join(out, p + '.simg')) >> 20))


# the device's OEM customization answer file (MCSF ImageCustomizations) in its oem directory, if it has one: ImageApp
# builds an OEM package from it (/OEMCustomizationXML). Settings Microsoft's packages allow an OEM to set (their
# \Windows\CustomizationPolicy) go there, e.g. the touch screen's viewable size, instead of into HIVE_VALUES.
CUSTOMIZATIONS = 'akitaCustomizations.xml'

# (hive, key, value name, data: str = REG_SZ, int = REG_DWORD) set in the built MainOS by `ak images`.
# Wow64\arm's default: the ARM32 CPU backend of every ARM32 program without a value of its own. Microsoft's is
# wowarmhw.dll, which switches the core into AArch32: these cores have none, and the kernel bugchecks (0x2B) when
# such a program starts (the Store, 2026-12-09). Woa64Arm32's wowarmsw.dll for all of them (user's ARM32 exception
# to the no-patching rule); the package's per-program values stay.
HIVE_VALUES = (('SOFTWARE', r'Microsoft\Wow64\arm', '', 'wowarmsw.dll'),)


def set_hive_values(mainos, log):
    import hivex
    m = work('hive-mnt')
    os.makedirs(m, exist_ok=True)
    ak.sh(['sudo', '-n', 'ntfs-3g', '-o', 'loop,rw', os.path.realpath(mainos), m], log=log)
    n = 0
    try:
        for hive, key, name, data in HIVE_VALUES:
            h = hivex.Hivex(ci_path(m, 'Windows/System32/config/' + hive), write=True)
            node = h.root()
            for part in key.split('\\'):
                node = h.node_get_child(node, part)
                if node is None:
                    sys.exit('ak: %s has no key %s' % (hive, key))
            keep = [{'key': h.value_key(v), 't': h.value_type(v)[0], 'value': h.value_value(v)[1]}
                    for v in h.node_values(node) if h.value_key(v) != name]
            if isinstance(data, int):
                new = {'key': name, 't': 4, 'value': struct.pack('<I', data)}
            else:
                new = {'key': name, 't': 1, 'value': (data + '\0').encode('utf-16-le')}
            h.node_set_values(node, keep + [new])
            h.commit(None)
            open(log, 'a').write('%s\\%s [%r] = %s\n' % (hive, key, name, data))
            n += 1
    finally:
        ak.sh(['sudo', '-n', 'umount', m], log=log)
    return n


# Byte patches to Microsoft files in the built MainOS, applied by `ak images` and re-signed with the kit's OEM test
# certificate (user's exceptions to the no-patching rule: re-signing at FFU creation; the shell's screen size).
# (path in MainOS, [(name, bytes to find exactly once, replacement of the same length)])
#
# UIXMobile.dll, the shell's UI framework, picks its asset DLLs (…Assets<size>.dll) by looking the layout size
# (ResolutionOverrideWidth/Height, see akita.Woa64Display.pkg.xml) up in a table of ten packed sizes (width | height
# << 16); the layout itself is done at that size. akita's panel is 1080 x 2400 (20:9), shown 4:3 from a 1440 x 3200
# desktop (Woa64Display): its entry for the image's only asset set, 1440x2560, is made 1440x3200, so the shell lays
# out the whole panel with the 1440x2560 assets (as Microsoft's table already does for 1200x1920 and 2560x1440 with
# the 1080x1920 ones). The ARM32 copy (SysArm32, used by the ARM32 Settings applets) has the same table.
def _sizes(*wh):
    return b''.join(struct.pack('<I', w | h << 16) for w, h in wh)


_UIX_TABLE = ((768, 1280), (480, 640), (1366, 768), (540, 960), (1920, 1080), (720, 1280), (2560, 1440),
              (1080, 1920), (1200, 1920))
FILE_PATCHES = (
    ('Windows/System32/UIXMobile.dll',
     [('size table: 1440x2560 -> 1440x3200', _sizes(*_UIX_TABLE, (1440, 2560)), _sizes(*_UIX_TABLE, (1440, 3200)))]),
    # ARM32: the same constants as a literal pool (1440x2560, 1200x1920, 1080x1920, 2560x1440), not a table
    ('Windows/SysArm32/UIXMobile.dll',
     [('size constant: 1440x2560 -> 1440x3200', _sizes((1440, 2560), (1200, 1920), (1080, 1920), (2560, 1440)),
       _sizes((1440, 3200), (1200, 1920), (1080, 1920), (2560, 1440)))]),
)


def patch_files(mainos, log):
    m = work('patch-mnt')
    os.makedirs(m, exist_ok=True)
    ak.sh(['sudo', '-n', 'ntfs-3g', '-o', 'loop,rw', os.path.realpath(mainos), m], log=log)
    n = 0
    try:
        with tempfile.TemporaryDirectory() as t:
            for rel, patches in FILE_PATCHES:
                path = ci_path(m, rel)
                data = bytearray(open(path, 'rb').read())
                for name, old, new in patches:
                    assert len(old) == len(new)
                    at = data.find(old)
                    if at < 0 or data.find(old, at + 1) >= 0:
                        sys.exit('ak: %s: %s: the bytes to patch occur %s' % (rel, name, 'nowhere' if at < 0 else
                                                                               'more than once'))
                    data[at:at + len(new)] = new
                    open(log, 'a').write('%s: %s at 0x%x\n' % (rel, name, at))
                src, dst = os.path.join(t, 'patched.dll'), os.path.join(t, 'signed.dll')
                open(src, 'wb').write(data)
                kitsign(src, dst, log)
                signed = open(dst, 'rb').read()
                with open(path, 'r+b') as f:         # in place: keeps the file's hard links (WinSxS) and security
                    f.write(signed)
                    f.truncate(len(signed))
                n += 1
    finally:
        ak.sh(['sudo', '-n', 'umount', m], log=log)
    return n


DATA_TREES = (('Users/Default', 'Users/Default'), ('Windows/System32/Config/SystemProfile', 'Users/System'),
              ('ProgramData', 'ProgramData'))


def ci_path(root, rel):
    """REL under ROOT, names compared without case; None if it is not there"""
    cur = root
    for part in [x for x in rel.split('/') if x and x != '.']:
        hit = [n for n in os.listdir(cur) if n.lower() == part.lower()] if os.path.isdir(cur) else []
        if not hit:
            return None
        cur = os.path.join(cur, hit[0])
    return cur


def mirror_dirs(mainos, data, log):
    """create in the Data image every directory that MainOS has under DATA_TREES' sources and Data lacks under their
    destinations (empty directories only: no file is copied); returns how many"""
    import tempfile
    m, d = tempfile.mkdtemp(), tempfile.mkdtemp()
    made = 0
    ak.sh(['sudo', '-n', 'ntfs-3g', '-o', 'loop,ro', os.path.realpath(mainos), m], log=log)
    try:
        ak.sh(['sudo', '-n', 'ntfs-3g', '-o', 'loop,rw,windows_names', os.path.realpath(data), d], log=log)
        try:
            with open(log, 'a') as f:
                for src, dst in DATA_TREES:
                    sroot, droot = ci_path(m, src), ci_path(d, dst)
                    if not sroot or not droot:
                        sys.exit('ak: no %s in MainOS or no %s in Data' % (src, dst))
                    for r, dirs, files in os.walk(sroot):
                        dirs[:] = [x for x in dirs if not os.path.islink(os.path.join(r, x))]
                        rel = os.path.relpath(r, sroot).replace(os.sep, '/')
                        if rel != '.' and ci_path(droot, rel) is None:
                            os.mkdir(os.path.join(ci_path(droot, os.path.dirname(rel)), os.path.basename(rel)))
                            f.write('Data: made %s/%s\n' % (dst, rel))
                            made += 1
        finally:
            ak.sh(['sync'], log=log)
            ak.sh(['sudo', '-n', 'umount', d], log=log)
    finally:
        ak.sh(['sudo', '-n', 'umount', m], log=log)
        os.rmdir(m)
        os.rmdir(d)
    return made


def replace_guid(path, old, new):
    """replace the partition GUID OLD by NEW wherever PATH has it as text (UTF-16 or ASCII, either case: mount points'
    Volume{...} targets, MountedDevices value names) or as mountmgr's binary id (MountedDevices data, DMIO:ID:<GUID>);
    returns how many places"""
    count = 0
    pairs = [(b'DMIO:ID:' + old.bytes_le, b'DMIO:ID:' + new.bytes_le)]
    for f in (str.lower, str.upper):
        o, n = f(str(old)), f(str(new))
        pairs += [(o.encode('utf-16-le'), n.encode('utf-16-le')), (o.encode(), n.encode())]
    keep = max(len(x) for x, y in pairs) - 1
    with open(path, 'r+b') as f:
        pos, prev = 0, b''
        while True:
            block = f.read(64 << 20)
            if not block:
                break
            buf = prev + block
            base = pos - len(prev)
            for a, b in pairs:
                i = buf.find(a)
                while i >= 0:
                    f.seek(base + i)
                    f.write(b)
                    count += 1
                    buf = buf[:i] + b + buf[i + len(a):]
                    i = buf.find(a, i + len(a))
            pos += len(block)
            f.seek(pos)
            prev = buf[-keep:]
    return count


def pinned_guids():
    """{partition: GUID} for the partitions the device's DeviceLayout.xml gives an Id"""
    import uuid
    import xml.etree.ElementTree as ET
    ns = '{http://schemas.microsoft.com/embedded/2004/10/ImageUpdate}'
    root = ET.parse(repo(ak.CONF['image']['oem'], 'DeviceLayout.xml')).getroot()
    return {p.findtext(ns + 'Name'): uuid.UUID(p.findtext(ns + 'Id').strip('{}'))
            for p in root.iter(ns + 'Partition') if p.find(ns + 'Id') is not None}


def partition_guids(log):
    """the FFU's partition GUIDs by name, from ffu2parts' listing in LOG"""
    import re, uuid
    found = {}
    for line in open(log, errors='replace'):
        m = re.match(r'(\S+)\s+lba .* guid ([0-9a-f-]{36})', line)
        if m:
            found[m.group(1)] = uuid.UUID(m.group(2))
    return found


def flash(a):
    out = ak.path('out')
    parts = list(ak.CONF['image']['flash']) + (['Data', 'DPP'] if a.data else [])
    for p in parts:
        if not os.path.exists(os.path.join(out, p + '.simg')):
            sys.exit('ak: no %s.simg: run `ak --target woa64 images` first' % p)
    ak.to_bootloader()
    for p in parts:
        ak.say('flashing', p)
        r = ak.fastboot('flash', p, os.path.join(out, p + '.simg'), timeout=1200)
        if r.returncode != 0:
            sys.exit('ak: fastboot flash %s failed: %s' % (p, r.stderr.strip()[-300:]))
    ak.say('flashed %s; `ak --target woa64 fwboot NAME` starts the firmware' % ', '.join(parts))


# ---- doctor -----------------------------------------------------------------------------------------------------------
def file_version(path):
    if not os.path.exists(path):
        return None
    r = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                        "(Get-Item '%s').VersionInfo.FileVersion" % win(path)], capture_output=True, text=True)
    return r.stdout.strip() or '?'


def doctor(a):
    c, bad = conf(), 0

    def check(what, ok, hint=''):
        nonlocal bad
        print('  %-4s %s%s' % ('ok' if ok else 'NO', what, '' if ok or not hint else '  -> ' + hint))
        bad += not ok
    print('Windows side ([woa64] in akios.toml, local.toml):')
    msb = wsl(c['msbuild'])
    check('Visual Studio 2017 MSBuild %s' % (file_version(msb) or ''), os.path.exists(msb), c['msbuild'])
    check('VS 2017 ARM64 compiler', bool(subprocess.run(
        ['bash', '-c', 'ls "%s"/../../../VC/Tools/MSVC/*/bin/Host*/arm64/cl.exe' % os.path.dirname(msb)],
        capture_output=True).returncode == 0), 'Visual C++ compilers and libraries for ARM64')
    for what, p in (('Windows SDK 10.0.16299', 'Include/10.0.16299.0/um/windows.h'),
                    ('WDK 10.0.16299 (km headers)', 'Include/10.0.16299.0/km/wdm.h'),
                    ('WDK 10.0.16299 ARM64 libraries', 'Lib/10.0.16299.0/km/arm64/ntoskrnl.lib'),
                    ('PkgGen', 'Tools/bin/i386/pkggen.exe'), ('FeatureMerger', 'Tools/bin/i386/FeatureMerger.exe'),
                    ('kit OEM test certificate', 'Tools/certificates/OEM_Test_Cert_2013.pfx')):
        check(what, os.path.exists(kits(p)), os.path.join(c['kits'], p.replace('/', '\\')))
    ia = os.path.join(wsl(c['kits15063']), 'Tools', 'bin', 'i386', 'ImageApp.exe')
    check('15063 imaging tools (ImageApp %s)' % (file_version(ia) or ''), os.path.exists(ia), c['kits15063'])
    kit = wsl(c['kit'])
    check('15254 adaptation kit', all(os.path.isdir(os.path.join(kit, s)) for s in ('MSPackages', 'FMFiles')), c['kit'])
    check('work directory on the kit\'s drive', c['work'][:2].lower() == c['kit'][:2].lower(), c['work'])
    check('Windows Sandbox', os.path.exists('/mnt/c/Windows/System32/WindowsSandbox.exe'),
          'turn on the Windows Sandbox feature')
    r = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                        "$c = Get-Item Cert:\\CurrentUser\\My\\%s -ErrorAction SilentlyContinue; "
                        "if ($c -and $c.HasPrivateKey) { 'yes' }" % c['sign']], capture_output=True, text=True)
    check('signing certificate %s (CurrentUser\\My, with key)' % c['sign'], 'yes' in r.stdout,
          'docs/woa64.md: signing certificate')
    print('WSL side:')
    for t in ('osslsigncode', 'openssl', 'cabextract', 'mcopy', 'ntfsfix', 'img2simg'):
        check(t, shutil.which(t) is not None, 'docs/woa64.md: WSL packages')
    for t in ('adb', 'fastboot'):
        check('%s (%s)' % (t, ak.tool(t)), shutil.which(ak.tool(t)) is not None,
              'platform-tools in PATH, or [tools] %s in local.toml' % t)
    check('woa64 repository', os.path.isdir(repo(ak.CONF['drivers']['dir'])), 'git submodule update --init woa64')
    sys.exit('ak: %d missing' % bad if bad else 0)

#!/usr/bin/env python3
"""Apply owned board overlay to prepared QEMU 10.1.0 and build externally."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from apply_fast_el3 import apply as apply_fast_el3
from apply_android_fast import apply as apply_android_fast
from apply_secure_hooks import apply as apply_secure_hooks
from apply_card_enumeration import apply as apply_card_enumeration
from apply_stock_card_reads import apply as apply_stock_card_reads
from apply_stock_card_writes import apply as apply_stock_card_writes
from apply_sdhci_autocmd23 import apply as apply_sdhci_autocmd23
from apply_sdhci_dma_phase import apply as apply_sdhci_dma_phase
from apply_board_migration import apply as apply_board_migration
from apply_emmc_bulk_reads import apply as apply_emmc_bulk_reads
from apply_emmc_bulk_writes import apply as apply_emmc_bulk_writes
from apply_emmc_boot_backends import apply as apply_emmc_boot_backends
from apply_gic_debug_access import apply as apply_gic_debug_access
from apply_arm_wfe_events import apply as apply_arm_wfe_events
from apply_arm_tlb_alignment import apply as apply_arm_tlb_alignment
from apply_timer_polling import apply as apply_timer_polling, apply_noop_writes
from apply_r5_timer_wait import apply as apply_r5_timer_wait
from apply_uart_dma import apply as apply_uart_dma
from apply_uart_tx_watch import apply as apply_uart_tx_watch
from apply_uart_tx_fifo import apply as apply_uart_tx_fifo
from apply_dwc2_gadget import apply as apply_dwc2_gadget
from apply_coreaudio_input import apply as apply_coreaudio_input
from windows import configure_command, executable_targets, meson_command, prepare_source
from apply_folder_usb import apply as apply_folder_usb

REPO = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('root', type=Path)
parser.add_argument('--cc', default='clang' if sys.platform == 'win32' else shutil.which('clang') or 'cc')
parser.add_argument('--cxx', default='clang++' if sys.platform == 'win32' else shutil.which('clang++') or 'c++')
parser.add_argument('--jobs', type=int, default=4)
parser.add_argument('--vnc', action=argparse.BooleanOptionalAction, default=True)
args = parser.parse_args()
root = args.root.resolve()
src = root / 'source'
if sys.platform == 'win32':
    prepare_source(src)
# macOS stores chmod metadata as AppleDouble on exFAT; Meson mistakes these
# sidecars for real wrap descriptors. Remove only generated wrap sidecars.
for sidecar in (src / 'subprojects').glob('._*.wrap'):
    sidecar.unlink()
if json.loads((root / 'pin.json').read_text())['archive_sha256'] != 'e0517349b50ca73ebec2fa85b06050d5c463ca65c738833bd8fc1f15f180be51':
    raise RuntimeError('wrong source pin')
if shutil.disk_usage(root).free < 8 * 1024**3:
    raise RuntimeError('8 GiB reserve required')
owned = REPO / 'runtime/qemu/hw/arm/gen5w-tcc803x.c'
for source in sorted(owned.parent.glob('gen5w-*')):
    if source.is_file():
        shutil.copyfile(source, src / 'hw/arm' / source.name)
r5_meson = src / 'hw/arm/meson.build'
for name in ('gen5w-cipher.c', 'gen5w-ddi-config.c', 'gen5w-audio.c', 'gen5w-io-protect.c'):
    entry = f"arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('{name}'))\n"
    if name not in r5_meson.read_text():
        with r5_meson.open('a') as stream:
            stream.write(entry)
aes_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-cm4-aes.c'))\n"
if aes_line not in r5_meson.read_text():
    with r5_meson.open('a') as stream:
        stream.write(aes_line)
r5_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-r5-ccu.c'))\n"
if r5_line not in r5_meson.read_text():
    with r5_meson.open('a') as stream:
        stream.write(r5_line)
pmu_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-r5-pmu.c'))\n"
if pmu_line not in r5_meson.read_text():
    with r5_meson.open('a') as stream:
        stream.write(pmu_line)
otp_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-r5-otp.c'))\n"
if otp_line not in r5_meson.read_text():
    with r5_meson.open('a') as stream:
        stream.write(otp_line)
cbc_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-cbc-mac.c'))\n"
if cbc_line not in r5_meson.read_text():
    with r5_meson.open('a') as stream:
        stream.write(cbc_line)
rng_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-trng.c'))\n"
if rng_line not in r5_meson.read_text():
    with r5_meson.open('a') as stream:
        stream.write(rng_line)
nic_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-nic400.c'))\n"
if nic_line not in r5_meson.read_text():
    with r5_meson.open('a') as stream:
        stream.write(nic_line)
watchdog_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-r5-watchdog.c'))\n"
if watchdog_line not in r5_meson.read_text():
    with r5_meson.open('a') as stream:
        stream.write(watchdog_line)
mailbox_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-mailbox.c'))\n"
if mailbox_line not in r5_meson.read_text():
    with r5_meson.open('a') as stream:
        stream.write(mailbox_line)
vpu_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: [files('gen5w-vpu.c'), dependency('libavcodec', method: 'pkg-config'), dependency('libavutil', method: 'pkg-config')])\n"
if vpu_line not in r5_meson.read_text():
    with r5_meson.open('a') as stream:
        stream.write(vpu_line)
memory_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-memory-config.c'))\n"
if memory_line not in r5_meson.read_text():
    with r5_meson.open('a') as stream:
        stream.write(memory_line)
timer = REPO / 'runtime/qemu/hw/arm/gen5w-timer.c'
apply_secure_hooks(src)
if "bool gen5w_enumeration;" not in (src / "hw/sd/sd.c").read_text():
    apply_card_enumeration(src)
apply_stock_card_reads(src)
apply_emmc_bulk_reads(src)
apply_emmc_bulk_writes(src)
apply_stock_card_writes(src)
apply_sdhci_autocmd23(src)
apply_sdhci_dma_phase(src)
apply_emmc_boot_backends(src)
apply_gic_debug_access(src)
apply_arm_wfe_events(src)
apply_fast_el3(src)
apply_android_fast(src)
apply_board_migration(src)
apply_arm_tlb_alignment(src)
apply_timer_polling(src)
apply_noop_writes(src)
apply_r5_timer_wait(src)
apply_uart_dma(src)
apply_uart_tx_watch(src)
apply_uart_tx_fifo(src)
apply_dwc2_gadget(src)
apply_coreaudio_input(src)
apply_folder_usb(src)
meson = src / 'hw/arm/meson.build'
line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-tcc803x.c'))\n"
if line not in meson.read_text():
    with meson.open('a') as f:
        f.write('\n' + line)
cm4_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-cm4-config.c'))\n"
if cm4_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(cm4_line)
jpu_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: [files('gen5w-jpu.c'), dependency('libjpeg', method: 'pkg-config')])\n"
if jpu_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(jpu_line)
micom_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-micom.c'))\n"
if micom_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(micom_line)
gps_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-gps.c'))\n"
if gps_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(gps_line)
hdmi_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-hdmi.c'))\n"
if hdmi_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(hdmi_line)
mbus_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-mbus-config.c'))\n"
if mbus_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(mbus_line)
timer_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-timer.c'))\n"
if timer_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(timer_line)
chmux_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-audio-chmux.c'))\n"
if chmux_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(chmux_line)
i2s0_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-i2s0.c'))\n"
if i2s0_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(i2s0_line)
channels_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-timer-channels.c'))\n"
if channels_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(channels_line)
identity_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-gpu-identity.c'))\n"
if identity_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(identity_line)
metal_entry = """if host_os == 'darwin' and host_machine.cpu_family() == 'aarch64'
  arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: [
    files('gen5w-gpu-metal.m'),
    dependency('appleframeworks', modules: ['Foundation', 'Metal']),
  ])
endif
"""
if metal_entry not in meson.read_text():
    with meson.open('a') as f:
        f.write(metal_entry)
camera_entry = """camera_deps = [
  dependency('libavcodec', method: 'pkg-config'),
  dependency('libavutil', method: 'pkg-config'),
  dependency('libswscale', method: 'pkg-config'),
]
camera_sources = files('gen5w-camera.c')
if host_os == 'darwin'
  camera_sources += files('gen5w-camera-macos.m')
  camera_deps += dependency('appleframeworks', modules: [
    'Foundation', 'AVFoundation', 'CoreMedia', 'CoreVideo',
  ])
elif host_os == 'linux'
  camera_deps += [
    dependency('libavdevice', method: 'pkg-config'),
    dependency('libavformat', method: 'pkg-config'),
  ]
endif
arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: camera_sources + camera_deps)
"""
if camera_entry not in meson.read_text():
    with meson.open('a') as f:
        f.write(camera_entry)
arbiter_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-rdma-arbiter.c'))\n"
if arbiter_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(arbiter_line)
psci_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-psci.c'))\n"
if psci_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(psci_line)
sdhci_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-sdhci.c'))\n"
if sdhci_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(sdhci_line)
rtc_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-rtc.c'))\n"
if rtc_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(rtc_line)
mux_phy_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-mux-host-phy.c'))\n"
if mux_phy_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(mux_phy_line)
dwc_phy_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-dwc-otg-phy.c'))\n"
if dwc_phy_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(dwc_phy_line)
phy_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-ehci-phy.c'))\n"
if phy_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(phy_line)
clock_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-clock.c'))\n"
if clock_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(clock_line)
vioc_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-vioc.c'))\n"
if vioc_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(vioc_line)
polarity_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-polarity.c'))\n"
if polarity_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(polarity_line)
info_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-secure-info.c'))\n"
if info_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(info_line)
gpio_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-gpio.c'))\n"
if gpio_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(gpio_line)
csi_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-csi.c'))\n"
if csi_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(csi_line)
adc_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-adc.c'))\n"
if adc_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(adc_line)
pwm_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-pwm.c'))\n"
if pwm_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(pwm_line)
i2c_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-i2c.c'))\n"
if i2c_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(i2c_line)
gpsb_line = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-gpsb.c'))\n"
if gpsb_line not in meson.read_text():
    with meson.open('a') as f:
        f.write(gpsb_line)
kconfig = src / 'hw/arm/Kconfig'
if 'config GEN5W_TCC803X\n' not in kconfig.read_text():
    with kconfig.open('a') as f:
        f.write('\nconfig GEN5W_TCC803X\n    bool\n    select ARM_GIC\n    select PL011\n')
config_text = kconfig.read_text()
prefix, owned_config = config_text.split('config GEN5W_TCC803X\n', 1)
owned_config = owned_config.replace('    select SERIAL_MM\n', '    select PL011\n')
for symbol in ['USB_DWC2', 'USB_OHCI_SYSBUS', 'USB_STORAGE_CLASSIC', 'OR_IRQ', 'SPLIT_IRQ', 'ARM_V7M']:
    if f'    select {symbol}\n' not in owned_config:
        owned_config = owned_config.replace('    bool\n', f'    bool\n    select {symbol}\n', 1)
if '    select USB_EHCI_SYSBUS\n' not in owned_config:
    owned_config = owned_config.replace('    bool\n', '    bool\n    select USB_EHCI_SYSBUS\n', 1)
if '    select PL080\n' not in owned_config:
    owned_config = owned_config.replace('    bool\n', '    bool\n    select PL080\n', 1)
config_text = prefix + 'config GEN5W_TCC803X\n' + owned_config
kconfig.write_text(config_text)
if 'config GEN5W_TCC803X\n    bool\n    select SDHCI\n' not in config_text:
    kconfig.write_text(config_text.replace('config GEN5W_TCC803X\n    bool\n',
                                          'config GEN5W_TCC803X\n    bool\n    select SDHCI\n'))
(src / 'configs/devices/aarch64-softmmu/gen5w.mak').write_text('CONFIG_GEN5W_TCC803X=y\nCONFIG_GENERIC_LOADER=y\n')
# Schedule host delivery at up to panel rate. Timed VIOC presents mark
# damage and pull an idle VNC timer forward. Keep a 100 ms idle cap for
# the untimed console path, which only checks scanout when polled.
vnc_source = src / 'ui/vnc.c'
original_vnc_text = vnc_source.read_text()
vnc_text = original_vnc_text
for old, new in [
    ('#define VNC_REFRESH_INTERVAL_BASE GUI_REFRESH_INTERVAL_DEFAULT',
     '#define VNC_REFRESH_INTERVAL_BASE 16'),
    ('#define VNC_REFRESH_INTERVAL_MAX  GUI_REFRESH_INTERVAL_IDLE',
     '#define VNC_REFRESH_INTERVAL_MAX  100'),
    ('    vnc_set_area_dirty(s->dirty, vd, x, y, w, h);\n',
     '    vnc_set_area_dirty(s->dirty, vd, x, y, w, h);\n'
     '    if (!QTAILQ_EMPTY(&vd->clients) &&\n'
     '        dcl->update_interval > VNC_REFRESH_INTERVAL_BASE) {\n'
     '        update_displaychangelistener(dcl, VNC_REFRESH_INTERVAL_BASE);\n'
     '    }\n'),
]:
    if new not in vnc_text:
        if vnc_text.count(old) != 1:
            raise RuntimeError('unexpected QEMU VNC refresh source')
        vnc_text = vnc_text.replace(old, new, 1)
if vnc_text != original_vnc_text:
    vnc_source.write_text(vnc_text)
build = root / 'build'
build.mkdir(exist_ok=True)
# Never embed the builder's $HOME (username) or checkout locations in QEMU
# binaries. __FILE__ and DWARF AT_comp_dir would otherwise record them.
# These maps apply to every future configure + ninja invocation.
_home = Path.home().as_posix()
_repo = REPO.as_posix()
_path_maps = [
    f'-ffile-prefix-map={_home}=~',
    f'-ffile-prefix-map={_repo}=/gen5w-emu',
    f'-fdebug-prefix-map={_home}=~',
    f'-fdebug-prefix-map={_repo}=/gen5w-emu',
    '-ffile-compilation-dir=/gen5w-emu',
    '-no-canonical-prefixes',
]
for _var in ('CFLAGS', 'CXXFLAGS', 'OBJCFLAGS', 'OBJCXXFLAGS'):
    _existing = os.environ.get(_var, '')
    os.environ[_var] = ((_existing + ' ') if _existing else '') + ' '.join(_path_maps)
# Cargo (MICOM helper and R5 bootstub via build.py) embeds absolute paths in
# panic strings and DWARF unless remapped; keep the same placeholder scheme.
_rust_existing = os.environ.get('RUSTFLAGS', '')
os.environ['RUSTFLAGS'] = ((_rust_existing + ' ') if _rust_existing else '') + \
    f'--remap-path-prefix={_home}=~ --remap-path-prefix={_repo}=/gen5w-emu'
argv = configure_command(src, ['--target-list=aarch64-softmmu', '--without-default-features',
        '--without-default-devices', '--with-devices-aarch64=gen5w', '--enable-tcg', '--enable-fdt', '--enable-pixman',
        '--enable-vnc' if args.vnc else '--disable-vnc',
        '--disable-docs', '--enable-tools', '--enable-vvfat', '--disable-user', '--disable-guest-agent',
        '--disable-install-blobs', '--disable-containers', '--disable-debug-info',
        f'--cc={args.cc}', f'--cxx={args.cxx}'])
if not (build / 'build.ninja').exists() or not (build / 'meson-private/coredata.dat').exists():
    with (root / 'configure.log').open('w') as log:
        subprocess.run(argv, cwd=build, stdout=log, stderr=subprocess.STDOUT, check=True)
options = {item['name']: item['value'] for item in
           json.loads((build/'meson-info/intro-buildoptions.json').read_text())}
features = {name: 'enabled' for name in ('pixman', 'tools', 'vvfat', 'usb_redir')}
if sys.platform == 'win32':
    features['sdl'] = 'enabled'
elif sys.platform == 'darwin':
    features['coreaudio'] = 'enabled'
elif sys.platform.startswith('linux') and shutil.which('pkg-config') and subprocess.run(
        ['pkg-config', '--exists', 'libpulse'], check=False).returncode == 0:
    # PulseAudio also works with PipeWire's PulseAudio service.
    features['pa'] = 'enabled'
features['vnc'] = 'enabled' if args.vnc else 'disabled'
updates = [f'-D{name}={value}' for name, value in features.items() if options[name] != value]
if updates:
    subprocess.run([*meson_command(build), 'configure', str(build), *updates], check=True)
targets = executable_targets()
subprocess.run(['ninja', '-C', str(build), '-j', str(args.jobs), *targets], check=True)
binary = build / targets[0]
bootstub = REPO / 'runtime/bootstub'
bootstub_target = root / 'cargo-bootstub'
bootstub_env = None
if sys.platform == 'win32':
    import tomllib
    # Cargo's environment flags replace the R5 linker flags from config.toml.
    config = tomllib.loads((bootstub / '.cargo/config.toml').read_text())
    bootstub_env = os.environ.copy()
    encoded = bootstub_env.get('CARGO_ENCODED_RUSTFLAGS')
    if encoded is None:
        flags = bootstub_env['RUSTFLAGS'].split()
    else:
        flags = encoded.split('\x1f') if encoded else []
    target = config['build']['target']
    bootstub_env['CARGO_ENCODED_RUSTFLAGS'] = '\x1f'.join(
        flags + config['target'][target]['rustflags'])
subprocess.run([sys.executable, str(bootstub / 'build.py'),
                str(build / 'bootrom_r5.bin'), '--target-dir', str(bootstub_target),
                '--manifest', str(build / 'bootstub-manifest.json')], env=bootstub_env, check=True)
bootstub_receipt = json.loads((build / 'bootstub-manifest.json').read_text())
def _redact_path(value: str) -> str:
    # The manifest ships inside the app; keep configure reproducible without
    # recording the builder's home directory or checkout location.
    if value.startswith(_home):
        value = '~' + value[len(_home):]
    if _repo in value:
        value = value.replace(_repo, '/gen5w-emu')
    return value


redacted_argv = [_redact_path(item) for item in argv]
manifest = {'owned_sources_sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                        for p in (REPO/'runtime/qemu').rglob('gen5w-*') if p.is_file()},
            'folder_usb_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_folder_usb.py').read_bytes()).hexdigest(),
            'coreaudio_input_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_coreaudio_input.py').read_bytes()).hexdigest(),
            'arm_wfe_events_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_arm_wfe_events.py').read_bytes()).hexdigest(),
            'fast_el3_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_fast_el3.py').read_bytes()).hexdigest(),
            'android_fast_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_android_fast.py').read_bytes()).hexdigest(),
            'timer_polling_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_timer_polling.py').read_bytes()).hexdigest(),
            'arm_tlb_alignment_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_arm_tlb_alignment.py').read_bytes()).hexdigest(),
            'arm_tlb_alignment_outputs': {p: hashlib.sha256((src / p).read_bytes()).hexdigest()
                                           for p in ['accel/tcg/cputlb.c', 'include/exec/memop.h',
                                                     'target/arm/ptw.c', 'target/arm/tcg/translate-a64.c',
                                                     'target/arm/tcg/translate-neon.c',
                                                     'target/arm/tcg/translate.h', 'tcg/tcg.c']},
            'uart_dma_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_uart_dma.py').read_bytes()).hexdigest(),
            'uart_tx_watch_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_uart_tx_watch.py').read_bytes()).hexdigest(),
            'uart_tx_fifo_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_uart_tx_fifo.py').read_bytes()).hexdigest(),
            'uart_tx_watch_outputs': {p: hashlib.sha256((src / p).read_bytes()).hexdigest()
                                      for p in ['hw/char/pl011.c', 'include/hw/char/pl011.h']},
            'gic_debug_access_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_gic_debug_access.py').read_bytes()).hexdigest(),
            'emmc_boot_backends_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_emmc_boot_backends.py').read_bytes()).hexdigest(),
            'sdhci_dma_phase_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_sdhci_dma_phase.py').read_bytes()).hexdigest(),
            'emmc_bulk_read_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_emmc_bulk_reads.py').read_bytes()).hexdigest(),
            'emmc_bulk_write_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_emmc_bulk_writes.py').read_bytes()).hexdigest(),
            'stock_card_read_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_stock_card_reads.py').read_bytes()).hexdigest(),
            'render_libraries': subprocess.check_output(['pkg-config', '--modversion', 'libjpeg', 'pixman-1'], text=True).splitlines(),
            'usbredir_library': subprocess.check_output(['pkg-config', '--modversion', 'libusbredirparser-0.5'], text=True).strip(),
            'schema_version': 1, 'qemu': json.loads((root / 'pin.json').read_text()),
            'configure': redacted_argv, 'board_sha256': hashlib.sha256(owned.read_bytes()).hexdigest(),
            'vioc_map_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-vioc-map.h').read_bytes()).hexdigest(),
            'vioc_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-vioc.c').read_bytes()).hexdigest(),
            'i2c_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-i2c.c').read_bytes()).hexdigest(),
            'gpsb_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-gpsb.c').read_bytes()).hexdigest(),
            'adc_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-adc.c').read_bytes()).hexdigest(),
            'gpio_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-gpio.c').read_bytes()).hexdigest(),
            'csi_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-csi.c').read_bytes()).hexdigest(),
            'secure_info_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-secure-info.c').read_bytes()).hexdigest(),
            'polarity_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-polarity.c').read_bytes()).hexdigest(),
            'gpu_identity_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-gpu-identity.c').read_bytes()).hexdigest(),
            'rdma_arbiter_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-rdma-arbiter.c').read_bytes()).hexdigest(),
            'audio_chmux_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-audio-chmux.c').read_bytes()).hexdigest(),
            'i2s0_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-i2s0.c').read_bytes()).hexdigest(),
            'timer_channels_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-timer-channels.c').read_bytes()).hexdigest(),
            'timer_sha256': hashlib.sha256(timer.read_bytes()).hexdigest(),
            'dwc_otg_phy_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-dwc-otg-phy.c').read_bytes()).hexdigest(),
            'rtc_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-rtc.c').read_bytes()).hexdigest(),
            'mux_host_phy_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-mux-host-phy.c').read_bytes()).hexdigest(),
            'ehci_phy_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-ehci-phy.c').read_bytes()).hexdigest(),
            'sdhci_control_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-sdhci.c').read_bytes()).hexdigest(),
            'clock_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-clock.c').read_bytes()).hexdigest(),
            'psci_sha256': hashlib.sha256((REPO / 'runtime/qemu/hw/arm/gen5w-psci.c').read_bytes()).hexdigest(),
            'card_hook_sha256': hashlib.sha256((REPO / 'scripts/runtime/apply_card_enumeration.py').read_bytes()).hexdigest(),
            'sdhci_autocmd23_hook_sha256': hashlib.sha256((REPO / 'scripts/runtime/apply_sdhci_autocmd23.py').read_bytes()).hexdigest(),
            'board_migration_hook_sha256': hashlib.sha256((REPO / 'scripts/runtime/apply_board_migration.py').read_bytes()).hexdigest(),
            'sdhci_upstream_sha256': hashlib.sha256((src / 'hw/sd/sdhci.c').read_bytes()).hexdigest(),
            'card_write_hook_sha256': hashlib.sha256((REPO / 'scripts/runtime/apply_stock_card_writes.py').read_bytes()).hexdigest(),
            'card_hook_output_sha256': hashlib.sha256((src / 'hw/sd/sd.c').read_bytes()).hexdigest(),
            'secure_hook_sha256': hashlib.sha256((REPO / 'scripts/runtime/apply_secure_hooks.py').read_bytes()).hexdigest(),
            'secure_hook_outputs': {p: hashlib.sha256((src / p).read_bytes()).hexdigest()
                                    for p in ['target/arm/cpu.h', 'target/arm/tcg/psci.c']},
            'binary_sha256': hashlib.sha256(binary.read_bytes()).hexdigest(),
            'bootstub': bootstub_receipt,
            'ohci_upstream_sha256': {p: hashlib.sha256((src / p).read_bytes()).hexdigest()
                                     for p in ['hw/usb/hcd-ohci.c', 'hw/usb/hcd-ohci-sysbus.c', 'hw/usb/hcd-ohci.h', 'hw/core/or-irq.c', 'include/hw/or-irq.h']},
            'dwc2_gadget_hook_sha256': hashlib.sha256((REPO/'scripts/runtime/apply_dwc2_gadget.py').read_bytes()).hexdigest(),
            'dwc2_sources_sha256': {p: hashlib.sha256((src / p).read_bytes()).hexdigest()
                                      for p in ['hw/usb/hcd-dwc2.c', 'hw/usb/hcd-dwc2.h', 'include/hw/usb/dwc2-regs.h']},
            'ehci_upstream_sha256': {p: hashlib.sha256((src / p).read_bytes()).hexdigest()
                                     for p in ['hw/usb/hcd-ehci.c', 'hw/usb/hcd-ehci-sysbus.c', 'hw/usb/hcd-ehci.h']},
            'compiler': subprocess.check_output([args.cc, '--version'], text=True)}
if sys.platform == 'win32':
    manifest['windows_manifest_sha256'] = hashlib.sha256(
        (REPO / 'scripts/runtime/windows.manifest').read_bytes()).hexdigest()
(root / 'build-manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
print(binary)

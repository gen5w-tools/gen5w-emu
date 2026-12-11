"""Canonical file imports shared by portable host tests and retained tools."""
import importlib.util
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / 'scripts/runtime'
QEMU_TESTS = ROOT / 'tests/qemu'
_MODULE_FILES = {
    'test_clock': 'tests/test_clock.py',
    'test_iobus': 'tests/test_iobus.py',
    'test_vioc': 'tests/test_vioc.py',
}
_RUNTIME_DEPS = {
    'build': ('apply_secure_hooks', 'apply_card_enumeration', 'apply_stock_card_reads',
              'apply_stock_card_writes'),
    'probe_monitor': ('test_supervisor',),
    'test_adc': ('test_supervisor',),
    'test_audio_chmux': ('test_supervisor',),
    'test_dma': ('test_supervisor',),
    'test_dwc2': ('test_supervisor',),
    'test_dwc_otg_phy': ('test_supervisor',),
    'test_ehci': ('test_supervisor',),
    'test_ehci_phy': ('test_supervisor',),
    'test_gpio': ('test_supervisor',),
    'test_gps': ('test_supervisor',),
    'test_gpsb': ('test_supervisor',),
    'test_gpu_identity': ('test_supervisor',),
    'test_handoff': ('handoff',),
    'test_i2c': ('test_supervisor',),
    'test_i2s0': ('test_supervisor',),
    'test_mux_host_phy': ('test_supervisor',),
    'test_polarity': ('test_supervisor',),
    'test_psci': ('guest_build',),
    'test_rdma_arbiter': ('test_supervisor',),
    'test_rtc': ('test_supervisor',),
    'test_sdhci': ('test_supervisor',),
    'test_secure_info': ('test_supervisor',),
    'test_serial': ('test_supervisor',),
    'test_timer_channels': ('test_supervisor',),
}


def load_runtime(name):
    """Load a canonical module and its explicit file dependencies."""
    module = sys.modules.get(name)
    if module is not None:
        return module
    for dep in _RUNTIME_DEPS.get(name, ()):
        load_runtime(dep)
    if name in _MODULE_FILES:
        path = ROOT / _MODULE_FILES[name]
    elif (QEMU_TESTS / f'{name}.py').is_file():
        path = QEMU_TESTS / f'{name}.py'
    else:
        path = RUNTIME / f'{name}.py'
    dep_spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(dep_spec)
    sys.modules[name] = module
    dep_spec.loader.exec_module(module)
    return module

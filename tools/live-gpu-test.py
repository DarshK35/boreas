#!/usr/bin/env python3
"""Bounded cardwire Eco probe. Requires reviewed installation and a running cardwired service.
Always restores firmware Standard.
"""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / 'outputs' / ('gpu-live-' + datetime.datetime.now(ZoneInfo('Europe/Istanbul')).strftime('%Y%m%d-%H%M%S'))
OUT.mkdir(parents=True)
report = {'started': datetime.datetime.now(ZoneInfo('Europe/Istanbul')).isoformat(), 'snapshots': {}, 'steps': [], 'access': {}}
changed = False


def call(*args):
    p = subprocess.run(['/usr/bin/boreasctl', *args], capture_output=True, text=True, timeout=100)
    report['steps'].append({'args': args, 'rc': p.returncode, 'stdout': p.stdout, 'stderr': p.stderr})
    if p.returncode:
        raise RuntimeError(p.stderr or p.stdout)
    return p.stdout


def snapshot(name):
    d = json.loads(call('status'))
    report['snapshots'][name] = d
    g = d['gpu']
    print(name, json.dumps(g, ensure_ascii=False), flush=True)
    return g


def expect(g, backend, mode):
    assert g['backend'] == backend and g['mode'] == mode and not g.get('backend_error'), g
    assert not g['pending_reboot'] and g['mux'] == 1, g


def access(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        os.close(fd)
        return {'accessible': True}
    except OSError as exc:
        return {'accessible': False, 'errno': exc.errno, 'error': str(exc)}


def device_nodes(device):
    pci = device['pci']
    assert re.fullmatch(r'[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]', pci), device
    drm = Path('/sys/bus/pci/devices') / pci / 'drm'
    nodes = ['/dev/dri/' + p.name for p in drm.glob('*')
             if re.fullmatch(r'(?:card|renderD)[0-9]+', p.name)]
    if device['vendor'] == 'nvidia':
        info = (Path('/proc/driver/nvidia/gpus') / pci / 'information').read_text()
        minor = re.search(r'^Device Minor:\s*([0-9]+)\s*$', info, re.M)
        assert minor, 'NVIDIA device minor is unavailable'
        nodes.append('/dev/nvidia' + minor.group(1))
    assert nodes, 'No dGPU device nodes found'
    return nodes


try:
    for name in ('gpu_engine.py', 'gpu_cardwire.py', 'daemon.py', 'gpu.py', 'client.py', 'hw.py'):
        a = REPO / 'boreas' / name
        b = Path('/usr/lib/boreas/boreas') / name
        assert hashlib.sha256(a.read_bytes()).digest() == hashlib.sha256(b.read_bytes()).digest(), f'Install mismatch: {name}'
    expect(snapshot('initial'), 'firmware', 'standard')
    changed = True
    call('gpu-backend', 'cardwire')
    standard = snapshot('cardwire_standard')
    expect(standard, 'cardwire', 'standard')
    device = standard['engine']['device']
    nodes = device_nodes(device)
    report['access']['standard_before'] = {p: access(p) for p in nodes}
    call('gpu', 'eco')
    eco = snapshot('eco_immediate')
    expect(eco, 'cardwire', 'eco')
    print('Waiting 60 seconds without GPU queries...', flush=True)
    time.sleep(60)
    eco = snapshot('eco_after_60s')
    expect(eco, 'cardwire', 'eco')
    engine = eco['engine']
    # cardwire leaves runtime_status unset in Eco to avoid waking the dGPU.
    report['real_sleep_confirmed'] = engine.get('power_state') == 'D3cold'
    report['access']['eco'] = {p: access(p) for p in nodes}
    for p, before in report['access']['standard_before'].items():
        if before['accessible']:
            assert not report['access']['eco'][p]['accessible'], f'Eco failed to block {p}'
    call('gpu', 'standard')
    expect(snapshot('standard_restored'), 'cardwire', 'standard')
    report['access']['standard_after'] = {p: access(p) for p in nodes}
    for p, before in report['access']['standard_before'].items():
        if before['accessible']:
            assert report['access']['standard_after'][p]['accessible'], f'Access not restored: {p}'
    call('gpu-backend', 'firmware')
    expect(snapshot('firmware_restored'), 'firmware', 'standard')
    call('gpu-backend', 'cardwire')
    expect(snapshot('second_enable'), 'cardwire', 'standard')
    call('gpu-backend', 'firmware')
    expect(snapshot('second_disable'), 'firmware', 'standard')
    report['functional_checks_passed'] = True
except BaseException as exc:
    report['error'] = f'{type(exc).__name__}: {exc}'
    print(report['error'], file=sys.stderr, flush=True)
finally:
    if changed:
        try:
            call('gpu-backend', 'firmware')
            expect(snapshot('final'), 'firmware', 'standard')
        except BaseException as exc:
            report['cleanup_error'] = str(exc)
    report['finished'] = datetime.datetime.now(ZoneInfo('Europe/Istanbul')).isoformat()
    (OUT / 'report.json').write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n')
    print('REPORT', OUT / 'report.json', flush=True)
sys.exit(0 if report.get('functional_checks_passed') and not report.get('cleanup_error') else 1)

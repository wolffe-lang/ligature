#!/usr/bin/env python3
"""Placement against the reference linkers, black box (Linux, the oracle image): the objects of
tests/placement.py, linked by ld.lld-17 and by GNU ld (ld.bfd) with wolf's own scripts and --sort-section=name,
and by target/ligature with wolf's own line. The keyed functions must come out in the same order and at the
same offsets from `.text.wolf`'s start under all three; with the cold script, `.wolf.cold` starts and ends on
a page under all three and holds the same functions in the same order.
  O1  keyed order and offsets: ligature = lld = GNU ld
  O2  .wolf.cold: page-aligned at both ends, the same members in the same order, under all three
Exit 0 when both hold."""
import importlib.util
import pathlib
import subprocess
import sys

sys.dont_write_bytecode = True  # placement_lib is loaded by path; leave no __pycache__ in tests/

R = pathlib.Path(__file__).resolve().parent.parent
B = R / 'target/ligature'
O = R / 'target/evidence/placement-oracles'
O.mkdir(parents=True, exist_ok=True)
_spec = importlib.util.spec_from_file_location('placement_lib', pathlib.Path(__file__).resolve().parent / 'placement_lib.py')
lib = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lib)

# tests/placement.py's functions and objects: three homes, one function of each in every object.
funcs = [(f'h{i % 3}', f'f{i}', f'_W{i}') for i in range(9)]
objs = [lib.obj(O / f'o{o}.o', [('.text.wolf.' + lib.key(*f), f[2], lib.body(i))
                                for i, f in enumerate(funcs) if i // 3 == o]) for o in range(3)]
cold = funcs[:2]
oc = lib.obj(O / 'cold.o', [('.wolf.cold.' + lib.key(*f), f[2] + 'c', lib.body(9)) for f in cold])
s0 = lib.start(O / 'start.o')
hot = O / 'hot.ld'
hot.write_text(lib.HOT)
cold_ld = O / 'cold.ld'
cold_ld.write_text(lib.cold_script(4096))


def layout(path, cold_names=()):
    b, sec, sym = lib.read(path)
    t = sec.get('.text.wolf')
    keyed = None
    if t:
        keyed = [(f[2], sym[f[2]] - t[3]) for f in sorted(funcs, key=lambda f: sym.get(f[2], -1)) if f[2] in sym]
    c = sec.get('.wolf.cold')
    coldview = None
    if c:
        coldview = (c[3] % 4096 == 0, (c[3] + c[5]) % 4096 == 0,
                    [n for n in sorted(cold_names, key=lambda n: sym.get(n, -1)) if c[3] <= sym.get(n, -1) < c[3] + c[5]])
    return keyed, coldview


rows = []
views = {}
for label, cmd in [('ligature', [B, '-nostdlib', '-Wl,--sort-section=name', '-Xlinker', '-T', '-Xlinker', hot]),
                   ('lld17', ['ld.lld-17', '-static', '--sort-section=name', '-T', hot]),
                   ('gnu', ['ld.bfd', '-static', '--sort-section=name', '-T', hot])]:
    out = O / f'hot-{label}'
    p = subprocess.run([*cmd, '-o', out, s0, *objs], capture_output=True)
    views[label] = layout(out)[0] if p.returncode == 0 else ('refused', p.stderr.decode(errors='replace').strip())
ok = views['ligature'] == views['lld17'] == views['gnu'] and isinstance(views['lld17'], list)
print(('PASS' if ok else 'FAIL') + ' O1-keyed-order-and-offsets' + ('' if ok else f' — {views}'))
rows.append(ok)
cviews = {}
names = [f[2] + 'c' for f in cold]
for label, cmd in [('ligature', [B, '-nostdlib', '-Wl,--sort-section=name', '-Xlinker', '-T', '-Xlinker', hot,
                                 '-Xlinker', '-T', '-Xlinker', cold_ld]),
                   ('lld17', ['ld.lld-17', '-static', '--sort-section=name', '-T', hot, '-T', cold_ld]),
                   ('gnu', ['ld.bfd', '-static', '--sort-section=name', '-T', hot, '-T', cold_ld])]:
    out = O / f'cold-{label}'
    p = subprocess.run([*cmd, '-o', out, s0, *objs, oc], capture_output=True)
    cviews[label] = layout(out, names)[1] if p.returncode == 0 else ('refused', p.stderr.decode(errors='replace').strip())
ok = cviews['ligature'] == cviews['lld17'] == cviews['gnu'] == (True, True, names)
print(('PASS' if ok else 'FAIL') + ' O2-cold-pages-and-members' + ('' if ok else f' — {cviews}'))
rows.append(ok)
print(f'placement oracles: {sum(rows)} of {len(rows)} rows hold; 0 SKIP')
sys.exit(0 if all(rows) else 1)

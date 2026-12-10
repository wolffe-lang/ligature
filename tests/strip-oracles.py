#!/usr/bin/env python3
"""Stripping against the reference linkers, black box (Linux, the oracle image).

A C hello compiled by musl-gcc with -g is linked three ways by target/ligature, by ld.lld-17 and by GNU ld
(ld.bfd): with nothing asked, --strip-debug and --strip-all. What each strip REMOVES (sections, and
symbol names) is compared, so each linker's own extra sections do not count against it:
  Q1  --strip-all: ligature removes the same sections and symbols as lld (GNU ld's differences are named)
  Q2  --strip-debug: ligature removes the same sections and symbols as lld (GNU ld's differences are named)
  Q3  `ligature verify` exits 0 on lld's and GNU ld's stripped outputs
  Q4  all nine programs print the same line and exit 0
  Q5  sizes, recorded only: the C hello (three linkers, three forms) and the corpus wolf hello linked by
      ligature (three forms) with the link bundle, which must be present (tools/fetch-bundle)
Exit 0 when every row holds."""
import os
import pathlib
import subprocess
import sys

sys.dont_write_bytecode = True

R = pathlib.Path(__file__).resolve().parent.parent
B = R / 'target/ligature'
O = R / 'target/evidence/strip-oracles'
O.mkdir(parents=True, exist_ok=True)
MUSL = pathlib.Path('/usr/lib/x86_64-linux-musl')
rows = []


def row(name, ok, detail=''):
    rows.append((name, ok))
    print(('PASS ' if ok else 'FAIL ') + name + (f' — {detail}' if detail and not ok else ''), flush=True)


def run(args, env=None):
    return subprocess.run(list(map(str, args)), capture_output=True, timeout=600, env=env)


def readelf(path, flag):
    p = run(['readelf', '-W', flag, path])
    return p.stdout.decode(errors='replace')


def section_names(path):
    names = set()
    for line in readelf(path, '-S').splitlines():
        line = line.strip()
        if line.startswith('[') and ']' in line:
            rest = line.split(']', 1)[1].split()
            if rest and rest[0] != 'NULL' and not rest[0].startswith('Name'):
                names.add(rest[0])
    return names


def symbol_names(path):
    names = set()
    for line in readelf(path, '-s').splitlines():
        parts = line.split()
        if len(parts) >= 8 and parts[0].endswith(':') and parts[7] != '':
            names.add(parts[7])
    return names


source = O / 'hello.c'
source.write_text('#include <stdio.h>\nstatic int twice(int x) { return 2 * x; }\n'
                  'int main(void) { printf("strip %d\\n", twice(21)); return 0; }\n')
obj = O / 'hello.o'
cp = run(['musl-gcc', '-g', '-O1', '-c', source, '-o', obj])
if cp.returncode != 0:
    print(f'FAIL strip-oracles: musl-gcc -g: {cp.stderr.decode(errors="replace")}')
    sys.exit(1)
env = dict(os.environ, LIGATURE_SYSROOT=str(MUSL))
FLAGS = {'none': [], 'debug': ['--strip-debug'], 'all': ['--strip-all']}
outs, fails = {}, []
for linker in ('ligature', 'lld', 'gnu'):
    for form, flags in FLAGS.items():
        out = O / f'{linker}-{form}'
        out.unlink(missing_ok=True)
        if linker == 'ligature':
            p = run([B, *[f'-Wl,{f}' for f in flags], '-o', out, obj], env=env)
        else:
            ld = 'ld.lld-17' if linker == 'lld' else 'ld.bfd'
            p = run([ld, '-static', *flags, '-o', out, MUSL / 'crt1.o', MUSL / 'crti.o', obj, MUSL / 'libc.a',
                     MUSL / 'crtn.o'])
        if p.returncode != 0:
            fails.append(f'{linker}-{form}: {p.stderr.decode(errors="replace").strip()[:160]}')
        outs[linker, form] = out if p.returncode == 0 else None


def removed(linker, form, common):
    """The sections a strip removes, and which of the symbols every linker's unstripped output names it
    removes: each linker's own extra sections and symbols do not count against it."""
    a, b = outs[linker, 'none'], outs[linker, form]
    if a is None or b is None:
        return None
    return (sorted(section_names(a) - section_names(b)), sorted(common - symbol_names(b)))


unstripped = [outs[k, 'none'] for k in ('ligature', 'lld', 'gnu')]
common = set.intersection(*(symbol_names(u) for u in unstripped)) if all(unstripped) else set()
for q, form in (('Q1-strip-all-as-lld', 'all'), ('Q2-strip-debug-as-lld', 'debug')):
    lig, lld, gnu = (removed(k, form, common) for k in ('ligature', 'lld', 'gnu'))
    if gnu is not None and lld is not None and gnu != lld:
        print(f'  NOTE {q}: GNU ld removes {gnu}, lld removes {lld}; the row follows lld', flush=True)
    row(q, lig is not None and lig == lld and len(common) > 3,
        f'ligature removes {lig}, lld removes {lld} (of {len(common)} common symbols); {"; ".join(fails)}')

vs = [(name, run([B, 'verify', outs[name, form]])) for name in ('lld', 'gnu') for form in ('debug', 'all')
      if outs[name, form] is not None]
row('Q3-verify-oracle-stripped', len(vs) == 4 and all(v.returncode == 0 for _, v in vs),
    '; '.join(f'{n}: rc={v.returncode} {v.stderr.decode(errors="replace").strip()[:120]}' for n, v in vs))

ran = {k: run([v]) for k, v in outs.items() if v is not None}
row('Q4-programs-run-the-same', len(ran) == 9 and all((p.stdout, p.returncode) == (b'strip 42\n', 0)
                                                       for p in ran.values()),
    '; '.join(f'{k}: {p.returncode} {p.stdout!r}' for k, p in ran.items() if (p.stdout, p.returncode) != (b'strip 42\n', 0))
    + ('; ' + '; '.join(fails) if fails else ''))

sizes = {f'c-hello {linker} {form}': v.stat().st_size for (linker, form), v in outs.items() if v is not None}
inputs = pathlib.Path(os.environ.get('LIGATURE_LINK_INPUTS', R / '.link-inputs'))
runtime = R / '.wolf-bin/musl/libwolf_rt.a'
wolf = pathlib.Path(os.environ.get('WOLF', R / '.wolf-bin/wolf'))
wolf_ok = (inputs / 'sysroot/libc.a').exists() and runtime.exists() and wolf.exists()
if wolf_ok:
    hello_obj = O / 'wolf-hello.o'
    wp = run([wolf, 'build', '--no-cache', '--emit=obj', R / 'tests/corpus/hello/hello.lu', '-o', hello_obj])
    lib = inputs / 'sysroot'
    for form, flags in FLAGS.items():
        out = O / f'wolf-hello-{form}'
        out.unlink(missing_ok=True)
        p = run([B, '-static', '-nostdlib', *[f'-Wl,{f}' for f in flags], '--gc-sections',
                 '--undefined=__wolf_rt_trap_at', '--defsym=wolf_trap=__wolf_rt_trap_at', lib / 'crt1.o',
                 lib / 'crti.o', '--start-group', hello_obj, runtime, lib / 'libc.a', lib / 'libunwind.a',
                 '--end-group', lib / 'crtn.o', '-o', out]) if wp.returncode == 0 else wp
        h = run([out]) if p.returncode == 0 else p
        wolf_ok = wolf_ok and p.returncode == 0 and h.stdout == b'hello, wolf\n'
        if p.returncode == 0:
            sizes[f'wolf-hello ligature {form}'] = out.stat().st_size
for k, v in sorted(sizes.items()):
    print(f'  SIZE {k} {v}', flush=True)
row('Q5-sizes-recorded', len(sizes) == 12 and wolf_ok,
    f'{len(sizes)} of 12 sizes; wolf hello linked and run: {wolf_ok} (the link bundle and the pinned runtime are needed)')

failed = [n for n, ok in rows if not ok]
print(f'strip oracles: {len(rows) - len(failed)} of {len(rows)} rows hold; 0 SKIP' + (f'; red: {", ".join(failed)}' if failed else ''))
sys.exit(1 if failed else 0)

#!/usr/bin/env python3
"""Stripping (`--strip-debug`, `--strip-all`), as wolf asks for it with `-Wl,`: the rows that need no other linker.

Small ELF64 objects written here (tests/placement_lib.py, with `.debug_info` and `.debug_line`), linked -nostdlib:
  S1  -Wl,--strip-all: no .symtab, no .strtab, no .debug_*; .text, .comment and .shstrtab stay
  S2  -Wl,--strip-debug: no .debug_*; .symtab stays, with every defined symbol the unstripped link names
  S3  `ligature verify` exits 0 on both stripped outputs, and 1 on the --strip-all output with a section header
      made to point past the end of the file
  S4  refused by name, the output left as it was: --strip-all with --provenance=sidecar (retained relocations
      name symbols by index), a strip option with the PAX kernel profile, and an unknown --strip-everything
  S5  `--print-plan` says "strip":"none" by default, "all" for -Wl,--strip-all and "debug" for --strip-debug
  S6  --strip-debug with --provenance=sidecar links, and verify passes: the manifest covers the stripped output
  S7  the bare options (--strip-all, --strip-debug) give the same bytes as their -Wl, forms
Against lld and GNU ld, and with programs that run: tests/strip-oracles.py (Linux).
Exit 0 when every row holds; prints each row's name."""
import importlib.util
import pathlib
import struct
import subprocess
import sys

sys.dont_write_bytecode = True  # placement_lib is loaded by path; leave no __pycache__ in tests/

R = pathlib.Path(__file__).resolve().parent.parent
B = R / 'target/ligature'
O = R / 'target/evidence/strip'
O.mkdir(parents=True, exist_ok=True)
_spec = importlib.util.spec_from_file_location('placement_lib', pathlib.Path(__file__).resolve().parent / 'placement_lib.py')
lib = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lib)

DEBUG = {'.debug_info': b'\x2a\x00\x00\x00' + bytes(42), '.debug_line': b'\x10\x00\x00\x00' + bytes(16)}
start = lib.obj(O / 'start.o', [('.text', '_start', bytes([0xf4]) * 16)], debug=DEBUG)
work = lib.obj(O / 'work.o', [('.text.work', 'work', lib.body(1))], debug=DEBUG)
KERNEL = R / 'tests/fixtures/pax-kernel.ld'
rows = []


def row(name, ok, detail=''):
    rows.append((name, ok))
    print(('PASS ' if ok else 'FAIL ') + name + (f' — {detail}' if detail and not ok else ''), flush=True)


def link(name, *extra, inputs=None):
    out = O / name
    for x in (out, pathlib.Path(str(out) + '.provenance')):
        x.unlink(missing_ok=True)
    p = subprocess.run([B, '-nostdlib', *extra, '-o', out, *(inputs or (start, work))], capture_output=True)
    return p, out


def sections(path):
    _, sec, _ = lib.read(path)
    return sec


def symbols(path):
    _, _, sym = lib.read(path)
    return sym


def err(p):
    return p.stderr.decode(errors='replace').strip()


plain_p, plain = link('plain')
all_p, stripped_all = link('all', '-Wl,--strip-all')
dbg_p, stripped_dbg = link('debug', '-Wl,--strip-debug')
plain_sec = sections(plain) if plain_p.returncode == 0 else {}

sec = sections(stripped_all) if all_p.returncode == 0 else {}
row('S1-strip-all', all_p.returncode == 0 and '.debug_info' in plain_sec
    and not {'.symtab', '.strtab'} & sec.keys() and not any(n.startswith('.debug_') for n in sec)
    and {'.text', '.comment', '.shstrtab'} <= sec.keys(),
    f'rc={all_p.returncode} sections={sorted(sec)} unstripped={sorted(plain_sec)} {err(all_p)}')

sec = sections(stripped_dbg) if dbg_p.returncode == 0 else {}
kept = dbg_p.returncode == 0 and plain_p.returncode == 0 and {'_start', 'work'} <= symbols(plain).keys() \
    and symbols(stripped_dbg).keys() == symbols(plain).keys()
row('S2-strip-debug', dbg_p.returncode == 0 and '.symtab' in sec and not any(n.startswith('.debug_') for n in sec)
    and kept, f'rc={dbg_p.returncode} sections={sorted(sec)} {err(dbg_p)}')

vs = [subprocess.run([B, 'verify', x], capture_output=True) for x in (stripped_all, stripped_dbg)]
ok3 = False
if all_p.returncode == 0:
    b = bytearray(stripped_all.read_bytes())
    shoff, = struct.unpack_from('<Q', b, 40)
    struct.pack_into('<Q', b, shoff + 64 * 1 + 24, len(b) + 4096)  # section 1's sh_offset past the end
    bad = O / 'all-damaged'
    bad.write_bytes(b)
    vb = subprocess.run([B, 'verify', bad], capture_output=True)
    ok3 = all(v.returncode == 0 for v in vs) and vb.returncode == 1
row('S3-verify-stripped', ok3, ' | '.join(f'rc={v.returncode} {err(v)[:120]!r}' for v in vs))


def refused(name, args, words):
    sentinel = O / ('refused-' + name)
    sentinel.write_bytes(b'unchanged')
    p = subprocess.run([B, *args, '-o', sentinel], capture_output=True)
    said = err(p)
    return (p.returncode == 1 and all(w in said for w in words) and sentinel.read_bytes() == b'unchanged',
            f'{name}: rc={p.returncode} {said[:160]!r}')


checks = [refused('provenance', ['-nostdlib', '-Wl,--strip-all', '-Wl,--provenance=sidecar', start, work],
                  ['--strip-all', 'provenance']),
          refused('kernel', ['-nostdlib', '-T', KERNEL, '-Wl,--strip-debug', start, work], ['strip', 'kernel profile']),
          refused('unknown', ['-nostdlib', '-Wl,--strip-everything', start, work], ['--strip-everything'])]
row('S4-refusals-by-name', all(c[0] for c in checks), '; '.join(c[1] for c in checks if not c[0]))


def plan(*extra):
    p = subprocess.run([B, '--print-plan', '-nostdlib', *extra, '-o', 'x', 'start.o'], capture_output=True)
    return p.stdout


plans = [plan(), plan('-Wl,--strip-all'), plan('--strip-debug')]
row('S5-plan-names-the-strip', b'"strip":"none"' in plans[0] and b'"strip":"all"' in plans[1]
    and b'"strip":"debug"' in plans[2], ' | '.join(repr(p[-60:]) for p in plans))

prov_p, prov = link('debug-sidecar', '-Wl,--strip-debug', '-Wl,--provenance=sidecar')
pv = subprocess.run([B, 'verify', prov], capture_output=True) if prov_p.returncode == 0 else prov_p
sec = sections(prov) if prov_p.returncode == 0 else {}
row('S6-strip-debug-with-provenance', prov_p.returncode == 0 and pv.returncode == 0
    and pathlib.Path(str(prov) + '.provenance').exists() and not any(n.startswith('.debug_') for n in sec),
    f'link rc={prov_p.returncode} verify rc={pv.returncode} {err(prov_p) or err(pv)}')

bare_all_p, bare_all = link('bare-all', '--strip-all')
bare_dbg_p, bare_dbg = link('bare-debug', '--strip-debug')
row('S7-bare-options', bare_all_p.returncode == 0 and bare_dbg_p.returncode == 0 and all_p.returncode == 0
    and dbg_p.returncode == 0 and bare_all.read_bytes() == stripped_all.read_bytes()
    and bare_dbg.read_bytes() == stripped_dbg.read_bytes(), f'{err(bare_all_p)} {err(bare_dbg_p)}')

failed = [n for n, ok in rows if not ok]
print(f'strip: {len(rows) - len(failed)} of {len(rows)} rows hold; 0 SKIP' + (f'; red: {", ".join(failed)}' if failed else ''))
sys.exit(1 if failed else 0)

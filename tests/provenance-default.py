#!/usr/bin/env python3
"""No provenance work unless asked: the default link of target/ligature records no provenance.

Small ELF64 objects written here (tests/placement_lib.py, no assembler: any host), linked -nostdlib:
  D1  the default link writes no NAME.provenance, and its output has neither .note.wolf.link nor
      .wolf.link.manifest; `--print-plan` says "provenance":"none"
  D2  -Wl,--provenance=sidecar still writes the sidecar and the note, and -Wl,--provenance=embed the note
      and the manifest section, with no sidecar: asking still works
  D3  `ligature verify` on a default output exits 0 and says no provenance was recorded; on the same output
      with a section header made to point past the end of the file it exits 1
  D4  every hosted-profile output carries .comment `Linker: ligature VERSION` (the version --version prints)
  D5  `ligature explain` on a default output exits 2 and says the output records no provenance
  D6  inputs that carry their own .comment: the output's .comment holds ligature's string first, then the
      inputs' strings in input order; the default, sidecar and embedded forms all pass `ligature verify`
Exit 0 when every row holds; prints each row's name."""
import importlib.util
import pathlib
import struct
import subprocess
import sys

sys.dont_write_bytecode = True  # placement_lib is loaded by path; leave no __pycache__ in tests/

R = pathlib.Path(__file__).resolve().parent.parent
B = R / 'target/ligature'
O = R / 'target/evidence/provenance-default'
O.mkdir(parents=True, exist_ok=True)
_spec = importlib.util.spec_from_file_location('placement_lib', pathlib.Path(__file__).resolve().parent / 'placement_lib.py')
lib = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lib)

start = lib.start(O / 'start.o')
work = lib.obj(O / 'work.o', [('.text.work', 'work', lib.body(1))])
rows = []


def row(name, ok, detail=''):
    rows.append((name, ok))
    print(('PASS ' if ok else 'FAIL ') + name + (f' — {detail}' if detail and not ok else ''), flush=True)


def link(name, *extra):
    out = O / name
    for x in (out, pathlib.Path(str(out) + '.provenance')):
        x.unlink(missing_ok=True)
    p = subprocess.run([B, '-nostdlib', *extra, '-o', out, start, work], capture_output=True)
    return p, out


def sections(path):
    _, sec, _ = lib.read(path)
    return sec


p, out = link('default')
plan = subprocess.run([B, '--print-plan', '-nostdlib', '-o', 'x', 'start.o'], capture_output=True)
ok = p.returncode == 0 and out.exists()
sec = sections(out) if ok else {}
row('D1-default-records-nothing', ok and not pathlib.Path(str(out) + '.provenance').exists()
    and '.note.wolf.link' not in sec and '.wolf.link.manifest' not in sec and b'"provenance":"none"' in plan.stdout,
    f'rc={p.returncode} sidecar={pathlib.Path(str(out) + ".provenance").exists()} sections={sorted(sec)} '
    f'plan={plan.stdout[-80:]!r} {p.stderr.decode(errors="replace").strip()}')

ps, side = link('sidecar', '-Wl,--provenance=sidecar')
pe, emb = link('embed', '-Wl,--provenance=embed')
ss = sections(side) if ps.returncode == 0 else {}
se = sections(emb) if pe.returncode == 0 else {}
row('D2-asking-still-records', ps.returncode == 0 and pathlib.Path(str(side) + '.provenance').exists()
    and '.note.wolf.link' in ss and pe.returncode == 0 and not pathlib.Path(str(emb) + '.provenance').exists()
    and '.note.wolf.link' in se and '.wolf.link.manifest' in se,
    f'sidecar rc={ps.returncode} {sorted(ss)}; embed rc={pe.returncode} {sorted(se)}')

v = subprocess.run([B, 'verify', out], capture_output=True)
said = (v.stdout + v.stderr).decode(errors='replace')
bad = O / 'default-damaged'
ok3 = False
if out.exists():
    b = bytearray(out.read_bytes())
    shoff, = struct.unpack_from('<Q', b, 40)
    struct.pack_into('<Q', b, shoff + 64 * 1 + 24, len(b) + 4096)  # section 1's sh_offset past the end
    bad.write_bytes(b)
    vb = subprocess.run([B, 'verify', bad], capture_output=True)
    ok3 = v.returncode == 0 and 'none recorded' in said and vb.returncode == 1
row('D3-verify-without-provenance', ok3, f'verify rc={v.returncode} {said.strip()[:200]!r}')

version = subprocess.run([B, '--version'], capture_output=True, text=True).stdout.split()[1]
want = f'Linker: ligature {version}'.encode()
comment = b''
if out.exists():
    data, sec, _ = lib.read(out)
    c = sec.get('.comment')
    comment = bytes(data[c[4]:c[4] + c[5]]) if c else b''
row('D4-comment-names-ligature', want in comment, f'.comment={comment[:120]!r}, want {want!r}')

e = subprocess.run([B, 'explain', out, '--symbol', 'work'], capture_output=True)
said = e.stderr.decode(errors='replace')
row('D5-explain-without-provenance', e.returncode == 2 and 'records no provenance' in said,
    f'explain rc={e.returncode} {said.strip()[:200]!r}')

noted = lib.obj(O / 'noted.o', [('.text.noted', 'noted', lib.body(2))], comment=b'GCC: (fixture) 1\0')
both = [lib.start(O / 'noted-start.o'), noted]
forms = {}
for form, extra in (('default', ()), ('sidecar', ('-Wl,--provenance=sidecar',)), ('embed', ('-Wl,--provenance=embed',))):
    target = O / ('noted-' + form)
    for x in (target, pathlib.Path(str(target) + '.provenance')):
        x.unlink(missing_ok=True)
    lp = subprocess.run([B, '-nostdlib', *extra, '-o', target, *both], capture_output=True)
    vp = subprocess.run([B, 'verify', target], capture_output=True) if lp.returncode == 0 else lp
    text = b''
    if lp.returncode == 0:
        data, sec, _ = lib.read(target)
        c = sec.get('.comment')
        text = bytes(data[c[4]:c[4] + c[5]]) if c else b''
    forms[form] = (lp.returncode, vp.returncode, text)
row('D6-comment-ahead-of-inputs', all(f[0] == 0 and f[1] == 0 and f[2] == want + b'\0GCC: (fixture) 1\0'
                                      for f in forms.values()), f'{forms}')

failed = [n for n, ok in rows if not ok]
print(f'provenance default: {len(rows) - len(failed)} of {len(rows)} rows hold; 0 SKIP' + (f'; red: {", ".join(failed)}' if failed else ''))
sys.exit(1 if failed else 0)

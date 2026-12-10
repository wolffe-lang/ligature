#!/usr/bin/env python3
"""Compiler-supplied placement (ligature#38): wolf's own link line, its two placement scripts, keyed order.

Builds ELF64 relocatable objects here (no assembler, so the rows run on any host), each wolf function in its
own `.text.wolf.<key>` or `.wolf.cold.<key>` section with the key as wolf writes it (hex of home, name and
symbol, joined by dots), links them with target/ligature through the line wolf gives every cc-shaped linker,
and reads the output's symbol table and section headers back:
  P0  wolf's line is accepted (`--print-plan` shows both scripts and the sort)
  P1  keyed functions from three objects interleave: the output follows key order, not object order
  P2  the objects in reverse order: the same order and the same `.text.wolf` bytes
  P3  one function added, one removed: every other function keeps its place relative to the rest
  P4  cold functions trail the hot text on whole pages of their own; no other executable section shares them
  P5  refusals by name: another script, another page size, a third script, another sort, a trailing
      -Xlinker, cold sections with no cold script
  P6  no placement asked: `.text.wolf.*` stays in `.text` in input order, as before
Exit 0 when every row holds; prints each row's name."""
import importlib.util
import pathlib
import subprocess
import sys

sys.dont_write_bytecode = True  # placement_lib is loaded by path; leave no __pycache__ in tests/

R = pathlib.Path(__file__).resolve().parent.parent
B = R / 'target/ligature'
O = R / 'target/evidence/placement'
O.mkdir(parents=True, exist_ok=True)
# wolf's scripts, its keys and the object writer and reader: tests/placement_lib.py, loaded by path.
_spec = importlib.util.spec_from_file_location('placement_lib', pathlib.Path(__file__).resolve().parent / 'placement_lib.py')
_lib = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_lib)
HOT, cold_script, key, obj, body, start, read = _lib.HOT, _lib.cold_script, _lib.key, _lib.obj, _lib.body, _lib.start, _lib.read


def link(name, objects, scripts=('hot',), extra=(), page=4096, tail=()):
    out = O / name
    for x in (out, pathlib.Path(str(out) + '.provenance')):
        x.unlink(missing_ok=True)
    line = ['-nostdlib', '-Wl,--sort-section=name']
    for i, s in enumerate(scripts):
        # A script given as text (a refusal row's) is named by its place, never by its text: the evidence
        # directory is uploaded, and the artifact store refuses names holding ':' or '*'.
        path = O / f'{name}.{s if s in ("hot", "cold") else f"script{i}"}.ld'
        path.write_text(HOT if s == 'hot' else cold_script(page) if s == 'cold' else s)
        line += ['-Xlinker', '-T', '-Xlinker', str(path)]
    p = subprocess.run([B, *line, *extra, '-o', out, *objects, *tail], capture_output=True)
    return p, out


rows = []


def row(name, ok, detail=''):
    rows.append((name, ok))
    print(('PASS ' if ok else 'FAIL ') + name + (f' — {detail}' if detail and not ok else ''))


# Nine functions in three modules, their keys interleaving across the objects.
# Nine functions of three homes in three objects. A key opens with its home, so object o holds one
# function of each home (f3o, f3o+1, f3o+2): key order interleaves the objects, and inside each object the
# sections are not in key order either.
funcs = [(f'h{i % 3}', f'f{i}', f'_W{i}') for i in range(9)]
held = [funcs[3 * o:3 * o + 3] for o in range(3)]
by_key = sorted(funcs, key=lambda f: key(*f))
assert [f[2] for f in by_key] != [f[2] for f in funcs], 'key order must differ from input order'


def section(f, cold=False):
    return ('.wolf.cold.' if cold else '.text.wolf.') + key(*f)


objs = [obj(O / f'o{o}.o', [(section(f), f[2], body(int(f[1][1:]))) for f in held[o]]) for o in range(3)]
s0 = start(O / 'start.o')

# P0: wolf's own line, parsed.
plan = subprocess.run([B, '--print-plan', '-Wl,--sort-section=name', '-Xlinker', '-T', '-Xlinker', '/x/hot.ld', '-Xlinker',
                       '-T', '-Xlinker', '/x/cold.ld', '-o', 'out', 'a.o', 'libwolf_rt.a', '-lpthread', '-ldl', '-lm',
                       '-Wl,--gc-sections'], capture_output=True)
row('P0-wolf-line', plan.returncode == 0 and b'"scripts":["/x/hot.ld","/x/cold.ld"]' in plan.stdout
    and b'"sort_section":"name"' in plan.stdout, plan.stderr.decode(errors='replace').strip() or plan.stdout[:300])


def order(path):
    _, _, sym = read(path)
    return [f[2] for f in sorted(funcs, key=lambda f: sym.get(f[2], -1))] if all(f[2] in sym for f in funcs) else None


# P1: key order, not object order.
p, out = link('interleave', [s0, *objs])
got = order(out) if p.returncode == 0 else None
row('P1-key-order', got == [f[2] for f in by_key], p.stderr.decode(errors='replace').strip() or str(got))

# P2: reversed objects, the same order and the same .text.wolf bytes.
p2, out2 = link('reversed', [s0, *reversed(objs)])
same = False
if p.returncode == 0 and p2.returncode == 0:
    b1, s1, _ = read(out)
    b2, s2, _ = read(out2)
    t1, t2 = s1.get('.text.wolf'), s2.get('.text.wolf')
    same = bool(t1 and t2) and b1[t1[4]:t1[4] + t1[5]] == b2[t2[4]:t2[4] + t2[5]] and order(out2) == got
row('P2-reversed-objects', same, p2.stderr.decode(errors='replace').strip())

# P3: insert one small function between two keys, remove another: the rest keep their relative order.
# Object 1 loses f5 and gains f4a, whose key falls between f4's and f7's.
extra = ('h1', 'f4a', '_W4a')
removed = funcs[5]
assert removed in held[1]
changed = [f for f in held[1] if f != removed] + [extra]
o1 = obj(O / 'o1-changed.o', [(section(f), f[2], body(7)) for f in changed])
p3, out3 = link('changed', [s0, objs[0], o1, objs[2]])
ok3 = False
if p3.returncode == 0:
    _, _, sym = read(out3)
    rest = [f for f in funcs if f != removed]
    want = [f[2] for f in sorted(rest + [extra], key=lambda f: key(*f))]
    have = [n for n in sorted(sym, key=lambda n: sym[n]) if n.startswith('_W')]
    ok3 = have == want
row('P3-insert-remove', ok3, p3.stderr.decode(errors='replace').strip())

# P4: two cold functions trail the hot text on whole pages; no other executable section shares their pages.
cold = funcs[:2]
oc = obj(O / 'cold.o', [(section(f, cold=True), f[2] + 'c', body(9)) for f in cold])
p4, out4 = link('cold', [s0, *objs, oc], scripts=('hot', 'cold'))
ok4, why4 = False, p4.stderr.decode(errors='replace').strip()
if p4.returncode == 0:
    b, sec, sym = read(out4)
    c = sec.get('.wolf.cold')
    page = 4096
    if c and c[2] & 4 and c[3] % page == 0 and (c[3] + c[5]) % page == 0 and c[5] > 0:
        lo, hi = c[3] // page, (c[3] + c[5] - 1) // page
        shares = [n for n, s in sec.items() if n != '.wolf.cold' and s[2] & 4 and s[5] and not (
            (s[3] + s[5] - 1) // page < lo or s[3] // page > hi)]
        inside = all(c[3] <= sym[f[2] + 'c'] < c[3] + c[5] for f in cold)
        hot_after = all(sym[f[2]] < c[3] for f in funcs)
        ok4, why4 = not shares and inside and hot_after, f'shares={shares} inside={inside} hot_before={hot_after}'
    else:
        why4 = f'.wolf.cold {c}'
row('P4-cold-pages', ok4, why4)


def refused(name, objects, scripts, extra, words, tail=()):
    p, out = link(name, objects, scripts, extra, tail=tail)
    msg = p.stderr.decode(errors='replace')
    row(f'P5-{name}', p.returncode != 0 and not out.exists() and all(w in msg for w in words), msg.strip())


refused('other-script', [s0, *objs], (HOT.replace('SORT_BY_NAME', 'SORT_BY_ALIGNMENT'),), (), ['not wolf\'s hot or cold placement profile'])
p5 = subprocess.run([B, '-nostdlib', '-Xlinker', '-T', '-Xlinker', str((O / 'page.ld').resolve()), '-o', O / 'page', s0],
                    capture_output=True) if (O / 'page.ld').write_text(cold_script(3000)) else None
row('P5-page-size', p5.returncode != 0 and b'ALIGN(3000)' in p5.stderr, p5.stderr.decode(errors='replace').strip())
refused('third-script', [s0, *objs], ('hot', 'cold', 'hot'), (), ['at most two -T scripts'])
refused('other-sort', [s0, *objs], ('hot',), ('-Wl,--sort-section=alignment',), ['--sort-section=alignment'])
refused('trailing-xlinker', [s0, *objs], ('hot',), (), ['-Xlinker needs an argument'], tail=('-Xlinker',))
refused('cold-without-script', [s0, *objs, oc], ('hot',), (), ['needs wolf\'s cold placement script'])

# P6: no placement asked: the keyed sections stay in .text, in input order, as before.
out6 = O / 'unasked'
pathlib.Path(str(out6) + '.provenance').unlink(missing_ok=True)
p6 = subprocess.run([B, '-nostdlib', '-o', out6, s0, *objs], capture_output=True)
ok6 = False
if p6.returncode == 0:
    _, sec, sym = read(out6)
    in_input = [f[2] for f in funcs]
    ok6 = '.text.wolf' not in sec and [n for n in sorted(sym, key=lambda n: sym[n]) if n.startswith('_W')] == in_input
row('P6-unasked-unchanged', ok6, p6.stderr.decode(errors='replace').strip())

failed = [n for n, ok in rows if not ok]
print(f'placement: {len(rows) - len(failed)} of {len(rows)} rows hold; 0 SKIP' + (f'; red: {", ".join(failed)}' if failed else ''))
sys.exit(1 if failed else 0)

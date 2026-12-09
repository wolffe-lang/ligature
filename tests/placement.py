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
import pathlib
import struct
import subprocess
import sys

R = pathlib.Path(__file__).resolve().parent.parent
B = R / 'target/ligature'
O = R / 'target/evidence/placement'
O.mkdir(parents=True, exist_ok=True)
# The scripts wolf writes, byte for byte (wolf-lang crates/wolf_driver/src/code_layout.rs, link_args and cold_script).
HOT = 'SECTIONS { .text.wolf : { *(SORT_BY_NAME(.text.wolf.*)) } } INSERT BEFORE .text;\n'


def cold_script(page):
    return f'SECTIONS {{ .wolf.cold : ALIGN({page}) {{ *(SORT_BY_NAME(.wolf.cold.*)) . = ALIGN({page}); }} }} INSERT AFTER .text;\n'


def key(home, name, symbol):
    return '.'.join(x.encode().hex() for x in (home, name, symbol))


def obj(path, functions):
    """functions: (section name, symbol name, body bytes). One section per function, executable, 16-aligned."""
    shstr, strtab = bytearray(b'\0'), bytearray(b'\0')

    def name_in(pool, s):
        at = len(pool)
        pool.extend(s.encode() + b'\0')
        return at

    data, headers, symbols = bytearray(), [], []
    offset = 64
    for section, symbol, body in functions:
        offset = (offset + 15) & ~15
        data.extend(b'\0' * (offset - 64 - len(data)))
        headers.append((name_in(shstr, section), 1, 6, 0, offset, len(body), 0, 0, 16, 0))
        data.extend(body)
        offset += len(body)
        symbols.append((name_in(strtab, symbol), 0x12, 0, len(headers), 0, len(body)))
    headers.append((name_in(shstr, '.note.GNU-stack'), 1, 0, 0, offset, 0, 0, 0, 1, 0))
    sym = bytearray(24) + b''.join(struct.pack('<IBBHQQ', *s) for s in symbols)
    symtab_index = len(headers) + 1
    offset = (offset + 7) & ~7
    data.extend(b'\0' * (offset - 64 - len(data)))
    headers.append((name_in(shstr, '.symtab'), 2, 0, 0, offset, len(sym), symtab_index + 1, 1, 8, 24))
    data.extend(sym)
    offset += len(sym)
    headers.append((name_in(shstr, '.strtab'), 3, 0, 0, offset, len(strtab), 0, 0, 1, 0))
    data.extend(strtab)
    offset += len(strtab)
    shstr_index = len(headers) + 1
    headers.append((name_in(shstr, '.shstrtab'), 3, 0, 0, offset + 0, 0, 0, 0, 1, 0))
    headers[-1] = headers[-1][:4] + (offset, len(shstr)) + headers[-1][6:]
    data.extend(shstr)
    offset += len(shstr)
    shoff = (offset + 7) & ~7
    data.extend(b'\0' * (shoff - 64 - len(data)))
    table = bytearray(64) + b''.join(struct.pack('<IIQQQQIIQQ', *h) for h in headers)
    head = b'\x7fELF\x02\x01\x01' + bytes(9) + struct.pack('<HHIQQQIHHHHHH', 1, 62, 1, 0, 0, shoff, 0, 64, 0, 0, 64,
                                                             len(headers) + 1, shstr_index)
    pathlib.Path(path).write_bytes(head + data + table)
    return pathlib.Path(path)


def body(tag):
    return bytes([0xc3]) + bytes([tag & 0xff]) * 15


def start(path):
    return obj(path, [('.text', '_start', bytes([0xf4]) * 16)])


def read(path):
    b = pathlib.Path(path).read_bytes()
    shoff, = struct.unpack_from('<Q', b, 40)
    n, ns = struct.unpack_from('<HH', b, 60)
    sh = [struct.unpack_from('<IIQQQQIIQQ', b, shoff + 64 * i) for i in range(n)]
    pool = sh[ns][4]
    names = [b[pool + s[0]:b.index(b'\0', pool + s[0])].decode() for s in sh]
    sections = {names[i]: sh[i] for i in range(n)}
    symbols = {}
    for i, s in enumerate(sh):
        if s[1] != 2:
            continue
        strs = sh[s[6]][4]
        for j in range(s[5] // 24):
            st_name, _, _, _, value, _ = struct.unpack_from('<IBBHQQ', b, s[4] + 24 * j)
            if st_name:
                symbols[b[strs + st_name:b.index(b'\0', strs + st_name)].decode()] = value
    return b, sections, symbols


def link(name, objects, scripts=('hot',), extra=(), page=4096):
    out = O / name
    for x in (out, pathlib.Path(str(out) + '.provenance')):
        x.unlink(missing_ok=True)
    line = ['-nostdlib', '-Wl,--sort-section=name']
    for s in scripts:
        path = O / f'{name}.{s}.ld'
        path.write_text(HOT if s == 'hot' else cold_script(page) if s == 'cold' else s)
        line += ['-Xlinker', '-T', '-Xlinker', str(path)]
    p = subprocess.run([B, *line, *extra, '-o', out, *objects], capture_output=True)
    return p, out


rows = []


def row(name, ok, detail=''):
    rows.append((name, ok))
    print(('PASS ' if ok else 'FAIL ') + name + (f' — {detail}' if detail and not ok else ''))


# Nine functions in three modules, their keys interleaving across the objects.
funcs = [(f'm{i % 3}', f'f{i}', f'_W{i}') for i in range(9)]
by_key = sorted(funcs, key=lambda f: key(*f))


def section(f, cold=False):
    return ('.wolf.cold.' if cold else '.text.wolf.') + key(*f)


objs = []
for m in range(3):
    mine = [f for f in funcs if f[0] == f'm{m}']
    objs.append(obj(O / f'm{m}.o', [(section(f), f[2], body(int(f[1][1:]))) for f in mine]))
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
extra = ('m1', 'f4a', '_W4a')
removed = funcs[5]
m1 = [f for f in funcs if f[0] == 'm1' and f != removed] + [extra]
o1 = obj(O / 'm1-changed.o', [(section(f), f[2], body(7)) for f in m1])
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


def refused(name, objects, scripts, extra, words):
    p, out = link(name, objects, scripts, extra)
    msg = p.stderr.decode(errors='replace')
    row(f'P5-{name}', p.returncode != 0 and not out.exists() and all(w in msg for w in words), msg.strip())


refused('other-script', [s0, *objs], (HOT.replace('SORT_BY_NAME', 'SORT_BY_ALIGNMENT'),), (), ['not wolf\'s hot or cold placement profile'])
p5 = subprocess.run([B, '-nostdlib', '-Xlinker', '-T', '-Xlinker', str((O / 'page.ld').resolve()), '-o', O / 'page', s0],
                    capture_output=True) if (O / 'page.ld').write_text(cold_script(3000)) else None
row('P5-page-size', p5.returncode != 0 and b'ALIGN(3000)' in p5.stderr, p5.stderr.decode(errors='replace').strip())
refused('third-script', [s0, *objs], ('hot', 'cold', 'hot'), (), ['at most two -T scripts'])
refused('other-sort', [s0, *objs], ('hot',), ('-Wl,--sort-section=alignment',), ['--sort-section=alignment'])
refused('trailing-xlinker', [s0, *objs], ('hot',), ('-Xlinker',), ['-Xlinker needs an argument'])
refused('cold-without-script', [s0, *objs, oc], ('hot',), (), ['needs wolf\'s cold placement script'])

# P6: no placement asked: the keyed sections stay in .text, in input order, as before.
out6 = O / 'unasked'
pathlib.Path(str(out6) + '.provenance').unlink(missing_ok=True)
p6 = subprocess.run([B, '-nostdlib', '-o', out6, s0, *objs], capture_output=True)
ok6 = False
if p6.returncode == 0:
    _, sec, sym = read(out6)
    in_input = [f[2] for m in range(3) for f in funcs if f[0] == f'm{m}']
    ok6 = '.text.wolf' not in sec and [n for n in sorted(sym, key=lambda n: sym[n]) if n.startswith('_W')] == in_input
row('P6-unasked-unchanged', ok6, p6.stderr.decode(errors='replace').strip())

failed = [n for n, ok in rows if not ok]
print(f'placement: {len(rows) - len(failed)} of {len(rows)} rows hold; 0 SKIP' + (f'; red: {", ".join(failed)}' if failed else ''))
sys.exit(1 if failed else 0)

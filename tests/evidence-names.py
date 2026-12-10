#!/usr/bin/env python3
"""The evidence CI uploads (target/evidence, as `linux-evidence`) holds only names the artifact store takes: no
path component carries a double quote, colon, less-than, greater-than, vertical bar, asterisk, question mark,
carriage return or line feed. A test that names a file after its contents would otherwise turn a green check into
a red upload. Run last by tools/check, after every test has written its evidence. Exit 0 when every name is
taken; prints each refused path."""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
EVIDENCE = ROOT / 'target/evidence'
BAD = set('":<>|*?\r\n')
if not EVIDENCE.is_dir():
    print(f'FAIL evidence-names: {EVIDENCE} is absent; run after the tests that write it')
    sys.exit(1)
paths = sorted(p for p in EVIDENCE.rglob('*'))
refused = [p for p in paths if BAD & set(p.relative_to(EVIDENCE).as_posix())]
for p in refused:
    print(f'FAIL evidence-names: {p.relative_to(EVIDENCE).as_posix()!r} carries {"".join(sorted(BAD & set(p.name)))!r}')
print(f'evidence-names: {len(paths)} paths, {len(refused)} refused; 0 SKIP')
sys.exit(1 if refused else 0)

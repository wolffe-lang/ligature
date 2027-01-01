#!/usr/bin/env python3
"""The newest released wolf accepts every ligature program, warnings denied.

The production pin can stay behind the releases, and a newer release can refuse a source the pin
accepts: 0.2.50 frees a region value at the end of its owner's scope and refuses data that would
outlive it. Each program is checked through memory checking; nothing is built or run here.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
LATEST = ROOT / '.wolf-bin/latest'


def main():
    pin = tomllib.loads((ROOT / 'wolf-toolchain.toml').read_text())['wolf-latest']
    wolf = LATEST / 'wolf'
    if not wolf.is_file():
        print('FAIL latest-wolf-staged: run tools/fetch-latest-wolf')
        return 1
    env = dict(os.environ, WOLF_STD=str(LATEST / 'std'))
    version = subprocess.run([wolf, '--version'], env=env, capture_output=True, text=True).stdout.splitlines()[0]
    failed = version != pin['version_line']
    print(('FAIL ' if failed else 'PASS ') + f'latest-wolf-version {version}')
    programs = [p for p in sorted((ROOT / 'src').rglob('*.lu'))
                if re.search(r'^fn (main|test_\w+)\(', p.read_text(), re.M)]
    tests = set((ROOT / 'src').rglob('*_test.lu'))
    if ROOT / 'src/ligature.lu' not in programs or tests - set(programs):
        print('FAIL latest-wolf-inventory')
        return 1
    for path in programs:
        name = path.relative_to(ROOT).as_posix()
        q = subprocess.run([wolf, 'conform-run', '--phase=mem', '--deny-warnings', name],
                           cwd=ROOT, env=env, capture_output=True, text=True)
        try:
            verdict = json.loads(q.stdout)['verdict']
        except (ValueError, KeyError):
            verdict = f'no record, exit {q.returncode}'
        ok = q.returncode == 0 and verdict == 'pass'
        failed |= not ok
        print(('PASS ' if ok else 'FAIL ') + f'latest-wolf {name}' + ('' if ok else f': {verdict}'), flush=True)
        if not ok:
            sys.stderr.write(q.stderr)
    print(f'latest-wolf: {len(programs)} programs; 0 SKIP')
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())

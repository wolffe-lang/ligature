#!/usr/bin/env python3
"""Edge tests for sibling temporary files, read-only directory fallback, and worker fallback.

Covers:
1. Exclusive sibling temp/old naming: pre-existing OUTPUT.ligature.tmp and OUTPUT.ligature.old
   files are never opened or clobbered, and a hard link at OUTPUT is replaced rather than
   written through.
2. Read-only directory fallback: a writable output in a 0555 directory links cleanly in place
   (byte-identical to a normal directory) on both single-threaded and parallel streaming inputs,
   while a refused link leaves the existing output untouched.
3. Temporary cleanup on refusal: single-threaded, parallel-worker, and parallel-main streaming
   refusals remove their temporary file and leave both OUTPUT and OUTPUT.provenance untouched.
4. Worker-thread second-pass fallback marker: both a succeeding worker-triggered second pass
   (kind 9 in worker-owned .debug_info) and a failing worker-triggered second pass where main
   simultaneously hits a later relocation overflow (worker kind 19 in .debug_info must trigger
   pass 2 and report the earlier TLS addend refusal, matching --provenance=sidecar).
5. Special files at OUTPUT and OUTPUT.provenance (directory, named pipe, character device,
   socket) are refused before anything is opened, moved, or written and left unchanged by inode
   and mode, and so are output symlinks to those file kinds. An output symlink to a regular or a
   missing file is written through and stays.
6. Ordinary relink removes an old sidecar left behind by an earlier --provenance=sidecar link.
"""
import argparse
import contextlib
import errno
import os
import pathlib
import socket
import stat
import struct
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent


def push_shdr(buf, name, kind, flags, off, size, link, info, align, entsize):
    buf.extend(struct.pack('<IIQQQQIIQQ', name, kind, flags, 0, off, size, link, info, align, entsize))


def build_debug_obj(
    dbg_kind=1,
    dbg_addend=0,
    extra_dbg=0,
    extra_sz=70000,
    last_extra_kind=1,
    last_extra_addend=0,
):
    shstr = bytearray(b'\x00')
    nms = {}
    for s in (
        '.text',
        '.rela.text',
        '.data',
        '.debug_info',
        '.rela.debug_info',
        '.debug_line',
        '.rela.debug_line',
        '.shstrtab',
        '.symtab',
        '.strtab',
    ):
        nms[s] = len(shstr)
        shstr.extend(s.encode('ascii') + b'\x00')

    # lea v(%rip), %rax; xor edi, edi; mov eax, 60; syscall
    text = bytes([72, 141, 5, 0, 0, 0, 0, 49, 255, 184, 60, 0, 0, 0, 15, 5])
    data = struct.pack('<Q', 0x1122334455667788)
    dinfo = bytes(24)
    rtext = struct.pack('<QQq', 3, (2 << 32) | 2, -4)
    rdinfo = struct.pack('<QQq', 0, (2 << 32) | 1, 0) + struct.pack(
        '<QQq', 8, (2 << 32) | dbg_kind, dbg_addend
    )
    rdline_ok = struct.pack('<QQq', 0, (2 << 32) | 1, 0)
    rdline_last = struct.pack('<QQq', 0, (2 << 32) | last_extra_kind, last_extra_addend)

    strtab = b'\x00_start\x00v\x00'
    symtab = bytearray(24)
    symtab.extend(struct.pack('<IBBHQQ', 1, 18, 0, 1, 0, len(text)))
    symtab.extend(struct.pack('<IBBHQQ', 8, 17, 0, 3, 0, len(data)))

    shstr_idx = 6 + 2 * extra_dbg
    sym_idx = shstr_idx + 1
    str_idx = shstr_idx + 2
    shnum = str_idx + 1

    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
    data_off = len(body)
    body.extend(data)
    dinfo_off = len(body)
    body.extend(dinfo)
    rtext_off = len(body)
    body.extend(rtext)
    rdinfo_off = len(body)
    body.extend(rdinfo)

    extra_offs = []
    extra_roffs = []
    zeros = bytes(extra_sz)
    for i in range(extra_dbg):
        extra_offs.append(len(body))
        body.extend(zeros)
        extra_roffs.append(len(body))
        body.extend(rdline_last if i == extra_dbg - 1 else rdline_ok)

    shstr_off = len(body)
    body.extend(shstr)
    while len(body) % 8:
        body.append(0)
    sym_off = len(body)
    body.extend(symtab)
    str_off = len(body)
    body.extend(strtab)
    while len(body) % 8:
        body.append(0)
    shoff = len(body)

    body[0:64] = struct.pack(
        '<16sHHIQQQIHHHHHH',
        b'\x7fELF\x02\x01\x01' + b'\x00' * 9,
        1, 62, 1, 0, 0, shoff, 0, 64, 0, 0, 64, shnum, shstr_idx,
    )
    push_shdr(body, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    push_shdr(body, nms['.text'], 1, 6, text_off, len(text), 0, 0, 16, 0)
    push_shdr(body, nms['.rela.text'], 4, 0, rtext_off, len(rtext), sym_idx, 1, 8, 24)
    push_shdr(body, nms['.data'], 1, 3, data_off, len(data), 0, 0, 8, 0)
    push_shdr(body, nms['.debug_info'], 1, 0, dinfo_off, len(dinfo), 0, 0, 1, 0)
    push_shdr(body, nms['.rela.debug_info'], 4, 0, rdinfo_off, len(rdinfo), sym_idx, 4, 8, 24)
    for i in range(extra_dbg):
        d_si = 6 + 2 * i
        rl_len = len(rdline_last if i == extra_dbg - 1 else rdline_ok)
        push_shdr(body, nms['.debug_line'], 1, 0, extra_offs[i], extra_sz, 0, 0, 1, 0)
        push_shdr(body, nms['.rela.debug_line'], 4, 0, extra_roffs[i], rl_len, sym_idx, d_si, 8, 24)
    push_shdr(body, nms['.shstrtab'], 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, nms['.symtab'], 2, 0, sym_off, len(symtab), str_idx, 1, 8, 24)
    push_shdr(body, nms['.strtab'], 3, 0, str_off, len(strtab), 0, 0, 1, 0)
    return bytes(body)


def read_section(blob, want):
    e_shoff, = struct.unpack_from('<Q', blob, 40)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from('<HHH', blob, 58)
    shdrs = [
        struct.unpack_from('<IIQQQQIIQQ', blob, e_shoff + i * e_shentsize)
        for i in range(e_shnum)
    ]
    soff, ssz = shdrs[e_shstrndx][4], shdrs[e_shstrndx][5]
    shstr = blob[soff:soff + ssz]
    for sh in shdrs:
        end = shstr.index(0, sh[0])
        if shstr[sh[0]:end].decode('ascii') == want:
            return blob[sh[4]:sh[4] + sh[5]]
    raise AssertionError(f'missing section {want}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bin', default=str(ROOT / 'target/ligature'))
    args = ap.parse_args()
    linker = pathlib.Path(args.bin)
    assert linker.exists(), f'missing linker binary: {linker}'

    with tempfile.TemporaryDirectory(prefix='tmp-file-edge-', dir=str(ROOT / 'target')) as td:
        work = pathlib.Path(td)

        # 1. Existing OUTPUT.ligature.tmp & OUTPUT.ligature.old must never be touched;
        #    hard links at OUTPUT must be replaced rather than written through.
        for label, extra_dbg in (('single', 0), ('parallel', 4)):
            d = work / f'excl-{label}'
            d.mkdir()
            obj = d / 'ok.o'
            obj.write_bytes(build_debug_obj(dbg_kind=1, extra_dbg=extra_dbg))
            out = d / 'prog'
            user_tmp = d / 'prog.ligature.tmp'
            user_old = d / 'prog.ligature.old'
            user_tmp.write_bytes(b'USER-OWNED-TMP')
            user_old.write_bytes(b'USER-OWNED-OLD')

            # Hard link at OUTPUT
            hard_peer = d / 'hard_peer'
            hard_peer.write_bytes(b'HARDLINK-PEER-BYTES')
            os.link(hard_peer, out)
            peer_ino = os.stat(hard_peer).st_ino
            res = subprocess.run(
                [str(linker), '-nostdlib', '--gc-sections', '-o', str(out), str(obj)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert res.returncode == 0, (label, 'hardlink', res.returncode, res.stderr)
            assert os.stat(out).st_ino != peer_ino, (label, 'hardlink was written through instead of replaced')
            assert hard_peer.read_bytes() == b'HARDLINK-PEER-BYTES'
            assert user_tmp.read_bytes() == b'USER-OWNED-TMP'
            assert user_old.read_bytes() == b'USER-OWNED-OLD'
            assert sorted(os.listdir(d)) == [
                'hard_peer',
                'ok.o',
                'prog',
                'prog.ligature.old',
                'prog.ligature.tmp',
            ], (label, 'hardlink leftover files', sorted(os.listdir(d)))

        # 2. Writable output in a read-only directory (0555): links in place identically to a
        #    normal directory on valid inputs, and leaves output untouched on refusal.
        for label, extra_dbg in (('single', 0), ('parallel', 4)):
            ref_d = work / f'rw-{label}'
            ref_d.mkdir()
            ro_d = work / f'ro-{label}'
            ro_d.mkdir()
            obj_ok = ref_d / 'ok.o'
            obj_bad = ref_d / 'bad.o'
            obj_ok.write_bytes(build_debug_obj(dbg_kind=1, extra_dbg=extra_dbg))
            obj_bad.write_bytes(build_debug_obj(dbg_kind=0, extra_dbg=extra_dbg))
            ref_out = ref_d / 'prog'
            ro_out = ro_d / 'prog'

            res_ref = subprocess.run(
                [str(linker), '-nostdlib', '--gc-sections', '-o', str(ref_out), str(obj_ok)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert res_ref.returncode == 0, (label, 'ref', res_ref.stderr)

            ro_out.write_bytes(b'RO-SENTINEL')
            os.chmod(ro_out, 0o644)
            os.chmod(ro_d, 0o555)
            try:
                if os.geteuid() != 0:
                    blocked = False
                    try:
                        with open(ro_d / 'probe.tmp', 'xb'):
                            pass
                    except PermissionError:
                        blocked = True
                    assert blocked, 'read-only directory did not refuse file creation'

                # Refused link in read-only directory must leave existing output untouched.
                res_bad = subprocess.run(
                    [str(linker), '-nostdlib', '--gc-sections', '-o', str(ro_out), str(obj_bad)],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                assert res_bad.returncode == 1, (label, 'ro-bad', res_bad.returncode, res_bad.stderr)
                assert (
                    res_bad.stderr.strip()
                    == 'ligature: unsupported R_X86_64 relocation 0 (AMD64 psABI table 4.9)'
                ), repr(res_bad.stderr)
                assert ro_out.read_bytes() == b'RO-SENTINEL', (label, 'ro-bad clobbered sentinel')

                # Valid link in read-only directory must succeed in place with identical bytes.
                res_ok = subprocess.run(
                    [str(linker), '-nostdlib', '--gc-sections', '-o', str(ro_out), str(obj_ok)],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                assert res_ok.returncode == 0, (label, 'ro-ok', res_ok.returncode, res_ok.stderr)
                assert ro_out.read_bytes() == ref_out.read_bytes(), (label, 'ro-ok bytes differ')
                assert (os.stat(ro_out).st_mode & 0o777) == 0o755
                ver = subprocess.run([str(linker), 'verify', str(ro_out)], capture_output=True, text=True, timeout=60)
                assert ver.returncode == 0, ver.stderr
            finally:
                os.chmod(ro_d, 0o755)

        # 3. Left-over temporary file removed after refusal (single-threaded, parallel worker,
        #    and parallel main), with OUTPUT and OUTPUT.provenance both untouched.
        refusal_cases = [
            ('single-refusal', build_debug_obj(dbg_kind=0, extra_dbg=0)),
            ('parallel-worker-refusal', build_debug_obj(dbg_kind=0, extra_dbg=5)),
            ('parallel-main-refusal', build_debug_obj(dbg_kind=1, extra_dbg=5, last_extra_kind=0)),
        ]
        for label, obj_bytes in refusal_cases:
            d = work / label
            d.mkdir()
            obj = d / 'bad.o'
            obj.write_bytes(obj_bytes)
            out = d / 'out'
            side = d / 'out.provenance'
            out.write_bytes(b'OLD-OUT')
            side.write_bytes(b'OLD-SIDE')
            res = subprocess.run(
                [str(linker), '-nostdlib', '--gc-sections', '-o', str(out), str(obj)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert res.returncode == 1, (label, res.returncode, res.stderr)
            assert out.read_bytes() == b'OLD-OUT', (label, 'output modified')
            assert side.read_bytes() == b'OLD-SIDE', (label, 'sidecar modified')
            assert sorted(os.listdir(d)) == ['bad.o', 'out', 'out.provenance'], (
                label,
                'leftover temporary file after refusal',
                sorted(os.listdir(d)),
            )

        # 4. Worker thread raises the second-pass fallback marker (__ligature_defer_fallback__):
        #    (a) Worker-owned .debug_info has kind 9 (GOTPCREL) while main owns the 5th .debug_line:
        #        second pass succeeds with byte-identical .got and .debug_info and zero leftovers.
        d4a = work / 'worker-fallback-ok'
        d4a.mkdir()
        obj_fb_ok = d4a / 'fb_ok.o'
        obj_fb_ok.write_bytes(build_debug_obj(dbg_kind=9, extra_dbg=5))
        out_fast = d4a / 'out'
        out_prov = d4a / 'out_prov'
        r1 = subprocess.run(
            [str(linker), '-nostdlib', '--gc-sections', '-o', str(out_fast), str(obj_fb_ok)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r1.returncode == 0, ('worker-fallback-ok', r1.returncode, r1.stderr)
        ver = subprocess.run([str(linker), 'verify', str(out_fast)], capture_output=True, text=True, timeout=60)
        assert ver.returncode == 0, ver.stderr
        assert sorted(os.listdir(d4a)) == ['fb_ok.o', 'out'], (
            'worker-fallback-ok leftover temp',
            sorted(os.listdir(d4a)),
        )
        r2 = subprocess.run(
            [str(linker), '-nostdlib', '--gc-sections', '--provenance=sidecar', '-o', str(out_prov), str(obj_fb_ok)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r2.returncode == 0, r2.stderr
        b_fast = out_fast.read_bytes()
        b_prov = out_prov.read_bytes()
        assert read_section(b_fast, '.debug_info') == read_section(b_prov, '.debug_info')
        assert read_section(b_fast, '.got') == read_section(b_prov, '.got')
        assert len(read_section(b_fast, '.got')) == 8

        #    (b) Worker-owned .debug_info has kind 19 (addend 0 -> raises fallback marker) WHILE
        #        main-owned 5th .debug_line has an R_X86_64_32 overflow (addend 0x100000000 ->
        #        main_err non-empty). Worker's fallback marker must still trigger pass 2 so the
        #        earlier .debug_info TLS addend refusal wins, matching --provenance=sidecar.
        d4b = work / 'worker-fallback-beats-main-err'
        d4b.mkdir()
        obj_fb_err = d4b / 'fb_err.o'
        obj_fb_err.write_bytes(
            build_debug_obj(
                dbg_kind=19,
                dbg_addend=0,
                extra_dbg=5,
                last_extra_kind=10,
                last_extra_addend=0x100000000,
            )
        )
        out_err = d4b / 'out'
        side_err = d4b / 'out.provenance'
        out_err.write_bytes(b'OLD-OUT-4B')
        side_err.write_bytes(b'OLD-SIDE-4B')
        want_err = f'ligature: unsupported TLS addend at {obj_fb_err}:.debug_info+8 type 19 (psABI 4.5)'
        r_prov = subprocess.run(
            [str(linker), '-nostdlib', '--gc-sections', '--provenance=sidecar', '-o', str(out_err), str(obj_fb_err)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r_prov.returncode == 1 and r_prov.stderr.strip() == want_err, (r_prov.returncode, r_prov.stderr)
        r_par = subprocess.run(
            [str(linker), '-nostdlib', '--gc-sections', '-o', str(out_err), str(obj_fb_err)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r_par.returncode == 1, (r_par.returncode, r_par.stderr)
        assert r_par.stderr.strip() == want_err, (
            'worker fallback marker did not trigger pass 2 over later main error',
            repr(r_par.stderr.strip()),
            repr(want_err),
        )
        assert out_err.read_bytes() == b'OLD-OUT-4B'
        assert side_err.read_bytes() == b'OLD-SIDE-4B'
        assert sorted(os.listdir(d4b)) == ['fb_err.o', 'out', 'out.provenance'], (
            'worker-fallback-err leftover temp',
            sorted(os.listdir(d4b)),
        )

        # 5. Special files at OUTPUT and OUTPUT.provenance (directory, named pipe, character
        #    device, socket) must be refused before anything is opened, moved, or written, and
        #    must remain completely unchanged by inode and mode.
        skips = []
        # Linux lets every user create the empty 0:0 character device, also in a rootless
        # container. Where a system or a file system refuses it, those rows are skipped by name.
        mknod_refused = ''
        probe = work / 'chr-probe'
        try:
            os.mknod(probe, stat.S_IFCHR | 0o600, os.makedev(0, 0))
            probe.unlink()
        except OSError as e:
            mknod_refused = errno.errorcode.get(e.errno, str(e.errno))

        def make_special(kind, path):
            if kind == 'dir':
                path.mkdir()
                (path / 'keep').write_bytes(b'KEEP')
            elif kind == 'fifo':
                os.mkfifo(path)
            elif kind == 'socket':
                # AF_UNIX limits the encoded bind name, not the checkout's full path.
                with contextlib.chdir(path.parent), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.bind(path.name)
            elif kind == 'chr':
                os.mknod(path, stat.S_IFCHR | 0o600, os.makedev(0, 0))
            else:
                raise AssertionError(kind)

        def check_special_refused(case_label, target_path, cmd, dir_path, expect_entries, out_sentinel=None):
            st_before = os.lstat(target_path)
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            assert res.returncode == 1, (case_label, res.returncode, res.stderr)
            want = f'ligature: cannot write {target_path}'
            assert res.stderr.strip() == want, (case_label, repr(res.stderr.strip()), repr(want))
            st_after = os.lstat(target_path)
            assert st_after.st_ino == st_before.st_ino and st_after.st_mode == st_before.st_mode, (
                case_label,
                (st_before.st_ino, oct(st_before.st_mode)),
                (st_after.st_ino, oct(st_after.st_mode)),
            )
            if stat.S_ISDIR(st_before.st_mode):
                assert (target_path / 'keep').read_bytes() == b'KEEP', (case_label, 'dir contents changed')
            if out_sentinel is not None:
                out_path, sentinel_bytes = out_sentinel
                assert out_path.read_bytes() == sentinel_bytes, (case_label, 'existing output changed')
            if dir_path is not None:
                assert sorted(os.listdir(dir_path)) == sorted(expect_entries), (
                    case_label,
                    'unexpected directory entries',
                    sorted(os.listdir(dir_path)),
                )

        obj_s5 = work / 'special-single.o'
        obj_p5 = work / 'special-parallel.o'
        obj_s5.write_bytes(build_debug_obj(dbg_kind=1, extra_dbg=0))
        obj_p5.write_bytes(build_debug_obj(dbg_kind=1, extra_dbg=4))

        # Report both paths for every kind even when an earlier row fails.
        failed = False
        for mode_lbl, obj_p in (('single', obj_s5), ('parallel', obj_p5)):
            for kind in ('dir', 'fifo', 'socket', 'chr'):
                name = f'output-symlink-{kind}-{mode_lbl}'
                d = work / name
                d.mkdir()
                target = d / 'target'
                if kind == 'chr' and mknod_refused:
                    target = pathlib.Path('/dev/null')
                    assert stat.S_ISCHR(target.stat().st_mode)
                else:
                    make_special(kind, target)
                out = d / 'prog'
                dest = target.name if target.parent == d else str(target)
                out.symlink_to(dest)
                # Refused before anything is touched: an earlier sidecar stays as well.
                side = d / 'prog.provenance'
                side.write_bytes(b'OLD-SIDE')
                before = out.lstat()
                target_before = target.stat()
                entries = sorted(os.listdir(d))
                res = subprocess.run(
                    [str(linker), '-nostdlib', '-o', str(out), str(obj_p)],
                    capture_output=True, text=True, timeout=15,
                )
                after = out.lstat() if os.path.lexists(out) else None
                intact = (
                    after is not None and stat.S_ISLNK(after.st_mode)
                    and (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode)
                    and os.readlink(out) == dest
                )
                target_after = target.stat()
                target_intact = (target_after.st_ino, target_after.st_mode) == (
                    target_before.st_ino, target_before.st_mode,
                )
                if kind == 'dir':
                    target_intact = target_intact and (target / 'keep').read_bytes() == b'KEEP'
                if (
                    res.returncode == 1 and res.stderr == f'ligature: cannot write {out}\n'
                    and intact and target_intact and sorted(os.listdir(d)) == entries
                ):
                    print(f'PASS {name}')
                else:
                    print(f'FAIL {name}: exit={res.returncode} stderr={res.stderr!r} '
                          f'link-intact={intact} target-intact={target_intact}')
                    failed = True
        # A symbolic link to a regular or a missing file is written through, whatever the options:
        # the link stays, its target gets the program and the executable mode, and nothing else is
        # left behind. A refused link leaves the target as it was.
        obj_bad5 = work / 'special-bad.o'
        obj_bad5.write_bytes(build_debug_obj(dbg_kind=0, extra_dbg=4))
        own_stdout = '/proc/self/fd/1' if sys.platform == 'linux' else '/dev/fd/1'

        def row(name, problems):
            nonlocal failed
            if problems:
                failed = True
                print(f'FAIL {name}: {"; ".join(problems)}')
            else:
                print(f'PASS {name}')

        def run_link(flags, out, obj, **kw):
            return subprocess.run(
                [str(linker), '-nostdlib', *flags, '-o', str(out), str(obj)],
                stderr=subprocess.PIPE, text=True, timeout=60, **{'stdout': subprocess.DEVNULL, **kw},
            )

        for mode_lbl, obj_p in (('single', obj_s5), ('parallel', obj_p5)):
            for flags in ([], ['--strip-all']):
                tag = f'{mode_lbl}-{"strip-all" if flags else "default"}'
                plain = work / f'plain-{tag}'
                res = run_link(flags, plain, obj_p)
                assert res.returncode == 0, (tag, res.stderr)
                want = plain.read_bytes()
                for case in ('regular', 'missing', 'stdout'):
                    d = work / f'link-{case}-{tag}'
                    d.mkdir()
                    out = d / 'prog'
                    target = d / 'target'
                    dest = own_stdout if case == 'stdout' else target.name
                    out.symlink_to(dest)
                    if case != 'missing':
                        target.write_bytes(b'KEEP')
                        target.chmod(0o640)
                    before = out.lstat().st_ino
                    problems = []
                    if case == 'stdout':
                        with target.open('w+b') as stream:
                            res = run_link(flags, out, obj_p, stdout=stream)
                    else:
                        res = run_link(flags, out, obj_p)
                    if res.returncode or res.stderr:
                        problems.append(f'exit={res.returncode} stderr={res.stderr!r}')
                    if not out.is_symlink() or os.readlink(out) != dest or out.lstat().st_ino != before:
                        problems.append('the link was replaced')
                    got = target.read_bytes() if target.exists() else None
                    if got != want:
                        problems.append(f'target holds {len(got) if got is not None else "nothing"}')
                    elif stat.S_IMODE(target.stat().st_mode) != 0o755:
                        problems.append(f'target mode {stat.S_IMODE(target.stat().st_mode):o}')
                    if sorted(os.listdir(d)) != ['prog', 'target']:
                        problems.append(f'entries {sorted(os.listdir(d))}')
                    row(f'output-link-{case}-{tag}', problems)

        d = work / 'link-refused'
        d.mkdir()
        (d / 'target').write_bytes(b'KEEP')
        (d / 'prog').symlink_to('target')
        res = run_link([], d / 'prog', obj_bad5)
        problems = [] if res.returncode == 1 else [f'exit={res.returncode}']
        if not (d / 'prog').is_symlink() or (d / 'target').read_bytes() != b'KEEP' or len(os.listdir(d)) != 2:
            problems.append('link or target changed')
        row('output-link-refused-input', problems)

        d = work / 'link-nowhere'
        d.mkdir()
        (d / 'prog').symlink_to('no-directory/target')
        res = run_link([], d / 'prog', obj_p5)
        problems = []
        if res.returncode != 1 or res.stderr != f'ligature: cannot write {d / "prog"}\n':
            problems.append(f'exit={res.returncode} stderr={res.stderr!r}')
        if os.listdir(d) != ['prog'] or not (d / 'prog').is_symlink():
            problems.append('the link was replaced')
        row('output-link-into-missing-directory', problems)
        if failed:
            raise SystemExit(1)

        # 5a. Special files at OUTPUT (dir, fifo, socket, plus char device)
        for mode_lbl, obj_p in (('single', obj_s5), ('parallel', obj_p5)):
            for kind in ('dir', 'fifo', 'socket'):
                d = work / f'out-{kind}-{mode_lbl}'
                d.mkdir()
                out_p = d / 'prog'
                make_special(kind, out_p)
                for extra in ([], ['--strip-all'], ['--provenance=sidecar']):
                    check_special_refused(
                        f'output-{kind}-{mode_lbl}-{extra}',
                        out_p,
                        [str(linker), '-nostdlib', '--gc-sections', *extra, '-o', str(out_p), str(obj_p)],
                        d,
                        ['prog'],
                    )
            # /dev/null is always a real character device, whatever mknod allows.
            dev_null = pathlib.Path('/dev/null')
            assert stat.S_ISCHR(os.lstat(dev_null).st_mode)
            for extra in ([], ['--strip-all'], ['--provenance=sidecar']):
                check_special_refused(
                    f'output-dev-null-{mode_lbl}-{extra}',
                    dev_null,
                    [str(linker), '-nostdlib', '--gc-sections', *extra, '-o', str(dev_null), str(obj_p)],
                    None,
                    None,
                )
        if not mknod_refused:
            for mode_lbl, obj_p in (('single', obj_s5), ('parallel', obj_p5)):
                d = work / f'out-chr-{mode_lbl}'
                d.mkdir()
                out_p = d / 'prog'
                make_special('chr', out_p)
                for extra in ([], ['--strip-all'], ['--provenance=sidecar']):
                    check_special_refused(
                        f'output-chr-mknod-{mode_lbl}-{extra}',
                        out_p,
                        [str(linker), '-nostdlib', '--gc-sections', *extra, '-o', str(out_p), str(obj_p)],
                        d,
                        ['prog'],
                    )
        else:
            skips.append(f'output-chr-mknod({mknod_refused})')

        # 5b. Special files at OUTPUT.provenance (dir, fifo, socket, plus char device)
        for mode_lbl, obj_p in (('single', obj_s5), ('parallel', obj_p5)):
            for kind in ('dir', 'fifo', 'socket'):
                d = work / f'side-{kind}-{mode_lbl}'
                d.mkdir()
                out_p = d / 'prog'
                side_p = d / 'prog.provenance'
                out_p.write_bytes(b'OLD-OUT-SPECIAL-SIDE')
                make_special(kind, side_p)
                for extra in ([], ['--strip-all'], ['--provenance=sidecar'], ['--provenance=embed']):
                    check_special_refused(
                        f'sidecar-{kind}-{mode_lbl}-{extra}',
                        side_p,
                        [str(linker), '-nostdlib', '--gc-sections', *extra, '-o', str(out_p), str(obj_p)],
                        d,
                        ['prog', 'prog.provenance'],
                        out_sentinel=(out_p, b'OLD-OUT-SPECIAL-SIDE'),
                    )
        if not mknod_refused:
            for mode_lbl, obj_p in (('single', obj_s5), ('parallel', obj_p5)):
                d = work / f'side-chr-{mode_lbl}'
                d.mkdir()
                out_p = d / 'prog'
                side_p = d / 'prog.provenance'
                out_p.write_bytes(b'OLD-OUT-CHR-SIDE')
                make_special('chr', side_p)
                for extra in ([], ['--strip-all'], ['--provenance=sidecar'], ['--provenance=embed']):
                    check_special_refused(
                        f'sidecar-chr-mknod-{mode_lbl}-{extra}',
                        side_p,
                        [str(linker), '-nostdlib', '--gc-sections', *extra, '-o', str(out_p), str(obj_p)],
                        d,
                        ['prog', 'prog.provenance'],
                        out_sentinel=(out_p, b'OLD-OUT-CHR-SIDE'),
                    )
        else:
            skips.append(f'sidecar-chr-mknod({mknod_refused})')

        # 6. Ordinary relink removes an old sidecar left behind by an earlier --provenance=sidecar link.
        for mode_lbl, obj_p in (('single', obj_s5), ('parallel', obj_p5)):
            for relink_extra in ([], ['--strip-all']):
                d = work / f'relink-sidecar-{mode_lbl}-{len(relink_extra)}'
                d.mkdir()
                out_p = d / 'prog'
                side_p = d / 'prog.provenance'
                r_prov = subprocess.run(
                    [str(linker), '-nostdlib', '--gc-sections', '--provenance=sidecar', '-o', str(out_p), str(obj_p)],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                assert r_prov.returncode == 0, (mode_lbl, 'seed sidecar', r_prov.stderr)
                assert side_p.is_file(), (mode_lbl, 'expected seed sidecar')
                v1 = subprocess.run([str(linker), 'verify', str(out_p)], capture_output=True, text=True, timeout=60)
                assert v1.returncode == 0, v1.stderr

                r_ord = subprocess.run(
                    [str(linker), '-nostdlib', '--gc-sections', *relink_extra, '-o', str(out_p), str(obj_p)],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                assert r_ord.returncode == 0, (mode_lbl, relink_extra, r_ord.stderr)
                assert not side_p.exists(), (mode_lbl, relink_extra, 'old sidecar was not removed on ordinary relink')
                v2 = subprocess.run([str(linker), 'verify', str(out_p)], capture_output=True, text=True, timeout=60)
                assert v2.returncode == 0, v2.stderr
                assert sorted(os.listdir(d)) == ['prog'], (mode_lbl, relink_extra, sorted(os.listdir(d)))

    skip_note = f'{len(skips)} SKIP ({", ".join(skips)})' if skips else '0 SKIP'
    print(
        'temp-file-edge: exclusive temp, ro-dir fallback, refusal cleanup, worker fallback, '
        f'special target/sidecar refusals, and relink sidecar removal passed; {skip_note}'
    )


if __name__ == '__main__':
    main()

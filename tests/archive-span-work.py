#!/usr/bin/env python3
"""Counted-syscall work test: archive members <= 64 KiB whose exact span is known from
adjacent archive index offsets must be read in one pread64 call, not probed at 8 KiB
and re-read."""
import argparse
import pathlib
import re
import shutil
import struct
import subprocess
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent


def push_shdr(buf, name, kind, flags, off, size, link, info, align, entsize):
    buf.extend(
        struct.pack(
            '<IIQQQQIIQQ',
            name,
            kind,
            flags,
            0,
            off,
            size,
            link,
            info,
            align,
            entsize,
        )
    )


def build_member_obj(def_name, call_name, pad_bytes):
    shstr = bytearray(b'\x00')
    names = {}
    for s in ('.text', '.rela.text', '.shstrtab', '.symtab', '.strtab'):
        names[s] = len(shstr)
        shstr.extend(s.encode('ascii') + b'\x00')

    # e8 00 00 00 00 c3 (call rel32; ret) or b8 3c 00 00 00 31 ff 0f 05 c3
    if call_name is not None:
        text = bytearray(b'\xe8\x00\x00\x00\x00\xc3' + b'\x90' * pad_bytes)
    else:
        text = bytearray(b'\xb8\x3c\x00\x00\x00\x31\xff\x0f\x05\xc3' + b'\x90' * pad_bytes)

    strtab = bytearray(b'\x00')
    def_ni = len(strtab)
    strtab.extend(def_name.encode('ascii') + b'\x00')
    call_ni = None
    if call_name is not None:
        call_ni = len(strtab)
        strtab.extend(call_name.encode('ascii') + b'\x00')

    symtab = bytearray(24)
    # sym 1: def_name (GLOBAL, FUNC, sec 1)
    symtab.extend(struct.pack('<IBBHQQ', def_ni, 18, 0, 1, 0, len(text)))
    if call_name is not None:
        # sym 2: call_name (GLOBAL, NOTYPE, SHN_UNDEF)
        symtab.extend(struct.pack('<IBBHQQ', call_ni, 16, 0, 0, 0, 0))

    rela_text = b''
    if call_name is not None:
        # R_X86_64_PLT32 (4) at offset 1 -> sym 2, addend -4
        rela_text = struct.pack('<QQq', 1, (2 << 32) | 4, -4)

    has_rela = len(rela_text) > 0
    shstr_idx = 3 if has_rela else 2
    symtab_idx = shstr_idx + 1
    strtab_idx = shstr_idx + 2
    shnum = strtab_idx + 1

    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
    while len(body) % 8:
        body.append(0)
    rela_off = len(body)
    body.extend(rela_text)
    shstr_off = len(body)
    body.extend(shstr)
    while len(body) % 8:
        body.append(0)
    symtab_off = len(body)
    body.extend(symtab)
    strtab_off = len(body)
    body.extend(strtab)
    while len(body) % 8:
        body.append(0)
    shoff = len(body)

    body[0:64] = struct.pack(
        '<16sHHIQQQIHHHHHH',
        b'\x7fELF\x02\x01\x01' + b'\x00' * 9,
        1,
        62,
        1,
        0,
        0,
        shoff,
        0,
        64,
        0,
        0,
        64,
        shnum,
        shstr_idx,
    )
    push_shdr(body, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    push_shdr(body, names['.text'], 1, 6, text_off, len(text), 0, 0, 16, 0)
    if has_rela:
        push_shdr(body, names['.rela.text'], 4, 0, rela_off, len(rela_text), symtab_idx, 1, 8, 24)
    push_shdr(body, names['.shstrtab'], 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, names['.symtab'], 2, 0, symtab_off, len(symtab), strtab_idx, 1, 8, 24)
    push_shdr(body, names['.strtab'], 3, 0, strtab_off, len(strtab), 0, 0, 1, 0)
    return bytes(body)


def ar_header(name, size):
    return (
        f'{name:<16}{"0":<12}{"0":<6}{"0":<6}{"100644":<8}{size:<10}`\n'.encode('ascii')
    )


def build_archive(members):
    # members: list of (member_name, sym_name, obj_bytes)
    sym_names = b''.join(sym.encode('ascii') + b'\x00' for _, sym, _ in members)
    symtab_size = 4 + 4 * len(members) + len(sym_names)
    symtab_padded = symtab_size + (symtab_size & 1)

    off = 8 + 60 + symtab_padded
    offsets = []
    for _, _, blob in members:
        offsets.append(off)
        off += 60 + len(blob) + (len(blob) & 1)

    symtab = bytearray()
    symtab.extend(struct.pack('>I', len(members)))
    for o in offsets:
        symtab.extend(struct.pack('>I', o))
    symtab.extend(sym_names)

    ar = bytearray(b'!<arch>\n')
    ar.extend(ar_header('/', len(symtab)))
    ar.extend(symtab)
    if len(symtab) & 1:
        ar.append(ord('\n'))
    for mname, _, blob in members:
        ar.extend(ar_header(f'{mname}/', len(blob)))
        ar.extend(blob)
        if len(blob) & 1:
            ar.append(ord('\n'))
    return bytes(ar)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bin', default=str(ROOT / 'target/ligature'))
    args = ap.parse_args()
    linker = pathlib.Path(args.bin)
    assert linker.exists(), f'missing linker binary: {linker}'
    assert shutil.which('strace'), 'strace is required'

    count = 64
    work = pathlib.Path(tempfile.mkdtemp(prefix='ar-span-', dir=str(ROOT / 'target')))
    try:
        main_o = work / 'main.o'
        lib_a = work / 'libchain.a'
        out = work / 'chain.elf'

        main_o.write_bytes(build_member_obj('_start', 'fn_0', 16))
        members = []
        for i in range(count):
            nxt = f'fn_{i + 1}' if i + 1 < count else None
            # ~12 KiB per member (> 8 KiB probe cap, <= 64 KiB single-read cap)
            blob = build_member_obj(f'fn_{i}', nxt, 12000)
            assert 10000 < len(blob) < 16384, len(blob)
            members.append((f'm{i}.o', f'fn_{i}', blob))
        lib_a.write_bytes(build_archive(members))

        cmd = [
            'strace',
            '-e',
            'trace=openat,pread64',
            str(linker),
            '-nostdlib',
            '--gc-sections',
            '--strip-all',
            '-o',
            str(out),
            str(main_o),
            str(lib_a),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, (res.returncode, res.stderr[-2000:])

        lib_fd = None
        lib_preads = 0
        for ln in res.stderr.splitlines():
            m = re.search(r'openat\([^,]+,\s*"([^"]+)".*?\)\s*=\s*(\d+)', ln)
            if m and m.group(1).endswith('libchain.a'):
                lib_fd = int(m.group(2))
                continue
            if lib_fd is not None:
                m = re.search(r'pread64\((\d+),', ln)
                if m and int(m.group(1)) == lib_fd:
                    lib_preads += 1

        ver = subprocess.run([str(linker), 'verify', str(out)], capture_output=True, text=True, timeout=60)
        assert ver.returncode == 0, ver.stderr

        print(f'archive-span-work: members={count} lib_preads={lib_preads}')
        assert lib_preads <= count + 12, (
            f'too many pread64 calls on archive ({lib_preads} for {count} 12 KiB members); '
            'expected 1 read per member using archive span'
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    main()

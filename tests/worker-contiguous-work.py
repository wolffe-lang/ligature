#!/usr/bin/env python3
"""Counted-syscall work test: parallel deferred debug worker must own contiguous
deferred atoms (including < 4 KiB atoms) instead of alternating seeks with main."""
import argparse
import os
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


def build_object(count):
    shstr = bytearray(b'\x00')
    names = {}
    for s in (
        '.text',
        '.data',
        '.debug_info',
        '.rela.text',
        '.rela.debug_info',
        '.shstrtab',
        '.symtab',
        '.strtab',
    ):
        names[s] = len(shstr)
        shstr.extend(s.encode('ascii') + b'\x00')

    # lea rax, [rip+disp32]; mov eax, 60; xor edi, edi; syscall; ret
    text = bytearray(b'\x48\x8d\x05\x00\x00\x00\x00\xb8\x3c\x00\x00\x00\x31\xff\x0f\x05\xc3' + b'\x90' * 15)
    data = bytearray(range(1, 17))
    rela_text = struct.pack('<QQq', 3, (2 << 32) | 2, -4)  # R_X86_64_PC32 -> target_a - 4

    strtab = bytearray(b'\x00')
    start_ni = len(strtab)
    strtab.extend(b'_start\x00')
    data_ni = len(strtab)
    strtab.extend(b'target_a\x00')

    symtab = bytearray(24)
    # sym 1: _start (GLOBAL, FUNC, sec 1)
    symtab.extend(struct.pack('<IBBHQQ', start_ni, 18, 0, 1, 0, len(text)))
    # sym 2: target_a (GLOBAL, OBJECT, sec 2)
    symtab.extend(struct.pack('<IBBHQQ', data_ni, 17, 0, 2, 0, 8))

    dbg_small = bytearray((i & 255) for i in range(2048))
    dbg_large = bytearray(((i * 3) & 255) for i in range(6144))

    rela_blobs = []
    for i in range(count):
        rb = bytearray()
        # R_X86_64_64 (1) -> sym 1 (_start) + i*4 at offset 0
        rb.extend(struct.pack('<QQq', 0, (1 << 32) | 1, i * 4))
        # R_X86_64_32 (10) -> sym 2 (target_a) + i at offset 8
        rb.extend(struct.pack('<QQq', 8, (2 << 32) | 10, i))
        rela_blobs.append(bytes(rb))

    # Sections:
    # 0=null, 1=.text, 2=.data, 3..3+count-1=.debug_info,
    # 3+count=.rela.text, 4+count..3+2*count=.rela.debug_info,
    # 4+2*count=.shstrtab, 5+2*count=.symtab, 6+2*count=.strtab
    shstr_idx = 4 + 2 * count
    symtab_idx = shstr_idx + 1
    strtab_idx = shstr_idx + 2
    shnum = strtab_idx + 1

    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
    data_off = len(body)
    body.extend(data)
    dbg_small_off = len(body)
    body.extend(dbg_small)
    dbg_large_off = len(body)
    body.extend(dbg_large)
    while len(body) % 8:
        body.append(0)
    rela_text_off = len(body)
    body.extend(rela_text)
    rela_offs = []
    for rb in rela_blobs:
        while len(body) % 8:
            body.append(0)
        rela_offs.append(len(body))
        body.extend(rb)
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

    # Fill ELF64 header
    ehdr = struct.pack(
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
    body[0:64] = ehdr

    push_shdr(body, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    push_shdr(body, names['.text'], 1, 6, text_off, len(text), 0, 0, 16, 0)
    push_shdr(body, names['.data'], 1, 3, data_off, len(data), 0, 0, 8, 0)
    for i in range(count):
        if i % 2 == 0:
            push_shdr(body, names['.debug_info'], 1, 0, dbg_small_off, len(dbg_small), 0, 0, 1, 0)
        else:
            push_shdr(body, names['.debug_info'], 1, 0, dbg_large_off, len(dbg_large), 0, 0, 1, 0)
    push_shdr(body, names['.rela.text'], 4, 0, rela_text_off, len(rela_text), symtab_idx, 1, 8, 24)
    for i in range(count):
        push_shdr(
            body,
            names['.rela.debug_info'],
            4,
            0,
            rela_offs[i],
            len(rela_blobs[i]),
            symtab_idx,
            3 + i,
            8,
            24,
        )
    push_shdr(body, names['.shstrtab'], 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, names['.symtab'], 2, 0, symtab_off, len(symtab), strtab_idx, 1, 8, 24)
    push_shdr(body, names['.strtab'], 3, 0, strtab_off, len(strtab), 0, 0, 1, 0)
    return bytes(body)


def parse_sections(blob):
    e_shoff, = struct.unpack_from('<Q', blob, 40)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from('<HHH', blob, 58)
    shdrs = []
    for i in range(e_shnum):
        shdrs.append(struct.unpack_from('<IIQQQQIIQQ', blob, e_shoff + i * e_shentsize))
    str_off, str_sz = shdrs[e_shstrndx][4], shdrs[e_shstrndx][5]
    shstr = blob[str_off:str_off + str_sz]
    out = {}
    for sh in shdrs:
        end = shstr.index(0, sh[0])
        out[shstr[sh[0]:end].decode('ascii')] = sh
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bin', default=str(ROOT / 'target/ligature'))
    args = ap.parse_args()
    linker = pathlib.Path(args.bin)
    assert linker.exists(), f'missing linker binary: {linker}'
    assert shutil.which('strace'), 'strace is required'

    count = 80
    work = pathlib.Path(tempfile.mkdtemp(prefix='worker-contig-', dir=str(ROOT / 'target')))
    try:
        obj = work / 'interleaved.o'
        out = work / 'interleaved.elf'
        obj.write_bytes(build_object(count))
        cmd = [
            'strace',
            '-f',
            '-e',
            'trace=lseek',
            str(linker),
            '-nostdlib',
            '--gc-sections',
            '-o',
            str(out),
            str(obj),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, (res.returncode, res.stderr[-2000:])
        lseeks = len(re.findall(r'\blseek\(', res.stderr))

        # Verify every interleaved 2 KiB and 6 KiB .debug_info atom was relocated accurately.
        blob = out.read_bytes()
        secs = parse_sections(blob)
        text_addr = secs['.text'][3]
        data_addr = secs['.data'][3]
        dbg_off, dbg_sz = secs['.debug_info'][4], secs['.debug_info'][5]
        want_sz = (count // 2) * (2048 + 6144)
        assert dbg_sz == want_sz, (dbg_sz, want_sz)
        cur = dbg_off
        for i in range(count):
            v64, v32 = struct.unpack_from('<QI', blob, cur)
            assert v64 == text_addr + i * 4, (i, hex(v64), hex(text_addr + i * 4))
            assert v32 == data_addr + i, (i, hex(v32), hex(data_addr + i))
            cur += 2048 if i % 2 == 0 else 6144

        ver = subprocess.run([str(linker), 'verify', str(out)], capture_output=True, text=True, timeout=60)
        assert ver.returncode == 0, ver.stderr

        print(f'worker-contiguous-work: lseeks={lseeks} atoms={count} dbg_bytes={dbg_sz}')
        assert lseeks <= 12, f'too many lseek syscalls ({lseeks}); worker fragmented small deferred atoms'
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    main()

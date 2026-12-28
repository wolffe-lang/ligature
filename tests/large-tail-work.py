#!/usr/bin/env python3
"""Counted-syscall work test: large ET_REL objects must coalesce end-of-file section
headers with trailing metadata and coalesce close (.debug_*, .rela.debug_*) pairs into
single pread64 calls."""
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


def build_large_object(dbg_count):
    shstr = bytearray(b'\x00')
    names = {}
    for s in (
        '.text',
        '.data',
        '.rodata.pad',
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
    # Unreferenced padding section (> 100 KiB) so total file exceeds 112 KiB (parse_object_large).
    pad = bytearray(114688)
    rela_text = struct.pack('<QQq', 3, (2 << 32) | 2, -4)

    strtab = bytearray(b'\x00')
    start_ni = len(strtab)
    strtab.extend(b'_start\x00')
    data_ni = len(strtab)
    strtab.extend(b'target_a\x00')

    symtab = bytearray(24)
    symtab.extend(struct.pack('<IBBHQQ', start_ni, 18, 0, 1, 0, len(text)))
    symtab.extend(struct.pack('<IBBHQQ', data_ni, 17, 0, 2, 0, 8))

    dbg_payload = bytearray((i & 255) for i in range(2048))
    rela_blobs = []
    for i in range(dbg_count):
        rb = bytearray()
        rb.extend(struct.pack('<QQq', 0, (1 << 32) | 1, i * 4))
        rb.extend(struct.pack('<QQq', 8, (2 << 32) | 10, i))
        rela_blobs.append(bytes(rb))

    # Sections:
    # 0=null, 1=.text, 2=.data, 3=.rodata.pad,
    # 4..4+dbg_count-1=.debug_info,
    # 4+dbg_count=.rela.text,
    # 5+dbg_count..4+2*dbg_count=.rela.debug_info,
    # 5+2*dbg_count=.shstrtab, 6+2*dbg_count=.symtab, 7+2*dbg_count=.strtab
    shstr_idx = 5 + 2 * dbg_count
    symtab_idx = shstr_idx + 1
    strtab_idx = shstr_idx + 2
    shnum = strtab_idx + 1

    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
    data_off = len(body)
    body.extend(data)
    pad_off = len(body)
    body.extend(pad)
    while len(body) % 8:
        body.append(0)
    rela_text_off = len(body)
    body.extend(rela_text)

    # Interleave each .debug_info with its .rela.debug_info (gap == 0..7 bytes).
    dbg_offs = []
    rela_offs = []
    for i in range(dbg_count):
        dbg_offs.append(len(body))
        body.extend(dbg_payload)
        while len(body) % 8:
            body.append(0)
        rela_offs.append(len(body))
        body.extend(rela_blobs[i])

    # Place .shstrtab, .symtab, .strtab contiguously right before the section header table.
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
    push_shdr(body, names['.data'], 1, 3, data_off, len(data), 0, 0, 8, 0)
    push_shdr(body, names['.rodata.pad'], 1, 2, pad_off, len(pad), 0, 0, 16, 0)
    for i in range(dbg_count):
        push_shdr(body, names['.debug_info'], 1, 0, dbg_offs[i], len(dbg_payload), 0, 0, 1, 0)
    push_shdr(body, names['.rela.text'], 4, 0, rela_text_off, len(rela_text), symtab_idx, 1, 8, 24)
    for i in range(dbg_count):
        push_shdr(
            body,
            names['.rela.debug_info'],
            4,
            0,
            rela_offs[i],
            len(rela_blobs[i]),
            symtab_idx,
            4 + i,
            8,
            24,
        )
    push_shdr(body, names['.shstrtab'], 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, names['.symtab'], 2, 0, symtab_off, len(symtab), strtab_idx, 1, 8, 24)
    push_shdr(body, names['.strtab'], 3, 0, strtab_off, len(strtab), 0, 0, 1, 0)
    assert len(body) > 131072, len(body)
    return bytes(body)


def parse_sections(blob):
    e_shoff, = struct.unpack_from('<Q', blob, 40)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from('<HHH', blob, 58)
    shdrs = [
        struct.unpack_from('<IIQQQQIIQQ', blob, e_shoff + i * e_shentsize)
        for i in range(e_shnum)
    ]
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

    dbg_count = 16
    work = pathlib.Path(tempfile.mkdtemp(prefix='large-tail-', dir=str(ROOT / 'target')))
    try:
        obj = work / 'big.o'
        out = work / 'big.elf'
        obj.write_bytes(build_large_object(dbg_count))

        cmd = [
            'strace',
            '-f',
            '-e',
            'trace=openat,pread64',
            str(linker),
            '-nostdlib',
            '--gc-sections',
            '-o',
            str(out),
            str(obj),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, (res.returncode, res.stderr[-2000:])

        obj_fd = None
        obj_preads = 0
        for ln in res.stderr.splitlines():
            m = re.search(r'openat\([^,]+,\s*"([^"]+)".*?\)\s*=\s*(\d+)', ln)
            if m and m.group(1).endswith('big.o'):
                obj_fd = int(m.group(2))
                continue
            if obj_fd is not None:
                m = re.search(r'pread64\((\d+),', ln)
                if m and int(m.group(1)) == obj_fd:
                    obj_preads += 1

        blob = out.read_bytes()
        secs = parse_sections(blob)
        text_addr = secs['.text'][3]
        data_addr = secs['.data'][3]
        dbg_off, dbg_sz = secs['.debug_info'][4], secs['.debug_info'][5]
        assert dbg_sz == dbg_count * 2048, (dbg_sz, dbg_count * 2048)
        for i in range(dbg_count):
            v64, v32 = struct.unpack_from('<QI', blob, dbg_off + i * 2048)
            assert v64 == text_addr + i * 4, (i, hex(v64), hex(text_addr + i * 4))
            assert v32 == data_addr + i, (i, hex(v32), hex(data_addr + i))

        ver = subprocess.run([str(linker), 'verify', str(out)], capture_output=True, text=True, timeout=60)
        assert ver.returncode == 0, ver.stderr

        print(f'large-tail-work: dbg_pairs={dbg_count} obj_preads={obj_preads}')
        assert obj_preads <= dbg_count + 6, (
            f'too many pread64 calls on large object ({obj_preads} for {dbg_count} close debug pairs); '
            'expected coalesced tail metadata and coalesced (debug, rela) reads'
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    main()

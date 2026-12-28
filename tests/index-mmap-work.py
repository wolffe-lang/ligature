#!/usr/bin/env python3
"""Counted-syscall work test: reading a large SysV archive symbol index (> 112 KiB) must stream
the symbol string table in <= 112 KiB chunks so temporary read/copy buffers stay below the
128 KiB anonymous mmap threshold and recycle through pooled chunks instead of triggering large
anonymous mmap/munmap faults."""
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


def build_main_obj(callee_name):
    shstr = b'\x00.text\x00.rela.text\x00.shstrtab\x00.symtab\x00.strtab\x00'
    text = bytearray(b'\xe8\x00\x00\x00\x00\xb8\x3c\x00\x00\x00\x31\xff\x0f\x05\xc3\x90')
    strtab = b'\x00_start\x00' + callee_name.encode('ascii') + b'\x00'
    symtab = bytearray(24)
    symtab.extend(struct.pack('<IBBHQQ', 1, 18, 0, 1, 0, len(text)))
    symtab.extend(struct.pack('<IBBHQQ', 8, 16, 0, 0, 0, 0))
    rela = struct.pack('<QQq', 1, (2 << 32) | 4, -4)

    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
    while len(body) % 8:
        body.append(0)
    rela_off = len(body)
    body.extend(rela)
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
        6,
        3,
    )
    push_shdr(body, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    push_shdr(body, 1, 1, 6, text_off, len(text), 0, 0, 16, 0)
    push_shdr(body, 7, 4, 0, rela_off, len(rela), 4, 1, 8, 24)
    push_shdr(body, 18, 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, 28, 2, 0, sym_off, len(symtab), 5, 1, 8, 24)
    push_shdr(body, 36, 3, 0, str_off, len(strtab), 0, 0, 1, 0)
    return bytes(body)


def build_member_obj(sym_names):
    shstr = b'\x00.text\x00.shstrtab\x00.symtab\x00.strtab\x00'
    text = bytearray(b'\xc3' + b'\x90' * 15)
    strtab = bytearray(b'\x00')
    symtab = bytearray(24)
    for nm in sym_names:
        ni = len(strtab)
        strtab.extend(nm.encode('ascii') + b'\x00')
        symtab.extend(struct.pack('<IBBHQQ', ni, 18, 0, 1, 0, len(text)))

    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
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
        5,
        2,
    )
    push_shdr(body, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    push_shdr(body, 1, 1, 6, text_off, len(text), 0, 0, 16, 0)
    push_shdr(body, 7, 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, 17, 2, 0, sym_off, len(symtab), 4, 1, 8, 24)
    push_shdr(body, 25, 3, 0, str_off, len(strtab), 0, 0, 1, 0)
    return bytes(body)


def ar_hdr(name, size):
    return f'{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{size:<10}`\n'.encode('ascii')


def build_large_index_archive():
    # ~320 KiB SysV symbol string table across 64 members (50 long symbols per member) so
    # index_size > 256 KiB and streaming <= 112 KiB avoids large anonymous mmap/munmap calls.
    members = []
    sym_entries = []
    for mi in range(64):
        syms = [
            f'archive_member_{mi:02d}_exported_symbol_padding_name_{si:03d}_zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz'
            for si in range(50)
        ]
        blob = build_member_obj(syms)
        members.append((f'm{mi:02d}.o/', blob))
        for s in syms:
            sym_entries.append((mi, s))

    str_blob = b''.join(s.encode('ascii') + b'\x00' for _, s in sym_entries)
    idx_size = 4 + 4 * len(sym_entries) + len(str_blob)
    idx_pad = idx_size % 2
    first_member_off = 8 + 60 + idx_size + idx_pad

    member_offs = []
    cur = first_member_off
    for _, blob in members:
        member_offs.append(cur)
        cur += 60 + len(blob) + (len(blob) % 2)

    idx_body = bytearray()
    idx_body.extend(struct.pack('>I', len(sym_entries)))
    for mi, _ in sym_entries:
        idx_body.extend(struct.pack('>I', member_offs[mi]))
    idx_body.extend(str_blob)
    assert len(idx_body) == idx_size
    assert len(str_blob) > 262144, len(str_blob)

    ar = bytearray(b'!<arch>\n')
    ar.extend(ar_hdr('/', idx_size))
    ar.extend(idx_body)
    if idx_pad:
        ar.append(10)
    for name, blob in members:
        ar.extend(ar_hdr(name, len(blob)))
        ar.extend(blob)
        if len(blob) % 2:
            ar.append(10)
    return bytes(ar), sym_entries[0][1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bin', default=str(ROOT / 'target/ligature'))
    args = ap.parse_args()
    linker = pathlib.Path(args.bin)
    assert linker.exists(), f'missing linker binary: {linker}'
    assert shutil.which('strace'), 'strace is required'

    work = pathlib.Path(tempfile.mkdtemp(prefix='index-mmap-', dir=str(ROOT / 'target')))
    try:
        ar_bytes, target_sym = build_large_index_archive()
        obj = work / 'main.o'
        lib = work / 'bigidx.a'
        out = work / 'out.elf'
        obj.write_bytes(build_main_obj(target_sym))
        lib.write_bytes(ar_bytes)

        cmd = [
            'strace',
            '-f',
            '-e',
            'trace=mmap',
            str(linker),
            '-nostdlib',
            '--gc-sections',
            '--strip-all',
            '-o',
            str(out),
            str(obj),
            str(lib),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, (res.returncode, res.stderr[-2000:])

        big_anon_mmaps = 0
        sizes = []
        for ln in res.stderr.splitlines():
            m = re.search(r'mmap\(NULL,\s*(\d+),\s*PROT_READ\|PROT_WRITE,\s*MAP_PRIVATE\|MAP_ANONYMOUS,\s*-1,\s*0\)', ln)
            if m:
                sz = int(m.group(1))
                if 262144 <= sz <= 1048576:
                    big_anon_mmaps += 1
                    sizes.append(sz)

        ver = subprocess.run([str(linker), 'verify', str(out)], capture_output=True, text=True, timeout=60)
        assert ver.returncode == 0, ver.stderr

        print(f'index-mmap-work: big_anon_mmaps={big_anon_mmaps} sizes={sizes}')
        assert big_anon_mmaps == 0, (
            f'large anonymous mmaps during archive index streaming ({big_anon_mmaps}: {sizes}); '
            'expected library_load to stream symbol strings in <= 112 KiB chunks'
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    main()

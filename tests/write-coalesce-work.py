#!/usr/bin/env python3
"""Counted-syscall work test: small-member archives must coalesce adjacent member reads via a
bounded sliding window, and contiguous medium deferred `.debug_*` atoms (32-112 KiB) must stage
into full 112 KiB output writes instead of issuing one write() per atom."""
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


def build_member(idx, count):
    shstr = bytearray(b'\x00')
    names = {}
    for s in ('.text', '.rodata.pad', '.rela.text', '.shstrtab', '.symtab', '.strtab'):
        names[s] = len(shstr)
        shstr.extend(s.encode('ascii') + b'\x00')

    # call rel32 (or ret for last member)
    if idx + 1 < count:
        text = bytearray(b'\xe8\x00\x00\x00\x00\xc3' + b'\x90' * 10)
    else:
        text = bytearray(b'\xc3' + b'\x90' * 15)
    # Pad member to ~4 KiB total so 7-8 adjacent members fit in one 32 KiB archive window.
    rodata = bytearray((idx + i) & 255 for i in range(3200))

    strtab = bytearray(b'\x00')
    def_ni = len(strtab)
    strtab.extend(f'f_{idx:02d}\x00'.encode('ascii'))
    ref_ni = 0
    if idx + 1 < count:
        ref_ni = len(strtab)
        strtab.extend(f'f_{idx + 1:02d}\x00'.encode('ascii'))

    symtab = bytearray(24)
    # local section sym for .text
    symtab.extend(struct.pack('<IBBHQQ', 0, 3, 0, 1, 0, 0))
    # global def f_XX
    symtab.extend(struct.pack('<IBBHQQ', def_ni, 18, 0, 1, 0, len(text)))
    rela = bytearray()
    if idx + 1 < count:
        # global undef f_{idx+1} (sym index 3)
        symtab.extend(struct.pack('<IBBHQQ', ref_ni, 16, 0, 0, 0, 0))
        rela.extend(struct.pack('<QQq', 1, (3 << 32) | 4, -4))

    has_rela = len(rela) > 0
    # Sections: 0=null, 1=.text, 2=.rodata.pad, [3=.rela.text], shstr, symtab, strtab
    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
    ro_off = len(body)
    body.extend(rodata)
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

    shstr_idx = 4 if has_rela else 3
    sym_idx = shstr_idx + 1
    str_idx = shstr_idx + 2
    shnum = str_idx + 1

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
    push_shdr(body, names['.rodata.pad'], 1, 2, ro_off, len(rodata), 0, 0, 8, 0)
    if has_rela:
        push_shdr(body, names['.rela.text'], 4, 0, rela_off, len(rela), sym_idx, 1, 8, 24)
    push_shdr(body, names['.shstrtab'], 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, names['.symtab'], 2, 0, sym_off, len(symtab), str_idx, 2, 8, 24)
    push_shdr(body, names['.strtab'], 3, 0, str_off, len(strtab), 0, 0, 1, 0)
    return bytes(body)


def build_archive(count):
    members = [(f'm{i:02d}.o', build_member(i, count)) for i in range(count)]
    sym_names = [f'f_{i:02d}'.encode('ascii') for i in range(count)]
    sym_strings = b''.join(nm + b'\x00' for nm in sym_names)
    sym_payload_len = 4 + 4 * count + len(sym_strings)
    sym_padded = sym_payload_len + (sym_payload_len & 1)

    first_member_off = 8 + 60 + sym_padded
    offsets = []
    cur = first_member_off
    for _, blob in members:
        offsets.append(cur)
        cur += 60 + len(blob) + (len(blob) & 1)

    sym_payload = bytearray()
    sym_payload.extend(struct.pack('>I', count))
    for off in offsets:
        sym_payload.extend(struct.pack('>I', off))
    sym_payload.extend(sym_strings)
    assert len(sym_payload) == sym_payload_len

    def ar_hdr(name, size):
        s = f'{name:<16}{0:<12}{0:<6}{0:<6}{0o100644:<8o}{size:<10}`\n'
        raw = s.encode('ascii')
        assert len(raw) == 60
        return raw

    out = bytearray(b'!<arch>\n')
    out.extend(ar_hdr('/', sym_payload_len))
    out.extend(sym_payload)
    if sym_payload_len & 1:
        out.append(0x0A)
    for name, blob in members:
        out.extend(ar_hdr(name + '/', len(blob)))
        out.extend(blob)
        if len(blob) & 1:
            out.append(0x0A)
    return bytes(out)


def build_main_with_debug(dbg_count, dbg_size):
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

    # call f_00; lea rax, [rip+target_a]; mov eax, 60; xor edi, edi; syscall; ret
    text = bytearray(
        b'\xe8\x00\x00\x00\x00\x48\x8d\x05\x00\x00\x00\x00\xb8\x3c\x00\x00\x00\x31\xff\x0f\x05\xc3'
        + b'\x90' * 10
    )
    data = bytearray(range(1, 17))
    rela_text = bytearray()
    rela_text.extend(struct.pack('<QQq', 1, (3 << 32) | 4, -4))
    rela_text.extend(struct.pack('<QQq', 8, (2 << 32) | 2, -4))

    strtab = bytearray(b'\x00')
    start_ni = len(strtab)
    strtab.extend(b'_start\x00')
    data_ni = len(strtab)
    strtab.extend(b'target_a\x00')
    f0_ni = len(strtab)
    strtab.extend(b'f_00\x00')

    symtab = bytearray(24)
    symtab.extend(struct.pack('<IBBHQQ', start_ni, 18, 0, 1, 0, len(text)))
    symtab.extend(struct.pack('<IBBHQQ', data_ni, 17, 0, 2, 0, 8))
    symtab.extend(struct.pack('<IBBHQQ', f0_ni, 16, 0, 0, 0, 0))

    dbg_payload = bytearray((i & 255) for i in range(dbg_size))
    rela_blobs = []
    for i in range(dbg_count):
        rb = bytearray()
        rb.extend(struct.pack('<QQq', 0, (1 << 32) | 1, i * 4))
        rb.extend(struct.pack('<QQq', 8, (2 << 32) | 10, i))
        rela_blobs.append(bytes(rb))

    # Sections:
    # 0=null, 1=.text, 2=.data,
    # 3..3+dbg_count-1=.debug_info,
    # 3+dbg_count=.rela.text,
    # 4+dbg_count..3+2*dbg_count=.rela.debug_info,
    # 4+2*dbg_count=.shstrtab, 5+2*dbg_count=.symtab, 6+2*dbg_count=.strtab
    shstr_idx = 4 + 2 * dbg_count
    symtab_idx = shstr_idx + 1
    strtab_idx = shstr_idx + 2
    shnum = strtab_idx + 1

    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
    data_off = len(body)
    body.extend(data)
    while len(body) % 8:
        body.append(0)
    rela_text_off = len(body)
    body.extend(rela_text)

    dbg_offs = []
    rela_offs = []
    for i in range(dbg_count):
        dbg_offs.append(len(body))
        body.extend(dbg_payload)
        while len(body) % 8:
            body.append(0)
        rela_offs.append(len(body))
        body.extend(rela_blobs[i])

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
    for i in range(dbg_count):
        push_shdr(body, names['.debug_info'], 1, 0, dbg_offs[i], dbg_size, 0, 0, 1, 0)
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

    ar_members = 48
    dbg_count = 16
    dbg_size = 40960  # 40 KiB > 32 KiB old direct_cap, < 112 KiB staging cap
    work = pathlib.Path(tempfile.mkdtemp(prefix='write-coalesce-', dir=str(ROOT / 'target')))
    try:
        main_obj = work / 'main.o'
        lib = work / 'libsmall.a'
        out = work / 'out.elf'
        main_obj.write_bytes(build_main_with_debug(dbg_count, dbg_size))
        lib.write_bytes(build_archive(ar_members))

        cmd = [
            'strace',
            '-f',
            '-e',
            'trace=openat,close,pread64,write',
            str(linker),
            '-nostdlib',
            '--gc-sections',
            '-o',
            str(out),
            str(main_obj),
            str(lib),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, (res.returncode, res.stderr[-2000:])

        fd_kind = {}
        ar_preads = 0
        tmp_writes = 0
        for ln in res.stderr.splitlines():
            m = re.search(r'openat\([^,]+,\s*"([^"]+)".*?\)\s*=\s*(\d+)', ln)
            if m:
                path, fd = m.group(1), int(m.group(2))
                if path.endswith('libsmall.a'):
                    fd_kind[fd] = 'ar'
                elif path.endswith('.ligature.tmp'):
                    fd_kind[fd] = 'tmp'
                else:
                    fd_kind.pop(fd, None)
                continue
            m = re.search(r'close\((\d+)\)\s*=\s*0', ln)
            if m:
                fd_kind.pop(int(m.group(1)), None)
                continue
            m = re.search(r'pread64\((\d+),', ln)
            if m and fd_kind.get(int(m.group(1))) == 'ar':
                ar_preads += 1
                continue
            m = re.search(r'write\((\d+),', ln)
            if m and fd_kind.get(int(m.group(1))) == 'tmp':
                tmp_writes += 1

        blob = out.read_bytes()
        secs = parse_sections(blob)
        text_addr = secs['.text'][3]
        data_addr = secs['.data'][3]
        dbg_off, dbg_sz = secs['.debug_info'][4], secs['.debug_info'][5]
        assert dbg_sz == dbg_count * dbg_size, (dbg_sz, dbg_count * dbg_size)
        for i in range(dbg_count):
            v64, v32 = struct.unpack_from('<QI', blob, dbg_off + i * dbg_size)
            assert v64 == text_addr + i * 4, (i, hex(v64), hex(text_addr + i * 4))
            assert v32 == data_addr + i, (i, hex(v32), hex(data_addr + i))

        ver = subprocess.run([str(linker), 'verify', str(out)], capture_output=True, text=True, timeout=60)
        assert ver.returncode == 0, ver.stderr

        print(f'write-coalesce-work: ar_members={ar_members} ar_preads={ar_preads} tmp_writes={tmp_writes}')
        assert ar_preads <= 22, (
            f'too many pread64 calls on small-member archive ({ar_preads} for {ar_members} 4-KiB members); '
            'expected sliding-window archive read coalescing'
        )
        assert tmp_writes <= 12, (
            f'too many write() calls on contiguous 40-KiB debug output ({tmp_writes} for {dbg_count} atoms); '
            'expected full 112-KiB staging instead of per-atom direct writes'
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    main()

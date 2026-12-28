#!/usr/bin/env python3
"""Counted-syscall work test:
1. Validating member headers of a >1 MiB archive must walk 60-byte headers without reading
   unused member bodies, while still refusing a corrupted unused member header.
2. Single-threaded (--strip-all) output emission must stage contiguous 8 KiB sections into
   112 KiB writes instead of issuing one write() per section."""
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


def build_obj(def_name, call_name, text_pad, extra_text_secs=0, sec_pad=8192):
    shstr = bytearray(b'\x00')
    names = {}
    sec_names = ['.text']
    for i in range(extra_text_secs):
        sec_names.append(f'.text.part{i:02d}')
    if call_name is not None or extra_text_secs > 0:
        sec_names.append('.rela.text')
    for i in range(extra_text_secs):
        sec_names.append(f'.rela.text.part{i:02d}')
    sec_names.extend(['.shstrtab', '.symtab', '.strtab'])
    for s in sec_names:
        names[s] = len(shstr)
        shstr.extend(s.encode('ascii') + b'\x00')

    # Main .text calls call_name (if any) and every extra part so --gc-sections keeps them live.
    text = bytearray()
    rela_entries = []
    if call_name is not None:
        text.extend(b'\xe8\x00\x00\x00\x00')
    for i in range(extra_text_secs):
        text.extend(b'\xe8\x00\x00\x00\x00')
    text.extend(b'\xb8\x3c\x00\x00\x00\x31\xff\x0f\x05\xc3')
    text.extend(b'\x90' * text_pad)

    strtab = bytearray(b'\x00')
    def_ni = len(strtab)
    strtab.extend(def_name.encode('ascii') + b'\x00')
    call_ni = None
    if call_name is not None:
        call_ni = len(strtab)
        strtab.extend(call_name.encode('ascii') + b'\x00')
    part_nis = []
    for i in range(extra_text_secs):
        part_nis.append(len(strtab))
        strtab.extend(f'part_fn_{i:02d}\x00'.encode('ascii'))

    symtab = bytearray(24)
    # sym 1: def_name
    symtab.extend(struct.pack('<IBBHQQ', def_ni, 18, 0, 1, 0, len(text)))
    next_sym = 2
    cur_off = 0
    call_sym_idx = 1
    if call_name is not None:
        symtab.extend(struct.pack('<IBBHQQ', call_ni, 16, 0, 0, 0, 0))
        rela_entries.append((cur_off + 1, next_sym, 4, -4))
        call_sym_idx = next_sym
        cur_off += 5
        next_sym += 1
    for i in range(extra_text_secs):
        symtab.extend(struct.pack('<IBBHQQ', part_nis[i], 18, 0, 2 + i, 0, sec_pad))
        rela_entries.append((cur_off + 1, next_sym, 4, -4))
        cur_off += 5
        next_sym += 1

    rela_text = bytearray()
    for roff, sym_i, rtype, radd in rela_entries:
        rela_text.extend(struct.pack('<QQq', roff, (sym_i << 32) | rtype, radd))
    part_rela = struct.pack('<QQq', 1, (call_sym_idx << 32) | 4, -4)

    has_rela = len(rela_text) > 0
    shstr_idx = 2 + extra_text_secs + (1 if has_rela else 0) + extra_text_secs
    symtab_idx = shstr_idx + 1
    strtab_idx = shstr_idx + 2
    shnum = strtab_idx + 1

    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
    part_offs = []
    part_payload = b'\xe8\x00\x00\x00\x00\xc3' + b'\x90' * (sec_pad - 6)
    for _ in range(extra_text_secs):
        while len(body) % 16:
            body.append(0)
        part_offs.append(len(body))
        body.extend(part_payload)
    while len(body) % 8:
        body.append(0)
    rela_off = len(body)
    body.extend(rela_text)
    part_rela_offs = []
    for _ in range(extra_text_secs):
        part_rela_offs.append(len(body))
        body.extend(part_rela)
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
    for i in range(extra_text_secs):
        push_shdr(body, names[f'.text.part{i:02d}'], 1, 6, part_offs[i], sec_pad, 0, 0, 16, 0)
    if has_rela:
        push_shdr(body, names['.rela.text'], 4, 0, rela_off, len(rela_text), symtab_idx, 1, 8, 24)
    for i in range(extra_text_secs):
        push_shdr(
            body,
            names[f'.rela.text.part{i:02d}'],
            4,
            0,
            part_rela_offs[i],
            len(part_rela),
            symtab_idx,
            2 + i,
            8,
            24,
        )
    push_shdr(body, names['.shstrtab'], 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, names['.symtab'], 2, 0, symtab_off, len(symtab), strtab_idx, 1, 8, 24)
    push_shdr(body, names['.strtab'], 3, 0, strtab_off, len(strtab), 0, 0, 1, 0)
    return bytes(body)


def ar_header(name, size):
    return f'{name:<16}{"0":<12}{"0":<6}{"0":<6}{"100644":<8}{size:<10}`\n'.encode('ascii')


def build_archive(members):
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
    return bytes(ar), offsets


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bin', default=str(ROOT / 'target/ligature'))
    args = ap.parse_args()
    linker = pathlib.Path(args.bin)
    assert linker.exists(), f'missing linker binary: {linker}'
    assert shutil.which('strace'), 'strace is required'

    work = pathlib.Path(tempfile.mkdtemp(prefix='ar-hdr-bytes-', dir=str(ROOT / 'target')))
    try:
        main_o = work / 'main.o'
        lib_a = work / 'libbig.a'
        bad_a = work / 'libbig-bad.a'
        out = work / 'out.elf'

        # Main object with 24 live 8 KiB .text parts (~192 KiB output) calling only used_fn.
        main_o.write_bytes(build_obj('_start', 'used_fn', 64, extra_text_secs=24, sec_pad=8192))

        # >1 MiB archive: 1 used 20 KiB member + 60 unused 24 KiB members (~1.46 MiB total).
        members = [('used.o', 'used_fn', build_obj('used_fn', None, 20000))]
        unused_blob = build_obj('unused_0', None, 24000)
        for i in range(60):
            members.append((f'u{i:02d}.o', f'unused_{i}', build_obj(f'unused_{i}', None, 24000) if i == 0 else unused_blob))
        ar_bytes, offsets = build_archive(members)
        assert len(ar_bytes) > 1048576, len(ar_bytes)
        lib_a.write_bytes(ar_bytes)

        # Mutate the last unused member's header trailer to verify full validation remains active.
        bad_bytes = bytearray(ar_bytes)
        assert bad_bytes[offsets[-1] + 58] == ord('`')
        bad_bytes[offsets[-1] + 58] = ord('?')
        bad_a.write_bytes(bad_bytes)

        bad_res = subprocess.run(
            [str(linker), '-nostdlib', '--gc-sections', '--strip-all', '-o', str(out), str(main_o), str(bad_a)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert bad_res.returncode != 0 and 'invalid ar member trailer' in bad_res.stderr, (
            bad_res.returncode,
            bad_res.stderr,
        )

        cmd = [
            'strace',
            '-e',
            'trace=openat,close,pread64,write',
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

        fd_kind = {}
        ar_bytes_read = 0
        out_writes = 0
        for ln in res.stderr.splitlines():
            m = re.search(r'openat\([^,]+,\s*"([^"]+)".*?\)\s*=\s*(\d+)', ln)
            if m:
                path, fd = m.group(1), int(m.group(2))
                if path.endswith('libbig.a'):
                    fd_kind[fd] = 'ar'
                elif path.endswith('out.elf'):
                    fd_kind[fd] = 'out'
                else:
                    fd_kind.pop(fd, None)
                continue
            m = re.search(r'close\((\d+)\)\s*=\s*0', ln)
            if m:
                fd_kind.pop(int(m.group(1)), None)
                continue
            m = re.search(r'pread64\((\d+),.*?=\s*(\d+)', ln)
            if m and fd_kind.get(int(m.group(1))) == 'ar':
                ar_bytes_read += int(m.group(2))
                continue
            m = re.search(r'write\((\d+),.*?=\s*(\d+)', ln)
            if m and fd_kind.get(int(m.group(1))) == 'out':
                out_writes += 1

        ver = subprocess.run([str(linker), 'verify', str(out)], capture_output=True, text=True, timeout=60)
        assert ver.returncode == 0, ver.stderr

        print(f'archive-header-bytes-work: ar_size={len(ar_bytes)} ar_bytes_read={ar_bytes_read} out_writes={out_writes}')
        assert ar_bytes_read <= 98304, (
            f'read too many bytes from >1 MiB archive ({ar_bytes_read} of {len(ar_bytes)}); '
            'expected 60-byte header walk without reading unused member bodies'
        )
        assert out_writes <= 6, (
            f'too many write() calls on --strip-all output ({out_writes} for ~220 KiB); '
            'expected 112 KiB staging instead of per-section direct writes'
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    main()

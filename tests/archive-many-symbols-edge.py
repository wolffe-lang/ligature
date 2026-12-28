#!/usr/bin/env python3
"""Edge test: archive symbol index past the 28,672-entry (112 KiB) offset chunk boundary.

Exercises resolve.library_load's multi-chunk offset and string streaming with 30,000 archive
symbols:
1. Pulling and executing a symbol whose sole index entry sits past 28,672 (index 29,999).
2. Refusing a corrupt interior offset at index 29,999 (past 28,672) with the exact base message.
3. Refusing truncated strings past 28,672 ahead of a later bad offset with exact error order.
"""
import argparse
import pathlib
import struct
import subprocess
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent


def push_shdr(buf, name, kind, flags, off, size, link, info, align, entsize):
    buf.extend(struct.pack('<IIQQQQIIQQ', name, kind, flags, 0, off, size, link, info, align, entsize))


def build_ret_obj(sym_name):
    shstr = b'\x00.text\x00.shstrtab\x00.symtab\x00.strtab\x00'
    nm_text = 1
    nm_shstr = 7
    nm_sym = 17
    nm_str = 25
    text = b'\x31\xc0\xc3' + b'\x90' * 5  # xor eax, eax; ret
    strtab = b'\x00' + sym_name.encode('ascii') + b'\x00'
    symtab = bytearray(24)
    symtab.extend(struct.pack('<IBBHQQ', 1, 18, 0, 1, 0, len(text)))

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
        1, 62, 1, 0, 0, shoff, 0, 64, 0, 0, 64, 5, 2,
    )
    push_shdr(body, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    push_shdr(body, nm_text, 1, 6, text_off, len(text), 0, 0, 16, 0)
    push_shdr(body, nm_shstr, 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, nm_sym, 2, 0, sym_off, len(symtab), 4, 1, 8, 24)
    push_shdr(body, nm_str, 3, 0, str_off, len(strtab), 0, 0, 1, 0)
    return bytes(body)


def build_entry_obj(callee_name):
    shstr = b'\x00.text\x00.rela.text\x00.shstrtab\x00.symtab\x00.strtab\x00'
    nm_text = 1
    nm_rtext = 7
    nm_shstr = 18
    nm_sym = 28
    nm_str = 36
    # call rel32; xor edi, edi; mov eax, 60; syscall
    text = b'\xe8\x00\x00\x00\x00\x31\xff\xb8\x3c\x00\x00\x00\x0f\x05\xc3\x90'
    strtab = bytearray(b'\x00')
    s_start = len(strtab)
    strtab.extend(b'_start\x00')
    s_callee = len(strtab)
    strtab.extend(callee_name.encode('ascii') + b'\x00')

    symtab = bytearray(24)
    symtab.extend(struct.pack('<IBBHQQ', s_start, 18, 0, 1, 0, len(text)))
    symtab.extend(struct.pack('<IBBHQQ', s_callee, 16, 0, 0, 0, 0))
    rela = struct.pack('<QQq', 1, (2 << 32) | 4, -4)

    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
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
        1, 62, 1, 0, 0, shoff, 0, 64, 0, 0, 64, 6, 3,
    )
    push_shdr(body, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    push_shdr(body, nm_text, 1, 6, text_off, len(text), 0, 0, 16, 0)
    push_shdr(body, nm_rtext, 4, 0, rela_off, len(rela), 4, 1, 8, 24)
    push_shdr(body, nm_shstr, 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, nm_sym, 2, 0, sym_off, len(symtab), 5, 1, 8, 24)
    push_shdr(body, nm_str, 3, 0, str_off, len(strtab), 0, 0, 1, 0)
    return bytes(body)


def ar_hdr(name, size):
    return f'{name:<16}0           0     0     100644  {size:<10}`\n'.encode('ascii')


def build_many_symbol_archive(total_syms, target_sym, bad_last_off=False, truncate_strings_at=None):
    assert total_syms > 28672, total_syms
    m0 = build_ret_obj('filler_sym')
    m1 = build_ret_obj(target_sym)

    names = [f's{i:05d}'.encode('ascii') for i in range(total_syms - 1)]
    names.append(target_sym.encode('ascii'))
    if truncate_strings_at is not None:
        strings = b'\x00'.join(names[:truncate_strings_at]) + b'\x00'
    else:
        strings = b'\x00'.join(names) + b'\x00'

    idx_size = 4 + total_syms * 4 + len(strings)
    idx_padded = idx_size + (idx_size & 1)
    m0_off = 8 + 60 + idx_padded
    m0_padded = len(m0) + (len(m0) & 1)
    m1_off = m0_off + 60 + m0_padded

    offs = [m0_off] * (total_syms - 1)
    offs.append(m1_off + 4 if bad_last_off else m1_off)

    idx = bytearray(struct.pack('>I', total_syms))
    idx.extend(struct.pack(f'>{total_syms}I', *offs))
    idx.extend(strings)

    out = bytearray(b'!<arch>\n')
    out.extend(ar_hdr('/', len(idx)))
    out.extend(idx)
    if len(idx) & 1:
        out.append(10)
    out.extend(ar_hdr('m0.o/', len(m0)))
    out.extend(m0)
    if len(m0) & 1:
        out.append(10)
    out.extend(ar_hdr('m1.o/', len(m1)))
    out.extend(m1)
    if len(m1) & 1:
        out.append(10)
    return bytes(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bin', default=str(ROOT / 'target/ligature'))
    args = ap.parse_args()
    linker = pathlib.Path(args.bin)
    assert linker.exists(), f'missing linker binary: {linker}'

    target_sym = 'sym_past_28672'
    total_syms = 30000

    with tempfile.TemporaryDirectory(prefix='ar-many-edge-', dir=str(ROOT / 'target')) as td:
        work = pathlib.Path(td)
        entry = work / 'main.o'
        good_ar = work / 'many.a'
        bad_off_ar = work / 'bad_off.a'
        bad_str_ar = work / 'bad_str.a'
        out = work / 'prog'

        entry.write_bytes(build_entry_obj(target_sym))
        good_ar.write_bytes(build_many_symbol_archive(total_syms, target_sym))
        bad_off_ar.write_bytes(build_many_symbol_archive(total_syms, target_sym, bad_last_off=True))
        bad_str_ar.write_bytes(
            build_many_symbol_archive(
                total_syms,
                target_sym,
                bad_last_off=True,
                truncate_strings_at=29500,
            )
        )

        # 1. Resolve, link, verify, and execute symbol at index 29,999 (past 28,672 chunk edge).
        for flags in ([], ['--gc-sections', '--strip-all']):
            if out.exists():
                out.unlink()
            res = subprocess.run(
                [str(linker), '-nostdlib', *flags, '-o', str(out), str(entry), str(good_ar)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert res.returncode == 0, (flags, res.returncode, res.stderr)
            ver = subprocess.run([str(linker), 'verify', str(out)], capture_output=True, text=True, timeout=60)
            assert ver.returncode == 0, ver.stderr
            run = subprocess.run([str(out)], timeout=30)
            assert run.returncode == 0, (flags, run.returncode)

        # 2. Corrupt offset at index 29,999 (past 28,672) must be refused and leave sentinel intact.
        sentinel = b'SENTINEL'
        out.write_bytes(sentinel)
        res = subprocess.run(
            [str(linker), '-nostdlib', '--gc-sections', '-o', str(out), str(entry), str(bad_off_ar)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert res.returncode == 1, (res.returncode, res.stderr)
        assert res.stderr.strip() == 'ligature: archive index target is not a member', repr(res.stderr)
        assert out.read_bytes() == sentinel

        # 3. Truncated string table at index 29,500 (past 28,672) before bad offset at 29,999
        #    must report string offset outside ELF table.
        res = subprocess.run(
            [str(linker), '-nostdlib', '--gc-sections', '-o', str(out), str(entry), str(bad_str_ar)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert res.returncode == 1, (res.returncode, res.stderr)
        assert res.stderr.strip() == 'ligature: string offset outside ELF table', repr(res.stderr)
        assert out.read_bytes() == sentinel

    print(f'archive-many-symbols-edge: {total_syms} archive symbols (>28,672 chunk edge) passed; 0 SKIP')


if __name__ == '__main__':
    main()

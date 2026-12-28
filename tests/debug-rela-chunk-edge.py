#!/usr/bin/env python3
"""Edge test: deferred debug relocation tables past the 20,480-entry (480 KiB) chunk boundary.

Exercises both relocate.patch_deferred_atom (main thread) and relocate.patch_deferred_direct
(parallel deferred worker) past the 20,480-entry chunk limit:
1. Single .debug_info with 22,000 relocations (528 KiB RELA): verifies every patched slot
   including 20,479, 20,480, 20,481, and 21,999.
2. Four .debug_info sections with 22,000 relocations each (triggers parallel worker + main
   thread): verifies every patched slot across all 88,000 entries.
3. Unsupported relocation kind at entry 21,000 (past 20,480): verifies exact refusal and
   untouched output sentinel.
"""
import argparse
import pathlib
import struct
import subprocess
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent


def push_shdr(buf, name, kind, flags, off, size, link, info, align, entsize):
    buf.extend(struct.pack('<IIQQQQIIQQ', name, kind, flags, 0, off, size, link, info, align, entsize))


def build_large_debug_obj(sec_count, relocs_per_sec, bad_at=None):
    assert relocs_per_sec > 20480, relocs_per_sec
    shstr = bytearray(b'\x00')
    nms = {}
    for s in (
        '.text',
        '.rela.text',
        '.data',
        '.debug_info',
        '.rela.debug_info',
        '.shstrtab',
        '.symtab',
        '.strtab',
    ):
        nms[s] = len(shstr)
        shstr.extend(s.encode('ascii') + b'\x00')

    # lea d_sym(%rip), %rax; xor edi, edi; mov eax, 60; syscall
    text = bytes([72, 141, 5, 0, 0, 0, 0, 49, 255, 184, 60, 0, 0, 0, 15, 5])
    data = struct.pack('<Q', 0x1122334455667788)
    rtext = struct.pack('<QQq', 3, (2 << 32) | 2, -4)

    strtab = b'\x00_start\x00d_sym\x00'
    symtab = bytearray(24)
    symtab.extend(struct.pack('<IBBHQQ', 1, 18, 0, 1, 0, len(text)))
    symtab.extend(struct.pack('<IBBHQQ', 8, 17, 0, 3, 0, len(data)))

    dbg_size = relocs_per_sec * 8
    dbg_zeros = bytes(dbg_size)

    # Build one reusable 22,000-entry RELA blob in pure struct.pack chunks.
    rela_template = bytearray(relocs_per_sec * 24)
    pack_into = struct.Struct('<QQq').pack_into
    info64 = (1 << 32) | 1   # sym 1 (_start), R_X86_64_64
    info32 = (2 << 32) | 10  # sym 2 (d_sym), R_X86_64_32
    for k in range(relocs_per_sec):
        pack_into(rela_template, k * 24, k * 8, info64 if (k & 1) == 0 else info32, k)
    if bad_at is not None:
        pack_into(rela_template, bad_at * 24, bad_at * 8, (1 << 32) | 0, 0)

    # Sections:
    # 0=null, 1=.text, 2=.rela.text, 3=.data,
    # 4..4+2*sec_count-1: (.debug_info, .rela.debug_info) pairs,
    # shstr_idx, sym_idx, str_idx
    shstr_idx = 4 + 2 * sec_count
    sym_idx = shstr_idx + 1
    str_idx = shstr_idx + 2
    shnum = str_idx + 1

    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
    data_off = len(body)
    body.extend(data)
    rtext_off = len(body)
    body.extend(rtext)

    dbg_offs = []
    rela_offs = []
    for _ in range(sec_count):
        dbg_offs.append(len(body))
        body.extend(dbg_zeros)
        rela_offs.append(len(body))
        body.extend(rela_template)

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
    for i in range(sec_count):
        dsi = 4 + 2 * i
        push_shdr(body, nms['.debug_info'], 1, 0, dbg_offs[i], dbg_size, 0, 0, 1, 0)
        push_shdr(body, nms['.rela.debug_info'], 4, 0, rela_offs[i], len(rela_template), sym_idx, dsi, 8, 24)
    push_shdr(body, nms['.shstrtab'], 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, nms['.symtab'], 2, 0, sym_off, len(symtab), str_idx, 1, 8, 24)
    push_shdr(body, nms['.strtab'], 3, 0, str_off, len(strtab), 0, 0, 1, 0)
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


def verify_debug_slots(out_path, sec_count, relocs_per_sec):
    blob = out_path.read_bytes()
    secs = parse_sections(blob)
    text_addr = secs['.text'][3]
    data_addr = secs['.data'][3]
    dbg_off, dbg_sz = secs['.debug_info'][4], secs['.debug_info'][5]
    assert dbg_sz == sec_count * relocs_per_sec * 8, (dbg_sz, sec_count * relocs_per_sec * 8)

    # Compare entire section against expected packed values in one fast check.
    expected_one = bytearray(relocs_per_sec * 8)
    pack_q = struct.Struct('<Q').pack_into
    for k in range(relocs_per_sec):
        val = (text_addr + k) if (k & 1) == 0 else ((data_addr + k) & 0xFFFFFFFF)
        pack_q(expected_one, k * 8, val)
    expected_all = bytes(expected_one) * sec_count
    actual = blob[dbg_off:dbg_off + dbg_sz]
    if actual != expected_all:
        # Pinpoint the exact first differing slot for clear diagnostics.
        for s_idx in range(sec_count):
            base = s_idx * relocs_per_sec * 8
            for k in range(relocs_per_sec):
                got, = struct.unpack_from('<Q', actual, base + k * 8)
                want, = struct.unpack_from('<Q', expected_one, k * 8)
                if got != want:
                    raise AssertionError(
                        f'debug mismatch sec={s_idx} entry={k}: got={got:#x} want={want:#x}'
                    )
        raise AssertionError('debug section mismatch')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bin', default=str(ROOT / 'target/ligature'))
    args = ap.parse_args()
    linker = pathlib.Path(args.bin)
    assert linker.exists(), f'missing linker binary: {linker}'

    relocs_per_sec = 22000

    with tempfile.TemporaryDirectory(prefix='dbg-rela-edge-', dir=str(ROOT / 'target')) as td:
        work = pathlib.Path(td)
        obj1 = work / 'single.o'
        obj4 = work / 'quad.o'
        obj_bad = work / 'bad.o'
        out = work / 'prog'

        # 1. Single .debug_info with 22,000 relocations (main-thread patch_deferred_atom).
        obj1.write_bytes(build_large_debug_obj(1, relocs_per_sec))
        res = subprocess.run(
            [str(linker), '-nostdlib', '--gc-sections', '-o', str(out), str(obj1)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert res.returncode == 0, (res.returncode, res.stderr)
        ver = subprocess.run([str(linker), 'verify', str(out)], capture_output=True, text=True, timeout=60)
        assert ver.returncode == 0, ver.stderr
        verify_debug_slots(out, 1, relocs_per_sec)

        # 2. Four .debug_info sections with 22,000 relocations each (parallel worker
        #    patch_deferred_direct + main-thread patch_deferred_atom).
        obj4.write_bytes(build_large_debug_obj(4, relocs_per_sec))
        res = subprocess.run(
            [str(linker), '-nostdlib', '--gc-sections', '-o', str(out), str(obj4)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert res.returncode == 0, (res.returncode, res.stderr)
        ver = subprocess.run([str(linker), 'verify', str(out)], capture_output=True, text=True, timeout=60)
        assert ver.returncode == 0, ver.stderr
        verify_debug_slots(out, 4, relocs_per_sec)

        # 3. Bad relocation kind at entry 21,000 (past 20,480) must be refused cleanly.
        obj_bad.write_bytes(build_large_debug_obj(1, relocs_per_sec, bad_at=21000))
        sentinel = b'SENTINEL'
        out.write_bytes(sentinel)
        res = subprocess.run(
            [str(linker), '-nostdlib', '--gc-sections', '-o', str(out), str(obj_bad)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert res.returncode == 1, (res.returncode, res.stderr)
        assert (
            res.stderr.strip()
            == 'ligature: unsupported R_X86_64 relocation 0 (AMD64 psABI table 4.9)'
        ), repr(res.stderr)
        assert out.read_bytes() == sentinel

    print(
        f'debug-rela-chunk-edge: 1x{relocs_per_sec} and 4x{relocs_per_sec} (>20,480 chunk edge) passed; 0 SKIP'
    )


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Edge test: discarded relocation tables past the 112 KiB (4,778-entry) chunk boundary.

Exercises layout.validate_rela_chunked on a 12,000-entry (288,000-byte, 3-chunk)
.rela.text.dead table whose target section is discarded by --gc-sections:
1. Valid 12,000-entry discarded table links cleanly under --gc-sections and --strip-all.
2. Damaged entries in chunk 2 (4,778 and 5,000) and chunk 3 (9,556, 11,998, and 11,999)
   covering unsupported kind, bad symbol index, offset past section, and width past section
   are refused identically to base, leaving any existing output untouched.
"""
import argparse
import pathlib
import struct
import subprocess
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent


def push_shdr(buf, name, kind, flags, off, size, link, info, align, entsize):
    buf.extend(struct.pack('<IIQQQQIIQQ', name, kind, flags, 0, off, size, link, info, align, entsize))


def build_discarded_chunk_obj(entries, mutation=None):
    assert entries > 4778 * 2, entries
    shstr = bytearray(b'\x00')
    nms = {}
    for s in (
        '.text',
        '.text.dead',
        '.rela.text.dead',
        '.shstrtab',
        '.symtab',
        '.strtab',
    ):
        nms[s] = len(shstr)
        shstr.extend(s.encode('ascii') + b'\x00')

    # xor edi, edi; mov eax, 60; syscall; ret
    text = bytes([49, 255, 184, 60, 0, 0, 0, 15, 5, 195])
    dead_size = entries * 8
    dead_bytes = bytes(dead_size)

    strtab = b'\x00_start\x00dead_fn\x00'
    symtab = bytearray(24)
    symtab.extend(struct.pack('<IBBHQQ', 1, 18, 0, 1, 0, len(text)))
    symtab.extend(struct.pack('<IBBHQQ', 8, 18, 0, 2, 0, dead_size))

    rela = bytearray(entries * 24)
    pack_into = struct.Struct('<QQq').pack_into
    valid_info = (1 << 32) | 1  # sym 1 (_start), R_X86_64_64 (width 8)
    for k in range(entries):
        pack_into(rela, k * 24, k * 8, valid_info, 0)
    if mutation is not None:
        idx, r_off, r_sym, r_kind, r_add = mutation
        pack_into(rela, idx * 24, r_off, (r_sym << 32) | r_kind, r_add)

    # Sections: 0=null, 1=.text, 2=.text.dead, 3=.rela.text.dead, 4=.shstrtab, 5=.symtab, 6=.strtab
    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
    dead_off = len(body)
    body.extend(dead_bytes)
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
        1, 62, 1, 0, 0, shoff, 0, 64, 0, 0, 64, 7, 4,
    )
    push_shdr(body, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    push_shdr(body, nms['.text'], 1, 6, text_off, len(text), 0, 0, 16, 0)
    push_shdr(body, nms['.text.dead'], 1, 6, dead_off, dead_size, 0, 0, 16, 0)
    push_shdr(body, nms['.rela.text.dead'], 4, 0, rela_off, len(rela), 5, 2, 8, 24)
    push_shdr(body, nms['.shstrtab'], 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, nms['.symtab'], 2, 0, sym_off, len(symtab), 6, 1, 8, 24)
    push_shdr(body, nms['.strtab'], 3, 0, str_off, len(strtab), 0, 0, 1, 0)
    return bytes(body), dead_size


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bin', default=str(ROOT / 'target/ligature'))
    args = ap.parse_args()
    linker = pathlib.Path(args.bin)
    assert linker.exists(), f'missing linker binary: {linker}'

    entries = 12000  # 288,000 bytes (> 2 * 114,672 -> 3 chunks in validate_rela_chunked)
    sentinel = b'SENTINEL'

    with tempfile.TemporaryDirectory(prefix='gc-disc-chunk-', dir=str(ROOT / 'target')) as td:
        work = pathlib.Path(td)
        obj = work / 'disc.o'
        out = work / 'prog'

        # 1. Valid 288,000-byte discarded table links cleanly in both modes.
        blob, dead_size = build_discarded_chunk_obj(entries)
        obj.write_bytes(blob)
        for flags in (['--gc-sections'], ['--gc-sections', '--strip-all']):
            res = subprocess.run(
                [str(linker), '-nostdlib', *flags, '-o', str(out), str(obj)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert res.returncode == 0, (flags, res.returncode, res.stderr)
            ver = subprocess.run([str(linker), 'verify', str(out)], capture_output=True, text=True, timeout=60)
            assert ver.returncode == 0, ver.stderr
            assert out.stat().st_size < dead_size, (flags, out.stat().st_size, dead_size)

        # 2. Damaged entries in chunks 2 and 3 (past the first 4,778 entries / 114,672 B)
        #    must be refused with exact base messages and untouched output sentinel.
        cases = [
            (
                'chunk2-first-bad-kind-0',
                (4778, 4778 * 8, 1, 0, 0),
                'ligature: unsupported R_X86_64 relocation 0 (AMD64 psABI table 4.9)',
            ),
            (
                'chunk2-mid-bad-sym',
                (5000, 5000 * 8, 999, 1, 0),
                'ligature: relocation symbol index outside table',
            ),
            (
                'chunk3-first-bad-off',
                (9556, dead_size + 8, 1, 1, 0),
                'ligature: offset exceeds input (gABI ch.4)',
            ),
            (
                'chunk3-bad-kind-41',
                (11998, 11998 * 8, 1, 41, 0),
                'ligature: unsupported R_X86_64 relocation 41 (AMD64 psABI table 4.9)',
            ),
            (
                'chunk3-last-width-past',
                (11999, dead_size - 4, 1, 1, 0),
                'ligature: relocation extends past section',
            ),
        ]
        for label, mut, want in cases:
            blob, _ = build_discarded_chunk_obj(entries, mutation=mut)
            obj.write_bytes(blob)
            for flags in (['--gc-sections'], ['--gc-sections', '--strip-all']):
                out.write_bytes(sentinel)
                res = subprocess.run(
                    [str(linker), '-nostdlib', *flags, '-o', str(out), str(obj)],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                assert res.returncode == 1, (label, flags, res.returncode, res.stderr)
                assert res.stderr.strip() == want, (label, flags, repr(res.stderr.strip()), repr(want))
                assert out.read_bytes() == sentinel, (label, flags, 'sentinel overwritten')

    print(
        f'gc-discarded-chunk-edge: {entries}-entry (288,000 B, 3-chunk) discarded RELA table passed; 0 SKIP'
    )


if __name__ == '__main__':
    main()

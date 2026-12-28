#!/usr/bin/env python3
"""Counted-syscall work test: large ET_REL objects whose trailing 112 KiB EOF tail covers
non-debug RELA tables (such as .rela.eh_frame and .rela.text.*) must retain that slice in
resolve's object_tail cache so layout does not re-read those RELA sections from disk."""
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


def build_large_eh_object(fn_count):
    shstr = bytearray(b'\x00')
    names = {}
    sec_names = ['.text', '.data', '.rodata.pad', '.eh_frame', '.rela.text', '.rela.eh_frame', '.shstrtab', '.symtab', '.strtab']
    for i in range(fn_count):
        sec_names.append(f'.text.f{i}')
        sec_names.append(f'.rela.text.f{i}')
    for s in sec_names:
        names[s] = len(shstr)
        shstr.extend(s.encode('ascii') + b'\x00')

    # _start calls f0, then exits cleanly.
    text = bytearray(b'\xe8\x00\x00\x00\x00\xb8\x3c\x00\x00\x00\x31\xff\x0f\x05\xc3' + b'\x90')
    data = bytearray(range(1, 17))
    # > 112 KiB unreferenced pad so total file exceeds 112 KiB (parse_object_large path).
    pad = bytearray(122880)
    # Minimal valid .eh_frame: 1 CIE (length=16, id=0) + 1 FDE (length=16, cie_ptr=20) + terminator 0
    eh_frame = bytearray()
    eh_frame.extend(struct.pack('<II', 16, 0) + b'\x01\x00\x01\x78\x10\x0c\x07\x08\x90\x01\x00\x00')
    eh_frame.extend(struct.pack('<II', 16, 20) + struct.pack('<II', 0, len(text)) + b'\x00' * 4)
    eh_frame.extend(struct.pack('<I', 0))

    fn_blobs = []
    for i in range(fn_count):
        if i + 1 < fn_count:
            fn_blobs.append(bytearray(b'\xe8\x00\x00\x00\x00\xc3' + b'\x90' * 10))
        else:
            fn_blobs.append(bytearray(b'\x48\x8d\x05\x00\x00\x00\x00\xc3' + b'\x90' * 8))

    strtab = bytearray(b'\x00')
    start_ni = len(strtab)
    strtab.extend(b'_start\x00')
    data_ni = len(strtab)
    strtab.extend(b'target_a\x00')
    fn_nis = []
    for i in range(fn_count):
        fn_nis.append(len(strtab))
        strtab.extend(f'fn_{i}\x00'.encode('ascii'))

    # Sections:
    # 0=null, 1=.text, 2=.data, 3=.rodata.pad, 4=.eh_frame,
    # 5..5+fn_count-1=.text.f{i},
    # 5+fn_count=.rela.text, 6+fn_count=.rela.eh_frame,
    # 7+fn_count..6+2*fn_count=.rela.text.f{i},
    # 7+2*fn_count=.shstrtab, 8+2*fn_count=.symtab, 9+2*fn_count=.strtab
    shstr_idx = 7 + 2 * fn_count
    symtab_idx = shstr_idx + 1
    strtab_idx = shstr_idx + 2
    shnum = strtab_idx + 1

    # Symtab: 0=null, 1=_start (.text), 2=target_a (.data), 3..3+fn_count-1=fn_i (.text.f{i})
    symtab = bytearray(24)
    symtab.extend(struct.pack('<IBBHQQ', start_ni, 18, 0, 1, 0, len(text)))
    symtab.extend(struct.pack('<IBBHQQ', data_ni, 17, 0, 2, 0, 8))
    for i in range(fn_count):
        symtab.extend(struct.pack('<IBBHQQ', fn_nis[i], 18, 0, 5 + i, 0, len(fn_blobs[i])))

    rela_text = struct.pack('<QQq', 1, (3 << 32) | 4, -4)
    # FDE initial_location at offset 28 references _start (sym 1) with R_X86_64_PC32
    rela_eh = struct.pack('<QQq', 28, (1 << 32) | 2, 0)
    rela_fns = []
    for i in range(fn_count):
        if i + 1 < fn_count:
            rela_fns.append(struct.pack('<QQq', 1, ((3 + i + 1) << 32) | 4, -4))
        else:
            rela_fns.append(struct.pack('<QQq', 3, (2 << 32) | 2, -4))

    body = bytearray(64)
    text_off = len(body)
    body.extend(text)
    data_off = len(body)
    body.extend(data)
    fn_offs = []
    for fb in fn_blobs:
        fn_offs.append(len(body))
        body.extend(fb)
    eh_off = len(body)
    body.extend(eh_frame)
    # Place .symtab BEFORE the large pad (matching rustc/LLVM layout where .symtab precedes debug).
    while len(body) % 8:
        body.append(0)
    symtab_off = len(body)
    body.extend(symtab)
    pad_off = len(body)
    body.extend(pad)
    while len(body) % 8:
        body.append(0)

    # Trailing <= 64 KiB before EOF: interleave RELA tables with 10 KiB gaps so without tail_buf
    # retention layout cannot coalesce them in one <= 8 KiB gap span.
    rela_text_off = len(body)
    body.extend(rela_text)
    body.extend(b'\x00' * 10240)
    rela_eh_off = len(body)
    body.extend(rela_eh)
    body.extend(b'\x00' * 10240)
    rela_fn_offs = []
    for i, rf in enumerate(rela_fns):
        if i == fn_count // 2:
            body.extend(b'\x00' * 10240)
        rela_fn_offs.append(len(body))
        body.extend(rf)
    shstr_off = len(body)
    body.extend(shstr)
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
    push_shdr(body, names['.eh_frame'], 1, 2, eh_off, len(eh_frame), 0, 0, 8, 0)
    for i in range(fn_count):
        push_shdr(body, names[f'.text.f{i}'], 1, 6, fn_offs[i], len(fn_blobs[i]), 0, 0, 16, 0)
    push_shdr(body, names['.rela.text'], 4, 0, rela_text_off, len(rela_text), symtab_idx, 1, 8, 24)
    push_shdr(body, names['.rela.eh_frame'], 4, 0, rela_eh_off, len(rela_eh), symtab_idx, 4, 8, 24)
    for i in range(fn_count):
        push_shdr(
            body,
            names[f'.rela.text.f{i}'],
            4,
            0,
            rela_fn_offs[i],
            len(rela_fns[i]),
            symtab_idx,
            5 + i,
            8,
            24,
        )
    push_shdr(body, names['.shstrtab'], 3, 0, shstr_off, len(shstr), 0, 0, 1, 0)
    push_shdr(body, names['.symtab'], 2, 0, symtab_off, len(symtab), strtab_idx, 1, 8, 24)
    push_shdr(body, names['.strtab'], 3, 0, strtab_off, len(strtab), 0, 0, 1, 0)
    assert len(body) - rela_text_off < 114688, len(body) - rela_text_off
    return bytes(body)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bin', default=str(ROOT / 'target/ligature'))
    args = ap.parse_args()
    linker = pathlib.Path(args.bin)
    assert linker.exists(), f'missing linker binary: {linker}'
    assert shutil.which('strace'), 'strace is required'

    work = pathlib.Path(tempfile.mkdtemp(prefix='tail-rela-', dir=str(ROOT / 'target')))
    try:
        obj = work / 'big_eh.o'
        out = work / 'big_eh.elf'
        obj.write_bytes(build_large_eh_object(8))

        cmd = [
            'strace',
            '-f',
            '-e',
            'trace=openat,close,pread64',
            str(linker),
            '-nostdlib',
            '--gc-sections',
            '--strip-all',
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
            if m:
                fd = int(m.group(2))
                if m.group(1).endswith('big_eh.o'):
                    obj_fd = fd
                elif fd == obj_fd:
                    obj_fd = None
                continue
            m = re.search(r'close\((\d+)\)\s*=\s*0', ln)
            if m and int(m.group(1)) == obj_fd:
                obj_fd = None
                continue
            if obj_fd is not None:
                m = re.search(r'pread64\((\d+),', ln)
                if m and int(m.group(1)) == obj_fd:
                    obj_preads += 1

        ver = subprocess.run([str(linker), 'verify', str(out)], capture_output=True, text=True, timeout=60)
        assert ver.returncode == 0, ver.stderr

        print(f'tail-rela-work: obj_preads={obj_preads}')
        assert obj_preads <= 5, (
            f'too many pread64 calls on large object with trailing RELAs ({obj_preads}); '
            'expected resolve.parse_object_large to retain trailing non-debug RELA slice'
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    main()

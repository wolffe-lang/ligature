"""Shared by tests/placement.py and tests/placement-oracles.py: wolf's two placement scripts, its section keys,
and a writer and reader of the small ELF64 relocatable objects and executables the rows use. Loaded by path
(the rows run under `python3 -I`)."""
import pathlib
import struct

# The scripts wolf writes, byte for byte (wolf-lang crates/wolf_driver/src/code_layout.rs, link_args and cold_script).
HOT = 'SECTIONS { .text.wolf : { *(SORT_BY_NAME(.text.wolf.*)) } } INSERT BEFORE .text;\n'


def cold_script(page):
    return f'SECTIONS {{ .wolf.cold : ALIGN({page}) {{ *(SORT_BY_NAME(.wolf.cold.*)) . = ALIGN({page}); }} }} INSERT AFTER .text;\n'


def key(home, name, symbol):
    return '.'.join(x.encode().hex() for x in (home, name, symbol))


def obj(path, functions, comment=None, debug=None):
    """functions: (section name, symbol name, body bytes). One section per function, executable, 16-aligned.
    comment: bytes for a .comment section (SHF_MERGE|SHF_STRINGS, entsize 1), as a compiler writes one.
    debug: {name: bytes} for nonallocated debug sections (`.debug_info`, `.debug_line`, ...), in order."""
    shstr, strtab = bytearray(b'\0'), bytearray(b'\0')

    def name_in(pool, s):
        at = len(pool)
        pool.extend(s.encode() + b'\0')
        return at

    data, headers, symbols = bytearray(), [], []
    offset = 64
    for section, symbol, body in functions:
        offset = (offset + 15) & ~15
        data.extend(b'\0' * (offset - 64 - len(data)))
        headers.append((name_in(shstr, section), 1, 6, 0, offset, len(body), 0, 0, 16, 0))
        data.extend(body)
        offset += len(body)
        symbols.append((name_in(strtab, symbol), 0x12, 0, len(headers), 0, len(body)))
    if comment is not None:
        headers.append((name_in(shstr, '.comment'), 1, 0x30, 0, offset, len(comment), 0, 0, 1, 1))
        data.extend(comment)
        offset += len(comment)
    for name, body in (debug or {}).items():
        headers.append((name_in(shstr, name), 1, 0, 0, offset, len(body), 0, 0, 1, 0))
        data.extend(body)
        offset += len(body)
    headers.append((name_in(shstr, '.note.GNU-stack'), 1, 0, 0, offset, 0, 0, 0, 1, 0))
    sym = bytearray(24) + b''.join(struct.pack('<IBBHQQ', *s) for s in symbols)
    symtab_index = len(headers) + 1
    offset = (offset + 7) & ~7
    data.extend(b'\0' * (offset - 64 - len(data)))
    headers.append((name_in(shstr, '.symtab'), 2, 0, 0, offset, len(sym), symtab_index + 1, 1, 8, 24))
    data.extend(sym)
    offset += len(sym)
    headers.append((name_in(shstr, '.strtab'), 3, 0, 0, offset, len(strtab), 0, 0, 1, 0))
    data.extend(strtab)
    offset += len(strtab)
    shstr_index = len(headers) + 1
    headers.append((name_in(shstr, '.shstrtab'), 3, 0, 0, offset + 0, 0, 0, 0, 1, 0))
    headers[-1] = headers[-1][:4] + (offset, len(shstr)) + headers[-1][6:]
    data.extend(shstr)
    offset += len(shstr)
    shoff = (offset + 7) & ~7
    data.extend(b'\0' * (shoff - 64 - len(data)))
    table = bytearray(64) + b''.join(struct.pack('<IIQQQQIIQQ', *h) for h in headers)
    head = b'\x7fELF\x02\x01\x01' + bytes(9) + struct.pack('<HHIQQQIHHHHHH', 1, 62, 1, 0, 0, shoff, 0, 64, 0, 0, 64,
                                                             len(headers) + 1, shstr_index)
    pathlib.Path(path).write_bytes(head + data + table)
    return pathlib.Path(path)


def body(tag):
    return bytes([0xc3]) + bytes([tag & 0xff]) * 15


def start(path):
    return obj(path, [('.text', '_start', bytes([0xf4]) * 16)])


def read(path):
    b = pathlib.Path(path).read_bytes()
    shoff, = struct.unpack_from('<Q', b, 40)
    n, ns = struct.unpack_from('<HH', b, 60)
    sh = [struct.unpack_from('<IIQQQQIIQQ', b, shoff + 64 * i) for i in range(n)]
    pool = sh[ns][4]
    names = [b[pool + s[0]:b.index(b'\0', pool + s[0])].decode() for s in sh]
    sections = {names[i]: sh[i] for i in range(n)}
    symbols = {}
    for i, s in enumerate(sh):
        if s[1] != 2:
            continue
        strs = sh[s[6]][4]
        for j in range(s[5] // 24):
            st_name, _, _, _, value, _ = struct.unpack_from('<IBBHQQ', b, s[4] + 24 * j)
            if st_name:
                symbols[b[strs + st_name:b.index(b'\0', strs + st_name)].decode()] = value
    return b, sections, symbols

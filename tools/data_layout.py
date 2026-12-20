"""Lay out a translation unit's data the way the original toolchain did.

The original was built with SN's compiler, ASPSX and PSYLINK. Our objects come
from egcs 1.1.1 and maspsx, which produce the same instructions but arrange some
data differently. This pass rewrites one unit's maspsx output (before the
lifecycle records are lowered) so that its sections have the original layout.
It moves and aligns data only; no instruction changes.

- egcs adds a DWARF frame-info block (_GLOBAL_.F.*) to .data in units built
  with exception handling; the original has none, so it is dropped.
- String literals of up to 16 bytes (with the terminating NUL) go to .sdata,
  longer ones stay in .rodata.
- The local-common (.lcomm) block maspsx appends is aligned like ASPSX 2.86:
  every entry to the next power of two of its size, at most 16.
- Switch jump tables move behind all other read-only data of the unit, in
  order (egcs writes each one right after its function).
- When a unit has both .rodata and .rdata, they become one section in
  emission order (the original keeps vtables inline with tables and strings).
"""
import re


def drop_frame_info(ms):
    lines = ms.split('\n')
    fi = next((k for k, l in enumerate(lines) if l.startswith('.globl\t_GLOBAL_.F.')), None)
    if fi is None:
        return ms
    st = fi
    while not lines[st].startswith('.section') and not lines[st].strip().startswith('.data'):
        st -= 1
    en = next((k for k in range(fi, len(lines))
               if lines[k].startswith(('.extern', '.ident', '.size'))), len(lines))
    return '\n'.join(lines[:st] + lines[en:])


def _data_size(chunk):
    """Bytes emitted by a run of data directives, or None if it holds anything else."""
    n = 0
    for l in chunk:
        mw = re.match(r'\.(word|half|byte|space)\s+(.*)$', l)
        if mw:
            unit = {'word': 4, 'half': 2, 'byte': 1, 'space': 1}[mw.group(1)]
            n += unit * (int(mw.group(2), 0) if mw.group(1) == 'space' else len(mw.group(2).split(',')))
            continue
        m = re.match(r'\.asci[iz]\s+"(.*)"\s*$', l)
        if not m:
            return None
        t, i, k = m.group(1), 0, 0
        while i < len(t):
            if t[i] == '\\':
                if t[i + 1] in '01234567':
                    j = i + 1
                    while j < len(t) and j < i + 4 and t[j] in '01234567':
                        j += 1
                    i = j
                else:
                    i += 2
            else:
                i += 1
            k += 1
        n += k + (1 if l.startswith('.asciz') else 0)
    return n


def strings_to_sdata(ms):
    """Literals ($LCn) of at most 16 bytes go to .sdata, longer ones to .rodata."""
    lines = ms.split('\n')
    out, i, cur = [], 0, '.text'
    while i < len(lines):
        l = lines[i]
        st = l.strip()
        if st.startswith('.section'):
            cur = st.split()[1].split(',')[0]
        elif st in ('.text', '.data'):
            cur = st
        if re.match(r'^\$LC\d+:', l) and cur in ('.rodata', '.sdata'):
            j = i + 1
            while j < len(lines) and re.match(r'\.(asci|word|half|byte|space)', lines[j].strip()):
                j += 1
            n = _data_size(lines[i + 1:j])
            if n is not None:
                k = len(out)        # take the preceding .align along
                while k > 0 and out[k - 1].strip() == '':
                    k -= 1
                al = []
                while k > 0 and out[k - 1].startswith('.align'):
                    al.insert(0, out.pop(k - 1))
                    k -= 1
                out.append('.section ' + ('.sdata' if n <= 16 else '.rodata'))
                out += al
                out.append(l)
                out += lines[i + 1:j]
                out.append('.section ' + cur)
                i = j
                continue
        out.append(l)
        i += 1
    return '\n'.join(out)


def aspsx_lcomm(ms):
    """Align the trailing .lcomm block like ASPSX 2.86 (next power of two of the size, at most 16).
    maspsx aligns .sbss entries by size class and .bss entries not at all."""
    lines = ms.split('\n')
    k = len(lines)
    while k > 0 and (lines[k - 1].strip() == '' or re.match(r'^\t\.(align|space|globl)\s', lines[k - 1])
                     or re.match(r'^[\w.$]+:$', lines[k - 1])
                     or lines[k - 1] in ('.section .sbss', '.section .bss')):
        k -= 1
    tail = lines[k:]
    if not any(l in ('.section .sbss', '.section .bss') for l in tail):
        return ms
    out, i = [], 0
    while i < len(tail):
        l = tail[i]
        if l.startswith('\t.align'):
            i += 1
            continue
        m = re.match(r'^([\w.$]+):$', l)
        if m and i + 1 < len(tail) and tail[i + 1].startswith('\t.space'):
            n = int(tail[i + 1].split()[1])
            j = len(out)
            if j and out[-1].startswith('\t.globl'):
                j -= 1
            out.insert(j, f'\t.align {min(max(n - 1, 0).bit_length(), 4)}')
        out.append(l)
        i += 1
    return '\n'.join(lines[:k] + out)


_JUMP_TABLE = re.compile(r'\.section \.rodata\n\.align\t(\d+)\n(\$L\d+):\n((?:\.(?:word|gpword)\t[^\n]*\n)+)')


def jump_tables_last(ms):
    """Move the switch jump tables, in order, behind all other .rodata of the unit."""
    tables = [m[0] for m in _JUMP_TABLE.finditer(ms)]
    if not tables:
        return ms
    return _JUMP_TABLE.sub('', ms) + '\n' + ''.join(tables)


def merge_rdata(ms):
    if re.search(r'^\.section\s+\.rodata', ms, re.M) and re.search(r'^\.section\s+\.rdata', ms, re.M):
        ms = re.sub(r'^\.section\s+\.rdata(,"a")?\s*$', '.section .rodata', ms, flags=re.M)
    return ms


def apply(ms):
    """maspsx output (section flags already normalised, lifecycle records not yet lowered)
    -> the same unit with the original data layout."""
    for step in (drop_frame_info, strings_to_sdata, aspsx_lcomm, jump_tables_last, merge_rdata):
        ms = step(ms)
    return ms

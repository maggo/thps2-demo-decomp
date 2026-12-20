#!/usr/bin/env python3
"""Rebuild the whole executable from the sources and compare it byte for byte.

    python3 tools/link_exe.py --exe original/SLUS_900.86 --sym original/MAIN.SYM [--include DIR]

1. Compile every translation unit exactly as verify.py does.
2. Lay out each unit's data like the original toolchain (tools/data_layout.py)
   and assemble it again; instructions do not change.
3. Find where the original has each of our sections: .text from MAIN.SYM
   function and symbol addresses, confirmed by content; data by a unique
   content match, MAIN.SYM symbols, the addresses our placed code loads from
   the original, the constructor tables, or end to end after the previous unit.
4. Link the sections there with GNU ld. Addresses of everything we do not
   compile come from MAIN.SYM, or from the original's code where MAIN.SYM
   lacks the name.
5. Write the PS-X EXE header from MAIN.SYM, copy every range our sources do not
   produce (assembly, Psy-Q libraries, other data) from the original, and
   compare. Exit status 0 only if every byte is identical.

Writes OUT/rebuilt.exe, plus OUT/link/ (objects, link.ld, rebuilt.elf, manifest.json).
Neither disc file is part of this repository. The only facts about the executable
kept here are two PS-X EXE header fields that MAIN.SYM does not record.
"""
import argparse, bisect, collections, json, os, re, struct, subprocess, sys
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
import verify   # Toolchain, aliases, resolve_include; exits if pyelftools is missing
import sym, data_layout
from psyq_lifecycle import lower_psyq_lifecycle_records
from elftools.elf.elffile import ELFFile
from verify_egcs_1_1_1 import VerificationError, verify_directory

# Facts about SLUS_900.86 that MAIN.SYM does not record (PS-X EXE header fields).
STACK_TOP = 0x801ffff0
REGION_MARKER = b'Sony Computer Entertainment Inc. for North America area'

DATA_SECS = ('.rodata', '.rdata', '.data', '.sdata', '.sbss', '.bss', '.ctors', '.dtors')
NOBITS = ('.sbss', '.bss')
# bits of a relocated word that the object already holds (the rest is the linker's)
KEEP = {4: 0xfc000000, 5: 0xffff0000, 6: 0xffff0000, 7: 0xffff0000}   # J26, HI16, LO16, GPREL16
SCRATCH_TEXT, SCRATCH_SMALL, SCRATCH_FAR = 0x80e00000, 0x800de000, 0x80f00000


def u32(b, o):
    return struct.unpack_from('<I', b, o)[0]


def sx(v):
    return (v ^ 0x8000) - 0x8000


def run(*cmd):
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f'{Path(str(cmd[0])).name} failed:\n{(r.stderr + r.stdout)[:3000]}')
    return r


# ------------------------------------------------------------------ ELF access
class Obj:
    """The parts of an ELF file the link step needs."""
    def __init__(self, path):
        self.path = path
        with open(path, 'rb') as fh:
            e = ELFFile(fh)
            secs = list(e.iter_sections())
            self.sec = {}
            for s in secs:
                self.sec.setdefault(s.name, dict(type=s['sh_type'], flags=s['sh_flags'], addr=s['sh_addr'],
                                                 size=s['sh_size'],
                                                 data=b'' if s['sh_type'] == 'SHT_NOBITS' else s.data()))
            self.syms = []
            for x in e.get_section_by_name('.symtab').iter_symbols():
                shn = x['st_shndx']
                self.syms.append(dict(name=x.name, value=x['st_value'], bind=x['st_info']['bind'],
                                      type=x['st_info']['type'], undef=shn == 'SHN_UNDEF',
                                      sec=secs[shn].name if isinstance(shn, int) and 0 < shn < len(secs) else None))
            self.rels = {}
            for s in secs:
                if s['sh_type'] == 'SHT_REL':
                    self.rels[secs[s['sh_info']].name] = sorted(
                        (r['r_offset'], r['r_info_type'], r['r_info_sym']) for r in s.iter_relocations())

    def size(self, name):
        return self.sec[name]['size'] if name in self.sec else 0

    def data(self, name):
        return self.sec[name]['data'] if name in self.sec else b''

    def mask(self, name):
        """bytes -> bit mask of the bits our object determines (relocated bits cleared)"""
        m = bytearray(b'\xff' * self.size(name))
        for off, ty, _ in self.rels.get(name, ()):
            keep = KEEP.get(ty, 0)
            for k in range(4):
                if off + k < len(m):
                    m[off + k] &= (keep >> (8 * k)) & 0xff
        return bytes(m)


# ---------------------------------------------------------------- the original
class Original:
    """The user's executable and the section layout MAIN.SYM records for it."""
    REGIONS = ('text', 'rdata', 'data', 'ctors', 'dtors', 'sdata', 'sbss', 'bss')

    def __init__(self, exe_path, sym_path):
        s = sym.read(sym_path)
        self.symbols, self.funcs, self.lines = s['symbols'], s['functions'], s['lines']
        need = [f'__{r}_{e}' for r in self.REGIONS for e in ('org', 'orgend')] + ['__SN_GP_BASE', '__SN_ENTRY_POINT']
        missing = [n for n in need if n not in self.symbols]
        if missing:
            sys.exit(f'MAIN.SYM lacks {", ".join(missing)}')
        self.region = {r: (self.symbols[f'__{r}_org'], self.symbols[f'__{r}_orgend']) for r in self.REGIONS}
        self.base = self.region['text'][0]
        self.gp, self.entry = self.symbols['__SN_GP_BASE'], self.symbols['__SN_ENTRY_POINT']
        self.size = (self.region['bss'][1] - self.base + 0x7ff) & ~0x7ff   # the file includes .bss
        raw = Path(exe_path).read_bytes()
        if raw[:8] != b'PS-X EXE':
            sys.exit(f'{exe_path}: not a PS-X EXE')
        self.raw, self.img = raw, raw[0x800:]
        if u32(raw, 0x18) != self.base:
            sys.exit(f'{exe_path}: load address {u32(raw, 0x18):#x} disagrees with MAIN.SYM {self.base:#x}')
        self.sym_addrs = sorted(set(a for a in self.symbols.values() if self.base <= a))
        self.by_addr = sorted((a, n) for n, a in self.symbols.items() if a >= self.base)

    def header(self):
        h = bytearray(0x800)
        h[0:8] = b'PS-X EXE'
        struct.pack_into('<IIII', h, 0x10, self.entry, 0, self.base, self.size)
        struct.pack_into('<I', h, 0x30, STACK_TOP)
        h[0x4c:0x4c + len(REGION_MARKER)] = REGION_MARKER
        return bytes(h)

    def word(self, addr):
        return u32(self.img, addr - self.base)

    def region_of(self, addr):
        return next((r for r in self.REGIONS if self.region[r][0] <= addr < self.region[r][1]), 'file tail')

    def symbol_in(self, lo, hi):
        i = bisect.bisect_left(self.sym_addrs, lo)
        return i < len(self.sym_addrs) and self.sym_addrs[i] < hi

    def near(self, addr):
        i = bisect.bisect_right(self.by_addr, (addr, '\xff')) - 1
        return f'{self.by_addr[i][1]}+{addr - self.by_addr[i][0]:#x}' if i >= 0 else '?'

    def masked_equal(self, obj, sec, addr):
        d, m = obj.data(sec), obj.mask(sec)
        off = addr - self.base
        if off < 0 or off + len(d) > len(self.img):
            return False
        x = int.from_bytes(d, 'little') ^ int.from_bytes(self.img[off:off + len(d)], 'little')
        return x & int.from_bytes(m, 'little') == 0

    def find(self, obj, sec, lo, hi):
        """Addresses in [lo, hi) where the section's bytes appear (relocated bits ignored);
        None if the section holds too little fixed content to tell."""
        d, m = obj.data(sec), obj.mask(sec)
        runs, i = [], 0
        while i < len(d):
            if m[i] != 0xff:
                i += 1
                continue
            j = i
            while j < len(d) and m[j] == 0xff:
                j += 1
            runs.append((i, j))
            i = j
        if not runs:
            return None
        a, b = max(runs, key=lambda r: (min(sum(1 for c in d[r[0]:r[1]] if c), 64), r[1] - r[0]))
        seg = d[a:min(b, a + 64)]
        if sum(1 for c in seg if c) < 6:
            return None
        found, p = [], lo - self.base - 1
        while True:
            p = self.img.find(seg, p + 1, hi - self.base)
            if p < 0:
                break
            t = self.base + p - a
            if lo <= t and t + len(d) <= hi and self.masked_equal(obj, sec, t):
                found.append(t)
        return found


# --------------------------------------------------------------------- compile
def compile_units(a, tus):
    tc = verify.Toolchain(Namespace(cc_dir=a.cc_dir, maspsx=a.maspsx, include=a.include, out=a.work))
    tc.keep_maspsx = True
    failed = {}

    def one(tu):
        try:
            tc.build(tu)
            prepare(tc, tu.stem, a.work)
        except (RuntimeError, SystemExit) as e:
            failed[tu.stem] = str(e)
    with ThreadPoolExecutor(a.jobs) as ex:
        list(ex.map(one, tus))
    for n, msg in sorted(failed.items()):
        print('BUILD FAIL', n, msg, file=sys.stderr)
    print(f'compiled {len(tus) - len(failed)}/{len(tus)} translation units')
    if failed:
        sys.exit(1)


def prepare(tc, n, work):
    """maspsx output -> link object with the original data layout and byte-aligned sections."""
    ms = (work / f'{n}.maspsx.s').read_text()
    ms = re.sub(r'^(\s*\.section\s+\.rdata)\s*,.*$', r'\1,"a"', ms, flags=re.M)
    ms = lower_psyq_lifecycle_records(data_layout.apply(ms))
    src, raw, obj = work / f'{n}.link.ms', work / f'{n}.link-raw.o', work / f'{n}.link.o'
    src.write_text(ms)
    gp = tc.settings.get(n)[1]
    run('mips-linux-gnu-as', '-EL', '-march=r3000', '-mtune=r3000', '-no-pad-sections', '-O1', f'-G{gp}',
        src, '-o', raw)
    # sections are placed at exact addresses, so their own alignment must not add padding
    args = []
    for name, s in Obj(raw).sec.items():
        if s['flags'] & 2:
            args += ['--set-section-alignment', f'{name}=1']
    run('mips-linux-gnu-objcopy', *args, raw, obj)
    raw.unlink()


# ------------------------------------------------------------------- placement
def place_text(orig, objs):
    """-> ({TU: address} placed, {TU: (address, why)} not placed, {TU: address} for ordering)"""
    alias = collections.defaultdict(set)
    for f in orig.funcs:
        for name in verify.aliases(f['name'], f['start']):
            alias[name].add(f['start'])
    lo, hi = orig.region['text']
    placed, rejected, anchor = {}, {}, {}
    for t, o in objs.items():
        n = o.size('.text')
        if not n:
            continue
        votes = collections.Counter()
        for y in o.syms:
            name = y['name']
            if y['sec'] != '.text' or not name or y['type'] in ('STT_SECTION', 'STT_FILE') \
                    or name.startswith('$') or name in ('gcc2_compiled.', '__gnu_compiled_cplusplus'):
                continue
            cands = set(alias.get(name, ()))
            if y['bind'] == 'STB_GLOBAL' and name in orig.symbols:
                cands.add(orig.symbols[name])
            for addr in cands:
                if lo <= addr - y['value'] and addr - y['value'] + n <= hi:
                    votes[addr - y['value']] += 1
        if votes:
            base = max(votes, key=lambda b: (votes[b], -b))
            anchor[t] = base
            if orig.masked_equal(o, '.text', base):
                placed[t] = base
            else:
                rejected[t] = (base, 'code differs from the original at its MAIN.SYM address')
            continue
        found = orig.find(o, '.text', lo, hi)
        if found and len(found) == 1:
            placed[t] = anchor[t] = found[0]
        else:
            rejected[t] = (None, 'no MAIN.SYM symbol and no unique content match')
    return placed, rejected, anchor


def place_data(orig, objs, text, anchor):
    """-> ({(TU, section): {'addr', 'how'}}, [(TU, section, size, reason)])"""
    lo, hi = orig.region['rdata'][0], orig.region['sdata'][1]
    secs = [(t, s) for t in sorted(objs) for s in DATA_SECS if objs[t].size(s)]
    cands = collections.defaultdict(list)          # (TU, sec) -> [(kind, address, weight)]
    for t, s in secs:
        o = objs[t]
        if s not in NOBITS:
            found = orig.find(o, s, lo, hi)
            if found and len(found) == 1:
                cands[(t, s)].append(('content', found[0], 1000))
            elif found:
                cands[(t, s)] += [('content?', addr, 1) for addr in found]
        anchors = collections.Counter(
            (orig.symbols[y['name']] - y['value']) & 0xffffffff for y in o.syms
            if y['sec'] == s and y['bind'] == 'STB_GLOBAL' and y['type'] != 'STT_SECTION'
            and y['name'] in orig.symbols)
        cands[(t, s)] += [('symbol', addr, k) for addr, k in anchors.items()]
    for t, base in text.items():
        for s, votes in code_references(orig, objs[t], base).items():
            cands[(t, s)] += [('code', addr, k) for addr, k in votes.most_common(4)]

    chosen = {}
    for t, s in secs:
        c = cands.get((t, s))
        if not c:
            continue
        pri = {'content': 3, 'symbol': 2, 'code': 2.5 if s in NOBITS else 1, 'content?': 0}
        best = max(c, key=lambda x: (pri[x[0]], x[2]))
        chosen[(t, s)] = dict(addr=best[1], how='+'.join(sorted({x[0] for x in c if x[1] == best[1]})))

    # constructor/destructor tables: one slot per unit, ordered like the owners' code
    owner = sorted((base, base + objs[t].size('.text'), t) for t, base in text.items())
    for s in ('.ctors', '.dtors'):
        r0, r1 = orig.region[s[1:]]
        used = set()
        for addr in range(r0, r1, 4):
            v = orig.word(addr)
            t = next((t for b0, b1, t in owner if b0 <= v < b1), None)
            if t and objs[t].size(s) and t not in used:
                chosen[(t, s)] = dict(addr=addr, how='table')
                used.add(t)

    def strength(v):
        h = v['how'].split('+')
        return 4 * any(k.startswith('content') for k in h) + 4 * ('table' in h) + 2 * ('symbol' in h) + ('code' in h)
    placed, taken, unplaced = {}, [], []

    def free(a, n):
        return not any(a < y and x < a + n for x, y in taken)
    for t, s in sorted((k for k in secs if k in chosen), key=lambda k: -strength(chosen[k])):
        v, n = chosen[(t, s)], objs[t].size(s)
        if free(v['addr'], n):
            placed[(t, s)] = v
            taken.append((v['addr'], v['addr'] + n))
    # the rest: end to end after the previous unit's section of the same name (units in .text order)
    order = sorted(anchor, key=anchor.get)
    for s in DATA_SECS:
        seq = [t for t in order if objs[t].size(s)]
        for i, t in enumerate(seq):
            if (t, s) in placed:
                continue
            prev = next((u for u in reversed(seq[:i]) if (u, s) in placed), None)
            nxt = next((u for u in seq[i + 1:] if (u, s) in placed), None)
            if prev is None:
                continue
            a = (placed[(prev, s)]['addr'] + objs[prev].size(s) + 3) & ~3
            n = objs[t].size(s)
            if (nxt is None or a + n <= placed[(nxt, s)]['addr']) and free(a, n):
                placed[(t, s)] = dict(addr=a, how='order')
                taken.append((a, a + n))
    for t, s in secs:
        if (t, s) not in placed:
            why = 'overlaps a better-supported section' if (t, s) in chosen else 'no evidence'
            unplaced.append((t, s, objs[t].size(s), why))
    return placed, unplaced


def code_references(orig, o, base):
    """Section base addresses implied by our placed code's data references, read from the original's code."""
    ev = collections.defaultdict(collections.Counter)
    txt, rels = o.data('.text'), o.rels.get('.text', [])
    lo16 = collections.defaultdict(list)
    for off, ty, si in rels:
        if ty == 6:
            lo16[si].append(off)
    for off, ty, si in rels:
        y = o.syms[si]
        if y['sec'] not in DATA_SECS or ty not in (5, 7):
            continue
        sv = 0 if y['type'] == 'STT_SECTION' else y['value']
        ow, w = orig.word(base + off), u32(txt, off)
        if ty == 7:
            ev[y['sec']][(orig.gp + sx(ow & 0xffff) - sx(w & 0xffff) - sv) & 0xffffffff] += 1
            continue
        k = bisect.bisect_right(lo16[si], off)
        if k == len(lo16[si]):
            continue
        lo = lo16[si][k]
        ow2, w2 = orig.word(base + lo), u32(txt, lo)
        target = ((ow & 0xffff) << 16) + sx(ow2 & 0xffff)
        addend = ((w & 0xffff) << 16) + sx(w2 & 0xffff)
        ev[y['sec']][(target - addend - sv) & 0xffffffff] += 1
    return ev


def derive_externs(orig, objs, text, defined):
    """Addresses of referenced symbols that neither MAIN.SYM nor our objects define,
    read from the original's instructions at our placed relocations."""
    und = {y['name'] for o in objs.values() for y in o.syms
           if y['undef'] and y['name'] and y['name'] not in orig.symbols and y['name'] not in defined}
    votes = collections.defaultdict(collections.Counter)
    for t, base in text.items():
        o = objs[t]
        txt, rels = o.data('.text'), o.rels.get('.text', [])
        lo16 = collections.defaultdict(list)
        for off, ty, si in rels:
            if ty == 6:
                lo16[si].append(off)
        for off, ty, si in rels:
            y = o.syms[si]
            if y['name'] not in und or not y['undef']:
                continue
            ow, w = orig.word(base + off), u32(txt, off)
            if ty == 7:
                votes[y['name']][orig.gp + sx(ow & 0xffff) - sx(w & 0xffff)] += 1
            elif ty == 4:
                votes[y['name']][(((ow & 0x3ffffff) << 2) | (base & 0xf0000000)) - ((w & 0x3ffffff) << 2)] += 1
            elif ty == 5:
                k = bisect.bisect_right(lo16[si], off)
                if k < len(lo16[si]):
                    ow2, w2 = orig.word(base + lo16[si][k]), u32(txt, lo16[si][k])
                    votes[y['name']][((ow & 0xffff) << 16) + sx(ow2 & 0xffff)
                                     - (((w & 0xffff) << 16) + sx(w2 & 0xffff))] += 1
    out = {n: c.most_common(1)[0][0] & 0xffffffff for n, c in votes.items()}
    for n in und:
        m = re.match(r'^DAT_([0-9a-fA-F]{8})$', n)
        if m:
            out[n] = int(m[1], 16)
    return out, sorted(und - set(out))


# ------------------------------------------------------------------------ link
def link(orig, objs, text, rejected, placed, unplaced, extern, defined, work):
    paths = {t: o.path for t, o in objs.items()}
    for t in rejected:     # their code is not used: let callers bind to the original addresses
        names = [y['name'] for y in objs[t].syms if y['sec'] == '.text' and y['bind'] == 'STB_GLOBAL' and y['name']]
        paths[t] = work / f'{t}.unused-text.o'
        run('mips-linux-gnu-objcopy', *sum((['--localize-symbol', n] for n in names), []), objs[t].path, paths[t])
    ld = [f'{n} = 0x{a:x};' for n, a in sorted(orig.symbols.items())
          if n not in defined and a >= 0x80000000 and re.match(r'^[A-Za-z_][\w.$]*$', n)]
    ld += [f'{n} = 0x{a:x};' for n, a in sorted(extern.items()) if n not in defined]
    ld += [f'_gp = 0x{orig.gp:x};', 'SECTIONS {']
    for t, a in sorted(text.items(), key=lambda x: x[1]):
        ld.append(f'  .t_{t} 0x{a:x} : {{ {paths[t]}(.text) }}')
    scratch = SCRATCH_TEXT
    for t in sorted(rejected):
        ld.append(f'  .u_{t}_text 0x{scratch:x} : {{ {paths[t]}(.text) }}')
        scratch += (objs[t].size('.text') + 0xfff) & ~0xfff
    for (t, s), v in sorted(placed.items(), key=lambda kv: kv[1]['addr']):
        ld.append(f'  .d_{t}_{s[1:]} 0x{v["addr"]:x} : {{ {paths[t]}({s}) }}')
    small, far = SCRATCH_SMALL, SCRATCH_FAR
    for t, s, n, _ in unplaced:
        if s in ('.sdata', '.sbss'):
            ld.append(f'  .u_{t}_{s[1:]} 0x{small:x} : {{ {paths[t]}({s}) }}')
            small += (n + 0xff) & ~0xff
        else:
            ld.append(f'  .u_{t}_{s[1:]} 0x{far:x} : {{ {paths[t]}({s}) }}')
            far += (n + 0xfff) & ~0xfff
    ld.append('  /DISCARD/ : { *(.reginfo) *(.MIPS.abiflags) *(.pdr) *(.gnu.attributes) *(.mdebug*) *(.comment) }\n}')
    script, elf = work / 'link.ld', work / 'rebuilt.elf'
    script.write_text('\n'.join(ld) + '\n')
    run('mips-linux-gnu-ld', '-EL', '-static', '-T', script, '--no-warn-mismatch', '--unresolved-symbols=report-all',
        '-o', elf, *[paths[t] for t in sorted(objs)])
    return Obj(elf)


# ----------------------------------------------------------------------- image
def copied_kinds(orig, objs, anchor, rejected):
    """-> function (lo, hi) -> [(lo, hi, label)] naming what a copied range holds"""
    ext = collections.defaultdict(list)     # assembly modules: extent of their line records per region
    for a, f in orig.lines:
        if not f.upper().endswith(('.C', '.CPP', '.H')):
            ext[(f.split('\\')[-1], orig.region_of(a))].append(a)
    spans = [(min(v), max(max(v), min(v) + 4), f'assembly module {f}') for (f, _), v in ext.items()]
    spans += [(anchor[t], anchor[t] + objs[t].size('.text'), f'{t} code (our {t} source does not reproduce it)')
              for t in rejected if t in anchor]

    def pieces(lo, hi):
        cuts = sorted({lo, hi} | {x for a, b, _ in spans for x in (a, b) if lo < x < hi})
        out = []
        for a, b in zip(cuts, cuts[1:]):
            label = next((l for x, y, l in spans if x <= a < y), None) or (
                'code without MAIN.SYM source records (Psy-Q libraries)' if orig.region_of(a) == 'text'
                else 'data our sources do not define')
            if out and out[-1][1] == a and out[-1][2] == label:
                out[-1] = (out[-1][0], b, label)
            else:
                out.append((a, b, label))
        return out
    return pieces


def build_image(orig, elf, kinds):
    """-> (image bytes after the header, [segments]); a segment is a dict lo, hi, what, detail
    with what = ours (our section), bss (our .sbss/.bss), padding, zero or copied"""
    img = bytearray(orig.size)
    covered = bytearray(orig.size)
    segs = []
    end = orig.base + orig.size
    for name, s in elf.sec.items():
        if not (s['flags'] & 2) or not s['size'] or name.startswith('.u_'):
            continue
        if not name.startswith(('.t_', '.d_')) or not orig.base <= s['addr'] or s['addr'] + s['size'] > end:
            sys.exit(f'unexpected output section {name} at {s["addr"]:#x}')
        lo = s['addr'] - orig.base
        if s['type'] != 'SHT_NOBITS':
            img[lo:lo + s['size']] = s['data']
        covered[lo:lo + s['size']] = b'\1' * s['size']
        segs.append(dict(lo=s['addr'], hi=s['addr'] + s['size'], what='bss' if s['type'] == 'SHT_NOBITS' else 'ours',
                         detail=name))
    bounds = sorted({x - orig.base for r in orig.region.values() for x in r if orig.base < x < end})
    i = 0
    while i < orig.size:
        if covered[i]:
            i += 1
            continue
        stop = next((x for x in bounds if x > i), orig.size)
        j = i
        while j < stop and not covered[j]:
            j += 1
        lo, hi = orig.base + i, orig.base + j
        region = orig.region_of(lo)
        if region in ('sbss', 'bss', 'file tail'):      # zero in the file: copy only nonzero words
            k = i
            while k < j:
                nonzero = any(orig.img[k:min(k + 4, j)])
                m = k
                while m < j and any(orig.img[m:min(m + 4, j)]) == nonzero:
                    m = min(m + 4, j)
                if nonzero:
                    img[k:m] = orig.img[k:m]
                    segs += [dict(lo=a, hi=b, what='copied', region=region, detail=label)
                             for a, b, label in kinds(orig.base + k, orig.base + m)]
                else:
                    segs.append(dict(lo=orig.base + k, hi=orig.base + m, what='zero', detail='uninitialised data'))
                k = m
        elif not any(orig.img[i:j]) and hi - lo < min(hi & -hi, 16) and not orig.symbol_in(lo, hi):
            segs.append(dict(lo=lo, hi=hi, what='padding', detail='alignment'))
        else:
            img[i:j] = orig.img[i:j]
            segs += [dict(lo=a, hi=b, what='copied', region=region, detail=label) for a, b, label in kinds(lo, hi)]
        i = j
    return bytes(img), sorted(segs, key=lambda s: s['lo'])


# ------------------------------------------------------------------------ main
def main():
    env = os.environ.get
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--exe', default=env('THPS_EXE', 'original/SLUS_900.86'), help='original PS-EXE [$THPS_EXE]')
    ap.add_argument('--sym', default=env('THPS_SYM', 'original/MAIN.SYM'), help='original MAIN.SYM [$THPS_SYM]')
    ap.add_argument('--src', type=Path, default=ROOT / 'src')
    ap.add_argument('--include', default=env('PSYQ_INCLUDE'), help='Psy-Q 4.6 INCLUDE dir [$PSYQ_INCLUDE]')
    ap.add_argument('--cc-dir', type=Path, default=Path(env('CC_DIR', ROOT / 'toolchain/gcc-2.91.60-psx')),
                    help='dir with cc1 and cc1plus [$CC_DIR]')
    ap.add_argument('--skip-cc-hash', action='store_true',
                    help='do not require the stock compiler hashes (e.g. a native rebuild)')
    ap.add_argument('--maspsx', type=Path, default=Path(env('MASPSX_DIR', ROOT / 'toolchain/maspsx')))
    ap.add_argument('--out', type=Path, default=ROOT / 'out',
                    help='writes OUT/rebuilt.exe; build products go to OUT/link/')
    ap.add_argument('-j', '--jobs', type=int, default=os.cpu_count() or 1)
    ap.add_argument('-v', '--verbose', action='store_true', help='list every copied range')
    a = ap.parse_args()

    if a.jobs < 1:
        ap.error('--jobs must be a positive integer')
    for p, what in ((a.exe, '--exe'), (a.sym, '--sym')):
        if not Path(p).is_file():
            sys.exit(f'{what}: {p} not found (supply your own disc files)')
    for name in ('cc1', 'cc1plus'):
        if not (a.cc_dir / name).is_file():
            sys.exit(f'{a.cc_dir / name} missing: run setup.sh')
    if not a.skip_cc_hash:
        try:
            verify_directory(a.cc_dir)
        except VerificationError as error:
            sys.exit(str(error))
    else:
        print('NONCANONICAL: compiler identity check skipped.', file=sys.stderr)
    for tool in ('as', 'ld', 'objcopy'):
        if subprocess.run(['sh', '-c', f'command -v mips-linux-gnu-{tool}'], capture_output=True).returncode:
            sys.exit(f'mips-linux-gnu-{tool} not found (MIPS GNU binutils)')
    a.include = verify.resolve_include(a)
    a.work = a.out / 'link'
    a.work.mkdir(parents=True, exist_ok=True)

    orig = Original(a.exe, a.sym)
    tus = sorted(set(a.src.glob('*.cpp')) | set(a.src.glob('*.c')))
    compile_units(a, tus)
    objs = {t.stem: Obj(a.work / f'{t.stem}.link.o') for t in tus}

    text, rejected, anchor = place_text(orig, objs)
    placed, unplaced = place_data(orig, objs, text, anchor)
    defined = {y['name'] for t, o in objs.items() for y in o.syms
               if y['sec'] and y['bind'] == 'STB_GLOBAL' and y['name'] and not (t in rejected and y['sec'] == '.text')}
    extern, unresolved = derive_externs(orig, objs, text, defined)
    if unresolved:
        sys.exit(f'no address for {", ".join(unresolved)}')
    elf = link(orig, objs, text, rejected, placed, unplaced, extern, defined, a.work)
    body, segs = build_image(orig, elf, copied_kinds(orig, objs, anchor, rejected))
    rebuilt = orig.header() + body
    (a.out / 'rebuilt.exe').write_bytes(rebuilt)
    ok = report(a, orig, objs, rebuilt, elf, segs, text, rejected, anchor, placed, unplaced, extern)
    sys.exit(0 if ok else 1)


def report(a, orig, objs, rebuilt, elf, segs, text, rejected, anchor, placed, unplaced, extern):
    def nbytes(pred):
        return sum(s['hi'] - s['lo'] for s in segs if pred(s))

    print(f'\ntext: {len(text)} sections placed at their MAIN.SYM function/symbol addresses, '
          'each confirmed by content')
    for t, (addr, why) in sorted(rejected.items()):
        print(f'  not placed: {t} .text ({objs[t].size(".text")} bytes' + (f' at {addr:#x}' if addr else '')
              + f'): {why}')
    how = collections.Counter(v['how'] for v in placed.values())
    print(f'data: {len(placed)} sections placed; evidence: '
          + ', '.join(f'{k} {v}' for k, v in sorted(how.items(), key=lambda kv: (-kv[1], kv[0]))))
    for t, s, n, why in unplaced:
        print(f'  not placed: {t} {s} ({n} bytes): {why}')
    print('  (content: unique match in the original; symbol: MAIN.SYM address; code: the addresses our placed\n'
          '   code loads in the original; table: constructor/destructor slot of the unit\'s code;\n'
          '   order: end to end after the previous unit; content?: one of several content matches)')
    print(f'symbols MAIN.SYM lacks, addressed from the original\'s code: {len(extern)}')

    # every region: are our sections in the units' .text order, and what lies between them?
    section = {f'.t_{t}': t for t in text}
    section.update({f'.d_{t}_{s[1:]}': t for t, s in placed})
    rank = {t: i for i, t in enumerate(sorted(anchor, key=anchor.get))}
    inversions, gaps = 0, collections.Counter()
    for r in Original.REGIONS:
        ours = [s for s in segs if s['what'] in ('ours', 'bss') and orig.region_of(s['lo']) == r]
        ranks = [rank[section[s['detail']]] for s in ours if section[s['detail']] in rank]
        inversions += sum(1 for x, y in zip(ranks, ranks[1:]) if y < x)
        for x, y in zip(ours, ours[1:]):
            gaps[tuple(sorted({s['what'] for s in segs if x['hi'] <= s['lo'] < y['lo']})) or ('none',)] += 1
    print(f'layout: in every region our sections follow the units\' .text order ({inversions} exceptions);'
          ' between neighbours: ' + ', '.join(f'{"+".join(k)} {v}' for k, v in sorted(gaps.items())))

    same = sum(1 for x, y in zip(rebuilt, orig.raw) if x == y)
    total = len(orig.raw)
    print(f'\n{a.out / "rebuilt.exe"}: {same}/{total} bytes identical')
    print(f'  {0x800:7d}  header, written from MAIN.SYM and two constants')
    print(f'  {nbytes(lambda s: s["what"] == "ours"):7d}  our sections'
          f' (text {nbytes(lambda s: s["what"] == "ours" and s["detail"].startswith(".t_"))},'
          f' data {nbytes(lambda s: s["what"] == "ours" and s["detail"].startswith(".d_"))})')
    print(f'  {nbytes(lambda s: s["what"] == "padding"):7d}  alignment padding between sections (zero)')
    print(f'  {nbytes(lambda s: s["what"] in ("bss", "zero")):7d}  .sbss/.bss and file tail, zero'
          f' ({nbytes(lambda s: s["what"] == "bss")} of it our .sbss/.bss)')
    copied = [s for s in segs if s['what'] == 'copied']
    print(f'  {sum(s["hi"] - s["lo"] for s in copied):7d}  copied from the original executable:')
    kinds = collections.defaultdict(lambda: [0, 0])
    for s in copied:
        kinds[(s['region'], s['detail'])][0] += s['hi'] - s['lo']
        kinds[(s['region'], s['detail'])][1] += 1
    for (region, detail), (n, k) in sorted(kinds.items(), key=lambda kv: -kv[1][0]):
        print(f'  {n:7d}    {region:9s} {k:3d} range{"s" if k > 1 else " "}  {detail}')
    if a.verbose:
        for s in copied:
            print(f'    {s["lo"]:#x}-{s["hi"]:#x} {s["hi"] - s["lo"]:6d}  {s["region"]:9s} {orig.near(s["lo"])}'
                  f'  [{s["detail"]}]')

    bad = [(y['name'], y['value']) for y in elf.syms
           if y['bind'] == 'STB_GLOBAL' and y['sec'] and y['sec'].startswith(('.t_', '.d_'))
           and y['name'] in orig.symbols and y['value'] != orig.symbols[y['name']]]
    checked = sum(1 for y in elf.syms if y['bind'] == 'STB_GLOBAL' and y['sec']
                  and y['sec'].startswith(('.t_', '.d_')) and y['name'] in orig.symbols)
    print(f'global symbols from our objects at the original address: {checked - len(bad)}/{checked}')
    for n, v in bad[:10]:
        print(f'  {n}: ours {v:#x}, original {orig.symbols[n]:#x}')
    if same != total:
        diffs, i = [], 0
        while i < total:
            if rebuilt[i] == orig.raw[i]:
                i += 1
                continue
            j = i
            while j < total and rebuilt[j] != orig.raw[j]:
                j += 1
            diffs.append((j - i, i))
            i = j
        print('largest differing ranges:')
        for n, i in sorted(diffs, reverse=True)[:10]:
            addr = orig.base + i - 0x800
            owner = next((s['detail'] for s in segs if s['lo'] <= addr < s['hi']), 'header')
            print(f'  {n:6d} bytes at {addr:#x} ({orig.near(addr)}) in {owner}')

    manifest = dict(identical=same, total=total, symbols_checked=checked, symbols_wrong=[n for n, _ in bad],
                    text={t: hex(v) for t, v in sorted(text.items())},
                    text_not_placed={t: [hex(v[0]) if v[0] else None, v[1]] for t, v in rejected.items()},
                    data={f'{t} {s}': dict(addr=hex(v['addr']), how=v['how']) for (t, s), v in sorted(placed.items())},
                    data_not_placed=[list(u) for u in unplaced], derived={n: hex(v) for n, v in sorted(extern.items())},
                    segments=[dict(s, lo=hex(s['lo']), hi=hex(s['hi'])) for s in segs])
    (a.work / 'manifest.json').write_text(json.dumps(manifest, indent=1) + '\n')
    return same == total and not bad


if __name__ == '__main__':
    main()

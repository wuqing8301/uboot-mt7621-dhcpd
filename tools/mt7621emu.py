#!/usr/bin/env python3
"""MT7621 NOR U-Boot execution triage with Unicorn, not a board certification.

Inspired by tools/mt7620emu.py in the user's MT7620 tree. Physical mappings
are used because Unicorn translates MIPS KSEG0/KSEG1 itself. Main-stage mode
explicitly assumes working DDR and host-decompresses the verified NOR payload.
No U-Boot functions are replaced with success-returning stubs.
"""
import argparse
import collections
import hashlib
import json
import lzma
from pathlib import Path
import struct
import sys
import time
import zlib

import unicorn as U
from unicorn import mips_const as M

FLASH_BASE = 0x1fc00000
FLASH_SIZE = 0x1000000
FLASH_WINDOW = 0x400000
RAM_SIZE = 0x1c000000
SYS = 0x1e000000
SPI = SYS + 0xb00
UART = SYS + 0xc00


def uimage(data, offset=0):
    if len(data) < offset + 64:
        raise ValueError('truncated uImage header')
    hdr = bytearray(data[offset:offset + 64])
    h = struct.unpack('>7I4B32s', hdr)
    if h[0] != 0x27051956:
        raise ValueError('bad uImage magic')
    hdr[4:8] = bytes(4)
    if zlib.crc32(hdr) != h[1]:
        raise ValueError('bad uImage header CRC')
    body = data[offset + 64:offset + 64 + h[3]]
    if len(body) != h[3] or zlib.crc32(body) != h[6]:
        raise ValueError('bad/truncated uImage data CRC')
    return h, body


def inspect_image(image):
    if not 0x10040 <= len(image) <= 0x40000:
        raise ValueError('expected complete RE-CP-02 NOR image within 256 KiB')
    magic, spl_end, alignment, reserved = struct.unpack_from('<4I', image, 0x40)
    if magic != 0x31323637 or alignment != 0x10000 or not 0x80 < spl_end <= alignment:
        raise ValueError('invalid MT7621 ROM configuration')
    # The uncompressed XLOADER is embedded immediately after TPL. Its end
    # must agree with the size patched into the ROM configuration.
    candidates = []
    for off in range(0x50, spl_end - 63, 4):
        if image[off:off + 4] == b'\x27\x05\x19\x56':
            size = struct.unpack_from('>I', image, off + 12)[0]
            if off + 64 + size == spl_end:
                sh, sb = uimage(image, off)
                if sh[8:11] != (5, 5, 0):
                    raise ValueError('expected uncompressed MIPS XLOADER')
                candidates.append(off)
    if len(candidates) != 1:
        raise ValueError('missing/ambiguous embedded SPL uImage')
    h, packed = uimage(image, alignment)
    if h[8:11] != (5, 5, 3):
        raise ValueError('expected MIPS LZMA U-Boot payload')
    if h[4] != 0x80200000 or h[5] != 0x80200000:
        raise ValueError('unexpected main-stage load/entry address')
    return h, lzma.decompress(packed), {'rom_size': hex(spl_end),
        'spl_header_offset': hex(candidates[0]), 'main_header_offset': hex(alignment),
        'spl_header_and_data_crc': 'PASS', 'main_header_and_data_crc': 'PASS'}


def elf_symbols(path, raw, load):
    """Only accept symbols whose ELF .text matches the actual NOR payload."""
    data = Path(path).read_bytes()
    if data[:6] != b'\x7fELF\x01\x01':
        raise ValueError('expected little-endian ELF32')
    e = struct.unpack_from('<16sHHIIIIIHHHHHH', data)
    if e[2] != 8:
        raise ValueError('expected MIPS ELF')
    sections = [struct.unpack_from('<10I', data, e[6] + i * e[11])
                for i in range(e[12])]
    names_sec = sections[e[13]]
    names = data[names_sec[4]:names_sec[4] + names_sec[5]]
    symbols, text = {}, None
    for s in sections:
        name = names[s[0]:].split(b'\0', 1)[0]
        if name == b'.text':
            text = (s[3], s[5])
            start = s[3] - load
            if start < 0 or data[s[4]:s[4] + s[5]] != raw[start:start + s[5]]:
                raise ValueError('ELF .text does not match this NOR image')
        if s[1] == 2:
            st = sections[s[6]]
            strings = data[st[4]:st[4] + st[5]]
            for off in range(s[4], s[4] + s[5], s[9]):
                n, value, size, info, other, shndx = struct.unpack_from('<IIIBBH', data, off)
                if n and shndx:
                    symbols[strings[n:].split(b'\0', 1)[0].decode()] = value
    if text is None:
        raise ValueError('ELF has no .text')
    return symbols, text


class Nor:
    """Synchronous single-CS NOR model; writes never touch the input file."""
    def __init__(self, data):
        self.data = data
        self.tx = bytearray()
        self.rxpos = 0
        self.wel = False
        self.changes = []
        self.commands = collections.Counter()

    def begin(self):
        self.tx.clear()
        self.rxpos = 0

    def read(self, count):
        if not self.tx:
            raise ValueError('SPI receive without an opcode')
        op = self.tx[0]
        if op == 0x9f:
            result = (b'\x20\x40\x18' + bytes(32))[self.rxpos:self.rxpos + count]
        elif op == 0x05:
            result = bytes([2 if self.wel else 0]) * count
        elif op in (0x35, 0x15):
            result = bytes(count)
        elif op in (0x03, 0x0b):
            if len(self.tx) < (5 if op == 0x0b else 4):
                raise ValueError('incomplete SPI read address')
            addr = int.from_bytes(self.tx[1:4], 'big') + self.rxpos
            if addr + count > len(self.data):
                raise ValueError('SPI read outside NOR')
            result = bytes(self.data[addr:addr + count])
        else:
            raise ValueError('unmodelled SPI read opcode 0x%02x' % op)
        self.rxpos += count
        return result.ljust(count, b'\xff')

    def end(self):
        if not self.tx:
            return
        op = self.tx[0]
        self.commands[op] += 1
        if op == 0x06:
            self.wel = True
        elif op == 0x04:
            self.wel = False
        elif op in (0x02, 0x20, 0xd8):
            if not self.wel or len(self.tx) < 4:
                raise ValueError('invalid NOR write/erase transaction')
            addr = int.from_bytes(self.tx[1:4], 'big')
            count = len(self.tx) - 4 if op == 2 else (4096 if op == 0x20 else 65536)
            if addr + count > len(self.data):
                raise ValueError('NOR mutation outside chip')
            if op == 2:
                if addr // 256 != (addr + count - 1) // 256:
                    raise ValueError('page program crosses page boundary')
                for i, value in enumerate(self.tx[4:]):
                    self.data[addr + i] &= value
            else:
                if addr % count:
                    raise ValueError('unaligned NOR erase')
                self.data[addr:addr + count] = b'\xff' * count
            self.changes.append({'opcode': hex(op), 'offset': hex(addr), 'length': count})
            self.wel = False
        elif op not in (0x9f, 0x05, 0x35, 0x15, 0x03, 0x0b):
            raise ValueError('unmodelled SPI opcode 0x%02x' % op)


class Soc:
    def __init__(self, flash):
        self.nor = Nor(flash)
        self.regs = {SYS + 0x0c: 0x30103, SYS + 0x10: 3 << 6,
                     SYS + 0x2c: 1 << 30, SYS + 0x44: 0x101,
                     SYS + 0x5648: 21 << 4, SYS + 0x5618: (2 << 12) | (53 << 4),
                     SYS + 0x5604: 2, SYS + 0x620: 0xffffffff}
        self.console = bytearray()
        self.input = collections.deque()
        self.reads = collections.Counter()
        self.writes = collections.Counter()
        self.unmodelled = collections.Counter()
        self.mdio = {}

    def read(self, uc, off, size, base):
        addr = base + off
        self.reads[addr] += 1
        if addr == UART + 0x14:
            return 0x60 | bool(self.input)
        if addr == UART and not self.regs.get(UART + 0xc, 0) & 0x80:
            return self.input.popleft() if self.input else 0
        if addr not in self.regs:
            self.unmodelled[addr] += 1
        return self.regs.get(addr, 0)

    def write(self, uc, off, size, value, base):
        addr = base + off
        self.writes[addr] += 1
        prev = self.regs.get(addr, 0)
        self.regs[addr] = value
        if addr == UART and not self.regs.get(UART + 0xc, 0) & 0x80:
            self.console.append(value & 255)
        elif addr == SPI + 0x38:
            if value and not prev:
                self.nor.begin()
            elif prev and not value:
                self.nor.end()
                # Mirror only the CPU-visible low 4 MiB flash aperture.
                for change in self.nor.changes[-1:]:
                    start = int(change['offset'], 16)
                    end = min(start + change['length'], FLASH_WINDOW)
                    if start < end:
                        uc.mem_write(FLASH_BASE + start, bytes(self.nor.data[start:end]))
        elif addr == SPI and value & 0x100:
            more = self.regs.get(SPI + 0x2c, 0)
            cmd_n, tx_n, rx_n = (more >> 24 & 63) // 8, (more & 511) // 8, (more >> 12 & 511) // 8
            if cmd_n:
                self.nor.tx.extend(self.regs.get(SPI + 4, 0).to_bytes(4, 'big')[4 - cmd_n:])
            fifo = b''.join(self.regs.get(SPI + 8 + i * 4, 0).to_bytes(4, 'little') for i in range(8))
            self.nor.tx.extend(fifo[:tx_n])
            if rx_n:
                result = self.nor.read(rx_n).ljust(32, b'\0')
                for i in range(8):
                    self.regs[SPI + 8 + i * 4] = int.from_bytes(result[i * 4:i * 4 + 4], 'little')
            self.regs[SPI] = value & ~0x10100
        elif addr == 0x1e110004 and value & (1 << 31):
            phy, reg, cmd = value >> 20 & 31, value >> 25 & 31, value >> 18 & 3
            if cmd == 1:
                self.mdio[phy, reg] = value & 0xffff
            datum = self.mdio.get((phy, reg), 0)
            self.regs[addr] = (value & ~0x8000ffff) | datum
        elif SYS + 0x630 <= addr < SYS + 0x640:
            data = addr - 0x10
            self.regs[data] = self.regs.get(data, 0) | value
        elif SYS + 0x640 <= addr < SYS + 0x650:
            data = addr - 0x20
            self.regs[data] = self.regs.get(data, 0) & ~value


def run(args):
    image = args.image.read_bytes()
    h, raw, image_checks = inspect_image(image)
    load, entry = h[4], h[5]
    symbols, code = elf_symbols(args.elf, raw, load) if args.elf else ({}, (load, len(raw)))
    flash = bytearray(b'\xff' * FLASH_SIZE)
    flash[:len(image)] = image
    if args.firmware:
        fw = args.firmware.read_bytes()
        uimage(fw)
        if len(fw) > FLASH_SIZE - 0x90000:
            raise ValueError('firmware exceeds partition')
        flash[0x90000:0x90000 + len(fw)] = fw
    if args.environment == 'console':
        env = b'bootcmd=echo EMU_BOOT_READY\0bootdelay=0\0ethaddr=02:00:00:76:21:02\0\0'
        env = env.ljust(0xfffc, b'\0')
        flash[0x40000:0x50000] = struct.pack('<I', zlib.crc32(env)) + env
    initial = bytes(flash)
    soc = Soc(flash)
    uc = U.Uc(U.UC_ARCH_MIPS, U.UC_MODE_MIPS32 | U.UC_MODE_LITTLE_ENDIAN)
    uc.ctl_set_cpu_model(M.UC_CPU_MIPS32_34KF)
    uc.mem_map(0, RAM_SIZE)
    uc.mem_map(FLASH_BASE, FLASH_WINDOW, U.UC_PROT_READ | U.UC_PROT_EXEC)
    uc.mem_write(FLASH_BASE, bytes(flash[:FLASH_WINDOW]))
    regions = [(SYS, 0x200000), (0x1fbc0000, 0x40000)]
    if args.stage == 'reset':
        # FE SRAM used for the early stack. This is a storage model only.
        regions = [(SYS, 0x108000), (0x1e10e000, 0xf2000), (0x1fbc0000, 0x40000)]
        uc.mem_map(0x1e108000, 0x6000)
    for base, size in regions:
        uc.mmio_map(base, size,
                    lambda u, o, s, ud, b=base: soc.read(u, o, s, b), None,
                    lambda u, o, s, v, ud, b=base: soc.write(u, o, s, v, b), None)
    if args.stage == 'main':
        uc.mem_write(load & 0x1fffffff, raw)
    else:
        entry = 0xbfc00000
    milestones, recent, blocks = [], collections.deque(maxlen=32), collections.Counter()
    state = {'reason': None, 'reloc': None, 'insn_estimate': 0, 'clock_reads': 0,
             'pending_count': None, 'cp0_overrides': collections.Counter()}

    def clock_read(u, addr, size, reg):
        # CP0 Count is virtual time, not a replacement of a U-Boot function.
        state['clock_reads'] += 1
        state['pending_count'] = (reg, (state['clock_reads'] * 44000) & 0xffffffff)

    def apply_count(u, addr=0, size=0, _=None):
        # Apply after the instruction. Never change PC: mfc0 may be in a
        # branch delay slot, where PC += 4 would silently discard the branch.
        if state['pending_count']:
            reg, value = state['pending_count']
            u.reg_write(reg, value)
            state['pending_count'] = None

    def fixed_cp0_read(u, addr, size, spec):
        reg, value, name = spec
        state['cp0_overrides'][name] += 1
        state['pending_count'] = (reg, value)

    def unsupported_cache(u, addr, size, _):
        state['reason'] = ('reset path reached cache initialization at 0x%08x; '
                           'MT7621 cache/locked-L2 SRAM model is not implemented' % addr)
        u.emu_stop()

    def install_count_hooks(base, data):
        # Register before Unicorn translates these basic blocks. Adding a
        # code hook from inside its first block callback can miss cached TBs.
        for off in range(0, len(data) - 3, 4):
            word = int.from_bytes(data[off:off + 4], 'little')
            if args.stage == 'reset' and word >> 26 == 0x2f:
                uc.hook_add(U.UC_HOOK_CODE, unsupported_cache, None, base + off, base + off)
            if word & 0xffe0ffff == 0x40004800:
                reg = getattr(M, 'UC_MIPS_REG_%d' % (word >> 16 & 31))
                uc.hook_add(U.UC_HOOK_CODE, clock_read, reg, base + off, base + off)
                uc.hook_add(U.UC_HOOK_CODE, apply_count, None, base + off + 4, base + off + 4)
            elif args.stage == 'reset' and word & 0xffe0ffff in (0x40007801, 0x40007803):
                # Model boot CPU0 and the fixed MT7621 CM address, not a
                # secondary core selected by Unicorn's generic CPU defaults.
                ebase = word & 0xffe0ffff == 0x40007801
                spec = (getattr(M, 'UC_MIPS_REG_%d' % (word >> 16 & 31)),
                        0x80000000 if ebase else 0x1fbf800,
                        'EBase CPU0' if ebase else 'CMGCRBase')
                uc.hook_add(U.UC_HOOK_CODE, fixed_cp0_read, spec, base + off, base + off)
                uc.hook_add(U.UC_HOOK_CODE, apply_count, None, base + off + 4, base + off + 4)

    install_count_hooks(load if args.stage == 'main' else 0xbfc00000,
                        raw[:code[1]] if args.stage == 'main' else image)

    def block(u, addr, size, _):
        apply_count(u)
        recent.append(addr)
        blocks[addr] += 1
        state['insn_estimate'] += size // 4
        if args.stage == 'main':
            if addr == symbols.get('relocate_code'):
                state['reloc'] = u.reg_read(M.UC_MIPS_REG_A2)
                milestones.append('relocate_code entered')
                install_count_hooks(state['reloc'], raw[:code[1]])
            relocated = state['reloc']
            normalized = addr - relocated + load if relocated and relocated <= addr < relocated + len(raw) else addr
            if not code[0] <= normalized < code[0] + code[1]:
                state['reason'] = 'execution outside verified .text at 0x%08x' % addr
                u.emu_stop()
                return
            for name in ('board_init_r', 'main_loop', 'cli_loop', 'hang', 'panic'):
                if normalized == symbols.get(name) and name not in milestones:
                    milestones.append(name)
                    if name in ('hang', 'panic'):
                        state['reason'] = 'U-Boot reached ' + name
                        u.emu_stop()

    uc.hook_add(U.UC_HOOK_BLOCK, block)
    def fault(u, access, addr, size, value, _):
        state['reason'] = 'memory fault type=%d address=0x%08x pc=0x%08x' % (access, addr, u.reg_read(M.UC_MIPS_REG_PC))
        return False
    uc.hook_add(U.UC_HOOK_MEM_INVALID, fault)
    sent, shown, pc, count = 0, 0, entry, 0
    started = time.monotonic()
    commands = list(args.command or [])
    if args.commands_file:
        commands += [line for line in args.commands_file.read_text(encoding='utf8').splitlines()
                     if line.strip() and not line.lstrip().startswith('#')]
    prompts = 0
    try:
        while count < args.max_insn and time.monotonic() - started < args.timeout:
            uc.emu_start(pc, 0, count=args.step)
            pc = uc.reg_read(M.UC_MIPS_REG_PC)
            count += args.step
            if len(soc.console) > shown:
                sys.stdout.write(soc.console[shown:].decode('utf8', 'replace'))
                sys.stdout.flush()
                shown = len(soc.console)
            if state['reason']:
                break
            prompts = bytes(soc.console).count(b'=> ')
            if prompts > sent:
                if sent < len(commands):
                    soc.input.extend((commands[sent] + '\r').encode())
                    sent += 1
                else:
                    state['reason'] = 'console scenario completed'
                    break
    except (U.UcError, ValueError) as exc:
        state['reason'] = state['reason'] or str(exc)
        pc = uc.reg_read(M.UC_MIPS_REG_PC)
    state['reason'] = state['reason'] or 'instruction/time budget exhausted (inconclusive)'
    expectations = {text: text in soc.console.decode('utf8', 'replace') for text in args.expect}
    forbidden = {text: text in soc.console.decode('utf8', 'replace') for text in args.forbid}
    report = {
        'image': str(args.image), 'sha256': hashlib.sha256(image).hexdigest(),
        'image_checks': image_checks,
        'elf_sha256': hashlib.sha256(args.elf.read_bytes()).hexdigest() if args.elf else None,
        'firmware_sha256': hashlib.sha256(args.firmware.read_bytes()).hexdigest() if args.firmware else None,
        'elf_text_verified': bool(args.elf),
        'stage': args.stage, 'unicorn': U.__version__, 'cpu_model': '34Kf (not an MT7621 1004Kc model)',
        'environment': args.environment, 'stop': state['reason'], 'pc': hex(pc),
        'milestones': milestones, 'relocation_base': hex(state['reloc']) if state['reloc'] else None,
        'elapsed_seconds': round(time.monotonic() - started, 3),
        'instructions_estimate': state['insn_estimate'], 'virtual_count_reads': state['clock_reads'],
        'cp0_overrides': dict(state['cp0_overrides']),
        'console': soc.console.decode('utf8', 'replace'), 'commands': commands,
        'expectations': expectations, 'forbidden_output': forbidden,
        'flash_mutations': soc.nor.changes, 'spi_opcodes': {hex(k): v for k, v in soc.nor.commands.items()},
        'uboot_unchanged': initial[:0x40000] == flash[:0x40000],
        'factory_unchanged': initial[0x50000:0x90000] == flash[0x50000:0x90000],
        'firmware_unchanged': initial[0x90000:] == flash[0x90000:],
        'recent_blocks': [hex(x) for x in recent],
        'unmodelled_mmio_reads': {hex(k): v for k, v in soc.unmodelled.items()},
        'coverage_limits': ['DDR assumed initialized in main-stage mode',
                            'host LZMA extraction in main-stage mode; SPL decompressor not tested',
                            'no DDR training, cache/coherency, secondary cores or electrical timing model',
                            'MDIO/register stubs do not test Ethernet traffic or Web recovery',
                            'unknown MMIO reads return zero and are reported',
                            'not proof of safe flashing or successful physical boot'],
    }
    report['verdict'] = 'MAIN_STAGE_SCENARIO_COMPLETED' if (args.stage == 'main' and args.elf and
        state['reason'] == 'console scenario completed' and 'board_init_r' in milestones and 'cli_loop' in milestones
        and all(expectations.values()) and not any(forbidden.values())) else 'INCONCLUSIVE'
    print('\n[emulator] ' + report['verdict'] + ': ' + state['reason'])
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n', encoding='utf8')
    return 0 if report['verdict'] == 'MAIN_STAGE_SCENARIO_COMPLETED' else 2


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('image', type=Path)
    ap.add_argument('--elf', type=Path, help='matching main U-Boot ELF for verified code bounds/symbols')
    ap.add_argument('--stage', choices=('main', 'reset'), default='main')
    ap.add_argument('--environment', choices=('console', 'erased'), default='console')
    ap.add_argument('--firmware', type=Path)
    ap.add_argument('--command', action='append')
    ap.add_argument('--commands-file', type=Path, help='one UART command per line')
    ap.add_argument('--expect', action='append', default=[], help='required console substring')
    ap.add_argument('--forbid', action='append', default=[], help='console substring that fails the scenario')
    ap.add_argument('--report', type=Path)
    ap.add_argument('--max-insn', type=int, default=30000000)
    ap.add_argument('--step', type=int, default=100000)
    ap.add_argument('--timeout', type=float, default=90)
    args = ap.parse_args()
    try:
        return run(args)
    except (ValueError, OSError, lzma.LZMAError) as exc:
        print('Image/setup rejected: ' + str(exc), file=sys.stderr)
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps({'verdict': 'REJECTED', 'stop': str(exc),
                                              'image': str(args.image)}, indent=2) + '\n')
        return 1


if __name__ == '__main__':
    sys.exit(main())

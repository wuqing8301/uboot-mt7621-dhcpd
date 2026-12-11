#!/usr/bin/env python3
"""Regression checks, optionally executing the actual archived bootloader."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mt7621emu import Nor, inspect_image, elf_symbols


class FlashModelTests(unittest.TestCase):
    def setUp(self):
        self.nor = Nor(bytearray(b'\xff' * 0x20000))

    def transaction(self, tx):
        self.nor.begin()
        self.nor.tx.extend(tx)
        self.nor.end()

    def test_write_requires_enable(self):
        with self.assertRaises(ValueError):
            self.transaction(b'\x02\0\0\0\x12')
        self.assertEqual(self.nor.data[0], 255)

    def test_program_only_clears_bits_and_erase_restores(self):
        self.transaction(b'\x06')
        self.transaction(b'\x02\0\0\0\x55')
        self.transaction(b'\x06')
        self.transaction(b'\x02\0\0\0\xaa')
        self.assertEqual(self.nor.data[0], 0)
        self.transaction(b'\x06')
        self.transaction(b'\xd8\0\0\0')
        self.assertEqual(self.nor.data[0], 255)

    def test_reject_cross_page_and_unaligned_erase(self):
        self.transaction(b'\x06')
        with self.assertRaises(ValueError):
            self.transaction(b'\x02\0\0\xff\0\0')
        with self.assertRaises(ValueError):
            self.transaction(b'\xd8\0\0\x01')

    def test_jedec_and_incremental_reads(self):
        self.nor.begin()
        self.nor.tx.extend(b'\x9f')
        self.assertEqual(self.nor.read(3), b'\x20\x40\x18')
        self.nor.data[0:4] = b'abcd'
        self.nor.begin()
        self.nor.tx.extend(b'\x03\0\0\0')
        self.assertEqual(self.nor.read(2), b'ab')
        self.assertEqual(self.nor.read(2), b'cd')


def integration(args):
    image = args.image.read_bytes()
    h, raw, checks = inspect_image(image)
    elf_symbols(args.elf, raw, h[4])
    negative = {}
    for label, offset in [('ROM configuration', 0x40), ('main header', 0x10004),
                          ('main payload', 0x10040),
                          ('SPL payload', int(checks['spl_header_offset'], 16) + 64)]:
        bad = bytearray(image)
        bad[offset] ^= 1
        try:
            inspect_image(bad)
        except ValueError:
            negative[label] = 'rejected'
        else:
            raise AssertionError('corrupt ' + label + ' accepted')
    with tempfile.TemporaryDirectory() as tmp:
        # A valid ELF with different .text must not provide trusted symbols.
        badelf = bytearray(args.elf.read_bytes())
        marker = badelf.find(raw[:32])
        assert marker >= 0
        badelf[marker] ^= 1
        path = Path(tmp) / 'wrong.elf'
        path.write_bytes(badelf)
        try:
            elf_symbols(path, raw, h[4])
        except ValueError:
            negative['mismatched ELF'] = 'rejected'
        else:
            raise AssertionError('mismatched ELF accepted')
    out = args.output
    out.mkdir(parents=True, exist_ok=True)
    base = [sys.executable, str(Path(__file__).with_name('mt7621emu.py')),
            str(args.image), '--elf', str(args.elf), '--firmware', str(args.firmware),
            '--max-insn', '150000000', '--timeout', '120']
    reports = {}
    for name in ('smoke', 'kernel', 'reset'):
        cmd = base + ['--report', str(out / ('emu-' + name + '.json'))]
        if name == 'reset':
            cmd += ['--stage', 'reset']
        else:
            cmd += ['--commands-file', str(Path(__file__).with_name('mt7621emu-' + name + '.txt')),
                    '--forbid', '## Error:', '--forbid', 'Unknown command', '--forbid', 'Bad Data CRC']
            if name == 'smoke':
                for text in ('Model: JDCloud RE-CP-02', '0x00f70000',
                             'emu_test=RE_CP_02_ENV_ROUNDTRIP', 'EMU_SMOKE_DONE'):
                    cmd += ['--expect', text]
            else:
                cmd += ['--expect', 'Verifying Checksum ... OK', '--expect', 'EMU_KERNEL_CHECK_DONE']
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=150)
        (out / ('emu-' + name + '.log')).write_bytes(result.stdout)
        r = json.loads((out / ('emu-' + name + '.json')).read_text())
        reports[name] = r
        if name == 'reset':
            assert result.returncode == 2 and r['verdict'] == 'INCONCLUSIVE', r
            assert 'cache/locked-L2' in r['stop'], r['stop']
        else:
            assert result.returncode == 0 and r['verdict'] == 'MAIN_STAGE_SCENARIO_COMPLETED', r
            assert r['elf_text_verified'] and r['virtual_count_reads'] > 0
            assert r['uboot_unchanged'] and r['factory_unchanged'] and r['firmware_unchanged']
            assert all(r['expectations'].values()) and not any(r['forbidden_output'].values())
        print(name + ': ' + r['verdict'] + ' -- ' + r['stop'], flush=True)
    changes = reports['smoke']['flash_mutations']
    assert changes, 'saveenv did not mutate model Flash'
    assert all(0x40000 <= int(c['offset'], 16) and
               int(c['offset'], 16) + c['length'] <= 0x50000 for c in changes)
    summary = {'image_sha256': reports['smoke']['sha256'], 'negative_tests': negative,
               'smoke': 'PASS under model assumptions', 'kernel_crc_in_guest': 'PASS',
               'saveenv_write_range': '0x40000..0x4ffff only',
               'uboot_factory_firmware_unchanged': True,
               'reset_path': reports['reset']['stop'],
               'safe_to_flash': 'NOT ESTABLISHED: DDR/cache/SPL and physical board remain unverified'}
    (out / 'emu-summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print('Corruption/ELF negative tests: PASS; protected partition comparisons: PASS')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--image', type=Path)
    ap.add_argument('--elf', type=Path)
    ap.add_argument('--firmware', type=Path)
    ap.add_argument('--output', type=Path, default=Path('archive'))
    args = ap.parse_args()
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(FlashModelTests)
    if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
        sys.exit(1)
    if args.image:
        if not args.elf or not args.firmware:
            ap.error('--image requires --elf and --firmware')
        integration(args)

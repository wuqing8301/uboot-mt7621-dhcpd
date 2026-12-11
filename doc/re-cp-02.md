# JDCloud RE-CP-02

For binary simulation results and commands, see [Unicorn emulator checks](mt7621-emulator.md).

## Web result retry fix

`archive/web-fix/u-boot-re-cp-02-web-fix.bin` fixes duplicate `/result` requests:
the first query performs the upgrade and caches its outcome; subsequent queries
return that same outcome without writing Flash again. Successful response close
callbacks finish the network loop, allowing `do_httpd` to reboot (or boot the
uploaded initramfs) outside TCP cleanup. A new upload invalidates older sessions.

This image is 213,511 bytes (`0x34207`), CRC32 `5e1d1eeb`, SHA256
`3ff7fc73715707488998495e0854c47ac1c63ab1ad9d681d6ba99179fdc999ca`.
TPL and the embedded SPL payload match the previous modern-UI image byte for byte.
Button handling is unchanged: use `bootcmd=mtkautoboot` for Reset/WPS recovery.
The host handler regression tests and Unicorn main-stage checks passed.
The user also confirmed successful on-device testing of this Web fix.

Run the handler tests with `python3 tools/test_failsafe_result.py`. They compile
the production upload/result functions with Flash/network test doubles and cover
duplicate success/failure queries, stale close callbacks, empty uploads, initramfs,
and allocation failure. They do not simulate HTTP packets or physical Flash.

The board profile now explicitly disables `FAILSAFE_LEGACY_MODE` and
`FAILSAFE_LEGACY_UI`, selecting the repository's modern HTML/JS/CSS interface
and backup support. The original 195,696-byte image used the template's legacy
UI. The modern image is archived separately under `archive/modern/` and copied
to `D:/Project/re-cp-02/u-boot-re-cp-02-modern.bin` (213,369 bytes).
Its CRC32 is `20c39c2a`, SHA256 is
`5317c0aa3f892540042f117a5d048a2cf930c35085abee160816835fc0dd4e58`.
The TPL bytes and embedded SPL payload are identical to the original image
that the user successfully booted on hardware. Main-stage emulator scenarios,
Flash environment roundtrip, kernel CRC and loadx/loady command checks also
passed for this new image; its modern Web interface has not yet been tested on
the physical device. Use the new image's own length `0x34179` when writing or
comparing it; do not reuse the old `0x2fc70` length.

This profile targets the 16 MiB SPI NOR / 512 MiB DDR3 RE-CP-02.
Hardware reference:
[OpenWrt v25.12.2 DTS](https://github.com/openwrt/openwrt/blob/v25.12.2/target/linux/ramips/dts/mt7621_jdcloud_re-cp-02.dts).
The dedicated DTS uses this U-Boot tree's bindings, not Linux's DSA or
nvmem bindings. GPIO recovery handling remains in the existing board code.

| Setting | Value |
| --- | --- |
| CPU | 880 MHz |
| DDR3 | 512 MiB profile, 1066 MT/s (existing repository timing) |
| Serial | 115200 baud |
| SPI clock | 10 MHz |
| U-Boot | `0x000000`, length `0x040000` |
| Environment | `0x040000`, length `0x010000` |
| Factory | `0x050000`, length `0x040000` |
| Firmware | `0x090000`, length `0xf70000` |
| Reset | GPIO18, active low |
| WPS / TFTP recovery button | GPIO15, active low |
| Recovery status LEDs | GPIO6 red / GPIO7 blue, active low |

UART3, JTAG and WDT pins are muxed to GPIO for the LEDs and buttons.
The green LED on GPIO8 has no assigned recovery role. SD/MMC and USB are
disabled; this profile does not add storage-card support. The HTTP upload
implementation is unchanged. Ethernet uses the existing MT7621 switch driver;
it does not import OpenWrt's Linux port/VLAN configuration or factory-MAC reader.
An existing valid `ethaddr` is retained, otherwise the driver's random MAC
fallback is used.

## Build

Install the dependencies from the repository README, including Python 2.7.
This profile was built with GCC 12.3.0, Python 2.7.18 and SWIG 4.0.2.
Newer SWIG releases may be incompatible with this tree's old pylibfdt wrappers.
On Windows, build in WSL's Linux filesystem rather than `/mnt/c` or `/mnt/d`:
U-Boot uses both `SPL` and `spl`, and its Git symbolic links must be preserved
(in particular `tools/binman/binman` must point to `binman.py`).
Use the provided OpenWrt MIPS little-endian toolchain:

```sh
BOARD=jdcloud_re-cp-02 ./build.sh
```

For a toolchain outside the default sibling directory, set `CROSS_COMPILE`
to its absolute executable prefix; `STAGING_DIR` can also be overridden.
Ensure `python2.7` is on `PATH`. For example:

```sh
export CROSS_COMPILE=/path/to/toolchain/bin/mipsel-openwrt-linux-
BOARD=jdcloud_re-cp-02 ./build.sh
```

The board argument file loads `jdcloud_re-cp-02.config` to select the
dedicated DTS and environment location. The build stops on errors and rejects
a final image larger than the 256 KiB U-Boot partition. Outputs are in
`archive/`; the NOR image is named `u-boot-mt7621_jdcloud_re-cp-02_md5-*.bin`.
The separate `.img` is not the complete NOR bootloader image.

## Initial hardware verification

Back up the existing U-Boot, environment and Factory partitions before replacing
the bootloader. Flash only the U-Boot partition with the complete `.bin` image.
Compilation and image-size checks do not replace testing on the physical board.

The default recovery address is `192.168.1.1`, with TFTP server `192.168.1.2`.
An existing environment at `0x40000` takes precedence: an old `ipaddr` of
`192.168.68.1` will remain in effect. Likewise, an existing
`bootcmd=mtkboardboot` skips this tree's `mtkautoboot` button/menu handling.
From the serial console, use `printenv bootcmd ipaddr serverip mtdparts`
to inspect settings first.
To adopt the new button/menu path while retaining other settings:

```text
setenv bootcmd mtkautoboot
saveenv
```

Verify the serial model is `JDCloud RE-CP-02`, the flash is detected as 16 MiB,
the partition offsets match the table, and official sysupgrade firmware boots
from `0x90000`. Then test Reset/Web recovery, WPS/TFTP recovery, LEDs and the
physical LAN ports. The 448 MiB U-Boot DRAM display can reflect this platform's
`0x1c000000` mapped-memory limit; the build uses the 512 MiB DDR profile.

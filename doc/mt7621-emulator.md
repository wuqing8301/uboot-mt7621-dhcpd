# RE-CP-02 Unicorn 模拟检查

模拟器位于 `tools/mt7621emu.py`，参考了 MT7620 项目的内存映射和串口捕获方式，
针对本项目的 MT7621 NOR 镜像重新实现。它运行真实二进制的 MIPS 指令，
不以直接返回成功的函数桩替换 U-Boot 初始化、重定位、CRC 或 Flash 驱动。
模拟过程中不会连接路由器，也不会修改输入镜像文件。

## 已验证的本次镜像

`archive/u-boot-mt7621_jdcloud_re-cp-02_md5-e0b658f8c8385d02f129e24df6bc68fa.bin`

SHA256：`8ff95d106489af013dbad17739918f048c36753e369d31e8033525739c565f61`

| 检查 | 结果 |
| --- | --- |
| ROM 配置、嵌入 SPL 和主程序 uImage CRC | 通过 |
| ELF 的 .text 与实际镜像匹配 | 通过 |
| 主程序初始化、实际重定位及命令行 | 通过；重定位地址 `0x9bfa0000` |
| XM25QH128C 识别、SPI 驱动读取内核镜像头 | 通过 |
| `mtdparts` 分区偏移 | 与 RE-CP-02 配置一致 |
| `saveenv`、Flash 回读、CRC 校验导入环境变量 | 通过；仅写 `0x40000..0x4ffff` |
| U-Boot、Factory、firmware 内容比较 | 上述保存环境变量操作没有改变这三个分区 |
| U-Boot 内执行 `iminfo 0xbfc90000` | 官方 25.12.2 内核 CRC 通过 |
| 损坏 ROM 配置、SPL、主程序及错误 ELF | 5 项拒绝测试通过 |
| 从复位向量运行 | 到 `0xbfc008b0` 的 cache 初始化，后续未覆盖 |

详细结果：`archive/emu-summary.json`；串口记录：`archive/emu-smoke.log`、
`archive/emu-kernel.log`；复位入口记录：`archive/emu-reset.json`。
探索性的 `emu-autoboot.json` 记录了空环境时进入默认启动菜单、校验内核成功，
随后在内核解压期间用完预算的过程；它不是一次完整启动通过记录。
按任务范围没有继续模拟 Linux。

## 运行

在 WSL/Linux 中，从仓库根目录运行：

```sh
image=archive/u-boot-mt7621_jdcloud_re-cp-02_md5-e0b658f8c8385d02f129e24df6bc68fa.bin
bash emu-check.sh "$image" --report archive/emu-main.json
```

包装脚本在独立 venv 安装 `unicorn==2.1.4`，自动寻找镜像旁的 `u-boot.elf`，
且模拟器会验证 ELF 代码与镜像匹配。也可以显式指定 `--elf`。
本机已有的 Python 可直接复用：

```sh
export MT7621EMU_PYTHON=/home/dengxh/.cache/mt7620emu/venv/bin/python
bash emu-check.sh "$image" --report archive/emu-main.json
```

完整的现有测试（不启动 Linux）：

```sh
"$MT7621EMU_PYTHON" tools/test_mt7621emu.py \
  --image "$image" --elf archive/u-boot.elf \
  --firmware /mnt/d/Project/re-cp-02/openwrt-25.12.2-ramips-mt7621-jdcloud_re-cp-02-squashfs-sysupgrade.bin \
  --output archive
```

退出码：`0` 表示指定主程序场景在模型假设下完成；`1` 表示镜像/参数被拒绝；
`2` 表示未完成或未覆盖。只有没有跳飞、却没到命令行，也不会判为通过。

## 验证边界

默认 `main` 模式由宿主机校验并解压主程序，假设 DDR 已初始化，
从主程序真实入口 `0x80200000` 开始执行。默认环境是明确构造的测试环境：
`bootcmd=echo EMU_BOOT_READY`，用于进入命令行，不是读取设备上的真实环境。
`--environment erased` 可检查环境 CRC 失败后的默认配置路径。

CPU 使用 Unicorn 的 34Kf 模型；CP0 Count 使用虚拟时间，读值在指令执行后注入，
保留 MIPS 分支延迟槽行为。SPI NOR 是内存中的同步模型；MDIO 和部分寄存器是
简化模型，未建模的 MMIO 读返回 0 并全部记录。输出的时钟频率来自预设寄存器，
不是硬件测量。没有测试实际网络收发或 HTTP 恢复。

`reset` 模式从 `0xbfc00000` 执行；CPU0 的 EBase/CMGCRBase 使用显式模型值。
到 cache 初始化即停止，因为本工具未实现 MT7621 的 cache、锁定 L2 SRAM、
多核一致性和 DDR 训练。**主程序测试通过不能证明上电 TPL/SPL/DDR 一定工作，
不能作为“刷入必定不砖”的保证。** 本次没有对物理设备执行任何刷写。

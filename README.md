# zxic-sigmo-qmi

面向中兴微随身 Wi-Fi 的 Sigmo QMI 转译层，目前仍在开发，尚不能接入 Sigmo。

当前代码包含 QMUX 和 CTL 基础处理、部分 DMS 和 NAS 查询，以及 UIM 卡状态、卡槽状态、EF.ICCID、逻辑通道和 APDU 的初步映射。未经支持的操作返回 QMI NotSupported；AT 执行结果不明时不会重发 APDU。已用 wwan-go 实机验证基本身份和 SIM 查询，并用 Sigmo 所用的 euicc-go 库通过 QMI 转译层只读获取 EID 和配置清单。

目标环境是 Sigmo `2e94821b19919750461bf37290766b435b4f7b43`、wwan-go `v0.0.1`。Sigmo 会从 Linux sysfs 发现 QMI 设备，随后直接访问设备节点或使用 qmi-proxy；仓库包含基于 Linux WWAN 的实验性设备入口；该入口尚未加载和验证，还需要实现其他 QMI 服务和 IMS 数据路径。当前没有对设备或 Sigmo 部署任何更改。

`zxic_qmi/usb_at.py` 来自 ZXW-Sigmo，许可证见 `LICENSE-ZXW-Sigmo`。

内核模块可通过 `make -C /lib/modules/$(uname -r)/build M="$PWD/kernel" modules` 构建。`python3 -m zxic_qmi --device USB设备名` 是实验转译进程；在功能和设备接入验证完成前不应投入使用。

需要在本机终端进行 Sigmo 发现测试时，可在仓库目录运行 `pkexec "$PWD/scripts/experiment-bridge.sh" 3-4`，将 `3-4` 换成实际 USB sysfs 设备名。脚本临时加载实验模块、启动转译进程，并把该 QMI 节点交给执行者访问；终端中按 Ctrl+C 会停止进程并尝试卸载模块。它尚未完成数据接口或所有 QMI 服务，不适用于日常使用。

# zxic-sigmo-qmi

面向中兴微随身 Wi-Fi 的 Sigmo QMI 转译层，目前仍在开发，尚不能接入 Sigmo。

当前代码包含 QMUX 请求解析和 UIM 逻辑通道、APDU 的初步映射：`AT+CCHO`、`AT+CCHC` 和 `AT+ZSIM`。未经支持的操作返回 QMI NotSupported；AT 执行结果不明时不会重发 APDU。相关操作尚未在此转译层中实机验证。

目标环境是 Sigmo `2e94821b19919750461bf37290766b435b4f7b43`、wwan-go `v0.0.1`。Sigmo 会从 Linux sysfs 发现 QMI 设备，随后直接访问设备节点或使用 qmi-proxy；因此还需要实现设备发现入口、完整 QMI 服务和 IMS 数据路径。当前没有对设备或 Sigmo 部署任何更改。

`zxic_qmi/usb_at.py` 来自 ZXW-Sigmo，许可证见 `LICENSE-ZXW-Sigmo`。

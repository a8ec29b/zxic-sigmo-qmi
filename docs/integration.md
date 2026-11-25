# 接入记录

目标为当前本机 Sigmo `2e94821b19919750461bf37290766b435b4f7b43`，它使用 `wwan-go v0.0.1` 发现并访问 QMI 设备。设备发现检查 `/sys/class/wwan` 和 `/sys/class/usbmisc` 的协议和字符设备；默认先尝试 qmi-proxy，然后直接打开节点。仓库中的 WWAN 模块提供实验性的用户态消息桥，实机已加载，Sigmo 已发现 modem 和 SIM。它只解决控制端点发现，尚未提供数据接口。

| 部分 | 当前实现 | 验证范围 |
| --- | --- | --- |
| CTL | 服务版本、客户端 ID 分配和释放、同步 | 单元测试，以及 wwan-go DMS 实际交互 |
| DMS | 设备身份、射频状态和 LTE 能力查询 | 已通过 wwan-go 对连接的棒子进行只读查询；最大速率填零，硬件版本返回空字符串，表示尚无 AT 来源 |
| UIM | 逻辑通道、APDU、IMS AKA、卡和卡槽状态，以及部分 SIM 文件的只读映射 | 通过 wwan-go 实机读取卡状态、卡槽、ICCID，列举 EF.DIR 应用并读取 USIM EF.AD；通过 Sigmo 的 MCP 接口读取一个安全元件和六个配置；AKA 和 eSIM 写操作尚未端到端验证 |
| NAS | 驻网和分组附着状态查询、无信号时的空信号信息 | wwan-go 实机状态查询成功；运营商、有效信号的测量值、频段、网络选择及事件待实现 |
| WMS / Voice | 待实现 | 需要原始 PDU、短信生命周期、通知与 USSD |
| WDS / WDA | 待实现 | 需要 IMS 和普通数据上下文、地址、P-CSCF、实际接口及断连 |
| IMSA / IMSS / CAT | 待实现 | 需要对照 Sigmo 实际请求和设备能力 |

棒子的 `zte_ufi` 进程会处理并删除基带短信，原厂数据库可能成为短信接收的实际来源。现有 ZXW-Sigmo 的管理接口可以读取和删除原厂数据库中的短信；但其文本记录与 WMS 所需原始 PDU 并不天然等价，长短信、编码、状态及转移确认均需进一步核对。不能在新通路可靠工作之前停止接收方或清空短信。

棒内当前运行 `/tmp/zxct-ims --webui`。它需要在 Sigmo IMS 路径实际接管后移除；`zxic-chnct-ims/deploy/uninstall-autostart.sh` 记录了其安装入口及卸载行为。旧项目已有 `AT+ZPDPACT` 激活 IMS、`AT+ZSIM` 鉴权和设备端 IPv6 转发的实验结果，但不能把 ECM 或 TUN 直接视作 QMAP。Sigmo 的 VoLTE QMI 路径要求相应数据接口和 mux 语义，需一并实现并验证。

当前卡状态来自 `AT+CPIN?` 和 `AT+CRSM` 读取的 EF.DIR，只有唯一 USIM 应用时才标记主应用。QMI 文件读取支持 MF 下的 EF.DIR、EF.ICCID、EF.ARR，以及唯一 USIM 应用的直接子文件；属性查询仅转换已识别的 EF.ARR 规则。ISIM、其他文件路径、复杂访问规则和卡状态变更事件仍待实现。未知 PIN 状态和重试次数保持未知；`AT+ZATR?` 和 `AT+ATR?` 均不支持。固件的 `AT+ZCARDATR?` 在通知开启时同时返回开关和真实 ATR；转译进程读取该值并通过 QMI UIM Get ATR 返回。Sigmo 已据此识别 eUICC。

当前工具环境的进程继承 `NoNewPrivs: 1`，使 `pkexec` 无法获得 root；已由用户在本机终端启动实验 WWAN 内核模块。`CCHO` 把产品 AID 探测的卡响应折叠为 CME 15；改用 `ZSIM` 发送 MANAGE CHANNEL 和 SELECT 后，Sigmo 的只读接口已取得安全元件和配置清单。重启桥接并刷新 SIM 状态后，网页已识别 eUICC 并显示六个配置。设备上现有的原厂后台和用户态 IMS 均未停止或卸载。

转译进程启动时查询 `ZCARDATR`，必要时开启通知并再次查询；退出时恢复原开关。每次 QMI Get ATR 都重新查询并返回设备当前报告的 ATR；查询未返回 ATR 时返回不支持，避免复用旧值。飞行模式开关测试后已恢复关闭状态，配置仍可读取。按需读取 ATR 已通过空闲 AT 接口实机验证；eSIM 写操作、卡更换、配置切换和卡状态通知尚需验证。

一次并发 QMI 诊断在发出临时逻辑通道的关闭命令后遇到 I/O 错误，无法确认该次关闭的结果；后续 Sigmo eSIM 只读查询成功。该实验入口不应与另一个直接 QMI 客户端并发使用。

`scripts/experiment-bridge.sh` 为人工测试准备了临时启动和退出清理：从可提权的本机终端通过 `pkexec` 运行，加载当前内核编译的模块、启动桥接进程，并将新 QMI 节点交给启动者。实机已验证模块加载、端口创建和 Sigmo 发现。

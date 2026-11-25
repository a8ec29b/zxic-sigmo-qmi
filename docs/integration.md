# 接入记录

目标为当前本机 Sigmo `2e94821b19919750461bf37290766b435b4f7b43`，它使用 `wwan-go v0.0.1` 发现并访问 QMI 设备。设备发现检查 `/sys/class/wwan` 和 `/sys/class/usbmisc` 的协议和字符设备；默认先尝试 qmi-proxy，然后直接打开节点。仓库中的 WWAN 模块提供实验性的用户态消息桥，实机已加载，Sigmo 已发现 modem 和 SIM。它只解决控制端点发现，尚未提供数据接口。

| 部分 | 当前实现 | 验证范围 |
| --- | --- | --- |
| CTL | 服务版本、客户端 ID 分配和释放、同步 | 单元测试，以及 wwan-go DMS 实际交互 |
| DMS | 设备身份、射频状态和 LTE 能力查询 | 已通过 wwan-go 对连接的棒子进行只读查询；最大速率填零，硬件版本返回空字符串，表示尚无 AT 来源 |
| UIM | 逻辑通道、APDU、IMS AKA、卡和卡槽状态，以及部分 SIM 文件的只读映射 | 通过 wwan-go 实机读取卡状态、卡槽、ICCID，列举 EF.DIR 应用并读取 USIM EF.AD；通过 Sigmo 的 MCP 接口读取安全元件及配置，验证昵称修改和恢复、下载测试配置及切换配置往返；AKA 和配置删除尚未端到端验证 |
| NAS | 驻网和分组附着状态查询、无信号时的空信号信息 | wwan-go 实机状态查询成功；运营商、有效信号的测量值、频段、网络选择及事件待实现 |
| WMS / Voice | 待实现 | 需要原始 PDU、短信生命周期、通知与 USSD |
| WDS / WDA | 待实现 | 需要 IMS 和普通数据上下文、地址、P-CSCF、实际接口及断连 |
| IMSA / IMSS / CAT | 待实现 | 需要对照 Sigmo 实际请求和设备能力 |

棒子的 `zte_ufi` 进程会处理并删除基带短信，原厂数据库可能成为短信接收的实际来源。现有 ZXW-Sigmo 的管理接口可以读取和删除原厂数据库中的短信；但其文本记录与 WMS 所需原始 PDU 并不天然等价，长短信、编码、状态及转移确认均需进一步核对。不能在新通路可靠工作之前停止接收方或清空短信。

棒内当前运行 `/tmp/zxct-ims --webui`。它需要在 Sigmo IMS 路径实际接管后移除；`zxic-chnct-ims/deploy/uninstall-autostart.sh` 记录了其安装入口及卸载行为。旧项目已有 `AT+ZPDPACT` 激活 IMS、`AT+ZSIM` 鉴权和设备端 IPv6 转发的实验结果，但不能把 ECM 或 TUN 直接视作 QMAP。Sigmo 的 VoLTE QMI 路径要求相应数据接口和 mux 语义，需一并实现并验证。

当前卡状态来自 `AT+CPIN?` 和 `AT+CRSM` 读取的 EF.DIR，只有唯一 USIM 应用时才标记主应用。QMI 文件读取支持 MF 下的 EF.DIR、EF.ICCID、EF.ARR，以及唯一 USIM 应用的直接子文件；属性查询仅转换已识别的 EF.ARR 规则。ISIM、其他文件路径、复杂访问规则和卡状态变更事件仍待实现。未知 PIN 状态和重试次数保持未知；`AT+ZATR?` 和 `AT+ATR?` 均不支持。固件的 `AT+ZCARDATR?` 在通知开启时同时返回开关和真实 ATR；转译进程读取该值并通过 QMI UIM Get ATR 返回。Sigmo 已据此识别 eUICC。

当前工具环境的进程继承 `NoNewPrivs: 1`，使 `pkexec` 无法获得 root；已由用户在本机终端启动实验 WWAN 内核模块。`CCHO` 把产品 AID 探测的卡响应折叠为 CME 15；改用 `ZSIM` 发送 MANAGE CHANNEL 和 SELECT 后，Sigmo 的只读接口已取得安全元件和配置清单。重启桥接并刷新 SIM 状态后，网页已识别 eUICC 并显示六个配置。设备上现有的原厂后台和用户态 IMS 均未停止或卸载。

转译进程启动时查询 `ZCARDATR`，必要时开启通知并再次查询；退出时恢复原开关。每次 QMI Get ATR 都重新查询并返回设备当前报告的 ATR；查询未返回 ATR 时返回不支持，避免复用旧值。飞行模式开关测试后已恢复关闭状态，配置仍可读取。按需读取 ATR 已通过空闲 AT 接口实机验证；昵称修改及恢复已通过 Sigmo 实机验证；一个公开测试码下载成功并新增停用配置，另两个测试码分别被拒绝和返回无可用配置。切换配置时，设备曾在卡已启用目标的情况下返回 `91xx`，Sigmo 将其当成错误；针对 eUICC 逻辑通道转换该成功状态后，Sigmo 切换及恢复原配置均返回成功，并已复查卡状态。切换期间曾短暂无法打开逻辑通道，UIM provisioning 和卡状态事件尚未实现；SIM Toolkit 待处理命令的 QMI CAT 转发及实体卡更换仍需验证。

更换 estkme 卡后，配置清单较长，卡返回 `61xx` 的分段响应时，其他 SIM 查询曾覆盖后续 `GET RESPONSE` 的内容，导致 Sigmo 解析失败。桥接现在暂缓其他 QMI 请求，优先处理同一客户端和逻辑通道的续读；若两秒内没有续读则释放队列。更新后 Sigmo 已完整读取这张卡的七个配置。此调度只覆盖本桥的 QMI 请求，不能阻止固件或其他 USB 接口并发访问卡。实体换卡曾使旧 USB 句柄失效，重启桥接后恢复；热插拔自动恢复仍待实现。

STK 探测中，向 `ZSIM` 发送与 Sigmo 相同的终端能力配置后，卡的 STATUS 返回过 `9145`；紧接着 FETCH 通过 `ZSIM` 和 `CSIM` 均返回 `6700`。同时设备发出 `+ZUPCI`，其中包含 estkme 的 SET UP MENU 和五个菜单项。向 `ZSIM` 发送标准 Menu Selection Envelope 选择 Tools 后，返回 `91A8` 并产生 SELECT ITEM 的 `+ZUPCI`；对该菜单发送标准终端响应选择 Debug Info 后返回 `9185`，设备继续发出两条包含实际文本的 DISPLAY TEXT `+ZUPCI`。已观察到 `+ZUEND` 会与这些事件交错。固件另有 `ZUTP`、`ZUTR` 和 `ZUEC`；其中 `AT+ZUTR=?` 和 `AT+ZUEC=?` 返回支持范围，但具体参数和终端响应归属尚需核实。当前还不能据此声称 CAT 已实现或所有 STK 命令可用。

实验性 CAT 转译支持观察到的菜单与显示文本，用户已在 Sigmo 中反复进入菜单，并成功通过 Tools → Debug Info 查看卡返回的信息。Tools → Service Code 产生的 `+ZUPCI: 35` 是 GET INPUT，包含文本和输入长度；转译后 Sigmo 成功显示输入框，取消后可以反复重新打开菜单和输入框。输入提交、其他尚未观察的主动命令、菜单可选属性和 `+ZUEND` 的语义仍待实现或验证，因此不能认为 STK 兼容已完成。

当前桥将 Sigmo 请求的终端能力配置原样发给卡，但只转译上述已观察的主动命令；未识别的通知会记录警告并丢弃，可能使卡等待响应。需要查明设备对主动命令和 `+ZUEND` 的响应归属，补齐命令或正确限制能力后，才能依赖其他 STK 功能。

一次并发 QMI 诊断在发出临时逻辑通道的关闭命令后遇到 I/O 错误，无法确认该次关闭的结果；后续 Sigmo eSIM 只读查询成功。该实验入口不应与另一个直接 QMI 客户端并发使用。

`scripts/experiment-bridge.sh` 为人工测试准备了临时启动和退出清理：从可提权的本机终端通过 `pkexec` 运行，加载当前内核编译的模块、启动桥接进程，并将新 QMI 节点交给启动者。实机已验证模块加载、端口创建和 Sigmo 发现。

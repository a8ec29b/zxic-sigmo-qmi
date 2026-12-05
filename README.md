# zxic-sigmo-qmi

面向中兴微随身 Wi-Fi 的 Sigmo QMI 转译层，目前仍在开发。

当前代码包含 QMUX 和 CTL 基础处理、部分 DMS 和 NAS 查询，以及 UIM 卡状态、卡槽状态、EF.ICCID、逻辑通道和 APDU 的初步映射。未经支持的操作返回 QMI NotSupported；AT 执行结果不明时不会重发 APDU。已用 wwan-go 实机验证基本身份和 SIM 查询，并通过本机 Sigmo 的只读接口获取 eSIM 安全元件和配置清单。

目标环境是 Sigmo `2e94821b19919750461bf37290766b435b4f7b43`、wwan-go `v0.0.1`。Sigmo 会从 Linux sysfs 发现 QMI 设备，随后直接访问设备节点或使用 qmi-proxy。仓库中的 Linux WWAN 实验入口已被本机 Sigmo 发现；Sigmo 已通过真实 ATR 识别 eUICC，并完整读取两张测试卡的配置清单。已通过 Sigmo 实测配置下载、昵称修改与恢复，以及配置切换往返；SIM 刷新通知、其他 QMI 服务和 IMS 数据路径仍需实现或验证。

本项目自有代码及文档采用 Apache-2.0 许可证，见 `LICENSE`。`kernel/zxic_wwan.c` 采用 GPL-2.0-only，见 `LICENSE-GPL-2.0`；`zxic_qmi/usb_at.py` 包含来自 ZXW-Sigmo 的代码，采用 MIT 许可证，见 `LICENSE-ZXW-Sigmo`。

运行时的 `state/` 保存鉴权记录及短信等数据，`.experimental-ims-relay.json` 保存本机配置；这些文件已由 Git 忽略。分享代码时请使用 `git archive HEAD` 导出已跟踪文件，避免直接打包整个工作目录。

内核模块可通过 `make -C /lib/modules/$(uname -r)/build M="$PWD/kernel" modules` 构建。`python3 -m zxic_qmi --device USB设备名` 是实验转译进程；在功能和设备接入验证完成前不应投入使用。

需要在本机终端进行 Sigmo 发现测试时，可在仓库目录运行 `pkexec "$PWD/scripts/experiment-bridge.sh" 3-4`，将 `3-4` 换成实际 USB sysfs 设备名。脚本临时加载实验模块、启动转译进程，并把该 QMI 节点交给执行者访问；终端中按 Ctrl+C 会停止进程并尝试卸载模块。它尚未完成数据接口或所有 QMI 服务，不适用于日常使用。

实验 IMS 转发配置中可设置 `"vendor_apn_write": true`，启用通过厂商管理服务管理 APN 的部分 WDS 转译。当前支持创建无认证、PAP、CHAP 和 PAP+CHAP 的启用状态、APN 类型为零的 IPv4、IPv6 和双栈配置；可修改非默认配置的名称、APN 和认证信息，删除非默认的末尾配置。厂商手动默认 APN 映射为 QMI tethered 默认配置，自动选择模式及 embedded 默认配置暂不支持。修改地址族及无法保留 DNS 的配置等请求仍不支持。该路径需要设备厂商管理服务运行，不能作为停用厂商服务后的最终方案。Sigmo 正在直接使用 QMI 端口时，不要并发使用其他直接 QMI 客户端。

实验配置可设置 `"activate_ims": true`：在唯一 IPv4v6 IMS PDP 明确未激活时，通过设备端厂商 IPC 请求建立，并等待实际运行参数。再设置 `"release_ims": true` 可在最后一个 WDS 客户端退出时尝试释放本进程请求建立且运行参数仍匹配的承载；桥接重启前已存在的承载不会释放。释放前核对设备默认路由和策略规则；厂商后台仍在运行，本进程发起请求并不证明承载的独占归属。中国移动测试卡上已实测自动建立、释放和 Sigmo VoLTE 重新注册。

需要多次重启时，可在本机终端运行 `pkexec "$PWD/scripts/bridge-supervisor.py" 3-4` 并保持终端打开。管理器以 root 启动本工作区的实验桥，控制接口只允许启动它的用户请求状态和重启：`scripts/bridge-control.py status`、`scripts/bridge-control.py restart`。桥日志位于 `/run/user/<用户ID>/zxic-sigmo-qmi-bridge.log`；在管理器终端按 Ctrl+C 会停止桥并退出。

设备需要其他 APDU 命令格式时，可在启动管理器或实验桥时添加 `--sim-command zsim-quoted`、`--sim-command csim` 或 `--sim-command csim-quoted`；不指定时使用 `zsim`。管理器重启桥时保留这一选择。CSIM 模式尚未实机验证，不会自动切换或重发失败的 APDU。 可选的实验性 `--sim-command auto` 会在启动时按顺序尝试各格式，发送 SELECT MF 到 SIM 基本通道；这会改变当前文件选择，可能影响其他 SIM 应用。仅在设备明确拒绝 AT 命令时尝试下一格式，结果不明时停止桥接自动重试，需检查后手动重启。探测成功只表明该次选择成功，不能证明逻辑通道、鉴权、eSIM 或 STK 可用。

当前测试固件可用 `pkexec python3 "$PWD/scripts/rpm-takeover.py" ADB序列号` 临时停止厂商后台并接管两个 USB AT 口。程序运行期间需要保持主机和 ADB 连接；正常停止、心跳丢失或转发器退出会触发设备重启，恢复厂商后台，也会中断当前网络。该实验不修改开机配置，当前固件之外的 RPM/TTY 映射未经验证，且没有消除设备启动后、接管前的厂商短信抢收窗口。直接 PDP 转发需另行配置，见 `docs/integration.md`。

桥接管理器还提供 `scripts/bridge-control.py takeover-start`、`takeover-status` 和 `takeover-stop` 管理临时接管。启动前须配置 `direct_pdp`，并确认 USB 序列号与 ADB 序列号一致。配置 `direct_pdp` 后，管理器会自动接管，成功后才启动桥接；接管失效时停止桥接，并在 USB 重新枚举后再次尝试。也可用 `--auto-takeover` 显式启用。手动 `takeover-stop` 会关闭本次自动接管并重启设备恢复原厂服务；手动 `takeover-start` 可重新启用。五分钟内尝试三次后自动接管会暂停，需检查日志并手动启动。不要同时运行独立接管程序。

当前实测的 MF761W 固件在厂商后台停止后不能用 `CGMM` 和 `CGMR` 读取型号与固件版本；其直接模式需在 `direct_pdp` 中设置 `"cpnv_identity": true`，使用固件特定的只读 NV 回退，否则 Sigmo 无法发现设备。这个选项和 CID 到设备接口的映射只能在对应固件上确认后使用。当前设备的映射为 `"interfaces": {"2": "wan2", "3": "wan3"}`，不代表其他设备相同。新版管理器已实测自动启动接管、设备端转发器异常退出后的恢复以及手动停止和重新启用；物理拔插、直接模式下数据及基带短信业务仍需验证。

直接接管的实验配置可额外设置 `"usb_link": {"usb_interface": 0, "device_bridge": "br0", "device_interface": "usblan0", "prefix": 24}`，使用顶层 `host` 和 `peer` 配置 USB 转发链路。桥接启动、建立数据会话和转发心跳异常时按 USB 设备的接口号准备链路，复用已经配置的相同地址；主机地址缺失时为 NetworkManager 创建不保存、不设置默认路由的临时连接，并在退出时删除，必要时尝试恢复之前的连接。设备端只在需要时为指定桥添加地址和 USB 端口，退出时撤销本次创建的配置。已有不同 IPv4 地址、其他桥归属或与其他接口的路由冲突时停止配置。当前设备的接口名及桥名不能推广到其他固件；主机地址恢复和较长中断后的会话重连仍需实机验证，进程被强杀可能留下临时连接。

直接 PDP 的 `"reconcile_inactive": true` 可在桥接启动时检查遗留的 `activate` 待核查记录：仅当对应 CID 明确停用、映射接口关闭且没有地址、路由或相关策略规则，并且设备没有检测到转发进程或相关过滤/NAT 规则时，才清除该记录。其他操作记录与活动或状态不明的承载仍保留；设备固件和其他程序可能有本项目未识别的资源，使用前应确认对应接口专供该桥接管理。

直接 PDP 拨号可将 QMI 的 PAP、CHAP 或两者组合以及用户名、密码临时写入 `ZGPCOAUTH`。设备不能读回密码，因此只为此前没有认证记录、由本进程新建的承载设置，双栈两次请求必须使用相同凭据；已有活动承载不能按新凭据复用。正常释放承载时会清除本次认证。当前固件只读回用户名和模式，不能识别其他程序用相同用户名及模式更换密码的情况；其他固件的命令兼容性及真实认证运营商尚未验证。异常中断后 `activate-auth` 待核查记录不会自动清除：停止桥接并确认 CID 停用、接口及转发资源已释放后，核对 `AT+ZGPCOAUTH?` 和实际归属，必要时清除本次认证，再按照 `docs/integration.md` 中待核查流程处理记录。不要覆盖已有认证，密码无法恢复。

# 厂商网页信号字段溯源

2026-12-02 对当前棒子以只读方式检查 `/etc_ro/web/js/com.js`、`lib.js`、设备缓存、厂商后台与独立 USB AT 接口。网页请求设备的状态缓存，再按以下方式显示：

| 网页项目 | 缓存字段 | 网页处理 | 设备侧来源及观察 |
| --- | --- | --- | --- |
| RSRP | `lte_rsrp` | `signalFormat`，正数前加负号并附加 dBm | 缓存已经是负的 dBm 数值；与 `CESQ` 的 RSRP 编码换算结果吻合。 |
| RSRQ | `detail_cell_rsrq` | `verifyRsrqSign`，正数前加负号并附加 dB | 后台取 `ZEMSCIQ=1` 响应第 11 项；该项与 `CESQ` 第 5 项编码相同，不能直接取负号当作 dB。 |
| RSSI | `detail_cell_rssi` | `signalFormat`，正数前加负号并附加 dBm | 后台取 `ZEMSCIQ=1` 响应第 10 项；实测该项与 `CESQ` 第 6 项 RSRP 编码相同，尚不是已确认的独立 RSSI。 |
| SINR | `detail_cell_sinr` | `verifyDeviceInfo` 原样显示 | 后台从 `ZEPCG=31,1,0` 响应 `31,1,1` 之后取值；网页没有标注单位或换算，尚不能确定数值缩放及其与 QMI SNR 的对应关系。 |

一次 AT 连续采样返回：`CESQ: 99,99,255,255,23,41`、`ZEMSCIQ: 1,16,134575876,255,22792,"46001",80,1650,3,41,23,255,5,0,0`、`ZEPCG: 31,1,1,6`。其中 RSRP 编码 41 对应约 -100 dBm，RSRQ 编码 23 对应约 -8.5 dB；网页格式化这两个原始编码会分别显示 RSSI -41 dBm 和 RSRQ -23 dB。用户截图的 -99、-42、-23 也符合此关系。设备缓存由厂商后台定期更新，与独立 AT 查询并非原子采样，采样期间值可能相差一档。

因此，网页可以确认 `ZEPCG` 是一个 SINR 候选来源，但不能凭字段名或页面单位认定 RSSI 和 RSRQ 均已换算。当前桥接仍从 `CESQ` 转换 RSRP、RSRQ，并对未核实的 RSSI 和 SNR 使用用户同意的临时占位；应继续寻找厂商命令文档或独立测量以确认 SINR 缩放和真实 RSSI。

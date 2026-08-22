# SlimeVR 刷机后自检 + 一键刷机工具 — 设计方案

> 状态：**M1（固件快速档 + 协议输出）已实现并落地**（`src/selftest/SelfTestManager.{h,cpp}`、`tools/selftest_flash.py`）；**M2 阈值标定进行中**（已收集好板 ×7、坏板 ×3 类参考数据，见 §10.1）。本文档描述刷机后设备自检（0 漂 + WiFi 扫描）与配套 PC 工具的完整设计，可直接作为实现依据。
>
> 已确认的决策：
> - "5s 内输出自检结果"的计时口径 = **从设备启动起算**（刷机本身需 10–40s，不计入 5s）
> - 工具技术栈 = **Python CLI（esptool + pyserial）**
> - 快速档算法需**兼容敲桌子场景**（扰动过滤），并**兼容现有 Logger 日志逻辑**

---

## 1. 目标与场景

设备刷完固件上电后，**自动、无需外接工具**地验证两件事：

1. **0 漂（静止零漂）达标**：静止放置时，IMU 输出的角度漂移在合格范围内；
2. **WiFi 扫描正常**：射频模块能搜到网络（找到 ≥1 个 AP 或指定 SSID）。

配套 PC 工具把「刷入固件 → 自动运行自检 → 读取结果」串成一条命令，结果以机器可解析形式输出，供产线/个人使用。

---

## 2. 总体架构与数据流

```
┌─ 工具侧（PC，Python CLI）───────────────────────────┐
│ ① esptool 刷入合并固件（默认不整片擦除，仅擦写入区） │
│ ② 等待端口释放 → 打开串口（115200，与固件一致）      │
│ ③ 从"启动日志首行"起算 5s+2s 内等 RESULT 行          │
│ ④ 解析协议行 → 退出码 + JSON/人类可读输出            │
└──────────────┬──────────────────────────────────────┘
               │ 串口 (USB-UART)
┌──────────────▼──────────────────────────────────────┐
│ 固件侧（ESP32，快速自检档位）                         │
│ 上电 → IMU 初始化+ID校验 → 【自检状态机】→ RESULT 行  │
│         （IMU 采样 2s ‖ WiFi 扫描 2s 并行）           │
└─────────────────────────────────────────────────────┘
```

**关于擦除**：当前快速档为无状态设计——`SelfTestManager` 不向 NVS 写"已自检"标记（每次上电都跑），因此刷机**默认无需 `--erase-all`**（只擦写入区域，刷入更快）。需要清掉 NVS 里的旧配置/WiFi 凭据/校准数据时，显式加 `--erase-all`。

---

## 3. 时间预算（从设备启动 T=0 起算，≤5s）

| 时段 | 内容 | 耗时 |
|---|---|---|
| T=0 | 复位完成，ESP32 上电 | — |
| 0–0.8s | 系统启动、配置加载、LED 初始化 | 0.8s |
| 0.8–1.2s | IMU 初始化（I2C 扫描、WHO_AM_I 校验）+ WiFi 射频启动 | 0.4s |
| 1.2–4.2s | **并行**：(a) 2s 静止采样（不足可延长 +1s）；(b) 限时 WiFi 扫描（3s 截止，实测单次 ~2.3s） | 2.0s |
| 3.2–3.5s | 指标计算、综合判定 | 0.3s |
| 3.5s | 打印 `RESULT=` 行（预算内余量 1.5s） | — |

最坏情况（含敲击容错导致的窗口延长 +1s、消抖 100ms）≈ 4.6s，仍在预算内。

**工具侧超时口径**：从检测到设备启动输出的首个非空行起，**5s + 2s 宽容期**。宽容期吸收串口打开延迟与启动日志抖动，不挤占固件预算。

---

## 4. 固件侧：快速自检档位

### 4.1 触发方式（两档并存）

| 档位 | 触发 | 用途 |
|---|---|---|
| **快速档（fast）** | 编译期 `-DSELFTEST_FAST`（产线镜像专用，确定性强） | 本工具 |
| **慢速档（full，30s）** | NVS"首次上电"标记或手动 `SELFTEST` 串口命令 | 深度诊断 |

产线/刷机场景**只用编译期开关**，避免 NVS 状态机带来的不确定性。快速档跑完打印 RESULT 后**继续正常启动**，不影响后续使用。

### 4.2 快速档指标与阈值（v1 建议值 + 2026-08-23 实测初标定，见 §10.1；M2 收尾按 P99/3σ 复核）

| 指标 | 快速档阈值 | 30s 档阈值 | 说明 |
|---|---|---|---|
| 静止检测 | 必须为静止（辅助佐证） | 必须为静止 | 复用现有 rest detection |
| 三轴角速度均值 \|μ\| | ≤ 1.5 °/s | ≤ 0.5 °/s | 短窗噪声大，快速档放宽；实测好板 max ≈0.67、P99=0.67 °/s（余量 ~2.2x）；DRIFT_NOISE 坏板 μz≈-8.5~-8.9 °/s 稳定触发 |
| 三轴角速度标准差 σ（**建议新增上限判据**） | **任一两轴 σ > 1.5 °/s → FAIL `DRIFT_NOISE`**（仅统计干净样本，扰动剔除后 σ 仍大 = 传感器噪声异常） | ≤ 0.8 °/s | 实测好板常规 σ ≤0.56（P90），P95=1.08；但 00:20–00:22 出现 clean≥82% 而 σ 达 1.08–3.34 的“高噪声板”——按当前判据会 PASS，存在漏检风险，**建议加 σ 上限**（见 §10.1 建议 ①） |
| 加速度健康（中位数） | ∈ [0.8g, 1.2g] | 同左 | 持续大加速度=损坏；实测好板 ≈1.00–1.01g |
| 恒定转速判据 | μ ≥ 1.5°/s **且** σ ≤ 0.5°/s | 同左 | "平静但转着"=损坏 |
| 读取失败 / 跳变尖峰 | 0 失败、0 尖峰 | 同左 | 尖峰判据：单样本 >10 °/s；好板偶发 1 尖峰仍 PASS（v4 后尖峰单独计数） |
| WiFi 扫描 | ≥1 个 AP（或已知 SSID 命中） | 同左 | 限时 3s 截止（实测单次 ~2.3s） |

---

## 5. 敲击容错算法（快速档核心）

不做复杂滤波，纯阈值 + 单遍扫描：

> **敲桌子 = 短暂冲击（几十毫秒），之后回到静止；损坏 = 持续异常（整个窗口都不正常）。**

### 5.1 算法流程（单遍扫描，O(n) 内存）

```
每收到一个样本 (a, g)：
  ├─ ① 扰动判定：| |a| − 1g | > 0.3g 或 |g| > 10°/s
  │     → 标记为扰动样本：不计入统计；并启动 100ms 消抖（跳过敲击后传感器稳定期）
  └─ ② 干净样本：计入统计（累加和/平方和，O(1) 内存）

窗口结束：
  ├─ ③ 干净样本占比 < 60% → 判 FAIL NOT_AT_REST（一直在动，测不了）
  │     （不足时窗口延长最多 +1s 再判一次）
  ├─ ④ 加速度中位数不在 [0.8g, 1.2g] → FAIL ACCEL_FAULT（读数持续异常）
  ├─ ⑤ μ ≥ 1.5°/s 且 σ ≤ 0.5°/s → FAIL DRIFT_GYRO_BIAS（恒定旋转角速度 = 损坏）
  ├─ ⑥ μ > 1.5°/s（σ 也大）→ FAIL DRIFT_NOISE（噪声异常）
  └─ ⑦ 其余 → PASS
```

### 5.2 判定矩阵

| 场景 | 统计特征 | 判定 |
|---|---|---|
| 正常静止 | 剔除后 μ≈0、σ 正常、加速度≈1g | **PASS** |
| 敲一下桌子（短暂） | 少数样本被剔除，剩余样本完全正常 | **PASS（被过滤）** |
| 陀螺恒定转速（损坏） | 样本"很平静"但 μ 大、σ≈0 | **FAIL** DRIFT_GYRO_BIAS |
| 加速度读数异常大（损坏） | 剔除扰动后加速度中位数仍远离 1g | **FAIL** ACCEL_FAULT |
| 一直乱动 / 频繁敲 | 干净样本占比 <60% | **FAIL** NOT_AT_REST |

### 5.3 关键参数（v1 建议值，初标定见 §10.1；M2 收尾复核）

| 项 | 值 | 说明 |
|---|---|---|
| 扰动门限：加速度 | \|a\| − 1g \> 0.3g | 敲击瞬间冲击可达 2–5g，静止 ≈1g |
| 扰动门限：角速度 | \|g\| > 10°/s | 与"尖峰"判据一致 |
| 敲击消抖 | 扰动簇后跳过 100ms | 传感器受冲击后有短暂稳定期 |
| 最少干净样本 | ≥60%，不足则延长窗口最多 +1s | 一次敲击约损失 100–300ms，不影响 |
| 恒速判据 | μ ≥ 1.5°/s 且 σ ≤ 0.5°/s | 用 σ 小来区别于噪声 |

### 5.4 必须避开的坑

**不能依赖现有 rest detection 来"过滤"敲击**。陀螺恒定转速的坏传感器会让 rest detection 永远判定为"在动"，把真故障也过滤掉、伪装成 PASS。因此：

- rest detection 只用作 **NOT_AT_REST 的辅助佐证**；
- 逐样本扰动剔除才是主判据（只针对"短时冲击"，不针对"持续异常"）。

---

## 6. 与现有日志逻辑的兼容

现有日志（`src/logging/Logger.cpp`）每行格式：

```
[%-5s] [prefix:tag] message
例：[INFO ] [SlimeVR] SlimeVR v0.3.14 starting up...
```

三个硬约束：
1. 所有输出走 `Logger`（单次 `Serial.printf`，行内原子），受 **`LOG_LEVEL` 过滤**（默认 `LOG_LEVEL_DEBUG`，INFO 能通过）；
2. 消息缓冲固定 **256 字节**，超长被截断；
3. 既有惯例：`[TEST]`、`[WSCAN]` 等命令的标记就在消息里（`src/serial/serialcommands.cpp`）。

### 6.1 固件侧输出决策

| 决策 | 方案 | 理由 |
|---|---|---|
| 输出通道 | **全部走现有 Logger**，不用裸 `Serial.printf` | 与 `[TEST]`/`[WSCAN]` 同构，尊重级别过滤 |
| 标记 | 消息内带 `[SELFTEST]` 标记 | 沿用方括号标记惯例；解析器只认标记 |
| logger 实例 | 自检模块独立实例（tag=`SelfTest`） | 人读清晰；对解析器无影响 |
| 级别 | **全部协议行用 INFO**（含 RESULT 行） | 默认 LOG_LEVEL 下必通过 |

真实输出示例：

```
[INFO ] [SlimeVR:SelfTest] [SELFTEST] START profile=fast ver=2
[INFO ] [SlimeVR:SelfTest] [SELFTEST] DRIFT window=2.5 clean=96% rejected=8 accel_median=1.01 rest=true gyro_mean=(-0.20,0.10,-0.31) gyro_std=(0.42,0.51,0.38) drop=0 spike=0 ok=true
[INFO ] [SlimeVR:SelfTest] [SELFTEST] WIFI scan_ms=2332 aps=12 rssi=-58 ok=true
[INFO ] [SlimeVR:SelfTest] [SELFTEST] RESULT=PASS drift=true wifi=true
```

### 6.2 两个必须遵守的约束

1. **256 字节缓冲**：协议行必须 ≤ **240 字节**。数值统一保留 2 位小数，RESULT 行保持最简（约 80 字节）。若字段膨胀超限，拆成 `DRIFT1`/`DRIFT2` 两行，绝不赌不截断。
2. **LOG_LEVEL 过滤**：产线镜像必须保证 `LOG_LEVEL ≤ INFO`（构建配置固定 + `static_assert` 防呆），否则 RESULT 行被静默吞掉 → 工具超时误报 FAIL。

---

## 7. 串口协议规范（工具解析的契约，冻结后不再改动）

- 每行 `[SELFTEST] ` 前缀（消息内标记）；键值对 `key=value`；数组 `(-0.20,0.10,-0.31)`；字符串加引号且截断 32 字符；ASCII；`\n` 结尾。
- `ver=` 字段（START 行）决定协议版本，工具按版本解析。

```
[SELFTEST] START profile=fast ver=2
[SELFTEST] DRIFT window=2.0 clean=95% rejected=12 accel_median=1.01 rest=true gyro_mean=(-0.20,0.10,-0.31) gyro_std=(0.42,0.51,0.38) drop=0 spike=0 ok=true
[SELFTEST] WIFI scan_ms=2332 aps=12 rssi=-58 ok=true
[SELFTEST] RESULT=PASS drift=true wifi=true
[SELFTEST] RESULT=FAIL drift=false wifi=true reason=DRIFT_GYRO_BIAS axis=z value=-1.90
```

### 7.1 原因码表（`reason=` 取值）

`NO_IMU`、`IMU_ID_MISMATCH`、`NOT_AT_REST`、`DISTURBANCE_RATIO`（扰动占比过高）、`DRIFT_GYRO_BIAS`、`DRIFT_NOISE`、`ACCEL_FAULT`、`DATA_ERROR`、`WIFI_NO_AP`、`WIFI_SCAN_TIMEOUT`、`WIFI_RSSI_WEAK`（提示性）。

### 7.2 单项超时

某单项超预算时打印 `ok=timeout` 的对应行，不阻塞整体流程。

---

## 8. 工具侧：`selftest-flash`（Python CLI）

### 8.1 依赖与命令

```
pip install esptool pyserial
selftest-flash --port COM5 --firmware dist/firmware-factory.bin
:: 需要清 NVS 旧配置时：selftest-flash --port COM5 --firmware x.bin --erase-all
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--port` | 自动探测 | COM 口 |
| `--firmware` | 必填 | 合并固件 bin（bootloader+分区+app） |
| `--chip` | esp32 | esp32 / esp32s3 / esp8266 |
| `--flash-baud` | 2000000 | 失败自动降到 1500000 重试（最低档） |
| `--serial-baud` | 115200 | **必须与固件 `serialBaudRate` 一致** |
| `--boot-timeout` / `--grace` | 5s / 2s | 启动后结果超时口径 |
| `--no-flash` | 关 | 只监听不刷机（开发调试用） |
| `--json` / `--log-file` / `--batch` | — | 输出与批量模式（Phase 3） |

### 8.2 执行流程

1. 子进程调用 esptool（参数透传；默认不整片擦除，`--erase-all` 可显式开启）→ 非零退出即刷机失败；
2. esptool 退出后 0–1s 端口释放延迟 → **重试打开串口（≤3s，退避重试）**；
3. 读行缓存（带半行拼接，串口分块可能切行），找到首个非空行记为 `T_boot`；
4. 从 `T_boot` 起等待 `RESULT=PASS|FAIL`（5s+2s 超时）；
5. 解析 DRIFT/WIFI 细节行 → 输出。

### 8.3 解析兼容规则

- **不锚定行首**：每行找 `[SELFTEST]` 标记（前面有 `[INFO ] [SlimeVR:SelfTest]` 头），取标记之后的内容解析——prefix/tag/级别变化都不影响；
- 天然免疫交错：正常启动日志、`[WSCAN]`、`[TEST]` 等行照常输出，逐行匹配标记互不干扰；
- **截断防护**：一行末尾缺预期的收尾 token（如 `ok=true`）→ 判"行被截断"并告警，不静默误解析。

### 8.4 退出码契约（产线脚本直接判断）

| 码 | 含义 |
|---|---|
| 0 | 自检通过 |
| 1 | 自检失败（附原因码/细节） |
| 2 | 超时 / 无 RESULT / 无串口输出 |
| 3 | 刷机失败 |
| 4 | 串口打不开（占用/无设备） |
| 5 | 参数错误 |

### 8.5 输出示例（JSON）

```json
{
  "flash": {"ok": true, "seconds": 18.4, "baud": 2000000},
  "selftest": {
    "result": "PASS",
    "boot_to_result_seconds": 3.4,
    "drift": {"window_s": 2.5, "clean_pct": 96, "rejected": 8, "rest": true,
              "gyro_mean_degps": [-0.2, 0.1, -0.31],
              "gyro_std_degps": [0.42, 0.51, 0.38],
              "accel_median_g": 1.01, "drop": 0, "spike": 0, "ok": true},
    "wifi": {"scan_ms": 2332, "aps": 12, "rssi": -58, "ok": true}
  }
}
```

人类可读模式示例：

```
刷机 ✓ (18.4s) → 自检 PASS (启动后 3.4s) | 0漂 ✓ (μz=-0.31°/s) | WiFi ✓ (12个AP, -58dBm)
```

### 8.6 与 PlatformIO 集成（可选）

`extra_scripts` 的 `post_upload` 钩子：`pio run -t upload` 完成后自动拉起工具的 `--no-flash` 监听模式，刷与测在同一命令里串起来。

---

## 9. 失败处理矩阵（工具侧）

| 场景 | 行为 |
|---|---|
| 刷机失败 | 退出码 3，不进入监听阶段 |
| 串口竞态（esptool 刚释放） | 退避重试 ≤3s，仍失败退出码 4 |
| 无任何串口输出 | 退出码 2，reason=`no serial output` |
| 5s+2s 内无 RESULT | 退出码 2，reason=`no result in time`，附已收到的日志尾部 |
| RESULT=FAIL | 退出码 1，完整展示原因码与各轴数值 |
| 0 个 AP（环境真无网） | 按协议判定，输出标注 `wifi=no_ap_hint`（提示可能是环境问题而非硬件） |

---

## 10. 阈值标定流程（实现后第一步）

1. 取 **3–5 块好板**（覆盖目标 IMU 型号：MPU6050 / BMI160 / BNO080…）+ **1 块已知坏板**（如虚焊 IMU）；
2. 每块板跑快速档 **≥20 次**，统计 μ/σ 分布；
3. 阈值取好板分布的 **P99（或 3σ）**，并验证坏板必须稳定触发 FAIL；
4. 无网环境用**金属屏蔽盒**验证"0 个 AP"分支的提示行为；
5. 敲击容错：好板上敲桌 ≥20 次，确认全部仍 PASS；坏板敲击不得变 PASS；
6. 输出标定报告，阈值固化进固件配置默认值。

### 10.1 标定进度（2026-08-22 现场实测，日志见仓库根目录 selftest-flash-*.log）

**好板参考**（LSM6DSV / ESP8266 系，快速档，全部 PASS，WiFi 均 ≥2 AP）：

| 日志（时间戳） | window | clean | accel_median | gyro_mean °/s | gyro_std °/s | 结果 |
|---|---|---|---|---|---|---|
| 211339 | 2.0 | 100% | 1.01 | (-0.15,0.07,0.38) | (0.16,0.04,0.08) | PASS |
| 211404 | 2.0 | 100% | 1.01 | (-0.15,0.07,0.39) | (0.25,0.07,0.08) | PASS |
| 212213 | 2.0 | 99% | 1.00 | (0.33,-0.09,-0.24) | (0.03,0.04,0.02) | PASS |
| 212257 | 2.0 | 100% | 1.00 | (-0.01,0.01,0.00) | (0.12,0.04,0.03) | PASS |
| **230344** | **2.0** | **100%** | **1.00** | **(0.02,-0.28,-0.09)** | **(0.21,0.52,0.55)** | **PASS（ESP8285N08，MAC 8c:ce:4e:44:74:6d）** |
| **230528** | **2.0** | **96%** | **1.00** | **(-0.10,-0.02,0.05)** | **(0.23,0.09,0.08)** | **PASS（ESP8285H16，MAC 70:03:9f:de:07:10；clean 96%/rejected 9，WiFi 5 AP）** |
| **230736（本次）** | **2.0** | **100%** | **1.01** | **(-0.13,0.03,0.40)** | **(0.17,0.04,0.09)** | **PASS（ESP8285H16，MAC 70:03:9f:87:b9:c5，WiFi 4 AP）** |

好板 μ 最大值 ≈ **0.67 °/s**（P99=0.67，阈值 1.5，余量 ~2.2x）；σ 常规 ≤ **0.56 °/s**（P90），P95=1.08——恒速判据 σ 门限 0.5 偏紧，但 μ 远低于 1.5 不受影响。

**同板重复性**（同板连续多次 PASS）：μz 波动 ≤ ±0.02 °/s（如板 A μz≈0.38/0.39 连续 5 次、板 C μz≈-0.02 连续 8 次），自检一致性良好。

**σ 上限判据建议（2026-08-23 数据驱动）**：
- 现象：00:20–00:22 三块 PASS 板 σ 达 (0.78,1.03,1.08)、(2.17,1.56,3.34)、(0.55,0.27,0.55)，clean≥82%——非扰动所致，属传感器本底噪声异常；
- 风险：按当前“只查 μ”判据会漏检这类潜在坏板（σ 大预示传感器松动/接触不良/器件劣化）；
- **建议**：在 finalize() 的 μ 判定后追加——`max(σ_x, σ_y, σ_z) > 1.5 °/s → FAIL DRIFT_NOISE`（σ 只统计干净样本，敲桌扰动已被剔除，不影响）；M2 收尾用更多样本复核门限值。

**坏板参考（5 类原因，全部稳定 FAIL）**：

| 日志（时间戳） | 原因码 | 特征 |
|---|---|---|
| 211018 / 211113 | `DATA_ERROR` | 丢样本/数据问题（旧构建，需用当前固件复测确认仍可捕获） |
| 212408 / 212440 / 212846 / 212909 / 212913 | `DRIFT_NOISE` | ESP8266EX（MAC d8:bf:c0:05:bb:8c），IMU 在，陀螺 z 轴均值 ≈ -8.5°/s、σ≈0.8，噪声异常；5 次中 4 次 `DRIFT_NOISE`，1 次（212440）因干净率 50% 判 `NOT_AT_REST` |
| **225620 / 230101 / 230645** | **`NO_IMU`** | **三块 ESP8266EX 参考板（MAC 60:01:94:22:68:a6、60:01:94:25:94:94、d8:bf:c0:fa:df:83），均为 IMU 虚焊。第一块 I2C 总线完全不通：`Can't clear I2C bus, error 3`、0x01–0x7f 全地址事务失败；后两块无总线错误但同样 0 sensor configured。WiFi 均正常（8/5/4 AP）→ 主控/射频好，故障在 IMU 焊接/走线/供电。三块均稳定输出 `RESULT=FAIL drift=false wifi=true reason=NO_IMU`，验证 NO_IMU 分支稳定与 WiFi 独立判定符合 §5.4 设计** |
| **2308xx（2026-08-23）** | **`FLASH_MD5_FAIL`** | **ESP8266EX（MAC 40:f5:20:cc:a2:ba），固件刷写校验失败：esptool 报 `MD5 of file does not match data in flash`（Input MD5 535b… vs Flash MD5 65b5…，写入内容与预期不符）；2000000 与 1500000 均触发，**`--erase-all` 整片擦除重试仍失败** → 判定 flash 硬件故障（非残留问题）。工具新增检测：MD5 不符自动 erase-all 重试一次，仍失败报 `reason=flash_md5_fail`（退出码 3），详见 §8.2** |
| **2308xx（2026-08-23）** | **`NO_POWER`** | **板子插入但未上电/未开机：esptool 报 `Failed to connect to Espressif device: No serial data received`，且无 MAC、无 chip 检测、无任何 ESP 响应（CH340 在线但 ESP 无供电）。工具新增检测：连接失败且完全无响应特征 → 判 `reason=no_power`（退出码 3），不触发 erase-all 重试（没开机重试无意义）** |

**初步结论**：v1 阈值（μ≤1.5、σ 恒速 0.5、accel∈[0.8,1.2]g、干净率≥60%、WiFi≥1 AP）对已收集数据**分离良好**（好板 4/4 PASS，坏板 9/9 FAIL）。距 §10 完整标定还差：每板 ≥20 次统计、敲击容错验证、无网屏蔽盒验证。

---

## 11. 验收标准

- 好板连续 20 次：**100% PASS**，启动→结果平均 ≤3.5s（预算 5s 内）；
- 好板敲桌 ≥20 次：全部 **PASS**（敲击被过滤）；
- 坏板/无天线板：**100% 正确 FAIL**，且原因码指向正确（如 `DRIFT_GYRO_BIAS`、`ACCEL_FAULT`）；
- 无网环境：给出明确环境提示，不误判为硬件 FAIL；
- 退出码契约在产线脚本中连续 50 次无误判。

---

## 12. 实施里程碑

| 里程碑 | 内容 | 依赖 | 状态 |
|---|---|---|---|
| M1 | 固件快速档 + 协议输出（SelfTestManager，复用 rest detection / LED / WIFISCAN，走现有 Logger） | — | ✅ 已完成（现场验证见 §10.1） |
| M2 | 快速档阈值标定（含敲击容错验证） | M1 | 🔄 进行中（§10.1：好板 ×7 + 坏板 3 类已收集） |
| M3 | 工具 v0：单板 刷→测→出结果 + 退出码 | M1 | ✅ 已完成（tools/selftest_flash.py） |
| M4 | PIO 钩子 + `--batch` 批量 + JSON 留档 | M3 | ✅ 取消（2026-08-23 决策）：JSON 已由 `--json`/CSV 覆盖；PIO 钩子与 `--batch` 被 `auto_selftest.py` 插拔流水线取代，无额外产线增益。流水线 + Web UI 部分已落地真机验证 |
| M5 | SOP 文档（5s 口径、环境要求、故障排查指引） | M2–M4 | ⬜ 未开始 |

---

## 13. 风险与注意事项

- **首次上电 RF 校准**：ESP32 第一次扫描可能略慢，WiFi 扫描要限时（3s 截止，实测单次 ~2.3s），必要时加一次预热扫描；
- **串口竞态**：esptool 复位后端口释放有延迟，读端必须重试，否则 5s 预算会被吃掉；
- **USB 转串口芯片质量**：921600 高波特率刷机在劣质 CH340/CP2102 上不稳，工具需支持降速重试；
- **2s 快速档是冒烟测试**：短窗内陀螺噪声会掩盖慢漂移，只能可靠测"零偏均值 + 数据质量"；深度诊断用 30s 慢速档；
- **5s 口径**：从设备启动起算，不是工具启动起算——文档与产线 SOP 必须写清，避免误解；
- **NVS 残留（已消除）**：早期方案担心"已自检"标记残留，要求刷机必须 `--erase-all`；当前实现不写该标记（无状态，每次上电都跑），故默认不再擦除。仅当需清 NVS 旧配置（WiFi 凭据/校准数据）时才用 `--erase-all`；
- **误判来源**：用户没放平/桌面持续震动（NOT_AT_REST）、环境真无 WiFi（no_ap_hint）、高温环境零偏偏大。建议记录原始采样数据供回溯；
- **首次自检延迟进入正常使用约 30–60s（慢速档）/ 3.5s（快速档）**，产品说明需写明。

---

## 附录 A：方案演进记录

| 版本 | 变更 |
|---|---|
| v1 | 初始方案：30s 慢速档 + WiFi 扫描 + 工具流程 |
| v2 | 5s 口径定为"从设备启动起算"；新增快速档（并行采样）；新增敲击容错算法 |
| v3 | 兼容现有 Logger 逻辑：`[SELFTEST]` 标记 + INFO 级别 + 240 字节行约束 + tag 无关解析 |
| v4 | M1 实现反馈：① 扰动来源区分——扰动以陀螺为主（加速度平静）时，干净率不足判 `DRIFT_NOISE` 而非 `NOT_AT_REST`（坏板原因码稳定）；② 新增卡死检测——整窗 6 通道零变化判 `DATA_ERROR`，DRIFT 行新增 `stuck` 字段；③ WiFi 扫描截止放宽至 3s（实测单次 ~2.4s）；④ `DATA_ERROR` 丢样本判据改为比例（>25% 干净样本）以容忍扫描期 FIFO 压力 |
| v5 | 标定数据收集（2026-08-22）：好板 ×7 PASS（跨 ESP8285H16/N08、ESP8266EX）；坏板 3 类——DATA_ERROR（旧构建）、DRIFT_NOISE ×5（z 轴 μ≈-8.5°/s 稳定 FAIL）、NO_IMU ×3（虚焊，reason=NO_IMU、wifi=true 稳定）。v1 阈值对现有数据分离良好，详见 §10.1 |
| v6 | 工具完善（2026-08-23）：① 全自动流水线 `auto_selftest.py`（插拔即测+CSV+Web UI+声音门禁+刷机进度条+防多开）落地；② 波特率默认 2000000（失败降 1500000→921600→460800→115200，后收窄为最低 1500000）；③ `--erase-all` 默认关（自检无状态、不写 NVS，仅擦写入区更快）；④ **M4 取消**（PIO 钩子/`--batch` 被流水线取代，JSON 已覆盖） |
| v7 | 刷机容错（2026-08-23）：① CSV 记录 MAC（CH340 USB 信息相同，MAC 才是板级唯一标识）+ 历史反查回填；② 波特率最低限 1500000；③ **MD5 校验失败检测**：`MD5 of file does not match data in flash` → 自动 `--erase-all` 重试一次，仍失败判定 flash 硬件故障（`flash_md5_fail`）；真机验证（MAC 40:f5:20:cc:a2:ba）触发完整链路 |
| v8 | 未上电检测（2026-08-23）：板子插入但未开机——esptool 报 `Failed to connect to Espressif device: No serial data received` 且无任何 ESP 响应特征（无 MAC/chip 检测）→ 判 `reason=no_power`（退出码 3），跳过 erase-all 重试；坏板参考扩至 5 类 |

## 附录 B：相关现有代码位置（参考）

- 日志格式：`src/logging/Logger.cpp`（`Serial.printf("[%-5s] [%s] %s\n", ...)`）
- 级别过滤：`src/logging/Level.h`、`src/debug.h`（默认 `LOG_LEVEL_DEBUG`）
- 消息内标记惯例：`src/serial/serialcommands.cpp`（`[TEST]`、`[WSCAN]`）
- 静止检测：`src/sensors/RestCalibrationDetector.cpp`、`SensorFusion::getRestDetected()`
- WiFi 扫描逻辑：`src/serial/serialcommands.cpp` 的 `WIFISCAN` 分支（断开→扫描→恢复）
- 状态/LED：`src/status/LEDManager.cpp`
- 配置/NVS：`src/configuration/Configuration.cpp`
- 自检状态机（M1 实现）：`src/selftest/SelfTestManager.{h,cpp}`（阈值常量在 .h 顶部，判定逻辑在 `finalize()`）
- 原始样本钩子：`src/sensors/sensor.h` 的 `RawSample`/`getRawSample()`/`getRestDetected()`；`src/sensors/softfusion/softfusionsensor.h` 的实现（缩放后样本 + FIFO 丢样本计数）
- 上电触发：`src/main.cpp`（`selfTestManager.setup()/update()`）+ `platformio.ini` 的 `-DSELFTEST_FAST`；手动触发：`src/serial/serialcommands.cpp` 的 `GET SELFTEST`
- 全自动流水线（M4 部分）：`tools/auto_selftest.py`（串口插拔轮询 → 自动调 `selftest_flash.py --json` → CSV 留档；支持 `--once` 单块调试；`--ui-host 0.0.0.0` 供局域网大屏）
- Web 提示界面（M4 部分）：`tools/selftest_ui.py`（内嵌 HTTP 服务 + 全屏 PASS/FAIL 页面 + 声音提示 + 计数；纯标准库）

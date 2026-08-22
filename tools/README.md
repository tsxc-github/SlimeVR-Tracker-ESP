# selftest-flash — ESP-12F 刷机 + 上电自检一体工具

把「刷入固件 → 打开串口监听 → 解析 `[SELFTEST]` 协议行 → 输出结果」串成一条命令，
面向 **ESP-12F（ESP8266，4MB flash，dio，40MHz）** 标定。设计依据见
[`docs/selftest-flash-tool-design.md`](../docs/selftest-flash-tool-design.md)。

## 环境准备

```bat
pip install -r tools\requirements.txt
:: 或
pip install esptool pyserial
```

- Python 3.8+
- CH340 / CP210x 等 USB 转串口驱动
- esptool（刷机）、pyserial（监听）

## 用法

```bat
:: 刷机 + 自检（默认不整片擦除，刷入更快；需要清 NVS 旧配置时加 --erase-all）
python tools\selftest_flash.py --port COM5 --firmware dist\firmware-factory.bin

:: 机器可解析输出（产线脚本）
python tools\selftest_flash.py --port COM5 --firmware dist\firmware-factory.bin --json

:: 只监听不刷机（开发调试，需固件已输出 [SELFTEST] 行）
python tools\selftest_flash.py --no-flash --port COM5
python tools\selftest_flash.py --no-flash --port COM5 --reset

:: 自动探测串口（仅当系统只有一个串口时）
python tools\selftest_flash.py --firmware dist\firmware-factory.bin
```

> 日志默认归档到 `logs/selftest-flash-<端口>-<时间戳>.log`（目录自动创建；含 esptool 全部输出与串口原始行）。
> 用 `--log-file PATH` 指定路径（此时不归档），`--no-log` 关闭。

## 固件要求

1. 固件为**合并固件 bin**（bootloader + 分区表 + app，写入地址 `0x0`）。
   PlatformIO 构建产物即 `.pio\build\<env>\firmware.bin`（ESP8266 单文件合并镜像），可直接使用。
2. 固件上电后须按协议输出 `[SELFTEST]` 行（走现有 `Logger`，`LOG_LEVEL ≤ INFO`）。
   > 固件侧 `SelfTestManager`（方案 M1）**已实现**（`src/selftest/SelfTestManager.{h,cpp}`），
   > 在 `platformio.ini` 的 `BOARD_SLIMEVR` env 上加 `-DSELFTEST_FAST` 即上电自动跑快速档并输出协议行；
   > 也可用串口命令 `GET SELFTEST` 手动触发（见 `src/serial/serialcommands.cpp`）。
   > 若收不到 `RESULT` 行（退出码 2），先确认固件确实带 `SELFTEST_FAST` 且 `LOG_LEVEL ≤ INFO`。
3. 串口波特率须与固件 `serialBaudRate` 一致（本仓库为 `115200`，工具默认值同）。

## 实际执行的刷机命令

ESP-12F（esp8266）默认构造如下（`--erase-all` 默认关闭，只擦写入区域更快；`--baud` 默认 2000000，失败自动降到 1500000 重试（最低档，长期实测稳定），`--flash-size` 默认自动探测，`--flash-mode` 默认 `dout`——与 esp8285 板卡官方配置一致）：

```
esptool.py --chip esp8266 --port COM5 --baud 2000000 --before default_reset --after hard_reset \
    write_flash --flash_mode dout --flash_freq 40m --flash_size detect 0x0 firmware.bin
```

> 注意：ESP8285 内嵌 flash 只保证 DOUT 模式（实测 dio 会导致 N08 板不启动）；ESP-12F 等外部
> flash 模块常用 dio。模式不对时设备刷完不输出，可换 `--flash-mode dout`/`dio` 重刷。

## 退出码契约

| 码 | 含义 |
|---|---|
| 0 | 自检通过 |
| 1 | 自检失败（附原因码/细节） |
| 2 | 超时 / 无 RESULT / 无串口输出 |
| 3 | 刷机失败 |
| 4 | 串口打不开（占用/无设备） |
| 5 | 参数错误 |

## JSON 输出示例（`--json`）

```json
{
  "flash": {"ok": true, "seconds": 18.4, "baud": 921600},
  "selftest": {
    "result": "PASS",
    "boot_to_result_seconds": 3.4,
    "drift": {
      "window_s": 2.5, "clean_pct": 96, "rejected": 8,
      "accel_median_g": 1.01, "rest": true,
      "gyro_mean_degps": [-0.2, 0.1, -0.31],
      "gyro_std_degps": [0.42, 0.51, 0.38],
      "drop": 0, "spike": 0, "ok": true, "truncated": false
    },
    "wifi": {"scan_ms": 2100, "aps": 12, "rssi": -58, "ok": true, "truncated": false}
  }
}
```

人类可读模式示例：

```
刷机 OK (18.4s @ 1500000 baud) → 自检 PASS (启动后 3.4s) | 0漂 OK (μz=-0.31°/s) | WiFi OK (12个AP, -58dBm)
```

## 全自动流水线：`auto_selftest.py`

插板即测、拔板即停的产线模式，**无需任何人工操作**：

```bat
:: 循环模式：插板 → 自动刷机+自检 → 记录 CSV → 拔出 → 等下一块
python tools\auto_selftest.py --firmware .pio\build\BOARD_SLIMEVR\firmware.bin

:: 只测一块就退出（调试）
python tools\auto_selftest.py --firmware x.bin --once

:: 指定结果文件 / 只认特定串口前缀
python tools\auto_selftest.py --firmware x.bin --csv results.csv --port-prefix COM
```

- 检测：轮询串口（默认 `COM` 前缀，可用 `--port-prefix` 改），检测到插入后去抖 1.2s 再开始；
- 每块板：复用 `selftest_flash.py` 的刷机+自检+JSON 解析（含降速重试、超时判定、退出码）；
- 留档：每块板一行追加到 CSV（时间、端口、**mac（板级唯一标识，CH340 的 USB VID/PID 全相同，用 MAC 区分板子）**、刷机耗时/波特率、结果、原因码、漂移/加速度/WiFi 全部指标）；
- 流程：测完等待拔出，拔出后自动等下一块；测试中被拔出会终止本次；
- 退出：Ctrl+C 优雅退出，已测数据不丢；`--once` 测一块即退出。

### Web 提示界面（默认开启）

启动流水线时自动起一个本地 HTTP 服务并打开浏览器，全屏显示当前板子的结果：
**大字号 PASS（绿）/ FAIL（红 + 原因码）色块 + 关键指标卡片 + 本班次计数 + 可开关声音提示**。
工作人员只需插板/拔板，看屏幕即可，无需操作电脑。

```bat
:: 默认：本机浏览器自动打开 http://127.0.0.1:8765/
python tools\auto_selftest.py --firmware x.bin

:: 产线大屏/其他设备查看（局域网可访问）
python tools\auto_selftest.py --firmware x.bin --ui-host 0.0.0.0 --ui-port 8765

:: 关闭界面（纯流水线）/ 不自动开浏览器
python tools\auto_selftest.py --firmware x.bin --no-ui
python tools\auto_selftest.py --firmware x.bin --no-browser
```

- 页面：浏览器打开后全屏深色界面；顶部 PASS/FAIL/合计计数，中间状态区（等待插入 / 测试中 / 结果色块），下方指标卡片（启动→结果耗时、干净率、加速度、陀螺均值/σ、丢样本、尖峰、WiFi、刷机耗时）；
- **刷机进度条**：测试中实时显示 esptool 阶段进度（擦除 Flash → 写入固件 XX% + 已写/总字节 → 校验 → 复位自检），写入阶段为确定进度条，擦除/校验/自检为不确定动画；
- 声音：**PASS = 上行四连音（C5-E5-G5-C6）**，**FAIL = 双段低音警报（E4-A3 ×2）**，总时长约 1.2–1.5s 更易辨识；页面首次点击解锁声音（浏览器策略），右上角静音开关，偏好存 localStorage；
- 网络：默认 `127.0.0.1` 仅本机；`--ui-host 0.0.0.0` 后局域网任意设备浏览器可访问（产线大屏场景）；
- 端口：默认 8765，被占用自动 `+1` 探测；
- 实现：`tools/selftest_ui.py`，纯 Python 标准库（`http.server` + 内嵌 HTML/JS），零额外依赖；
- 容错：UI 启动/更新失败只警告，不影响刷机/自检主流程。

## 打包为单文件 exe（产线免环境）

在项目根目录运行：

```bat
build_exe.ps1
```

- 自动安装 PyInstaller 并打包，产物：`dist\SlimeVR-SelfTest.exe`（约 12.9MB，含 esptool/pyserial/全部模块，目标机无需装 Python）；
- 单文件自包含：`auto_selftest.py` 已内嵌刷机（原 selftest_flash）与 Web UI（原 selftest_ui）逻辑，PyInstaller 只需打包这一个入口脚本；
- **双击即用**：把 exe 和 `firmware.bin` 放同一目录，双击 exe 自动开浏览器显示结果，插板即测、拔板即停；
- exe 缺省自动查找同目录 `firmware.bin`（找不到再找 `..\.pio\build\BOARD_SLIMEVR\firmware.bin`）；命令行仍可用 `--firmware` 指定；
- 产线场景建议：`dist\SlimeVR-SelfTest.exe` + `firmware.bin` 一起分发，拷贝到任意产线电脑即可用。

## 主要参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--port` | 自动探测 | 串口，如 `COM5` |
| `--firmware` | 必填 | 合并固件 bin（`--no-flash` 时可不填） |
| `--chip` | esp8266 | 芯片类型（本工具以 ESP-12F/esp8266 为主） |
| `--flash-baud` | 2000000 | 失败自动降到 1500000 重试（最低档） |
| `--flash-size` | detect | flash 容量，默认自动探测（ESP-12F 为 4MB，ESP8285 为 2MB） |
| `--serial-baud` | 115200 | 须与固件 `serialBaudRate` 一致 |
| `--boot-timeout` / `--grace` | 5s / 2s | 启动后结果超时口径 |
| `--erase-all` | 关 | 默认只擦写入区域（刷入更快）；开启则整片擦除（清 NVS 旧配置/校准数据时用） |
| `--no-flash` | 关 | 只监听不刷机 |
| `--reset` | 关 | 监听前 DTR/RTS 复位 |
| `--json` / `--log-file` / `--verbose` | — | 输出与留档 |

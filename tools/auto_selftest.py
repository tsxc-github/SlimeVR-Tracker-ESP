#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auto-selftest — 全自动产线流水线：插板即测，拔板即停，无需任何人工操作。

流程：轮询串口 → 检测到设备插入 → 自动刷入固件 → 自动跑快速自检 →
解析 [SELFTEST] 结果 → 追加 CSV 汇总 → 等待该设备拔出 → 等下一块，循环。

用法：
    python tools/auto_selftest.py --firmware .pio/build/BOARD_SLIMEVR/firmware.bin
    python tools/auto_selftest.py --firmware dist/firmware-factory.bin --csv results.csv
    python tools/auto_selftest.py --firmware x.bin --once        # 只测一块（调试）
    python tools/auto_selftest.py --firmware x.bin --no-ui       # 不带 Web 提示界面（纯流水线）
    python tools/auto_selftest.py --firmware x.bin --ui-host 0.0.0.0 --ui-port 8765
                                                                 # 局域网大屏查看（默认仅本机+自动开浏览器）

Web 提示界面：默认启动（tools/selftest_ui.py），浏览器全屏显示当前板 PASS/FAIL +
指标 + 计数 + 可开关声音。`--ui-host 0.0.0.0` 后任意设备可访问。

依赖：esptool、pyserial（与 selftest_flash.py 相同）；UI 仅用 Python 标准库。

退出：Ctrl+C 优雅退出（保留已测数据）。退出码：0 正常；1 内部错误。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
import webbrowser
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
FLASH_TOOL = SCRIPT_DIR / "selftest_flash.py"
DEFAULT_CSV = (SCRIPT_DIR / ".." / "selftest-results.csv").resolve()

try:
    from selftest_ui import SelftestUI  # 同目录模块（仅标准库）
except ImportError:  # 极端情况下 UI 不可用也不阻塞流水线
    SelftestUI = None  # type: ignore[assignment,misc]

POLL_INTERVAL = 0.3        # 串口轮询间隔（秒）
DEBOUNCE_S = 1.2           # 检测到插入后等待稳定（驱动枚举/端口就绪）
SETTLE_AFTER_TEST = 1.0    # 测试结束后等待（让 esptool 释放端口）


def list_devices() -> dict[str, str]:
    """返回 {设备名: hwid}，如 {"COM5": "USB VID:PID=1A86:7523 ..."}。"""
    try:
        from serial.tools import list_ports as lp
    except ImportError:
        print("错误：缺少 pyserial，请先执行：pip install pyserial", file=sys.stderr)
        return {}
    return {p.device: (p.hwid or "") for p in lp.comports() if p.device}


def build_cmd(args: argparse.Namespace, port: str) -> list[str]:
    cmd = [
        sys.executable, str(FLASH_TOOL),
        "--port", port,
        "--json",
        "--firmware", args.firmware,
    ]
    if args.chip:
        cmd += ["--chip", args.chip]
    if args.no_erase_all:
        cmd += ["--no-erase-all"]
    if args.flash_mode:
        cmd += ["--flash-mode", args.flash_mode]
    if args.boot_timeout is not None:
        cmd += ["--boot-timeout", str(args.boot_timeout)]
    if args.grace is not None:
        cmd += ["--grace", str(args.grace)]
    return cmd


def flatten(port: str, hwid: str, code: int, report: dict) -> dict:
    """把一次测试摊平成 CSV 行。MAC 取自 esptool 输出（CH340 的 USB VID/PID 全相同，MAC 才是板级唯一标识）。"""
    flash = report.get("flash", {}) or {}
    st = report.get("selftest", {}) or {}
    drift = st.get("drift", {}) or {}
    wifi = st.get("wifi", {}) or {}
    err = report.get("error", {}) or {}

    def vec(v):
        if isinstance(v, list):
            return "(" + ",".join(f"{x:.2f}" for x in v) + ")"
        return v

    flash_ok = flash.get("ok")
    flash_err = err.get("reason") or ""
    # flash 失败时 result 记为 FLASH_FAIL（区别于自检 TIMEOUT），原因进 error 列
    if flash_ok is False:
        result = "FLASH_FAIL"
    else:
        result = st.get("result")

    return {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "port": port,
        "hwid": hwid,  # USB 信息（CH340 系列均相同，仅供端口定位）
        "mac": (flash.get("mac") or ""),
        "flash_ok": flash_ok,
        "flash_seconds": flash.get("seconds"),
        "baud": flash.get("baud"),
        "exit_code": code,
        "result": result,
        "reason": st.get("reason"),
        "boot_to_result_s": st.get("boot_to_result_seconds"),
        "window_s": drift.get("window_s"),
        "clean_pct": drift.get("clean_pct"),
        "rejected": drift.get("rejected"),
        "accel_median_g": drift.get("accel_median_g"),
        "gyro_mean_degps": vec(drift.get("gyro_mean_degps")),
        "gyro_std_degps": vec(drift.get("gyro_std_degps")),
        "drop": drift.get("drop"),
        "spike": drift.get("spike"),
        "stuck": drift.get("stuck"),
        "wifi_aps": wifi.get("aps"),
        "wifi_rssi": wifi.get("rssi"),
        "wifi_scan_ms": wifi.get("scan_ms"),
        "error": flash_err or err.get("reason"),
        "flash_error": flash_err,  # 供 UI 显示（如 flash_md5_fail）
    }


FIELDS = [
    "time", "port", "hwid", "mac", "flash_ok", "flash_seconds", "baud", "exit_code",
    "result", "reason", "boot_to_result_s", "window_s", "clean_pct", "rejected",
    "accel_median_g", "gyro_mean_degps", "gyro_std_degps", "drop", "spike",
    "stuck", "wifi_aps", "wifi_rssi", "wifi_scan_ms", "error", "flash_error",
]


def append_csv(path: Path, row: dict) -> None:
    new_file = not path.exists()
    try:
        with open(path, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            if new_file:
                w.writeheader()
            w.writerow(row)
    except OSError as e:
        print(f"[auto] 警告：CSV 写入失败 {path}: {e}", file=sys.stderr)


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="auto-selftest",
        description="全自动产线流水线：插入检测 → 自动刷机 → 自动自检 → CSV 留档 → 等拔出 → 循环",
    )
    p.add_argument("--firmware", required=True, help="合并固件 bin（必填）")
    p.add_argument("--csv", default=str(DEFAULT_CSV), help=f"CSV 汇总文件（默认 {DEFAULT_CSV}）")
    p.add_argument("--port-prefix", default="COM", help="只认该前缀的串口（默认 COM，可设如 ACM/ttyUSB）")
    p.add_argument("--chip", default=None, help="透传给刷机工具")
    p.add_argument("--no-erase-all", action="store_true", help="刷机不整片擦除（默认擦除）")
    p.add_argument("--flash-mode", default=None, help="透传 flash 模式")
    p.add_argument("--boot-timeout", type=float, default=None, help="透传启动超时（默认 5s）")
    p.add_argument("--grace", type=float, default=None, help="透传宽容期（默认 2s）")
    p.add_argument("--run-timeout", type=float, default=180.0, help="单块板总超时秒数（默认 180，仅 --once 生效）")
    p.add_argument("--once", action="store_true", help="测一块就退出（调试用）")
    p.add_argument("--no-ui", action="store_true", help="不启动 Web 提示界面（纯流水线）")
    p.add_argument("--ui-host", default="127.0.0.1", help="UI 监听地址（默认 127.0.0.1；0.0.0.0 供局域网访问）")
    p.add_argument("--ui-port", type=int, default=8765, help="UI 端口（默认 8765，占用时自动 +1 探测）")
    p.add_argument("--no-browser", action="store_true", help="不自动打开浏览器（仅打印 URL）")
    return p.parse_args(argv)


def _ui_set(ui, state, port=None, data=None):
    """UI 状态推送（失败仅警告，不阻塞流水线）。"""
    if ui is None:
        return
    try:
        ui.set_state(state, port=port, data=data)
    except Exception as e:  # noqa: BLE001
        print(f"[auto] 警告：UI 更新失败 {e}", file=sys.stderr)


def main(argv=None) -> int:
    args = parse_args(argv)
    if not Path(args.firmware).is_file():
        print(f"错误：固件不存在 {args.firmware}", file=sys.stderr)
        return 1

    csv_path = Path(args.csv)

    # ---- 启动 Web UI（可选） ----
    # 端口占用直接拒绝启动（防多开）：第二个实例会因 UI 端口冲突而退出，
    # 避免两个流水线同时抢同一串口/同一块板。需要纯流水线请显式 --no-ui。
    ui = None
    if not args.no_ui and SelftestUI is not None:
        try:
            ui = SelftestUI(host=args.ui_host, port=args.ui_port)
            if not ui.start():
                print(
                    f"[auto] 错误：UI 端口 {args.ui_host}:{args.ui_port} 被占用，"
                    "拒绝启动（可能已有实例在运行）。请先关闭旧实例，"
                    "或用 --no-ui 运行纯流水线。",
                    file=sys.stderr,
                )
                return 2
            if not args.no_browser and args.ui_host in ("127.0.0.1", "localhost"):
                try:
                    webbrowser.open(ui.url or "")
                except Exception:  # noqa: BLE001
                    pass
            if args.ui_host not in ("127.0.0.1", "localhost"):
                print(f"[auto] UI 局域网地址: http://<本机IP>:{ui.port}/", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(
                f"[auto] 错误：UI 启动异常 {e}，拒绝启动。可用 --no-ui 运行纯流水线。",
                file=sys.stderr,
            )
            return 2

    print(f"[auto] 固件: {args.firmware}", file=sys.stderr)
    print(f"[auto] CSV : {csv_path}", file=sys.stderr)
    print(f"[auto] 就绪：插入设备自动测试，拔出后等待下一块。Ctrl+C 退出。", file=sys.stderr)

    last_tested: str | None = None   # 上次测试的端口（等它被拔出才测下一块）

    try:
        while True:
            devices = list_devices()

            # ---- 空闲：等上一块拔出 ----
            if last_tested is not None:
                if last_tested in devices:
                    time.sleep(POLL_INTERVAL)
                    continue
                print(f"[auto] {last_tested} 已拔出，等待下一块…", file=sys.stderr)
                last_tested = None
                _ui_set(ui, "waiting")
                continue

            # ---- 空闲：找新插入的设备 ----
            candidates = [p for p in sorted(devices) if p.startswith(args.port_prefix)]
            if not candidates:
                time.sleep(POLL_INTERVAL)
                continue

            port = candidates[0]
            hwid = devices[port]
            # 去抖：等端口稳定存在（避免插拔抖动/驱动枚举未完成）
            time.sleep(DEBOUNCE_S)
            devices2 = list_devices()
            if port not in devices2:
                print(f"[auto] {port} 消失（插拔抖动？），继续等待…", file=sys.stderr)
                continue

            print(f"[auto] [{datetime.now():%H:%M:%S}] 检测到插入: {port}（{hwid}）", file=sys.stderr)

            # ---- 声音门禁：UI 存在且声音未解锁时，等待工作人员点击"开启声音" ----
            # （--no-ui 或 UI 不可用时跳过此门禁）
            if ui is not None:
                _ui_set(ui, "waiting", port=port)  # waiting 区会显示解锁按钮
                while not ui.status.sound_unlocked:
                    if port not in list_devices():
                        print(f"[auto] {port} 在等待解锁时被拔出，重新等待…", file=sys.stderr)
                        last_tested = None
                        break
                    time.sleep(0.3)
                if port not in list_devices():
                    continue  # 已拔出，回到循环顶部
                print(f"[auto] 声音已解锁，开始测试 {port}", file=sys.stderr)

            _ui_set(ui, "testing", port=port)

            env = {**os.environ, "PYTHONIOENCODING": "utf-8"}

            def _run_once() -> tuple[int, str, str]:
                """流式运行：逐行读子进程 stderr 解析刷机进度推给 UI。
                返回 (returncode, stdout, stderr)。"""
                proc = subprocess.Popen(
                    build_cmd(args, port),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", errors="replace",
                    env=env,
                )
                assert proc.stdout is not None and proc.stderr is not None
                out_lines: list[str] = []
                err_lines: list[str] = []
                deadline = time.monotonic() + args.run_timeout

                # stdout 交给后台线程收集（JSON 是最后一次性输出）；stderr 由主线程独占
                # 逐行读取（同时解析刷机进度），避免两个迭代器抢同一管道丢行。
                import threading as _th

                def _read_stdout() -> None:
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        out_lines.append(line)

                t_out = _th.Thread(target=_read_stdout, daemon=True)
                t_out.start()

                # 主线程逐行消费 stderr（实时解析进度 + 收集尾部供错误诊断）
                # 进度解析：esptool 刷机阶段输出形如
                #   "Writing at 0x00005077 [> ] 4.8% 16384/343715 bytes..."
                #   "Erasing flash memory (this may take a while)..."
                #   "Verifying written data..." / "Hash of data verified."
                for line in proc.stderr:
                    err_lines.append(line)
                    line_s = line.strip()
                    low = line_s.lower()
                    if ui is not None:
                        try:
                            if "erasing flash" in low:
                                ui.set_progress("erase", None, "擦除 Flash…")
                            elif "writing at 0x" in low and "%" in line_s:
                                m = re.search(r"([\d.]+)%\s+(\d+)/(\d+)\s+bytes", line_s)
                                if m:
                                    pct = float(m.group(1))
                                    done_b = int(m.group(2))
                                    total_b = int(m.group(3))
                                    ui.set_progress("flash", pct, f"写入固件 {done_b//1024}K / {total_b//1024}K")
                            elif "verifying written data" in low:
                                ui.set_progress("verify", None, "校验固件…")
                            elif "hash of data verified" in low:
                                ui.set_progress("verify", 100, "校验完成")
                            elif "hard resetting" in low or "serial port" in low and "connecting" in low:
                                ui.set_progress("test", None, "复位，开始自检…")
                        except Exception:  # noqa: BLE001
                            pass

                t_out.join(timeout=5)
                rc = proc.wait(timeout=max(1, deadline - time.monotonic()))
                return rc, "".join(out_lines), "".join(err_lines)

            try:
                rc, stdout_text, stderr_text = _run_once()
            except subprocess.TimeoutExpired:
                print(f"[auto] {port}: 超时（>{args.run_timeout}s），记录后继续", file=sys.stderr)
                row = flatten(port, hwid, 2, {"error": {"code": 2, "reason": "run timeout"}})
                append_csv(csv_path, row)
                _ui_set(ui, "fail", port=port, data=row)
                last_tested = port
                continue
            except Exception as e:  # noqa: BLE001
                print(f"[auto] {port}: 子进程异常 {e}", file=sys.stderr)
                row = flatten(port, hwid, 1, {"error": {"code": 1, "reason": str(e)}})
                append_csv(csv_path, row)
                _ui_set(ui, "fail", port=port, data=row)
                last_tested = port  # 避免死循环重试同一块
                continue

            # 瞬时失败自动重试一次：串口打不开(4)/无输出(2 无 result)/其他非 JSON 且非明确 FAIL
            if rc in (2, 4) and not stdout_text.strip():
                print(f"[auto] {port}: 首次失败（exit {rc}），2s 后自动重试一次…", file=sys.stderr)
                time.sleep(2.0)
                try:
                    rc, stdout_text, stderr_text = _run_once()
                except subprocess.TimeoutExpired:
                    pass
                except Exception:  # noqa: BLE001
                    pass

            # 子进程非零退出且无 JSON 时，把 stderr 尾部带进错误信息（不再吞掉真实原因）
            err_tail = stderr_text.strip().splitlines()[-8:]
            report: dict = {}
            if stdout_text.strip():
                try:
                    report = json.loads(stdout_text)
                except json.JSONDecodeError:
                    report = {"error": {"code": rc, "reason": "JSON 解析失败", "raw": stdout_text[-300:]}}
            else:
                report = {"error": {"code": rc,
                                    "reason": "无输出" + (" | " + " / ".join(err_tail) if err_tail else "")}}

            # ---- no_power（未开机）：不写 CSV，UI 醒目提示，等待开机后自动重测 ----
            if report.get("flash", {}).get("no_power"):
                print(
                    f"[auto] [{datetime.now():%H:%M:%S}] {port} 未开机(no_power)，UI 提示等待开机，不记录…",
                    file=sys.stderr,
                )
                _ui_set(ui, "no_power", port=port, data={"mac": report.get("flash", {}).get("mac")})
                # 等待开机：每 3s 重测，直到刷机成功/换其他失败，或端口消失（拔出）
                while True:
                    time.sleep(3.0)
                    if port not in list_devices():
                        print(f"[auto] {port} 在等待开机时被拔出", file=sys.stderr)
                        last_tested = None
                        break
                    # 先切 testing：激活进度条区域（即使本次仍 no_power，刷机阶段的进度也能显示）
                    _ui_set(ui, "testing", port=port)
                    try:
                        rc, stdout_text, stderr_text = _run_once()
                    except (subprocess.TimeoutExpired, Exception):  # noqa: BLE001
                        continue
                    rpt: dict = {}
                    if (stdout_text or "").strip():
                        try:
                            rpt = json.loads(stdout_text)
                        except json.JSONDecodeError:
                            rpt = {}
                    if rpt.get("flash", {}).get("no_power"):
                        # 仍未开机：切回 no_power 醒目提醒（进度条区域会随 renderState 重建）
                        _ui_set(ui, "no_power", port=port, data={"mac": rpt.get("flash", {}).get("mac")})
                        continue
                    # 开机成功（或换成了其他失败）：保持 testing，进度条继续
                    report = rpt
                    break
                if port not in list_devices():
                    continue  # 拔出，回到循环顶部

            row = flatten(port, hwid, rc, report)
            append_csv(csv_path, row)
            res = row["result"] or "TIMEOUT"
            reason = row["reason"] or row["error"] or ""
            print(f"[auto] [{datetime.now():%H:%M:%S}] {port} → {res}" + (f" ({reason})" if reason else ""), file=sys.stderr)
            print(f"[auto] 已记录到 {csv_path}；等待拔出 {port}…", file=sys.stderr)
            _ui_set(ui, "pass" if res == "PASS" else "fail", port=port, data=row)
            last_tested = port
            time.sleep(SETTLE_AFTER_TEST)

            if args.once:
                print("[auto] --once：本块测完退出", file=sys.stderr)
                return 0

    except KeyboardInterrupt:
        print("", file=sys.stderr)
        print("[auto] 收到 Ctrl+C，退出（已测数据已写入 CSV）", file=sys.stderr)
        return 0
    except Exception as e:  # noqa: BLE001
        print(f"[auto] 内部错误: {e}", file=sys.stderr)
        return 1
    finally:
        if ui is not None:
            try:
                ui.stop()
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    sys.exit(main())

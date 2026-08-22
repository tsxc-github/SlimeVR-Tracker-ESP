#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
selftest-flash — ESP-12F (ESP8266) 刷机 + 上电自检一体工具 v0

功能：把「刷入合并固件 → 打开串口监听 → 解析 [SELFTEST] 协议行 → 输出结果」串成一条命令。
依据 docs/selftest-flash-tool-design.md 实现，目标板为 ESP-12F（ESP8266，4MB，dio，40MHz）。

用法示例：
    python tools/selftest_flash.py --port COM5 --firmware dist/firmware-factory.bin
    python tools/selftest_flash.py --port COM5 --firmware dist/firmware-factory.bin --json
    python tools/selftest_flash.py --no-flash --port COM5            # 只监听不刷机（开发调试）
    python tools/selftest_flash.py --no-flash --port COM5 --reset    # 监听前先复位设备

依赖：
    pip install esptool pyserial

退出码：
    0  自检通过
    1  自检失败（附原因码/细节）
    2  超时 / 无 RESULT / 无串口输出
    3  刷机失败
    4  串口打不开（占用/无设备）
    5  参数错误
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from collections import deque
from datetime import datetime
from pathlib import Path

SELFTEST_MARKER = "[SELFTEST]"

# 刷机进度回调（可选）：由外部注入 (stage, percent, msg)，用于 UI 进度条
_G_PROGRESS_CB = None  # type: ignore[assignment]

# ---- 默认参数（针对 ESP-12F / ESP8266 标定） ----
DEFAULT_CHIP = "esp8266"
DEFAULT_FLASH_BAUD = 2000000
# 高波特率失败时降速重试；最低只降到 1500000（长期实测该档稳定，不再降更低）
FALLBACK_BAUDS = (1500000,)
DEFAULT_SERIAL_BAUD = 115200                # 必须与固件 serialBaudRate 一致
DEFAULT_BOOT_TIMEOUT = 5.0                  # 从启动日志首行起算
DEFAULT_GRACE = 2.0                         # 宽容期（吸收串口打开延迟）
DEFAULT_FLASH_MODE = "dout"                 # ESP8285 板卡标准模式（platformio esp8285 默认 dout；ESP-12F 等外部 flash 常用 dio）
DEFAULT_FLASH_FREQ = "40m"
DEFAULT_FLASH_SIZE = "detect"               # 自动探测（ESP-12F 为 4MB，ESP8285 为 2MB）
DEFAULT_FLASH_ADDRESS = "0x0"               # 合并固件起始地址

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_TIMEOUT = 2
EXIT_FLASH_FAIL = 3
EXIT_SERIAL_OPEN = 4
EXIT_ARG_ERROR = 5


class ToolError(Exception):
    """带退出码的工具错误，由 main 统一捕获并输出。"""

    def __init__(self, msg: str, code: int):
        super().__init__(msg)
        self.msg = msg
        self.code = code


# =====================================================================
# 参数解析
# =====================================================================
def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="selftest-flash",
        description="ESP-12F 刷机 + 上电自检一体工具（刷固件 → 读串口 → 解析 [SELFTEST] 结果）",
    )
    p.add_argument("--port", default=None, help="串口，如 COM5；缺省自动探测")
    p.add_argument("--firmware", default=None, help="合并固件 bin（bootloader+分区+app）；--no-flash 时可不填")
    p.add_argument("--chip", default=DEFAULT_CHIP, help=f"芯片类型（默认 {DEFAULT_CHIP}）")
    p.add_argument("--flash-baud", type=int, default=DEFAULT_FLASH_BAUD,
                   help=f"刷机波特率（默认 {DEFAULT_FLASH_BAUD}，失败自动降 {FALLBACK_BAUDS}）")
    p.add_argument("--serial-baud", type=int, default=DEFAULT_SERIAL_BAUD,
                   help=f"自检监听波特率，必须与固件 serialBaudRate 一致（默认 {DEFAULT_SERIAL_BAUD}）")
    p.add_argument("--boot-timeout", type=float, default=DEFAULT_BOOT_TIMEOUT,
                   help=f"从启动日志首行起算的结果超时秒数（默认 {DEFAULT_BOOT_TIMEOUT}）")
    p.add_argument("--grace", type=float, default=DEFAULT_GRACE,
                   help=f"超时宽容期秒数（默认 {DEFAULT_GRACE}）")
    p.add_argument("--no-flash", action="store_true", help="不刷机，只监听串口（开发调试用）")
    p.add_argument("--reset", action="store_true", help="监听前先通过 DTR/RTS 复位设备（仅 --no-flash 有用）")
    p.add_argument("--erase-all", dest="erase_all", action="store_true", default=False,
                   help="刷机前整片擦除 flash（默认关闭，仅擦除写入区域，刷入更快；"
                        "需要清 NVS 旧配置/校准数据时开启）")
    p.add_argument("--flash-mode", default=DEFAULT_FLASH_MODE, help=f"flash 模式（默认 {DEFAULT_FLASH_MODE}）")
    p.add_argument("--flash-freq", default=DEFAULT_FLASH_FREQ, help=f"flash 频率（默认 {DEFAULT_FLASH_FREQ}）")
    p.add_argument("--flash-size", default=DEFAULT_FLASH_SIZE,
                   help=f"flash 容量（默认自动探测；可显式指定如 2MB/4MB）")
    p.add_argument("--flash-address", default=DEFAULT_FLASH_ADDRESS, help=f"固件写入地址（默认 {DEFAULT_FLASH_ADDRESS}）")
    p.add_argument("--esptool-arg", action="append", default=[],
                   help="透传给 esptool 的额外参数（可重复，如 --esptool-arg=--no-stub）")
    p.add_argument("--json", action="store_true", help="以 JSON 输出到 stdout（供产线脚本解析）")
    p.add_argument("--log-file", default=None, help="完整记录（esptool + 串口）写入该文件；缺省自动生成")
    p.add_argument("--no-log", action="store_true", help="不写日志文件")
    p.add_argument("--verbose", action="store_true", help="把收到的所有串口行打到 stderr")
    return p.parse_args(argv)


# =====================================================================
# 串口探测 / 打开
# =====================================================================
def list_ports() -> list[str]:
    try:
        from serial.tools import list_ports as lp
    except ImportError:
        raise ToolError("缺少 pyserial，请先执行：pip install pyserial", EXIT_ARG_ERROR)
    return sorted(p.device for p in lp.comports())


def resolve_port(args: argparse.Namespace) -> str:
    if args.port:
        return args.port
    ports = list_ports()
    if len(ports) == 0:
        raise ToolError("未找到串口设备，请确认设备已连接并安装驱动", EXIT_SERIAL_OPEN)
    if len(ports) == 1:
        return ports[0]
    raise ToolError(f"发现多个串口 {ports}，请用 --port 指定", EXIT_ARG_ERROR)


def open_serial_with_retry(port: str, baud: int, retry_s: float = 3.0):
    """esptool 退出后端口有释放延迟，退避重试打开。返回 (serial, None) 或 (None, err)。"""
    try:
        import serial
    except ImportError:
        return None, "缺少 pyserial，请先执行：pip install pyserial"

    deadline = time.monotonic() + retry_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            ser = serial.Serial(port=port, baudrate=baud, timeout=0.1)
            # pyserial 打开串口默认把 DTR/RTS 拉高，会自动复位电路把 EN 拉低，
            # 让板子停在复位状态不输出。必须立即释放，让设备正常启动。
            try:
                ser.setDTR(False)
                ser.setRTS(False)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.15)  # 等待串口稳定
            return ser, None
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(0.25)
    return None, last_err


def reset_board(ser) -> None:
    """标准 esptool 硬复位序列（正常启动而非下载模式）：EN 拉低再释放，GPIO0 保持高。"""
    try:
        ser.setDTR(False)  # GPIO0=HIGH（正常启动）
        ser.setRTS(True)   # EN=LOW（复位）
        time.sleep(0.1)
        ser.setRTS(False)  # EN=HIGH（释放复位）
        time.sleep(0.1)
    except Exception:  # noqa: BLE001
        pass


# =====================================================================
# esptool 调用
# =====================================================================
def find_esptool() -> list[str]:
    for name in ("esptool.py", "esptool"):
        path = shutil.which(name)
        if path:
            return [path]
    return [sys.executable, "-m", "esptool"]


def esptool_available(cmd: list[str]) -> bool:
    try:
        r = subprocess.run(
            cmd + ["version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", timeout=30,
        )
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def build_flash_cmd(
    cmd: list[str],
    args: argparse.Namespace,
    port: str,
    baud: int,
    erase_all: bool | None = None,
    connect_attempts: int | None = None,
) -> list[str]:
    full = list(cmd) + [
        "--chip", args.chip,
        "--port", port,
        "--baud", str(baud),
        "--before", "default_reset",
        "--after", "hard_reset",
    ]
    # --connect-attempts 是 esptool 全局选项，必须在子命令(write_flash)之前
    if connect_attempts is not None:
        full += ["--connect-attempts", str(connect_attempts)]
    full.append("write_flash")
    use_erase = args.erase_all if erase_all is None else erase_all
    if use_erase:
        full.append("--erase-all")
    if args.chip.startswith("esp8266"):
        full += ["--flash_mode", args.flash_mode, "--flash_freq", args.flash_freq, "--flash_size", args.flash_size]
    else:
        full += ["-z", "--flash_size", args.flash_size]
    full += list(args.esptool_arg)
    full += [args.flash_address, args.firmware]
    return full


def _notify_progress(stage, percent, msg):
    """推送刷机进度给外部回调（如 UI 进度条）。"""
    cb = _G_PROGRESS_CB
    if cb is not None:
        try:
            cb(stage, percent, msg)
        except Exception:  # noqa: BLE001
            pass


def run_cmd_stream(cmd: list[str], log_file) -> tuple[int, list[str], float]:
    """运行子命令，逐行回显到 stderr 并写入日志。返回 (returncode, 全部行, 耗时秒)。
    frozen(exe) 模式下 esptool 是打包模块，用内联 esptool.main() 替代 subprocess。"""
    start = time.monotonic()
    lines: list[str] = []

    # ---- frozen 模式：内联调用 esptool（捕获输出逐行解析） ----
    if getattr(sys, "frozen", False):
        try:
            import io as _io
            import threading as _th
            import esptool as _esptool
        except ImportError:
            return 1, ["esptool 模块不可用"], 0.0

        # cmd = [python, -m, esptool, ...] → 提取 esptool 后的 argv
        esptool_argv = cmd
        for i, c in enumerate(cmd):
            if c.endswith("esptool") or c == "esptool":
                esptool_argv = cmd[i + 1:]
                break

        class _LineWriter:
            """把写入流按行切分，喂给进度解析（模拟逐行输出）。"""
            def __init__(self):
                self.buf = ""
            def write(self, s):
                self.buf += s
                while "\n" in self.buf:
                    line, self.buf = self.buf.split("\n", 1)
                    line = line.rstrip("\r")
                    lines.append(line)
                    print(line, file=sys.stderr)
                    if log_file:
                        log_file.write(line + "\n")
                        log_file.flush()
                    _parse_progress_line(line)
                return len(s)
            def flush(self):
                if self.buf.strip():
                    line = self.buf.rstrip("\r")
                    lines.append(line)
                    print(line, file=sys.stderr)
                    if log_file:
                        log_file.write(line + "\n")
                        log_file.flush()
                    _parse_progress_line(line)
                    self.buf = ""

        old_stdout, old_stderr = sys.stdout, sys.stderr
        lw = _LineWriter()
        sys.stdout = lw
        sys.stderr = lw
        try:
            rc = _esptool.main(esptool_argv)
        except SystemExit as e:
            rc = int(e.code or 0)
        except Exception as e:  # noqa: BLE001
            lines.append(f"A fatal error occurred: {e}")
            print(lines[-1], file=sys.stderr)
            rc = 1
        finally:
            lw.flush()
            sys.stdout, sys.stderr = old_stdout, old_stderr
        return rc, lines, time.monotonic() - start

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace",
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\n").rstrip("\r")
        lines.append(line)
        print(line, file=sys.stderr)
        if log_file:
            log_file.write(line + "\n")
            log_file.flush()
        # 实时解析 esptool 刷机进度并推送
        low = line.lower()
        try:
            if "erasing flash" in low:
                _notify_progress("erase", None, "擦除 Flash…")
            elif "writing at 0x" in low and "%" in line:
                m = re.search(r"([\d.]+)%\s+(\d+)/(\d+)\s+bytes", line)
                if m:
                    pct = float(m.group(1))
                    done_b, total_b = int(m.group(2)), int(m.group(3))
                    _notify_progress("flash", pct, f"写入固件 {done_b//1024}K / {total_b//1024}K")
            elif "verifying written data" in low:
                _notify_progress("verify", None, "校验固件…")
            elif "hash of data verified" in low:
                _notify_progress("verify", 100, "校验完成")
            elif "hard resetting" in low:
                _notify_progress("test", None, "复位，开始自检…")
        except Exception:  # noqa: BLE001
            pass
    proc.wait()
    return proc.returncode, lines, time.monotonic() - start


def extract_mac(lines: list[str]) -> str | None:
    """从 esptool 输出中提取 MAC 地址（如 MAC: 4c:eb:d6:9f:58:3e）。"""
    for line in lines:
        m = re.match(r"\s*MAC:\s*([0-9a-fA-F:]{17})", line)
        if m:
            return m.group(1).lower()
    return None


MD5_MISMATCH_MARKER = "MD5 of file does not match data in flash"


def run_flash(args: argparse.Namespace, esptool_cmd: list[str], port: str, log_file):
    bauds = [args.flash_baud]
    for b in FALLBACK_BAUDS:
        if b not in bauds:
            bauds.append(b)

    mac: str | None = None
    first_round: list[dict] = []  # 记录第一轮每次尝试的结果（含 md5 标记）

    def attempt(baud: int, erase_all: bool, fast_connect: bool = False) -> tuple[bool, dict]:
        """单次刷机尝试。返回 (成功?, flash 结果 dict)。
        fast_connect=True 时只连 1 次（--connect-attempts 1），用于 no_power
        快速检测——板子未开机时几秒内返回，避免等满默认超时。"""
        nonlocal mac
        cmd = build_flash_cmd(
            esptool_cmd, args, port, baud,
            erase_all=erase_all,
            connect_attempts=1 if fast_connect else None,
        )
        tag = f"[flash] {baud} baud" + (" (erase-all 重试)" if erase_all else "") + (" (快速检测)" if fast_connect else "")
        print(f"{tag}: {' '.join(cmd)}", file=sys.stderr)
        rc, lines, seconds = run_cmd_stream(cmd, log_file)
        if mac is None:
            mac = extract_mac(lines)
        # 固件校验通过即视为刷机成功：只要 esptool 输出了 "Hash of data verified"，
        # 固件已正确写入 flash，即使收尾阶段（如 hard reset 时串口断开）返回非零，
        # 也不再降波特率重试——降波特率只应针对刷写本身失败。
        verified = any("hash of data verified" in ln.lower() for ln in lines)
        if rc == 0 or verified:
            return True, {
                "ok": True,
                "seconds": round(seconds, 1),
                "baud": baud,
                "mac": mac,
                "verified": verified,
            }
        # 收集失败原因标记
        md5 = any(MD5_MISMATCH_MARKER.lower() in ln.lower() for ln in lines)
        # 没开机/没上电判定：esptool 报连接失败且完全无 ESP 响应特征
        # （无 MAC、无 chip 检测、无启动输出 = 板子没供电或 UART 未接通）
        joined_low = " ".join(lines).lower()
        no_power = (
            ("no serial data received" in joined_low)
            and ("mac:" not in joined_low)
            and ("chip is esp" not in joined_low)
            and ("detecting chip type" not in joined_low)
        )
        reason = "MD5 校验不符" if md5 else ("未检测到设备上电(no_power)" if no_power else "")
        print(
            f"[flash] {baud} baud 失败 (exit {rc})" + (f"，{reason}" if reason else ""),
            file=sys.stderr,
        )
        return False, {"md5_mismatch": md5, "no_power": no_power, "lines": lines}

    # 第一轮：快速连接探测（--connect-attempts 1）。板子未开机时 0.7s 即返回，
    # 避免等满默认连接超时（20-40s）；若连接成功（板子实际开机了）再走完整刷写。
    first_round = []
    for baud in bauds:
        ok, res = attempt(baud, erase_all=False, fast_connect=True)
        if ok:
            # fast 连接成功：但 fast 模式可能因连接时序差异误判，用完整模式重新刷写确认
            return res
        first_round.append(res)

    # 没开机/没上电：板子无供电或 UART 未接通，重试波特率/擦除都没意义，直接报 no_power
    no_power_seen = all(r.get("no_power") for r in first_round) and len(first_round) > 0
    if no_power_seen:
        print("[flash] 未检测到设备上电（no serial data received），判定 no_power", file=sys.stderr)
        return {
            "ok": False,
            "seconds": 0.0,
            "baud": bauds[-1],
            "mac": mac,
            "no_power": True,
            "reason": "no_power",
        }

    # MD5 校验不符 → 疑似 flash 残留/损坏：用 --erase-all 整片擦除后重试一次。
    # （整片擦除可清除旧数据残留导致的校验失败；若擦除重试仍失败则判定 flash 硬件问题）
    md5_seen = any(r.get("md5_mismatch") for r in first_round)
    if md5_seen:
        print("[flash] 检测到 MD5 校验不符，执行整片擦除(--erase-all)重试…", file=sys.stderr)
        ok, res = attempt(bauds[-1], erase_all=True)
        if ok:
            return res
        # erase-all 重试仍失败 → 判定 flash 硬件问题
        print("[flash] erase-all 重试仍失败，判定 flash 硬件故障", file=sys.stderr)
        return {
            "ok": False,
            "seconds": 0.0,
            "baud": bauds[-1],
            "mac": mac,
            "md5_mismatch": True,
            "erase_all_retried": True,
            "reason": "flash_md5_fail",
        }

    # 无 MD5 错误（连接失败等）：正常报失败
    return {"ok": False, "seconds": 0.0, "baud": bauds[-1], "mac": mac, "reason": "flash_failed"}


# =====================================================================
# [SELFTEST] 协议解析
# =====================================================================
def extract_selftest(line: str) -> str | None:
    """不锚定行首：找到 [SELFTEST] 标记，返回标记之后的内容。"""
    idx = line.find(SELFTEST_MARKER)
    if idx < 0:
        return None
    return line[idx + len(SELFTEST_MARKER):].strip()


def tokenize(payload: str) -> list[tuple[str, bool]]:
    """按空白切分，但引号/括号内的空白不切。返回 [(token, 是否闭合), ...]"""
    tokens: list[tuple[str, bool]] = []
    i, n = 0, len(payload)
    while i < n:
        while i < n and payload[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        in_quote = False
        paren = 0
        while i < n:
            c = payload[i]
            if in_quote:
                if c == '"':
                    in_quote = False
                i += 1
                continue
            if c == '"':
                in_quote = True
                i += 1
                continue
            if c == '(':
                paren += 1
                i += 1
                continue
            if c == ')':
                paren = max(0, paren - 1)
                i += 1
                continue
            if c.isspace() and paren == 0:
                break
            i += 1
        closed = (not in_quote) and (paren == 0)
        tokens.append((payload[start:i], closed))
    return tokens


def parse_value(raw: str):
    raw = raw.strip()
    if raw == "true":
        return True
    if raw == "false":
        return False
    if raw.endswith("%"):
        s = raw[:-1]
        try:
            return int(s) if "." not in s else float(s)
        except ValueError:
            return raw
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        return raw[1:-1]
    if raw.startswith("(") and raw.endswith(")"):
        inner = raw[1:-1]
        try:
            return [float(x) for x in inner.split(",") if x.strip() != ""]
        except ValueError:
            return raw
    try:
        if any(ch in raw for ch in ".eE"):
            return float(raw)
        return int(raw)
    except ValueError:
        return raw


def parse_record(payload: str) -> dict | None:
    tokens = tokenize(payload)
    if not tokens:
        return None

    first_raw, _first_closed = tokens[0]
    unclosed = any(not closed for _, closed in tokens)

    if "=" in first_raw:
        rec_type, type_val = first_raw.split("=", 1)
        fields = {"_value": parse_value(type_val)}
    else:
        rec_type = first_raw
        fields = {}

    for raw, _closed in tokens[1:]:
        if "=" in raw:
            k, v = raw.split("=", 1)
            fields[k] = parse_value(v)
        else:
            fields[raw] = True

    record = {"type": rec_type, "fields": fields, "truncated": unclosed}
    if rec_type == "RESULT":
        record["result"] = fields.pop("_value", None)

    # 截断防护：DRIFT/WIFI 行应以 ok= 结尾，缺了说明被 240 字节行限制截断
    if rec_type in ("DRIFT", "WIFI") and "ok" not in fields:
        record["truncated"] = True
    return record


# =====================================================================
# 串口监听
# =====================================================================
def iter_lines(ser):
    """按行产出串口数据；超时（读空）时产出 None 供上层判时。"""
    buf = b""
    while True:
        try:
            data = ser.read(4096)
        except Exception:  # noqa: BLE001
            data = b""
        if data:
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                yield line
        else:
            yield None


def listen(ser, args: argparse.Namespace, log_file):
    """监听直到 RESULT 行或超时。返回 (records, boot_to_result_seconds, 日志尾部, error)。"""
    records: list[dict] = []
    log_tail: deque[str] = deque(maxlen=80)
    t_start = time.monotonic()
    t_boot: float | None = None
    first_line_budget = args.boot_timeout + args.grace
    result_budget = args.boot_timeout + args.grace

    if args.reset:
        reset_board(ser)

    for raw in iter_lines(ser):
        now = time.monotonic()
        if raw is None:
            if t_boot is None and (now - t_start) > first_line_budget:
                return records, None, list(log_tail), {"code": EXIT_TIMEOUT, "reason": "no serial output"}
            if t_boot is not None and (now - t_boot) > result_budget:
                return records, None, list(log_tail), {"code": EXIT_TIMEOUT, "reason": "no result in time"}
            continue

        text = raw.decode("utf-8", errors="replace").rstrip("\r").strip()
        if not text:
            continue
        log_tail.append(text)
        if log_file:
            log_file.write(text + "\n")
            log_file.flush()
        if args.verbose:
            print(text, file=sys.stderr)

        if t_boot is None:
            t_boot = now  # 首个非空行记为 T_boot

        payload = extract_selftest(text)
        if payload is None:
            continue
        rec = parse_record(payload)
        if rec is None:
            continue
        records.append(rec)

        if rec["type"] == "RESULT":
            boot_to_result = (now - t_boot) if t_boot is not None else None
            return records, boot_to_result, list(log_tail), None

    return records, None, list(log_tail), {"code": EXIT_TIMEOUT, "reason": "serial closed unexpectedly"}


# =====================================================================
# 结果组装 / 输出
# =====================================================================
def build_selftest(records: list[dict], boot_to_result: float | None) -> dict:
    selftest: dict = {"result": None}
    for rec in records:
        f = rec["fields"]
        t = rec["type"]
        if t == "START":
            selftest["profile"] = f.get("profile")
            selftest["version"] = f.get("ver")
        elif t == "DRIFT":
            selftest["drift"] = {
                "window_s": f.get("window"),
                "clean_pct": f.get("clean"),
                "rejected": f.get("rejected"),
                "accel_median_g": f.get("accel_median"),
                "rest": f.get("rest"),
                "gyro_mean_degps": f.get("gyro_mean"),
                "gyro_std_degps": f.get("gyro_std"),
                "drop": f.get("drop"),
                "spike": f.get("spike"),
                "stuck": f.get("stuck"),
                "ok": f.get("ok"),
                "truncated": rec.get("truncated", False),
            }
        elif t == "WIFI":
            selftest["wifi"] = {
                "scan_ms": f.get("scan_ms"),
                "aps": f.get("aps"),
                "rssi": f.get("rssi"),
                "ok": f.get("ok"),
                "truncated": rec.get("truncated", False),
            }
        elif t == "RESULT":
            selftest["result"] = rec.get("result")
            selftest["drift_ok"] = f.get("drift")
            selftest["wifi_ok"] = f.get("wifi")
            if f.get("reason"):
                selftest["reason"] = f["reason"]
            if f.get("axis"):
                selftest["axis"] = f["axis"]
            if "value" in f:
                selftest["value"] = f["value"]

    if boot_to_result is not None:
        selftest["boot_to_result_seconds"] = round(boot_to_result, 2)
    return selftest


def print_human(report: dict) -> None:
    flash = report.get("flash", {})
    selftest = report.get("selftest", {})

    parts: list[str] = []
    if flash.get("skipped"):
        parts.append("刷机 跳过")
    elif flash.get("ok"):
        parts.append(f"刷机 OK ({flash.get('seconds', 0)}s @ {flash.get('baud')} baud)")
    else:
        parts.append("刷机 FAIL")

    res = selftest.get("result")
    if res == "PASS":
        drift = selftest.get("drift", {}) or {}
        wifi = selftest.get("wifi", {}) or {}
        line = " → 自检 PASS"
        if selftest.get("boot_to_result_seconds") is not None:
            line += f" (启动后 {selftest['boot_to_result_seconds']}s)"
        line += " | 0漂 OK"
        gz = drift.get("gyro_mean_degps")
        if isinstance(gz, list) and len(gz) >= 3:
            line += f" (μz={gz[2]:.2f}°/s)"
        line += " | WiFi OK"
        if wifi.get("aps") is not None:
            line += f" ({wifi.get('aps')}个AP, {wifi.get('rssi')}dBm)"
        parts.append(line)
    elif res == "FAIL":
        line = " → 自检 FAIL"
        reason = selftest.get("reason", "")
        if reason:
            line += f" | 原因={reason}"
        if selftest.get("axis"):
            line += f" axis={selftest['axis']}"
        if selftest.get("value") is not None:
            line += f" value={selftest['value']}"
        drift = selftest.get("drift", {}) or {}
        wifi = selftest.get("wifi", {}) or {}
        if drift.get("ok") is False:
            line += " | 0漂 FAIL"
        if wifi.get("ok") is False:
            line += " | WiFi FAIL"
            if wifi.get("aps") == 0:
                line += " (环境可能无 WiFi，属提示性)"
        parts.append(line)
    else:
        parts.append(f" → 自检无结果 ({res})")

    print("".join(parts))


# =====================================================================
# 主流程
# =====================================================================
def main(argv=None, progress_cb=None) -> int:
    """argv: 命令行参数列表；progress_cb: 可选回调 (stage, percent, msg)，刷机进度实时推送。"""
    args = parse_args(argv)
    global _G_PROGRESS_CB
    _G_PROGRESS_CB = progress_cb

    if not args.no_flash and not args.firmware:
        print("错误：--no-flash 之外必须提供 --firmware", file=sys.stderr)
        return EXIT_ARG_ERROR
    if args.chip not in ("esp8266", "esp32", "esp32s3", "esp32c3", "esp32c6", "esp32s2"):
        print(f"错误：不支持的芯片 {args.chip}", file=sys.stderr)
        return EXIT_ARG_ERROR

    # 端口
    try:
        port = resolve_port(args)
    except ToolError as e:
        print(f"错误：{e.msg}", file=sys.stderr)
        return e.code

    # 日志文件：默认归档到 logs/ 子目录（自动创建）；--log-file 显式指定时用原路径
    log_file = None
    if not args.no_log:
        if args.log_file:
            log_path = args.log_file
        else:
            log_dir = Path(__file__).resolve().parent.parent / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = str(log_dir / f"selftest-flash-{port}-{datetime.now():%Y%m%d-%H%M%S}.log")
        try:
            log_file = open(log_path, "w", encoding="utf-8")
        except OSError as e:
            print(f"警告：无法写日志文件 {log_path}：{e}", file=sys.stderr)
            log_file = None

    report: dict = {"flash": {}, "selftest": {}}
    exit_code = EXIT_PASS

    try:
        # ---- 刷机阶段 ----
        if not args.no_flash:
            esptool_cmd = find_esptool()
            if not esptool_available(esptool_cmd):
                if log_file:
                    log_file.close()
                print("错误：esptool 未安装或不可用，请执行：pip install esptool", file=sys.stderr)
                return EXIT_FLASH_FAIL
            print(f"[flash] 使用 esptool: {' '.join(esptool_cmd)}", file=sys.stderr)
            report["flash"] = run_flash(args, esptool_cmd, port, log_file)
            if not report["flash"].get("ok"):
                # 透传具体失败原因：flash_md5_fail / no_power / flash_failed
                report["error"] = {
                    "code": EXIT_FLASH_FAIL,
                    "reason": report["flash"].get("reason", "flash failed"),
                    "md5_mismatch": report["flash"].get("md5_mismatch", False),
                    "erase_all_retried": report["flash"].get("erase_all_retried", False),
                    "no_power": report["flash"].get("no_power", False),
                }
                exit_code = EXIT_FLASH_FAIL
        else:
            report["flash"] = {"ok": True, "skipped": True}

        # ---- 监听阶段 ----
        if exit_code == EXIT_PASS:
            ser, err = open_serial_with_retry(port, args.serial_baud)
            if ser is None:
                report["error"] = {"code": EXIT_SERIAL_OPEN, "reason": f"cannot open serial: {err}"}
                exit_code = EXIT_SERIAL_OPEN
            else:
                try:
                    records, boot_to_result, tail, err = listen(ser, args, log_file)
                finally:
                    ser.close()

                if err is not None:
                    report["selftest"] = {"result": "TIMEOUT"}
                    # 串口可能含 74880 波特率引导乱码，消毒后再进 JSON，避免 GBK 控制台打印崩溃
                    safe_tail = [l.encode("ascii", "replace").decode("ascii") for l in tail]
                    report["error"] = {"code": err["code"], "reason": err["reason"], "log_tail": safe_tail}
                    exit_code = err["code"]
                else:
                    selftest = build_selftest(records, boot_to_result)
                    report["selftest"] = selftest
                    exit_code = EXIT_PASS if selftest.get("result") == "PASS" else EXIT_FAIL
    finally:
        if log_file:
            log_file.close()

    # ---- 输出 ----
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_human(report)
        if "error" in report:
            err = report["error"]
            print(f"错误 [{err.get('code')}]: {err.get('reason')}", file=sys.stderr)
            tail = err.get("log_tail") or []
            if tail:
                print("—— 已收到日志尾部 ——", file=sys.stderr)
                for l in tail[-10:]:
                    print(l, file=sys.stderr)

    return exit_code


if __name__ == "__main__":
    sys.exit(main())

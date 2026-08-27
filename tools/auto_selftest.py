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
import shutil
import subprocess
import sys
import time
import webbrowser
from collections import deque
from datetime import datetime
from pathlib import Path
import json
import socket
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# PyInstaller 单文件模式：__file__ 指向临时解压目录，基准必须是 sys.executable 所在目录
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
SCRIPT_DIR = BASE_DIR
DEFAULT_CSV = SCRIPT_DIR / "selftest-results.csv"  # 相对工具自身目录：exe 模式=exe 所在目录，源码模式=tools/ 目录（不依赖启动时的 cwd）
DEFAULT_VID_PID = "1A86:7523"  # CH340C 固定 USB VID:PID，用于排除系统自带串口（空字符串=不过滤）


POLL_INTERVAL = 0.3        # 串口轮询间隔（秒）
DEBOUNCE_S = 1.2           # 检测到插入后等待稳定（驱动枚举/端口就绪）
SETTLE_AFTER_TEST = 1.0    # 测试结束后等待（让 esptool 释放端口）

class _UITCPServer(ThreadingHTTPServer):
    """禁用 SO_REUSEADDR：Windows 下防止两个实例绑定同一端口（防多开）。"""

    allow_reuse_address = False

PAGE_TITLE = "SlimeVR 产线自检"

# ---------------------------------------------------------------------------
# 状态对象（线程安全）
# ---------------------------------------------------------------------------
class Status:
    """共享状态快照。state: waiting | testing | pass | fail。
    progress: {"stage": "erase"|"flash"|"verify"|"test", "percent": float|None,
               "msg": str}，刷机阶段实时更新（percent=None 表示不确定进度）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self.state = "waiting"
        self.port: str | None = None
        self.data: dict = {}
        self.counters = {"pass": 0, "fail": 0, "total": 0}
        self.last_change: float = time.time()
        self.progress: dict = {"stage": None, "percent": None, "msg": ""}
        # 声音门禁：工作人员点击"开启声音"后才允许流水线开始刷入测试
        self.sound_unlocked: bool = False

    def unlock_sound(self) -> None:
        with self._cond:
            self.sound_unlocked = True
            self.last_change = time.time()  # 更新 ts 使 SSE 推送解锁变化
            self._cond.notify_all()

    def update(self, state: str, port: str | None = None, data: dict | None = None) -> None:
        with self._cond:
            self.state = state
            self.port = port
            if data is not None:
                self.data = data
            self.last_change = time.time()
            if state == "pass":
                self.counters["pass"] += 1
                self.counters["total"] += 1
            elif state == "fail":
                self.counters["fail"] += 1
                self.counters["total"] += 1
            if state in ("pass", "fail", "waiting"):
                self.progress = {"stage": None, "percent": None, "msg": ""}
            self._cond.notify_all()

    def set_progress(self, stage: str | None, percent: float | None, msg: str = "") -> None:
        with self._cond:
            self.progress = {"stage": stage, "percent": percent, "msg": msg}
            self._cond.notify_all()

    def wait_change(self, timeout: float) -> bool:
        """等待状态变化。返回是否有变化（超时返回 False）。"""
        with self._cond:
            self._cond.wait(timeout)
            return True

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "state": self.state,
                "port": self.port,
                "data": self.data,
                "counters": dict(self.counters),
                "progress": dict(self.progress),
                "sound_unlocked": self.sound_unlocked,
                "ts": self.last_change,
            }


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------
class UIHandler(BaseHTTPRequestHandler):
    server_version = "SelftestUI/1.0"
    status_obj: Status = None  # type: ignore[assignment]  # 由 server 注入

    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    def handle_one_request(self):  # noqa: N802
        # 连接在请求间隙被客户端关闭（如 SSE 断开）时静默处理，不打 traceback
        try:
            super().handle_one_request()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
            try:
                self.close_connection = True
            except Exception:  # noqa: BLE001
                pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # 强制不缓存：页面每次刷新都取最新版本（避免旧 JS 残留）
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/" or path == "/index.html":
            self._send(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/status":
            body = json.dumps(self.status_obj.snapshot(), ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8")
        elif path == "/api/events":
            self._sse_loop()
        elif path == "/api/unlock-sound":
            self.status_obj.unlock_sound()
            self._send(200, b'{"ok": true}', "application/json; charset=utf-8")
        elif path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/unlock-sound":
            self.status_obj.unlock_sound()
            self._send(200, b'{"ok": true}', "application/json; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

    def _sse_loop(self) -> None:
        """Server-Sent Events：长连接，状态/进度变化即推送，30s 心跳保活。"""
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.flush()

            last_ts: float | None = None
            last_prog: tuple = (None, None, "")
            while True:
                # 有变化才推送；无变化最多等 30s（心跳）
                snap = self.status_obj.snapshot()
                cur_prog = (
                    snap["progress"].get("stage"),
                    snap["progress"].get("percent"),
                    snap["progress"].get("msg"),
                )
                if snap["ts"] != last_ts or cur_prog != last_prog:
                    body = json.dumps(snap, ensure_ascii=False).encode("utf-8")
                    self.wfile.write(b"data: " + body + b"\n\n")
                    self.wfile.flush()
                    last_ts = snap["ts"]
                    last_prog = cur_prog
                else:
                    # 心跳（30s），保持连接不被代理/防火墙断开
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                self.status_obj.wait_change(30.0)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass  # 客户端断开，结束本线程


class SelftestUI:
    """内嵌 Web UI：start() 起后台线程，stop() 关服。"""

    def __init__(self, host: str = "127.0.0.1", port: int = 8765,
                 quiet: bool = False, status: Status | None = None) -> None:
        self.host = host
        self.port = port
        self.quiet = quiet
        self.status = status or Status()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.url: str | None = None

    def _bind(self) -> ThreadingHTTPServer | None:
        """绑定指定端口；已有服务在监听则拒绝（防止多开实例）。

        Windows 下 SO_REUSEADDR 语义与 Linux 不同，单纯 bind 可能不抛错，
        所以先用 connect 探测：能连上说明端口已被服务占用。
        """
        bind_host = "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host
        try:
            probe = socket.create_connection((bind_host, self.port), timeout=0.5)
            probe.close()
            return None  # 端口有服务在监听 → 拒绝
        except (OSError, ConnectionRefusedError):
            pass  # 端口空闲，可以绑定
        try:
            srv = _UITCPServer((self.host, self.port), UIHandler)
        except OSError:
            return None
        srv.ui_status = self.status  # type: ignore[attr-defined]
        UIHandler.status_obj = self.status  # 类级注入（单例足够）
        self.url = f"http://{self.host}:{self.port}/"
        return srv

    def start(self) -> bool:
        """启动 HTTP 线程。返回是否成功。端口被占用时返回 False（上层应拒绝启动，防止多开）。"""
        srv = self._bind()
        if srv is None:
            if not self.quiet:
                print(
                    f"[ui] 端口 {self.host}:{self.port} 已被占用——可能已有 auto_selftest 实例在运行。"
                    "为防多开，本实例拒绝启动。请先关闭旧实例，或用 --no-ui 运行纯流水线。",
                    file=__import__("sys").stderr,
                )
            return False
        self._server = srv
        self._thread = threading.Thread(target=srv.serve_forever, daemon=True, name="selftest-ui")
        self._thread.start()
        if not self.quiet:
            print(f"[ui] Web UI: {self.url}", file=__import__("sys").stderr)
            if self.host in ("0.0.0.0", "::"):
                print(f"[ui] 局域网访问: http://<本机IP>:{self.port}/", file=__import__("sys").stderr)
        return True

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:  # noqa: BLE001
                pass
            self._server = None

    def set_state(self, state: str, port: str | None = None, data: dict | None = None) -> None:
        self.status.update(state, port, data)

    def set_progress(self, stage: str | None, percent: float | None, msg: str = "") -> None:
        self.status.set_progress(stage, percent, msg)


# ---------------------------------------------------------------------------
# 前端页面（内嵌 CSS/JS，单文件）
# ---------------------------------------------------------------------------
PAGE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%TITLE%</title>
<style>
  * { margin:0; padding:0; box-sizing:border-box; }
  html, body { height:100%; }
  body {
    font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif;
    background:#0d1117; color:#e6edf3;
    display:flex; flex-direction:column;
    overflow:hidden; user-select:none;
  }
  /* 顶部统计条 */
  #topbar {
    display:flex; align-items:center; justify-content:space-between;
    padding:1.2vh 2vw; background:#161b22; border-bottom:1px solid #30363d;
    font-size:2.2vh; flex:0 0 auto;
  }
  #counters { display:flex; gap:3vw; font-weight:600; }
  .cnt-pass { color:#3fb950; }
  .cnt-fail { color:#f85149; }
  .cnt-total { color:#e6edf3; }
  #sound-btn {
    background:#21262d; color:#e6edf3; border:1px solid #30363d;
    border-radius:0.6vh; padding:0.8vh 1.6vw; font-size:2vh; cursor:pointer;
  }
  #sound-btn.off { background:#2d333b; color:#8b949e; }
  /* 中间状态区 */
  #main {
    flex:1; display:flex; flex-direction:column; align-items:center; justify-content:center;
    transition: background 0.4s ease;
  }
  #main.waiting { background:#161b22; }
  #main.testing { background:#1f2a3a; }
  #main.pass    { background:linear-gradient(160deg,#0d3b1e,#0e6b2e); }
  #main.fail    { background:linear-gradient(160deg,#4a1210,#8b1e1a); }
  #main.no_power { background:linear-gradient(160deg,#4a3508,#8a5f10); }
  /* no_power 警示闪烁 */
  @keyframes blink { 0%,100% { opacity:1; } 50% { opacity:0.35; } }
  #np-title { font-size:12vh; font-weight:900; animation: blink 1.2s ease-in-out infinite; }
  #np-sub   { font-size:4.5vh; margin-top:2vh; color:rgba(255,230,150,0.95); }
  #np-hint  { font-size:2.6vh; margin-top:1.5vh; color:rgba(255,230,150,0.6); }

  #state-title { font-size:9vh; font-weight:800; letter-spacing:0.5vh; }
  #state-sub   { font-size:3.4vh; margin-top:1.2vh; color:rgba(230,237,243,0.85); }
  #big-result  { font-size:18vh; font-weight:900; line-height:1; }
  #reason      { font-size:6vh; font-weight:700; margin-top:1.5vh; }
  #detail-line { font-size:3vh; margin-top:1vh; color:rgba(230,237,243,0.8); }

  /* 指标卡片 */
  #metrics {
    display:flex; flex-wrap:wrap; gap:1.2vh 1.6vw; justify-content:center;
    margin-top:3vh; max-width:86vw;
  }
  .mcard {
    background:rgba(13,17,23,0.55); border:1px solid rgba(255,255,255,0.14);
    border-radius:1vh; padding:1.2vh 1.4vw; text-align:center; min-width:10vw;
  }
  .mcard .k { font-size:1.9vh; color:rgba(230,237,243,0.7); }
  .mcard .v { font-size:2.9vh; font-weight:700; margin-top:0.4vh; }
  .mcard .v.bad { color:#f85149; }

  /* 旋转动画（测试中） */
  .spin {
    width:7vh; height:7vh; border:0.9vh solid rgba(255,255,255,0.25);
    border-top-color:#58a6ff; border-radius:50%;
    animation: rot 0.9s linear infinite; margin-bottom:2.5vh;
  }
  @keyframes rot { to { transform: rotate(360deg); } }

  /* 刷机进度条 */
  #prog-wrap {
    width:min(70vw, 900px); margin-top:3vh; text-align:center;
  }
  #prog-msg { font-size:2.8vh; margin-bottom:1.4vh; color:rgba(230,237,243,0.9); }
  #prog-track {
    width:100%; height:3.2vh; background:rgba(13,17,23,0.6);
    border:1px solid rgba(255,255,255,0.18); border-radius:1.6vh;
    overflow:hidden; position:relative;
  }
  #prog-fill {
    height:100%; width:0%; background:linear-gradient(90deg,#58a6ff,#1f6feb);
    border-radius:1.6vh; transition:width 0.25s ease;
  }
  #prog-fill.indet {
    width:30% !important;
    animation: indet 1.2s ease-in-out infinite alternate;
  }
  @keyframes indet { from { margin-left:0%; } to { margin-left:70%; } }

  /* 声音解锁按钮（未解锁时居中大按钮） */
  #unlock {
    margin-top:4vh; background:#238636; color:#fff;
    border:none; border-radius:1.4vh; padding:2.6vh 5vw;
    font-size:4.6vh; font-weight:700; letter-spacing:0.3vh;
    cursor:pointer; z-index:10; box-shadow:0 1vh 3vh rgba(0,0,0,0.4);
  }
  #unlock:hover { background:#2ea043; }
  #unlock.hidden { display:none; }
</style>
</head>
<body>
  <div id="topbar">
    <div id="title" style="font-weight:700; font-size:2.4vh;">%TITLE%</div>
    <div id="counters">
      <span class="cnt-pass">✔ PASS <b id="n-pass">0</b></span>
      <span class="cnt-fail">✘ FAIL <b id="n-fail">0</b></span>
      <span class="cnt-total">合计 <b id="n-total">0</b></span>
    </div>
    <button id="sound-btn">🔊 声音开</button>
  </div>

  <div id="main" class="waiting">
    <div id="state-title">等待插入设备…</div>
    <div id="state-sub">插上板子自动开始测试</div>
  </div>

  <button id="unlock">🔊 点击开启声音</button>

<script>
const els = {
  main: document.getElementById('main'),
  title: document.getElementById('state-title'),
  sub: document.getElementById('state-sub'),
  nPass: document.getElementById('n-pass'),
  nFail: document.getElementById('n-fail'),
  nTotal: document.getElementById('n-total'),
  soundBtn: document.getElementById('sound-btn'),
  unlock: document.getElementById('unlock'),
};

let audioCtx = null;
let soundOn = localStorage.getItem('selftest_sound') !== 'off';
let lastState = null;
let lastResult = null;
let lastUnlocked = false;

function setSoundBtn() {
  els.soundBtn.textContent = soundOn ? '🔊 声音开' : '🔇 声音关';
  els.soundBtn.classList.toggle('off', !soundOn);
  localStorage.setItem('selftest_sound', soundOn ? 'on' : 'off');
}
setSoundBtn();

els.soundBtn.addEventListener('click', () => {
  soundOn = !soundOn;
  setSoundBtn();
  unlockAudio();
});

// 浏览器 autoplay 限制：解锁 AudioContext 并通知后端（后端凭此放行刷入测试）
function unlockAudio() {
  // 即时视觉反馈：按钮立即隐藏，不等 SSE 回来
  els.unlock.classList.add('hidden');
  els.title.textContent = '声音已开启';
  els.sub.textContent = '正在放行…请稍候';
  try {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
  } catch (e) { /* ignore */ }
  // 通知后端"声音已解锁"，流水线才允许开始刷入
  try {
    fetch('/api/unlock-sound', { method: 'POST' }).catch(() => {});
  } catch (e) { /* ignore */ }
}
els.unlock.addEventListener('click', unlockAudio);
// 页面任意点击也顺带解锁（但不主动通知后端，避免误放行；真正放行靠 unlock 按钮）
document.addEventListener('click', (e) => {
  if (e.target === els.unlock) return;  // 按钮已单独处理
  try {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
  } catch (err) { /* ignore */ }
});

function beep(freq, dur, when) {
  if (!soundOn || !audioCtx || audioCtx.state !== 'running') return;
  const osc = audioCtx.createOscillator();
  const gain = audioCtx.createGain();
  osc.type = 'sine'; osc.frequency.value = freq;
  gain.gain.setValueAtTime(0.0001, audioCtx.currentTime + when);
  gain.gain.exponentialRampToValueAtTime(0.5, audioCtx.currentTime + when + 0.02);
  gain.gain.exponentialRampToValueAtTime(0.0001, audioCtx.currentTime + when + dur);
  osc.connect(gain).connect(audioCtx.destination);
  osc.start(audioCtx.currentTime + when);
  osc.stop(audioCtx.currentTime + when + dur + 0.05);
}
// 更长、更有辨识度的提示音（总时长约 1.2–1.5s）
function playPass() {
  // 上行三连音 C5-E5-G5 + 收尾 C6 高音
  beep(523.25, 0.22, 0);
  beep(659.25, 0.22, 0.30);
  beep(783.99, 0.22, 0.60);
  beep(1046.5, 0.45, 0.92);
}
function playFail() {
  // 双段低音警报：E4-A3 两拍 + E4-A3 两拍（辨识度最高）
  beep(329.63, 0.30, 0);
  beep(220.00, 0.42, 0.36);
  beep(329.63, 0.30, 0.84);
  beep(220.00, 0.55, 1.22);
}

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function vec(s) { return s || '—'; }
function num(s, d=2) {
  if (s == null || s === '') return '—';
  const n = Number(s); return isFinite(n) ? n.toFixed(d) : esc(s);
}

// —— 进度条元素缓存：只更新不重建，保证动画连贯 ——
let progWrap = null, progFill = null, progMsg = null;

function ensureProg() {
  if (!progWrap) {
    els.main.insertAdjacentHTML('beforeend',
      '<div id="prog-wrap"><div id="prog-msg"></div>' +
      '<div id="prog-track"><div id="prog-fill"></div></div></div>');
    progWrap = document.getElementById('prog-wrap');
    progFill = document.getElementById('prog-fill');
    progMsg = document.getElementById('prog-msg');
  }
}

function updateProgress(pg) {
  ensureProg();  // 无条件创建容器（testing 期间持续存在，只更新不重建）
  const stageMsg = (pg && pg.msg) || '正在刷机并自检…';
  const pct = (pg && pg.percent != null) ? Number(pg.percent) : null;
  if (pct == null) {
    // 不确定进度：动画条 + 文案
    progFill.classList.add('indet');
    progFill.style.width = '';
    progMsg.textContent = stageMsg;
  } else {
    // 确定进度：平滑推进（CSS transition 负责），不重建 DOM
    progFill.classList.remove('indet');
    progFill.style.width = pct + '%';
    progMsg.textContent = stageMsg + ' · ' + Math.round(pct) + '%';
  }
}

function resetProgress() {
  progWrap = progFill = progMsg = null;
}

// 状态区重建（仅 state 切换时调用；testing 期间进度条不重建）
function renderState(s) {
  const d = s.data || {};
  els.main.className = s.state;
  resetProgress();

  if (s.state === 'waiting') {
    els.main.innerHTML = '';
    if (!s.sound_unlocked) {
      // 声音门禁：必须先开启声音，流水线才允许刷入测试
      els.title.textContent = '请先开启声音';
      els.sub.textContent = '点击下方按钮开启提示音，之后才能插入设备测试';
      els.unlock.classList.remove('hidden');
      els.unlock.textContent = '🔊 开启声音并放行测试';
    } else {
      els.title.textContent = '等待插入设备…';
      els.sub.textContent = '插上板子自动开始测试';
      els.unlock.classList.add('hidden');
    }
  } else if (s.state === 'testing') {
    els.main.innerHTML = '<div class="spin"></div>';
    els.title.textContent = '测试中…';
    els.sub.textContent = '端口 ' + esc(s.port || '');
    updateProgress(s.progress || {});
  } else if (s.state === 'no_power') {
    // 未开机：醒目提醒工作人员给板子上电（不记录结果）
    // 保留进度条区域：开机后刷机进度条能继续显示，不被警告覆盖
    els.main.innerHTML =
      '<div id="np-title">⚠ 请开机</div>' +
      '<div id="np-sub">板子未上电！请打开电源开关</div>' +
      '<div id="np-hint">端口 ' + esc(s.port || '') + ' · 开机后自动继续测试</div>';
    updateProgress(s.progress || {});
  } else if (s.state === 'pass' || s.state === 'fail') {
    const ok = s.state === 'pass';
    els.main.innerHTML = '';
    els.title.textContent = '';
    // flash 失败（如 flash_md5_fail）优先显示 flash_error，其次 selftest reason
    const flashErr = d.flash_error || '';
    const reasonText = flashErr || d.reason || '';
    const reason = reasonText ? '<div id="reason">' + esc(reasonText) + '</div>' : '';

    const cards = [
      ['启动→结果', num(d.boot_to_result_s) + ' s'],
      ['窗口', num(d.window_s, 1) + ' s'],
      ['干净样本', (d.clean_pct != null ? esc(d.clean_pct) : '—') + '%'],
      ['加速度中位', num(d.accel_median_g, 2) + ' g'],
      ['陀螺均值', esc(vec(d.gyro_mean_degps))],
      ['陀螺σ', esc(vec(d.gyro_std_degps))],
      ['丢样本', d.drop != null ? esc(d.drop) : '—'],
      ['尖峰', d.spike != null ? esc(d.spike) : '—'],
      ['卡死', d.stuck != null ? esc(d.stuck) : '—'],
      ['WiFi', (d.wifi_aps != null ? esc(d.wifi_aps) : '—') + ' AP / ' + (d.wifi_rssi != null ? esc(d.wifi_rssi) : '—') + ' dBm'],
      ['刷机', d.flash_ok === false ? '<span class="bad">失败</span>'
        : num(d.flash_seconds, 1) + ' s @ ' + (d.baud || '—')],
    ];
    const cardsHtml = cards.map(([k, v]) =>
      '<div class="mcard"><div class="k">' + esc(k) + '</div><div class="v">' + v + '</div></div>'
    ).join('');

    els.main.innerHTML =
      '<div id="big-result">' + (ok ? '✔ PASS' : '✘ FAIL') + '</div>' +
      reason +
      '<div id="detail-line">端口 ' + esc(s.port || '') + '</div>' +
      '<div id="metrics">' + cardsHtml + '</div>';
  }
}

// —— SSE 推送（替代轮询）：仅状态/进度变化时收到数据 ——
function onStatus(s) {
  els.nPass.textContent = s.counters.pass;
  els.nFail.textContent = s.counters.fail;
  els.nTotal.textContent = s.counters.total;

  if (s.state !== lastState) {
    // 状态切换：重建状态区 + 播放声音
    renderState(s);
    if (s.state === 'pass') playPass();
    else if (s.state === 'fail') playFail();
    lastState = s.state;
  } else if (s.state === 'waiting' && s.sound_unlocked !== lastUnlocked) {
    // 声音解锁状态变化（仍在 waiting）：刷新按钮区
    renderState(s);
    lastUnlocked = s.sound_unlocked;
  } else if (s.state === 'testing' || s.state === 'no_power') {
    // 同一状态内（刷机进度 / 未开机等开机）：只更新进度条，绝不重建 DOM
    // （no_power 时警告已在 renderState 渲染，此处仅推进度条，避免警告覆盖进度）
    updateProgress(s.progress || {});
  }
}

let es = null;
function connectSSE() {
  if (es) { es.close(); }
  es = new EventSource('/api/events');
  es.onmessage = (e) => {
    try { onStatus(JSON.parse(e.data)); } catch (err) { /* ignore */ }
  };
  es.onerror = () => {
    // 连接断开自动重连（EventSource 内建）
    try { es.close(); } catch (err) {}
    setTimeout(connectSSE, 1000);
  };
}
connectSSE();

// 兜底轮询：SSE 异常/时序丢失时也能恢复进度显示（低频 3s，状态未变则无开销）
setInterval(async () => {
  try {
    const r = await fetch('/api/status');
    onStatus(await r.json());
  } catch (e) { /* 忽略 */ }
}, 3000);
</script>
</body>
</html>
""".replace("%TITLE%", PAGE_TITLE)



# 以下为 selftest_flash.py 合并内容（刷机/监听/解析）
# =====================================================================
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
    # frozen(exe) 模式：esptool 已打包进 exe，run_cmd_stream 内联调用 esptool.main，
    # argv 提取依赖 [python, -m, esptool, ...] 形态；不能去 PATH 找 esptool.exe
    # （用户机器若装了 esptool 会返回 C:\...\Scripts\esptool.EXE，提取错位报
    # "No such command"），所以 frozen 下固定返回 python -m esptool 形态。
    if getattr(sys, "frozen", False):
        return [sys.executable, "-m", "esptool"]
    for name in ("esptool.py", "esptool"):
        path = shutil.which(name)
        if path:
            return [path]
    return [sys.executable, "-m", "esptool"]


def esptool_available(cmd: list[str]) -> bool:
    # frozen(exe) 模式下 esptool 已打包进 exe（run_cmd_stream 走内联 esptool.main），
    # 且 sys.executable 就是 exe 本身，subprocess 检查会错误地重启 exe，直接判定可用。
    if getattr(sys, "frozen", False):
        return True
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


def _parse_progress_line(line: str) -> None:
    """解析单行 esptool 输出，提取刷机进度推给回调（frozen 内联模式用）。"""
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
        # 不区分大小写：支持 esptool / esptool.EXE / esptool.py 任何形式
        esptool_argv = cmd
        for i, c in enumerate(cmd):
            base = os.path.basename(c).lower()
            if base == "esptool" or base.startswith("esptool."):
                esptool_argv = cmd[i + 1:]
                break

        class _LineWriter:
            """把写入流按行切分，喂给进度解析（模拟逐行输出）。
            注意：sys.stdout/sys.stderr 已被替换成本 writer，print 必须用
            保存的原始 stderr（_orig），否则 print→write→print 无限递归。"""
            def __init__(self, orig_stderr):
                self.buf = ""
                self._orig = orig_stderr
            def write(self, s):
                self.buf += s
                while chr(10) in self.buf:
                    line, self.buf = self.buf.split(chr(10), 1)
                    line = line.rstrip(chr(13))
                    lines.append(line)
                    print(line, file=self._orig)
                    if log_file:
                        log_file.write(line + chr(10))
                        log_file.flush()
                    _parse_progress_line(line)
                return len(s)
            def flush(self):
                if self.buf.strip():
                    line = self.buf.rstrip(chr(13))
                    lines.append(line)
                    print(line, file=self._orig)
                    if log_file:
                        log_file.write(line + chr(10))
                        log_file.flush()
                    _parse_progress_line(line)
                    self.buf = ""
        old_stdout, old_stderr = sys.stdout, sys.stderr
        lw = _LineWriter(old_stderr)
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
def sf_main(argv=None, progress_cb=None) -> int:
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



def list_devices(vid_pid: str = DEFAULT_VID_PID) -> dict[str, str]:
    """返回 {设备名: hwid}，如 {"COM5": "USB VID:PID=1A86:7523 ..."}。
    只认匹配 VID:PID 的串口（默认 CH340C 1A86:7523），排除系统自带串口；
    vid_pid 为空字符串时不过滤。"""
    try:
        from serial.tools import list_ports as lp
    except ImportError:
        print("错误：缺少 pyserial，请先执行：pip install pyserial", file=sys.stderr)
        return {}
    out: dict[str, str] = {}
    want = vid_pid.lower().replace("vid:pid=", "") if vid_pid else None
    for p in lp.comports():
        if not p.device:
            continue
        hwid = p.hwid or ""
        if want is not None:
            # hwid 形如 "USB VID:PID=1A86:7523 SER=..."，大小写不敏感匹配
            if f"vid:pid={want}" not in hwid.lower():
                continue
        out[p.device] = hwid
    return out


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


def auto_parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="auto-selftest",
        description="全自动产线流水线：插入检测 → 自动刷机 → 自动自检 → CSV 留档 → 等拔出 → 循环",
    )
    p.add_argument("--firmware", default=None,
                   help="合并固件 bin；缺省自动查找 exe/脚本同目录或 ../.pio/build 下的 firmware.bin")
    p.add_argument("--csv", default=str(DEFAULT_CSV), help=f"CSV 汇总文件（默认 {DEFAULT_CSV}）")
    p.add_argument("--port-prefix", default="COM", help="只认该前缀的串口（默认 COM，可设如 ACM/ttyUSB）")
    p.add_argument("--vid-pid", default=DEFAULT_VID_PID, help=f"只认该 USB VID:PID 的串口（默认 {DEFAULT_VID_PID}，CH340C；空字符串=不过滤）")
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
    args = auto_parse_args(argv)

    # ---- 固件解析：--firmware 缺省时自动查找 ----
    if args.firmware and Path(args.firmware).is_file():
        firmware_path = Path(args.firmware)
    else:
        candidates = []
        if args.firmware:
            candidates.append(Path(args.firmware))  # 显式但不存在，保留原错误提示
        candidates.append(SCRIPT_DIR / "firmware.bin")      # exe/脚本同目录
        candidates.append(SCRIPT_DIR / ".." / ".pio" / "build" / "BOARD_SLIMEVR" / "firmware.bin")
        found = next((c for c in candidates if c.is_file()), None)
        if found is not None:
            firmware_path = found
        elif args.firmware:
            firmware_path = Path(args.firmware)
        else:
            print("错误：未找到固件。请将 firmware.bin 放到本目录，或使用 --firmware 指定路径。", file=sys.stderr)
            return 1
    args.firmware = str(firmware_path)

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
            devices = list_devices(vid_pid=args.vid_pid)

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
            devices2 = list_devices(vid_pid=args.vid_pid)
            if port not in devices2:
                print(f"[auto] {port} 消失（插拔抖动？），继续等待…", file=sys.stderr)
                continue

            print(f"[auto] [{datetime.now():%H:%M:%S}] 检测到插入: {port}（{hwid}）", file=sys.stderr)

            # ---- 声音门禁：UI 存在且声音未解锁时，等待工作人员点击"开启声音" ----
            # （--no-ui 或 UI 不可用时跳过此门禁）
            if ui is not None:
                _ui_set(ui, "waiting", port=port)  # waiting 区会显示解锁按钮
                while not ui.status.sound_unlocked:
                    if port not in list_devices(vid_pid=args.vid_pid):
                        print(f"[auto] {port} 在等待解锁时被拔出，重新等待…", file=sys.stderr)
                        last_tested = None
                        break
                    time.sleep(0.3)
                if port not in list_devices(vid_pid=args.vid_pid):
                    continue  # 已拔出，回到循环顶部
                print(f"[auto] 声音已解锁，开始测试 {port}", file=sys.stderr)

            _ui_set(ui, "testing", port=port)

            env = {**os.environ, "PYTHONIOENCODING": "utf-8"}

            def _run_once() -> tuple[int, str, str]:
                """运行一次完整刷机+自检（内联调用 sf_main，捕获 JSON 输出）。
                返回 (returncode, stdout, stderr)。进度经回调实时推给 UI。"""
                import io as _io
                import threading as _th2

                def _cb(stage, percent, msg):
                    if ui is not None:
                        try:
                            ui.set_progress(stage, percent, msg)
                        except Exception:  # noqa: BLE001
                            pass

                buf = _io.StringIO()
                # 构造 selftest_flash 参数：--port --json --firmware 等
                sargv = [
                    "--port", port, "--json",
                    "--firmware", str(args.firmware),
                ]
                if args.chip:
                    sargv += ["--chip", args.chip]
                if args.no_erase_all:
                    sargv += ["--no-erase-all"]
                if args.flash_mode:
                    sargv += ["--flash-mode", args.flash_mode]
                if args.boot_timeout is not None:
                    sargv += ["--boot-timeout", str(args.boot_timeout)]
                if args.grace is not None:
                    sargv += ["--grace", str(args.grace)]

                def _run_main():
                    old_stdout = sys.stdout
                    sys.stdout = buf
                    try:
                        sf_main(sargv, progress_cb=_cb)
                    finally:
                        sys.stdout = old_stdout

                t = _th2.Thread(target=_run_main, daemon=True)
                t.start()
                t.join(timeout=args.run_timeout)
                if t.is_alive():
                    return 2, "", "run timeout (inline)"
                return 0, buf.getvalue(), ""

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
                    if port not in list_devices(vid_pid=args.vid_pid):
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
                if port not in list_devices(vid_pid=args.vid_pid):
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

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
selftest-ui — 产线自检结果 Web UI（PASS/FAIL 提示界面）

给 auto_selftest.py 提供内嵌的本地 HTTP 服务：浏览器打开后全屏显示
当前板子的测试状态（等待插入 / 测试中 / PASS / FAIL + 指标 + 计数），
并播放可开关的声音提示。纯 Python 标准库，零额外依赖。

独立使用（调试）：
    python -c "from selftest_ui import SelftestUI; u=SelftestUI(port=8765); u.start(); import time; time.sleep(2); u.set_state('pass', port='COM5'); time.sleep(5); u.stop()"

本模块不直接运行，由 auto_selftest.py 集成调用。
"""

from __future__ import annotations

import json
import socket
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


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


if __name__ == "__main__":
    # 冒烟自测：起服 → 切换状态 → 打印快照 → 关服
    import sys
    u = SelftestUI(port=8765, quiet=False)
    ok = u.start()
    if not ok:
        sys.exit(1)
    print("URL:", u.url)
    time.sleep(0.5)
    u.set_state("testing", port="COM5")
    time.sleep(0.5)
    u.set_state("pass", port="COM5", data={
        "boot_to_result_s": 3.1, "window_s": 2.0, "clean_pct": 100,
        "accel_median_g": 1.01, "gyro_mean_degps": "(-0.15,0.05,0.39)",
        "gyro_std_degps": "(0.17,0.04,0.09)", "drop": 23, "spike": 0,
        "stuck": False, "wifi_aps": 7, "wifi_rssi": -56,
        "flash_seconds": 11.7, "baud": 1500000,
    })
    print("SNAPSHOT:", json.dumps(u.status.snapshot(), ensure_ascii=False))
    u.stop()
    print("OK")

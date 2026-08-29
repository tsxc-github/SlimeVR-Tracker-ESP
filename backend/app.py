"""
电池统计上报服务（FastAPI + SQLite）

接口：
  POST /api/report   固件上报：{"mac","voltage","level","uptime_sec","total_sec"}
  GET  /api/stats    统计：每设备最新电量/累计使用时间 + 全局汇总
  GET  /api/devices  设备列表

启动：
  pip install fastapi uvicorn
  uvicorn app:app --host 0.0.0.0 --port 8000
"""
import json
import sqlite3
import time
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

DB_PATH = Path(__file__).parent / "battery_stats.db"

app = FastAPI(title="SlimeVR Battery Stats", version="1.0.0")

HTML_DASHBOARD = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>SlimeVR 电池数据看板</title>
<style>
* { margin:0; padding:0; box-sizing:border-box; }
body { font-family:"Segoe UI","Microsoft YaHei",system-ui,sans-serif; background:#0d1117; color:#e6edf3; padding:24px; }
h1 { font-size:24px; margin-bottom:8px; }
.sub { color:#8b949e; font-size:13px; margin-bottom:20px; }
.grp { background:#161b22; border:1px solid #30363d; border-radius:10px; margin-bottom:20px; overflow:hidden; }
.grp-head { display:flex; align-items:center; gap:12px; padding:14px 18px; background:#1c2128; border-bottom:1px solid #30363d; }
.grp-head .name { font-size:18px; font-weight:700; }
.grp-head .count { background:#238636; color:#fff; border-radius:12px; padding:2px 10px; font-size:12px; }
table { width:100%; border-collapse:collapse; }
th, td { padding:10px 14px; text-align:left; font-size:14px; border-bottom:1px solid #21262d; }
th { color:#8b949e; font-weight:600; font-size:12px; text-transform:uppercase; }
tr:last-child td { border-bottom:none; }
.v-bad { color:#f85149; font-weight:700; }
.v-ok { color:#3fb950; font-weight:700; }
.chg { color:#d29922; }
.mono { font-family:Consolas,monospace; font-size:13px; }
.btn { color:#58a6ff; text-decoration:none; cursor:pointer; }
.empty { padding:30px; text-align:center; color:#8b949e; }
.refresh { position:fixed; top:16px; right:20px; color:#8b949e; font-size:12px; }
</style>
</head>
<body>
<h1>🔋 SlimeVR 电池数据看板</h1>
<div class="sub" id="sub">加载中...</div>
<div class="refresh" id="refresh"></div>
<div id="content"></div>
<script>
let lastJson = null;
async function load() {
  try {
    const r = await fetch('/api/grouped');
    const data = await r.json();
    lastJson = data;
    render(data);
    document.getElementById('refresh').textContent = '更新于 ' + new Date().toLocaleTimeString();
  } catch (e) {
    document.getElementById('sub').textContent = '加载失败: ' + e;
  }
}
function fmtTs(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  return d.toLocaleString();
}
function fmtLevel(l) {
  if (l == null) return '—';
  return Math.round(l * 100) + '%';
}
function fmtVolt(v) {
  if (v == null) return '—';
  return v.toFixed(2) + 'V';
}
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function render(data) {
  const groups = data.groups || {};
  const keys = Object.keys(groups).sort();
  document.getElementById('sub').textContent =
    '共 ' + data.total_groups + ' 个 SSID 组';
  const c = document.getElementById('content');
  if (keys.length === 0) {
    c.innerHTML = '<div class="empty">暂无数据 — 等待板子上报</div>';
    return;
  }
  let html = '';
  for (const ssid of keys) {
    const devs = groups[ssid];
    html += '<div class="grp"><div class="grp-head">';
    html += '<span class="name">📶 ' + esc(ssid) + '</span>';
    html += '<span class="count">' + devs.length + ' 台</span></div>';
    html += '<table><tr><th>MAC</th><th>电压</th><th>电量</th><th>状态</th>';
    html += '<th>累计使用</th><th>上报次数</th><th>最后上报</th><th>操作</th></tr>';
    for (const d of devs) {
      const chg = d.charging ? '<span class="chg">⚡充电中</span>' : '使用中';
      const lvlCls = (d.level != null && d.level <= 0.2) ? 'v-bad' : 'v-ok';
      html += '<tr>';
      html += '<td class="mono">' + esc(d.mac) + '</td>';
      html += '<td>' + fmtVolt(d.voltage) + '</td>';
      html += '<td class="' + lvlCls + '">' + fmtLevel(d.level) + '</td>';
      html += '<td>' + chg + '</td>';
      html += '<td>' + (d.total_hours || 0) + ' h</td>';
      html += '<td>' + d.report_count + '</td>';
      html += '<td>' + fmtTs(d.last_report_ts) + '</td>';
      html += '<td><a class="btn" href="javascript:void(0)" onclick="openCurve('' + esc(d.mac) + '','' + esc(ssid) + '')">📈 曲线</a></td>';
      html += '</tr>';
    }
    html += '</table></div>';
  }
  c.innerHTML = html;
}
function openCurve(mac, ssid) {
  const w = window.open('', 'curve_' + mac.replace(/:/g,''), 'width=900,height=620');
  if (!w) { alert('请允许弹窗'); return; }
  w.document.write('<html><head><title>Curve ' + esc(mac) + '</title>');
  w.document.write('<style>body{font-family:Consolas,monospace;background:#0d1117;color:#e6edf3;margin:16px;}');
  w.document.write('h2{font-size:16px;margin:0 0 4px;} .sub{color:#8b949e;font-size:12px;margin-bottom:10px;}');
  w.document.write('canvas{border:1px solid #30363d;background:#161b22;}</style></head><body>');
  w.document.write('<h2>' + esc(mac) + '</h2><div class="sub">SSID: ' + esc(ssid || '(all)') + '</div>');
  w.document.write('<canvas id="c" width="860" height="460"></canvas>');
  w.document.write('<div class="sub" id="info" style="margin-top:8px;">加载中...</div></body></html>');
  w.document.close();
  fetch('/api/curve?mac=' + encodeURIComponent(mac) + '&ssid=' + encodeURIComponent(ssid || ''))
    .then(r => r.json())
    .then(data => {
      const pts = data.points || [];
      const info = w.document.getElementById('info');
      if (pts.length < 2) { info.textContent = '数据不足（' + pts.length + ' 个点）'; return; }
      info.textContent = pts.length + ' 个点 · 横轴=累计使用时间(h) · 绿点=使用中 黄点=充电中';
      drawChart(w, pts);
    })
    .catch(e => { const i = w.document.getElementById('info'); if (i) i.textContent = '加载失败: ' + e; });
}
function drawChart(w, pts) {
  const cv = w.document.getElementById('c');
  const ctx = cv.getContext('2d');
  const W = cv.width, H = cv.height, pad = {l:60, r:20, t:20, b:40};
  const voltages = pts.map(p => p.voltage).filter(v => v != null);
  const vMin = Math.floor((Math.min.apply(null, voltages) - 0.1) * 20) / 20;
  const vMax = Math.ceil((Math.max.apply(null, voltages) + 0.1) * 20) / 20;
  const tMax = Math.max.apply(null, pts.map(p => p.total_sec || 0));
  const pw = W - pad.l - pad.r, ph = H - pad.t - pad.b;
  const X = i => pad.l + (tMax ? pts[i].total_sec / tMax * pw : i / (pts.length-1) * pw);
  const Y = v => pad.t + ph - (v - vMin) / (vMax - vMin) * ph;
  ctx.clearRect(0,0,W,H);
  ctx.strokeStyle = '#21262d'; ctx.lineWidth = 1;
  for (let g=0; g<=4; g++) {
    const y = pad.t + ph * g/4;
    ctx.beginPath(); ctx.moveTo(pad.l,y); ctx.lineTo(W-pad.r,y); ctx.stroke();
    const vv = vMax - (vMax-vMin)*g/4;
    ctx.fillStyle = '#8b949e'; ctx.font = '11px Consolas';
    ctx.fillText(vv.toFixed(2)+'V', 8, y+4);
  }
  for (let g=0; g<=5; g++) {
    const x = pad.l + pw*g/5;
    ctx.beginPath(); ctx.moveTo(x,pad.t); ctx.lineTo(x,H-pad.b); ctx.stroke();
    ctx.fillText(Math.round(tMax*g/5/3600*10)/10+'h', x-12, H-pad.b+18);
  }
  ctx.fillStyle = '#8b949e'; ctx.fillText('累计使用时间 (h)', pad.l+pw/2-50, H-6);
  ctx.strokeStyle = '#58a6ff'; ctx.lineWidth = 2;
  ctx.beginPath();
  pts.forEach((p,i) => { const x=X(i), y=Y(p.voltage); i===0 ? ctx.moveTo(x,y) : ctx.lineTo(x,y); });
  ctx.stroke();
  pts.forEach((p,i) => {
    ctx.fillStyle = p.charging ? '#d29922' : '#3fb950';
    ctx.beginPath(); ctx.arc(X(i), Y(p.voltage), 2.5, 0, Math.PI*2); ctx.fill();
  });
}
load();
setInterval(load, 10000);
</script>
</body>
</html>
"""

class Report(BaseModel):
    mac: str
    ssid: str = Field("")
    voltage: float = Field(0.0)
    level: float = Field(0.0, ge=0.0, le=1.0)
    uptime_sec: int = Field(0, ge=0)
    total_sec: int = Field(0, ge=0)
    charging: bool = Field(False)


def get_db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mac TEXT NOT NULL,
            voltage REAL,
            level REAL,
            uptime_sec INTEGER,
            total_sec INTEGER,
            ts INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_reports_mac_ts ON reports(mac, ts)
    """)
    # 兼容旧库：加 charging 列（已存在则忽略）
    try:
        conn.execute("ALTER TABLE reports ADD COLUMN charging INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # 列已存在
    try:
        conn.execute("ALTER TABLE reports ADD COLUMN ssid TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # 列已存在
    conn.commit()
    conn.close()


@app.on_event("startup")
def startup():
    init_db()


@app.post("/api/report")
async def report(data: Report):
    ts = int(time.time())
    conn = get_db()
    conn.execute(
        "INSERT INTO reports (mac, ssid, voltage, level, uptime_sec, total_sec, ts, charging) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (data.mac, data.ssid, data.voltage, data.level, data.uptime_sec, data.total_sec, ts,
         int(data.charging)),
    )
    conn.commit()
    conn.close()
    return {"ok": True, "ts": ts}


@app.get("/api/stats")
def stats():
    conn = get_db()
    # 全局汇总
    total_reports = conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0]
    total_devices = conn.execute(
        "SELECT COUNT(DISTINCT mac) FROM reports"
    ).fetchone()[0]
    # 每设备最新状态
    rows = conn.execute("""
        SELECT r.mac, r.voltage, r.level, r.uptime_sec, r.total_sec, r.ts,
               (SELECT COUNT(*) FROM reports rr WHERE rr.mac = r.mac) AS report_count
        FROM reports r
        WHERE r.id IN (SELECT MAX(id) FROM reports GROUP BY mac)
        ORDER BY r.mac
    """).fetchall()
    conn.close()

    devices = []
    for row in rows:
        devices.append({
            "mac": row["mac"],
            "voltage": row["voltage"],
            "level": row["level"],
            "uptime_sec": row["uptime_sec"],
            "total_sec": row["total_sec"],
            "total_hours": round(row["total_sec"] / 3600.0, 2),
            "last_report_ts": row["ts"],
            "report_count": row["report_count"],
        })
    return {
        "total_reports": total_reports,
        "total_devices": total_devices,
        "devices": devices,
    }


@app.get("/api/curve")
def curve(mac: str, ssid: str = "", exclude_charging: bool = True):
    """放电曲线：该设备 (使用时间, 电压, 电量, 是否充电) 时间序列。

    时间轴用 total_sec（跨重启累计，充电中不增长）；
    默认排除充电中数据点（充电电压虚高，不是真实放电）。
    """
    conn = get_db()
    q = "SELECT uptime_sec, total_sec, voltage, level, charging, ts FROM reports WHERE mac = ?"
    args = [mac]
    if ssid:
        q += " AND ssid = ?"
        args.append(ssid)
    if exclude_charging:
        q += " AND charging = 0"
    q += " ORDER BY ts"
    rows = conn.execute(q, args).fetchall()
    conn.close()
    points = [{
        "uptime_sec": r["uptime_sec"],
        "total_sec": r["total_sec"],
        "voltage": r["voltage"],
        "level": r["level"],
        "ts": r["ts"],
    } for r in rows]
    return {
        "mac": mac,
        "ssid": ssid,
        "excluded_charging": exclude_charging,
        "points": points,
        "count": len(points),
    }


@app.get("/api/grouped")
def grouped():
    """按 SSID 分组看板数据。分组键 = (SSID, MAC)：
    同一 MAC 换了 SSID 会出现在新 SSID 组里（板子换网视为新设备）。
    每设备取最新一条上报。
    """
    conn = get_db()
    rows = conn.execute("""
        SELECT r.mac, r.ssid, r.voltage, r.level, r.uptime_sec, r.total_sec,
               r.charging, r.ts,
               (SELECT COUNT(*) FROM reports rr
                WHERE rr.mac = r.mac AND rr.ssid = r.ssid) AS report_count
        FROM reports r
        WHERE r.id IN (
            SELECT MAX(id) FROM reports GROUP BY mac, ssid
        )
        ORDER BY r.ssid, r.mac
    """).fetchall()
    conn.close()

    groups: dict[str, list] = {}
    for row in rows:
        ssid = row["ssid"] or "(unknown)"
        dev = {
            "mac": row["mac"],
            "voltage": row["voltage"],
            "level": row["level"],
            "uptime_sec": row["uptime_sec"],
            "total_sec": row["total_sec"],
            "total_hours": round((row["total_sec"] or 0) / 3600.0, 2),
            "charging": bool(row["charging"]),
            "last_report_ts": row["ts"],
            "report_count": row["report_count"],
        }
        groups.setdefault(ssid, []).append(dev)
    return {"groups": groups, "total_groups": len(groups)}


@app.get("/")
def dashboard():
    return HTMLResponse(content=HTML_DASHBOARD)


@app.get("/api/devices")
def devices():
    conn = get_db()
    rows = conn.execute(
        "SELECT DISTINCT mac FROM reports ORDER BY mac"
    ).fetchall()
    conn.close()
    return {"devices": [r["mac"] for r in rows]}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)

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

HTML_DASHBOARD = '<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n<title>SlimeVR 电池数据看板</title>\n<style>\n* { margin:0; padding:0; box-sizing:border-box; }\nbody { font-family:"Segoe UI","Microsoft YaHei",system-ui,sans-serif; background:#0d1117; color:#e6edf3; padding:24px; }\nh1 { font-size:24px; margin-bottom:8px; }\n.sub { color:#8b949e; font-size:13px; margin-bottom:20px; }\n.grp { background:#161b22; border:1px solid #30363d; border-radius:10px; margin-bottom:20px; overflow:hidden; }\n.grp-head { display:flex; align-items:center; gap:12px; padding:14px 18px; background:#1c2128; border-bottom:1px solid #30363d; }\n.grp-head .name { font-size:18px; font-weight:700; }\n.grp-head .count { background:#238636; color:#fff; border-radius:12px; padding:2px 10px; font-size:12px; }\ntable { width:100%; border-collapse:collapse; }\nth, td { padding:10px 14px; text-align:left; font-size:14px; border-bottom:1px solid #21262d; }\nth { color:#8b949e; font-weight:600; font-size:12px; text-transform:uppercase; }\ntr:last-child td { border-bottom:none; }\n.v-bad { color:#f85149; font-weight:700; }\n.v-ok { color:#3fb950; font-weight:700; }\n.chg { color:#d29922; }\n.mono { font-family:Consolas,monospace; font-size:13px; }\n.empty { padding:30px; text-align:center; color:#8b949e; }\n.refresh { position:fixed; top:16px; right:20px; color:#8b949e; font-size:12px; }\n</style>\n</head>\n<body>\n<h1>🔋 SlimeVR 电池数据看板</h1>\n<div class="sub" id="sub">加载中...</div>\n<div class="refresh" id="refresh"></div>\n<div id="content"></div>\n<script>\nlet lastJson = null;\nasync function load() {\n  try {\n    const r = await fetch(\'/api/grouped\');\n    const data = await r.json();\n    lastJson = data;\n    render(data);\n    document.getElementById(\'refresh\').textContent = \'更新于 \' + new Date().toLocaleTimeString();\n  } catch (e) {\n    document.getElementById(\'sub\').textContent = \'加载失败: \' + e;\n  }\n}\n\nfunction fmtTs(ts) {\n  if (!ts) return \'—\';\n  const d = new Date(ts * 1000);\n  return d.toLocaleString();\n}\nfunction fmtLevel(l) {\n  if (l == null) return \'—\';\n  return Math.round(l * 100) + \'%\';\n}\nfunction fmtVolt(v) {\n  if (v == null) return \'—\';\n  return v.toFixed(2) + \'V\';\n}\nfunction esc(s) {\n  return String(s == null ? \'\' : s).replace(/[&<>"\']/g,\n    c => ({\'&\':\'&amp;\',\'<\':\'&lt;\',\'>\':\'&gt;\',\'"\':\'&quot;\',"\'":\'&#39;\'}[c]));\n}\n\nfunction render(data) {\n  const groups = data.groups || {};\n  const keys = Object.keys(groups).sort();\n  document.getElementById(\'sub\').textContent =\n    \'共 \' + data.total_groups + \' 个 SSID 组\';\n  const c = document.getElementById(\'content\');\n  if (keys.length === 0) {\n    c.innerHTML = \'<div class="empty">暂无数据 — 等待板子上报</div>\';\n    return;\n  }\n  let html = \'\';\n  for (const ssid of keys) {\n    const devs = groups[ssid];\n    html += \'<div class="grp"><div class="grp-head">\';\n    html += \'<span class="name">📶 \' + esc(ssid) + \'</span>\';\n    html += \'<span class="count">\' + devs.length + \' 台</span></div>\';\n    html += \'<table><tr><th>MAC</th><th>电压</th><th>电量</th><th>状态</th>\';\n    html += \'<th>累计使用</th><th>上报次数</th><th>最后上报</th></tr>\';\n    for (const d of devs) {\n      const chg = d.charging ? \'<span class="chg">⚡充电中</span>\' : \'使用中\';\n      const lvlCls = (d.level != null && d.level <= 0.2) ? \'v-bad\' : \'v-ok\';\n      html += \'<tr>\';\n      html += \'<td class="mono">\' + esc(d.mac) + \'</td>\';\n      html += \'<td>\' + fmtVolt(d.voltage) + \'</td>\';\n      html += \'<td class="\' + lvlCls + \'">\' + fmtLevel(d.level) + \'</td>\';\n      html += \'<td>\' + chg + \'</td>\';\n      html += \'<td>\' + (d.total_hours || 0) + \' h</td>\';\n      html += \'<td>\' + d.report_count + \'</td>\';\n      html += \'<td>\' + fmtTs(d.last_report_ts) + \'</td>\';\n      html += \'</tr>\';\n    }\n    html += \'</table></div>\';\n  }\n  c.innerHTML = html;\n}\n\nload();\nsetInterval(load, 10000);  // 每 10s 自动刷新\n</script>\n</body>\n</html>'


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
def curve(mac: str, exclude_charging: bool = True):
    """放电曲线：该设备 (使用时间, 电压, 电量, 是否充电) 时间序列。

    时间轴用 total_sec（跨重启累计，充电中不增长）；
    默认排除充电中数据点（充电电压虚高，不是真实放电）。
    """
    conn = get_db()
    q = "SELECT uptime_sec, total_sec, voltage, level, charging, ts FROM reports WHERE mac = ?"
    args = [mac]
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

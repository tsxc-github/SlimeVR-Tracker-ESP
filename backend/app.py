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
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

DB_PATH = Path(__file__).parent / "battery_stats.db"

app = FastAPI(title="SlimeVR Battery Stats", version="1.0.0")


class Report(BaseModel):
    mac: str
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
        "INSERT INTO reports (mac, voltage, level, uptime_sec, total_sec, ts, charging) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (data.mac, data.voltage, data.level, data.uptime_sec, data.total_sec, ts,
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

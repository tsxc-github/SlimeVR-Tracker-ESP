# SlimeVR 电池统计后端（FastAPI）

固件（定义 `REPORT_SERVER_URL` 宏后）每 60s 上报：
`{"mac":"XX:XX:...","voltage":3.75,"level":0.63,"uptime_sec":1234,"total_sec":99999}`

## 启动

```bat
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8000
```

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /api/report | 固件上报（自动建库） |
| GET | /api/stats | 每设备最新电量/累计时间 + 全局汇总 |
| GET | /api/devices | 所有设备 MAC 列表 |

数据存 SQLite：`battery_stats.db`（自动创建）。

/*
	SlimeVR Code is placed under the MIT license
	Copyright (c) 2026 SlimeVR Contributors

	Permission is hereby granted, free of charge, to any person obtaining a copy
	of this software and associated documentation files (the "Software"), to deal
	in the Software without restriction, including without limitation the rights
	to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
	copies of the Software, and to permit persons to whom the Software is
	furnished to do so, subject to the following conditions:

	The above copyright notice and this permission notice shall be included in
	all copies or substantial portions of the Software.

	THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
	IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
	FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
	AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
	LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
	OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
	THE SOFTWARE.
*/
#pragma once

#include <cstdint>

#include "../logging/Logger.h"
#include "../sensors/sensor.h"

namespace SlimeVR {

// 上电自检管理器（方案 M1，见 docs/selftest-flash-tool-design.md）。
//
// 快速档（fast，编译期 -DSELFTEST_FAST 自动触发）：上电后 IMU 采样 2s（干净样本
// 不足时延长最多 +1s）与限时 WiFi 扫描（2.1s 截止）并行，跑完打印 [SELFTEST] 协议
// 行（START/DRIFT/WIFI/RESULT）后继续正常启动，不影响后续使用。
//
// 敲击容错：逐样本扰动剔除（| |a|−1g|>0.3g 或 |g|>10°/s 视为扰动，不计入统计，
// 扰动簇后消抖 100ms），不依赖 rest detection 过滤（见方案 §5.4）。
class SelfTestManager {
public:
	SelfTestManager();

	// 由 main setup() 调用；定义了 SELFTEST_FAST 时自动启动快速档
	void setup();

	// 由 main loop() 调用，驱动自检状态机
	void update();

	// 手动触发快速档（串口命令 GET SELFTEST 用；运行中则忽略，结束后可重跑）
	void startFastProfile();

	bool isRunning() const {
		return m_State == State::SAMPLING || m_State == State::FINALIZE;
	}

private:
	enum class State : uint8_t {
		IDLE,
		SAMPLING,
		FINALIZE,
		DONE,
	};

	// —— 参数（方案 §5.3，v1 建议值，待标定） ——
	static constexpr float kG = 9.80665f;                 // 地球重力加速度 m/s²
	static constexpr float kGyroDisturbDegS = 10.0f;      // 扰动/尖峰门限 °/s
	static constexpr float kAccelDisturbG = 0.3f;         // | |a|−1g | 扰动门限 g
	static constexpr float kAccelMedianMinG = 0.8f;       // 加速度中位数健康下限 g
	static constexpr float kAccelMedianMaxG = 1.2f;       // 加速度中位数健康上限 g
	static constexpr float kGyroMeanMaxDegS = 1.5f;       // 三轴角速度均值上限 °/s
	static constexpr float kGyroStdBiasDegS = 0.5f;       // 恒定转速判据 σ 门限 °/s
	static constexpr float kCleanRatioMin = 0.6f;         // 最少干净样本占比
	static constexpr uint32_t kDebounceMs = 100;          // 扰动簇后消抖
	static constexpr uint32_t kWindowMs = 2000;           // 采样窗
	static constexpr uint32_t kWindowExtendMs = 1000;     // 干净样本不足时的最大延长
	static constexpr uint32_t kWifiCutoffMs = 3000;       // WiFi 扫描截止（实测单次 ~2.4s）
	static constexpr uint32_t kMinConsumeIntervalMs = 5;  // 采样消费最小间隔（降频）
	static constexpr uint32_t kMaxAccelMags = 1024;       // 加速度中位数缓冲上限
	static constexpr float kRadToDeg = 57.295779513f;     // rad → °/s
	static constexpr float kGyroDisturbRadS
		= kGyroDisturbDegS / kRadToDeg;  // 10°/s 对应的 rad/s
	// DATA_ERROR 判据：丢样本超过干净样本的 1/4 才判失败。
	// v1 启发式：并行 WiFi 扫描会抢 CPU 导致传感器 FIFO 短暂溢出（实测 ~7-11%），
	// 健康板也会有小量 drop；M2 标定后再收紧为"0 失败"。
	static constexpr uint32_t kDropFailDivisor = 4;

	void start();
	bool pickSensor();
	void onNewSample(const float gyroRadS[3], const float accelMps2[3], uint32_t drops);
	void pollWifiScan();
	void finalize();
	float accelMedianG();

	Logging::Logger m_Logger;

	State m_State = State::IDLE;
	uint32_t m_StartMillis = 0;
	uint32_t m_LastSampleMillis = 0;

	::Sensor* m_Sensor = nullptr;
	uint32_t m_LastCounter = 0;
	uint32_t m_LastDrops = 0;
	bool m_SensorFailed = false;  // 无可用的原始样本传感器 → NO_IMU

	// —— 采样统计 ——
	uint32_t m_CleanCount = 0;
	uint32_t m_DisturbedCount = 0;
	uint32_t m_DisturbedByGyro = 0;   // 陀螺条件触发的扰动样本数
	uint32_t m_DisturbedByAccel = 0;  // 加速度条件触发的扰动样本数
	uint32_t m_SpikeCount = 0;
	uint32_t m_TotalDrops = 0;
	uint32_t m_WindowMillis = 0;
	bool m_Extended = false;
	double m_SumG[3] = {0, 0, 0};  // rad/s
	double m_SumsqG[3] = {0, 0, 0};
	double m_SumAccelMag = 0;  // m/s²
	float m_AccelMags[kMaxAccelMags];
	uint32_t m_AccelMagCount = 0;
	uint32_t m_DebounceUntilMillis = 0;

	// —— 卡死检测（数据恒常 = 传感器冻结） ——
	// 冻结的传感器输出恒定（如停在静止读数），μ/σ/accel 全部正常，会伪装成 PASS。
	// 方案：整窗内与上一样本逐通道比较，任何通道（陀螺 x/y/z、加速度 x/y/z）零变化
	// 即判冻结（健康传感器必有噪声/LSB 抖动，≥kMinStuckSamples 样本内不可能零变化）。
	static constexpr uint32_t kMinStuckSamples = 20;  // 判定卡死所需最少干净样本数
	bool m_ChannelVaries[6] = {false, false, false, false, false, false};
	bool m_HavePrevSample = false;
	float m_PrevGyro[3] = {0, 0, 0};
	float m_PrevAccel[3] = {0, 0, 0};
	bool m_Stuck = false;

	// —— WiFi 扫描 ——
	bool m_WifiStarted = false;
	bool m_WifiFinished = false;
	bool m_WifiOk = false;
	bool m_WifiTimeout = false;
	int m_WifiScanMs = 0;
	int m_WifiAps = 0;
	int m_WifiBestRssi = 0;

	// —— 结果（供协议行打印） ——
	double m_MeanG[3] = {0, 0, 0};  // °/s
	double m_StdG[3] = {0, 0, 0};   // °/s
	float m_CleanRatio = 0;
	float m_AccelMedianG = 0;  // g
	bool m_Rest = false;
	bool m_DriftOk = false;
	const char* m_Reason = nullptr;
	char m_Axis = 0;
	float m_ReasonValue = 0;
};

}  // namespace SlimeVR

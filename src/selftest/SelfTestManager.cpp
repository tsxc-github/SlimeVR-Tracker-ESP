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

#include "SelfTestManager.h"

#include <math.h>
#include <stdlib.h>
#include <string.h>

#include "../GlobalVars.h"
#include "../sensors/SensorManager.h"

#if defined(ESP8266)
#include <ESP8266WiFi.h>
#else
#include <WiFi.h>
#endif

namespace SlimeVR {

SelfTestManager::SelfTestManager()
	: m_Logger(SlimeVR::Logging::Logger("SlimeVR", "SelfTest")) {}

void SelfTestManager::setup() {
#ifdef SELFTEST_FAST
	startFastProfile();
#endif
}

void SelfTestManager::startFastProfile() {
	if (m_State == State::SAMPLING || m_State == State::FINALIZE) {
		return;  // 已在运行
	}
	start();
}

void SelfTestManager::start() {
	m_State = State::SAMPLING;
	m_StartMillis = millis();
	m_LastSampleMillis = m_StartMillis;

	m_CleanCount = 0;
	m_DisturbedCount = 0;
	m_DisturbedByGyro = 0;
	m_DisturbedByAccel = 0;
	m_SpikeCount = 0;
	m_TotalDrops = 0;
	m_LastDrops = 0;
	m_AccelMagCount = 0;
	m_WindowMillis = 0;
	m_Extended = false;
	m_DebounceUntilMillis = 0;
	for (int i = 0; i < 3; i++) {
		m_SumG[i] = 0;
		m_SumsqG[i] = 0;
	}
	m_SumAccelMag = 0;
	for (int i = 0; i < 6; i++) {
		m_ChannelVaries[i] = false;
	}
	m_HavePrevSample = false;
	m_Stuck = false;
	m_Reason = nullptr;
	m_Axis = 0;
	m_ReasonValue = 0;

	m_Logger.info("[SELFTEST] START profile=fast ver=2");

	// 传感器：优先取第一个工作且支持原始样本的
	m_SensorFailed = !pickSensor();
	if (m_SensorFailed) {
		m_Logger.warn("[SELFTEST] no working raw-sample sensor, drift will FAIL");
	}

	// WiFi 扫描：不手动 disconnect，由 SDK scanNetworks 自动处理
	// （已连接时时不断开，扫描完自动恢复），避免打断 WiFi 凭据保存流程
	// WiFi 检测：
	// - 已配网（正常使用）：跳过扫描，保护 WiFi 连接建立
	//   （SDK scanNetworks 在连接中会强制断开），避免误报错误进 SmartConfig
	// - 未配网（产线首次）：正常扫描测射频能力
	if (WiFi.SSID().length() > 0) {
		// 已配网：跳过扫描，WiFi 检测视为通过
		m_WifiStarted = true;
		m_WifiFinished = true;
		m_WifiTimeout = false;
		m_WifiAps = 0;
		m_WifiBestRssi = 0;
		m_WifiOk = true;
	} else {
		// 未配网（产线）：正常扫描
		m_WifiStarted = true;
		m_WifiFinished = false;
		m_WifiTimeout = false;
		m_WifiAps = 0;
		m_WifiBestRssi = 0;
		WiFi.scanNetworks(true);
	}
}

bool SelfTestManager::pickSensor() {
	for (auto& sensor : sensorManager.getSensors()) {
		Sensor::RawSample sample;
		if (sensor->isWorking() && sensor->getRawSample(sample)) {
			m_Sensor = sensor.get();
			m_LastCounter = sample.counter;
			return true;
		}
	}
	m_Sensor = nullptr;
	return false;
}

void SelfTestManager::update() {
	if (m_State != State::SAMPLING && m_State != State::FINALIZE) {
		return;
	}

	uint32_t now = millis();
	if (m_State == State::SAMPLING) {
		// —— IMU 采样（消费最新样本，按 counter 变化去重） ——
		if (m_Sensor != nullptr && now - m_LastSampleMillis >= kMinConsumeIntervalMs) {
			Sensor::RawSample sample;
			if (m_Sensor->getRawSample(sample) && sample.counter != m_LastCounter) {
				m_LastSampleMillis = now;
				m_LastCounter = sample.counter;
				onNewSample(sample.gyroRadS, sample.accelMps2, sample.drops);
			}
		}

		// —— WiFi 扫描轮询 ——
		pollWifiScan();

		// —— 采样窗口判定 ——
		uint32_t elapsed = now - m_StartMillis;
		bool samplingDone = false;
		if (m_SensorFailed) {
			// 无 IMU：不采样，直接等窗口走完
			samplingDone = elapsed >= kWindowMs;
		} else {
			uint32_t window = kWindowMs + (m_Extended ? kWindowExtendMs : 0);
			if (elapsed >= window) {
				if (!m_Extended) {
					uint32_t total = m_CleanCount + m_DisturbedCount;
					float ratio = total > 0 ? (float)m_CleanCount / (float)total : 0.0f;
					if (ratio < kCleanRatioMin) {
						// 干净样本不足：延长最多 +1s 再判一次
						m_Extended = true;
					} else {
						samplingDone = true;
						m_WindowMillis = window;
					}
				} else {
					samplingDone = true;
					m_WindowMillis = window;
				}
			}
		}

		// —— WiFi 截止 ——
		if (!m_WifiFinished && elapsed >= kWifiCutoffMs) {
			m_WifiFinished = true;
			m_WifiTimeout = true;
			m_WifiScanMs = kWifiCutoffMs;
			WiFi.scanDelete();
		}

		if (samplingDone && m_WifiFinished) {
			m_State = State::FINALIZE;
		}
	}

	if (m_State == State::FINALIZE) {
		finalize();
	}
}

void SelfTestManager::onNewSample(
	const float gyroRadS[3],
	const float accelMps2[3],
	uint32_t drops
) {
	// 丢样本计数（FIFO 溢出）
	if (drops > m_LastDrops) {
		m_TotalDrops += drops - m_LastDrops;
		m_LastDrops = drops;
	}

	// 卡死检测：与上一样本逐通道比较，任何通道有变化即标记
	// （阈值 1e-6 远小于 1 LSB，健康传感器噪声必远超它）
	if (m_HavePrevSample) {
		for (int i = 0; i < 3; i++) {
			if (fabsf(gyroRadS[i] - m_PrevGyro[i]) > 1e-6f) {
				m_ChannelVaries[i] = true;
			}
			if (fabsf(accelMps2[i] - m_PrevAccel[i]) > 1e-6f) {
				m_ChannelVaries[i + 3] = true;
			}
		}
	}
	m_HavePrevSample = true;
	m_PrevGyro[0] = gyroRadS[0];
	m_PrevGyro[1] = gyroRadS[1];
	m_PrevGyro[2] = gyroRadS[2];
	m_PrevAccel[0] = accelMps2[0];
	m_PrevAccel[1] = accelMps2[1];
	m_PrevAccel[2] = accelMps2[2];

	float aMag = sqrtf(
		accelMps2[0] * accelMps2[0] + accelMps2[1] * accelMps2[1]
		+ accelMps2[2] * accelMps2[2]
	);
	float gMax = fabsf(gyroRadS[0]);
	if (fabsf(gyroRadS[1]) > gMax) {
		gMax = fabsf(gyroRadS[1]);
	}
	if (fabsf(gyroRadS[2]) > gMax) {
		gMax = fabsf(gyroRadS[2]);
	}

	// ① 扰动判定：| |a| − 1g | > 0.3g 或 |g| > 10°/s
	bool disturbed = (fabsf(aMag - kG) > kAccelDisturbG * kG)
		|| (gMax > kGyroDisturbRadS);

	if (disturbed) {
		m_DisturbedCount++;
		if (gMax > kGyroDisturbRadS) {
			m_SpikeCount++;
			m_DisturbedByGyro++;
		}
		if (fabsf(aMag - kG) > kAccelDisturbG * kG) {
			m_DisturbedByAccel++;
		}
		// 扰动簇后消抖 100ms（跳过敲击后传感器稳定期）
		m_DebounceUntilMillis = millis() + kDebounceMs;
	} else if (millis() >= m_DebounceUntilMillis) {
		// ② 干净样本：计入统计（累加和/平方和，O(1) 内存）
		m_CleanCount++;
		for (int i = 0; i < 3; i++) {
			m_SumG[i] += gyroRadS[i];
			m_SumsqG[i] += (double)gyroRadS[i] * gyroRadS[i];
		}
		m_SumAccelMag += aMag;
		if (m_AccelMagCount < kMaxAccelMags) {
			m_AccelMags[m_AccelMagCount++] = aMag;
		}
	}
}

void SelfTestManager::pollWifiScan() {
	if (m_WifiFinished || !m_WifiStarted) {
		return;
	}
	int res = WiFi.scanComplete();
	if (res < 0) {
		return;  // -1 扫描中 / -2 尚未开始，继续等
	}

	// 扫描完成
	m_WifiFinished = true;
	m_WifiScanMs = (int)(millis() - m_StartMillis);
	m_WifiAps = res;
	if (res > 0) {
		int best = -1000;
		for (int i = 0; i < res; i++) {
			int rssi = WiFi.RSSI(i);
			if (rssi > best) {
				best = rssi;
			}
		}
		m_WifiBestRssi = best;
		m_WifiOk = true;
	} else {
		m_WifiBestRssi = 0;
		m_WifiOk = false;
	}
	WiFi.scanDelete();
}

static int cmpFloat(const void* a, const void* b) {
	float fa = *(const float*)a;
	float fb = *(const float*)b;
	return (fa > fb) - (fa < fb);
}

float SelfTestManager::accelMedianG() {
	if (m_AccelMagCount == 0) {
		return 0.0f;
	}
	// 原地排序求中位数（finalize 之后缓冲不再使用；避免大栈数组）
	qsort(m_AccelMags, m_AccelMagCount, sizeof(float), cmpFloat);
	uint32_t mid = m_AccelMagCount / 2;
	float median = (m_AccelMagCount % 2 == 0)
		? (m_AccelMags[mid - 1] + m_AccelMags[mid]) / 2.0f
		: m_AccelMags[mid];
	return median / kG;  // m/s² → g
}

void SelfTestManager::finalize() {
	// 保险：若 WiFi 未结束（异常路径），强制收尾
	if (!m_WifiFinished) {
		m_WifiFinished = true;
		m_WifiTimeout = true;
		m_WifiScanMs = (int)(millis() - m_StartMillis);
		WiFi.scanDelete();
	}

	m_Rest = (m_Sensor != nullptr) ? m_Sensor->getRestDetected() : false;

	// —— 漂移指标与判定 ——
	m_DriftOk = true;
	m_Reason = nullptr;
	if (!m_SensorFailed) {
		uint32_t total = m_CleanCount + m_DisturbedCount;
		m_CleanRatio = total > 0 ? (float)m_CleanCount / (float)total : 0.0f;
		m_AccelMedianG = accelMedianG();

		// 均值/标准差（rad/s → °/s）
		for (int i = 0; i < 3; i++) {
			m_MeanG[i] = m_CleanCount > 0
				? m_SumG[i] / m_CleanCount * kRadToDeg
				: 0.0;
			double var = m_CleanCount > 0
				? (m_SumsqG[i] / m_CleanCount
				   - (m_SumG[i] * m_SumG[i])
					   / ((double)m_CleanCount * m_CleanCount))
					* kRadToDeg * kRadToDeg
				: 0.0;
			m_StdG[i] = var > 0.0 ? sqrt(var) : 0.0;
		}

		// 卡死检测：整窗各通道零变化 = 传感器冻结（数据恒常，μ/σ/accel 全正常时
		// 会伪装成 PASS，必须单独判）
		m_Stuck = (m_CleanCount >= kMinStuckSamples)
			&& ((!m_ChannelVaries[0] && !m_ChannelVaries[1] && !m_ChannelVaries[2])
				|| (!m_ChannelVaries[3] && !m_ChannelVaries[4] && !m_ChannelVaries[5]));

		// 扰动来源区分：真实晃动/敲击会同时扰动加速度；坏板陀螺故障（噪声/尖峰/漂移）
		// 只扰动陀螺而加速度平静。扰动以陀螺为主 → 传感器故障而非设备在动，
		// 干净率不足时不判 NOT_AT_REST，归入 DRIFT_NOISE，保证坏板原因码稳定。
		bool gyroDominant = (m_DisturbedByGyro > 0)
			&& (m_DisturbedByAccel <= m_DisturbedByGyro / 4);

		// 判定顺序（方案 §5.1：③ 静止 → ④ 加速度 → ⑤⑥ 陀螺；其后补数据质量检查）
		if (m_CleanCount == 0 || m_CleanRatio < kCleanRatioMin) {
			m_DriftOk = false;
			if (gyroDominant) {
				// 干净样本不足但扰动以陀螺为主：持续尖峰/噪声 = 传感器故障
				m_Reason = "DRIFT_NOISE";
			} else {
				m_Reason = "NOT_AT_REST";
			}
		} else if (
			m_AccelMedianG < kAccelMedianMinG || m_AccelMedianG > kAccelMedianMaxG
		) {
			m_DriftOk = false;
			m_Reason = "ACCEL_FAULT";
			m_ReasonValue = m_AccelMedianG;
		} else {
			int worstAxis = 0;
			for (int i = 1; i < 3; i++) {
				if (fabs(m_MeanG[i]) > fabs(m_MeanG[worstAxis])) {
					worstAxis = i;
				}
			}
			float muMax = (float)fabs(m_MeanG[worstAxis]);
			if (muMax >= kGyroMeanMaxDegS) {
				m_DriftOk = false;
				if (m_StdG[worstAxis] <= kGyroStdBiasDegS) {
					m_Reason = "DRIFT_GYRO_BIAS";
				} else {
					m_Reason = "DRIFT_NOISE";
				}
				m_Axis = "xyz"[worstAxis];
				m_ReasonValue = (float)m_MeanG[worstAxis];
			} else if (m_Stuck) {
				m_DriftOk = false;
				m_Reason = "DATA_ERROR";
			} else if (m_TotalDrops > m_CleanCount / kDropFailDivisor) {
				m_DriftOk = false;
				m_Reason = "DATA_ERROR";
			}
		}
	} else {
		m_DriftOk = false;
		m_Reason = "NO_IMU";
	}

	// —— 协议输出 ——
	if (!m_SensorFailed) {
		m_Logger.info(
			"[SELFTEST] DRIFT window=%.1f clean=%u%% rejected=%u accel_median=%.2f "
			"rest=%s gyro_mean=(%.2f,%.2f,%.2f) gyro_std=(%.2f,%.2f,%.2f) drop=%u "
			"spike=%u stuck=%s ok=%s",
			m_WindowMillis / 1000.0f,
			(unsigned)(m_CleanRatio * 100),
			(unsigned)m_DisturbedCount,
			m_AccelMedianG,
			m_Rest ? "true" : "false",
			m_MeanG[0],
			m_MeanG[1],
			m_MeanG[2],
			m_StdG[0],
			m_StdG[1],
			m_StdG[2],
			(unsigned)m_TotalDrops,
			(unsigned)m_SpikeCount,
			m_Stuck ? "true" : "false",
			m_DriftOk ? "true" : "false"
		);
	} else {
		m_Logger.info("[SELFTEST] DRIFT ok=false");
	}

	m_Logger.info(
		"[SELFTEST] WIFI scan_ms=%d aps=%d rssi=%d ok=%s",
		m_WifiScanMs,
		m_WifiAps,
		m_WifiBestRssi,
		m_WifiTimeout ? "timeout" : (m_WifiOk ? "true" : "false")
	);

	if (m_DriftOk && m_WifiOk) {
		m_Logger.info("[SELFTEST] RESULT=PASS drift=true wifi=true");
	} else {
		const char* reason = m_DriftOk
			? (m_WifiTimeout ? "WIFI_SCAN_TIMEOUT" : "WIFI_NO_AP")
			: m_Reason;
		const char* driftStr = m_DriftOk ? "true" : "false";
		const char* wifiStr = m_WifiOk ? "true" : "false";
		if (m_Axis != 0) {
			m_Logger.info(
				"[SELFTEST] RESULT=FAIL drift=%s wifi=%s reason=%s axis=%c value=%.2f",
				driftStr,
				wifiStr,
				reason != nullptr ? reason : "UNKNOWN",
				m_Axis,
				m_ReasonValue
			);
		} else if (m_ReasonValue != 0.0f) {
			m_Logger.info(
				"[SELFTEST] RESULT=FAIL drift=%s wifi=%s reason=%s value=%.2f",
				driftStr,
				wifiStr,
				reason != nullptr ? reason : "UNKNOWN",
				m_ReasonValue
			);
		} else {
			m_Logger.info(
				"[SELFTEST] RESULT=FAIL drift=%s wifi=%s reason=%s",
				driftStr,
				wifiStr,
				reason != nullptr ? reason : "UNKNOWN"
			);
		}
	}

	m_State = State::DONE;
	m_Logger.info("[SELFTEST] DONE");
}

}  // namespace SlimeVR

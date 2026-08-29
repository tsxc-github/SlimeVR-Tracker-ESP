/*
	SlimeVR Code is placed under the MIT license
	Copyright (c) 2021 Eiren Rain & SlimeVR contributors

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
#include "batterymonitor.h"

#include "GlobalVars.h"

#if ESP8266
#endif

#if ESP8266 \
	&& (BATTERY_MONITOR == BAT_INTERNAL || BATTERY_MONITOR == BAT_INTERNAL_MCP3021)
ADC_MODE(ADC_VCC);
#endif

// ---- HTTP 上报（编译期宏控制；未定义 REPORT_SERVER_URL 时完全禁用） ----
#ifdef REPORT_SERVER_URL
#include <ESP8266WiFi.h>
#include <ESP8266HTTPClient.h>
#endif

void BatteryMonitor::Setup() {
#if BATTERY_MONITOR == BAT_MCP3021 || BATTERY_MONITOR == BAT_INTERNAL_MCP3021
	for (uint8_t i = 0x48; i < 0x4F; i++) {
		if (I2CSCAN::hasDevOnBus(i)) {
			address = i;
			break;
		}
	}
	if (address == 0) {
		m_Logger.error("MCP3021 not found on I2C bus");
	}
#endif

	// ---- 累计使用时间：从 RTC memory 恢复（不碰 flash/WiFi 凭据） ----
#if ESP8266
	uint32_t rtcData[2] = {0, 0};
	if (ESP.rtcUserMemoryRead(0, rtcData, sizeof(rtcData))) {
		if (rtcData[0] == BATTERY_RTC_MAGIC) {
			m_totalSeconds = rtcData[BATTERY_RTC_SLOT_SECONDS];
			m_Logger.info("Restored accumulated usage: %lus", (unsigned long)m_totalSeconds);
		} else {
			m_totalSeconds = 0;
			m_Logger.info("No usage record, starting from 0");
		}
	} else {
		m_totalSeconds = 0;
		m_Logger.warn("RTC memory read failed");
	}
	m_lastUptimeMark = millis();
#endif
}

void BatteryMonitor::Loop() {
#if BATTERY_MONITOR == BAT_EXTERNAL || BATTERY_MONITOR == BAT_INTERNAL \
	|| BATTERY_MONITOR == BAT_MCP3021 || BATTERY_MONITOR == BAT_INTERNAL_MCP3021
	auto now_ms = millis();
	if (now_ms - last_battery_sample >= batterySampleRate) {
		last_battery_sample = now_ms;
		voltage = -1;
#if ESP8266 \
	&& (BATTERY_MONITOR == BAT_INTERNAL || BATTERY_MONITOR == BAT_INTERNAL_MCP3021)
		// Find out what your max measurement is (voltage_3_3).
		// Take the max measurement and check if it was less than 50mV
		// if yes output 5.0V
		// if no output 3.3V - dropvoltage + 0.1V
		auto ESPmV = ESP.getVcc();
		if (ESPmV > voltage_3_3) {
			voltage_3_3 = ESPmV;
		} else {
			// Calculate drop in mV
			ESPmV = voltage_3_3 - ESPmV;
			if (ESPmV < 50) {
				voltage = 5.0F;
			} else {
				voltage = 3.3F - ((float)ESPmV / 1000.0F)
						+ 0.1F;  // we assume 100mV drop on the linear converter
			}
		}
#endif
#if ESP8266 && BATTERY_MONITOR == BAT_EXTERNAL
		voltage = ((float)analogRead(PIN_BATTERY_LEVEL)) * ADCVoltageMax / ADCResolution
				* ADCMultiplier;
#endif
#if defined(ESP32) && BATTERY_MONITOR == BAT_EXTERNAL
		voltage
			= ((float)analogReadMilliVolts(PIN_BATTERY_LEVEL)) / 1000 * ADCMultiplier;
#endif
#if BATTERY_MONITOR == BAT_MCP3021 || BATTERY_MONITOR == BAT_INTERNAL_MCP3021
		if (address > 0) {
			Wire.beginTransmission(address);
			Wire.requestFrom(address, (uint8_t)2);
			auto MSB = Wire.read();
			auto LSB = Wire.read();
			auto status = Wire.endTransmission();
			if (status == 0) {
				float v = (((uint16_t)(MSB & 0x0F) << 6) | (uint16_t)(LSB >> 2));
				v *= ADCMultiplier;
				voltage = (voltage > 0) ? min(voltage, v) : v;
			}
		}
#endif
		if (voltage > 0)  // valid measurement
		{
			// ---- 电量曲线：分段线性逼近典型 LiPo OCV-SOC 放电曲线 ----
			// 满电 4.2V=100%，3.2V=0%。平台期（3.7~3.9V）变化最缓（真实曲线最平），
			// 低端（<3.5V）加速下降，与真实锂电放电特性一致，避免"前慢后快"跳变。
			float raw;
			if (voltage > 3.90f) {
				// 满电区（4.2~3.9V）：斜率缓
				raw = 0.80f + (voltage - 3.90f) * 0.667f;      // 3.9V=80%, 4.2V=100%
			} else if (voltage > 3.70f) {
				// 平台期（3.9~3.7V）：变化最缓（真实曲线最平）
				raw = 0.60f + (voltage - 3.70f) * 1.00f;      // 3.7V=60%, 3.9V=80%
			} else if (voltage > 3.50f) {
				// 中段（3.7~3.5V）
				raw = 0.35f + (voltage - 3.50f) * 1.25f;      // 3.5V=35%, 3.7V=60%
			} else if (voltage > 3.30f) {
				// 低端（3.5~3.3V）：加速下降
				raw = 0.05f + (voltage - 3.30f) * 1.50f;      // 3.3V=5%, 3.5V=35%
			} else {
				// 截止区（3.3~3.2V）
				raw = (voltage - 3.20f) * 0.50f;               // 3.2V=0%, 3.3V=5%
			}
			// ---- 一阶低通滤波（平滑 ADC/采样抖动） ----
			if (m_filteredLevel < 0) {
				m_filteredLevel = raw;  // 首次直接采用
			} else {
				m_filteredLevel = m_filteredLevel * (1.0f - kFilterAlpha)
					+ raw * kFilterAlpha;
			}

			if (m_filteredLevel > 1.0f) {
				level = 1.0f;
			} else if (m_filteredLevel < 0.0f) {
				level = 0.0f;
			} else {
				level = m_filteredLevel;
			}

			// ---- 充电检测（电压判定） ----
			// ---- 电压后波水洒 ----
			// 后波到样重功后波为办，防幕电压后后压后压后
			if (m_filteredVoltage < 0) {
				m_filteredVoltage = voltage;
			} else {
				m_filteredVoltage = m_filteredVoltage * (1.0f - kFilterAlpha) + voltage * kFilterAlpha;
			}
			voltage = m_filteredVoltage;

			if (voltage > kChargingVoltage) {
				if (m_chargingSince == 0) {
					m_chargingSince = millis();
				} else if (!m_charging
					&& millis() - m_chargingSince >= kChargingHysteresisMs) {
					m_charging = true;
					m_Logger.info("Charging detected (%.2fV)", voltage);
				}
			} else {
				m_charging = false;
				m_chargingSince = 0;
			}
			if (m_charging) {
				level = 1.0f;
			}
			networkConnection.sendBatteryLevel(voltage, level);
#ifdef BATTERY_LOW_POWER_VOLTAGE
			if (voltage < BATTERY_LOW_POWER_VOLTAGE) {
#if defined(BATTERY_LOW_VOLTAGE_DEEP_SLEEP) && BATTERY_LOW_VOLTAGE_DEEP_SLEEP
				ESP.deepSleep(0);
#else
				statusManager.setStatus(SlimeVR::Status::LOW_BATTERY, true);
#endif
			} else {
				statusManager.setStatus(SlimeVR::Status::LOW_BATTERY, false);
			}
#endif
		}
	}

	// ---- 累计使用时间：每 60s 累加一次并持久化 ----
#if ESP8266
	if (millis() - m_lastUptimeMark >= 60000UL) {
		m_lastUptimeMark = millis();
		if (!m_charging) {
			m_totalSeconds += 60;
			// 写 RTC memory（累计值 + magic），不碷 flash/WiFi 凭据
			uint32_t rtcData[2] = {BATTERY_RTC_MAGIC, m_totalSeconds};
			ESP.rtcUserMemoryWrite(0, rtcData, sizeof(rtcData));
		}
	}
#endif

	// ---- HTTP 上报：每 60s 一次（仅当定义了 REPORT_SERVER_URL 且 WiFi 已连接） ----
#ifdef REPORT_SERVER_URL
	if (WiFi.status() == WL_CONNECTED
		&& (m_lastReportMs == 0 || millis() - m_lastReportMs >= 60000UL)) {
		m_lastReportMs = millis();
		reportToServer();
	}
#endif
#endif
}

#ifdef REPORT_SERVER_URL
void BatteryMonitor::reportToServer() {
	HTTPClient http;
	WiFiClient client;

	// MAC 地址
	uint8_t mac[6];
	WiFi.macAddress(mac);
	char macStr[18];
	snprintf(macStr, sizeof(macStr), "%02X:%02X:%02X:%02X:%02X:%02X",
		mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);

	// 本次开机时长（毫秒→秒）
	uint32_t bootSec = millis() / 1000UL;

	// JSON 报文（使用 ArduinoJson？无则手拼——先查是否可用）
	// 简单手拼 JSON 避免额外依赖
	// 当前连接的 SSID（分组展示用）
	String ssid = WiFi.SSID();
	if (ssid.length() > 32) {
		ssid = ssid.substring(0, 32);
	}

	char payload[320];
	snprintf(payload, sizeof(payload),
		"{\"mac\":\"%s\",\"ssid\":\"%s\",\"voltage\":%.2f,\"level\":%.3f,"
		"\"uptime_sec\":%lu,\"total_sec\":%lu,\"charging\":%s}",
		macStr, ssid.c_str(), voltage, level, (unsigned long)bootSec,
		(unsigned long)m_totalSeconds, m_charging ? "true" : "false");

	if (http.begin(client, REPORT_SERVER_URL)) {
		http.addHeader("Content-Type", "application/json");
		int code = http.POST(payload);
		m_Logger.info("Battery report -> HTTP %d", code);
		http.end();
	} else {
		m_Logger.warn("Battery report: cannot begin HTTP to %s", REPORT_SERVER_URL);
	}
}
#endif

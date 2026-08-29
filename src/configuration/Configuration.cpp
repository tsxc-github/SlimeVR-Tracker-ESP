/*
	SlimeVR Code is placed under the MIT license
	Copyright (c) 2022 TheDevMinerTV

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

#include "Configuration.h"

#include <EEPROM.h>

#include <cstdint>

#include "../utils.h"
#include "consts.h"
#include "sensors/SensorToggles.h"

// ---- EEPROM 存储布局（与 batterymonitor 共享同一个 4KB 扇区缓冲）----
// [0..15]   电池累计使用时间（batterymonitor 专用，勿动）
// [16..19]  配置区 magic "SVCF"
// [20..23]  布局总长（防结构体尺寸变化误读，不匹配按全新配置处理）
// [24..]    DeviceConfig -> SensorConfig x N -> SensorToggleValues x N
//           -> GyroTemperatureCalibrationConfig x N
//
// 注意：EEPROM.begin 必须以 EEPROM_TOTAL_SIZE 调用；用更小的 size 重复 begin
// 会重建（缩水）缓冲，导致后续大地址读写被静默丢弃（见 EEPROM 库 begin 实现）。
// 替代 LittleFS 的原因：1MB OTA 需要 ~500KB 暂存空间，应用区必须让出 SPIFFS。

namespace SlimeVR::Configuration {
namespace {
constexpr uint32_t EE_CONFIG_MAGIC = 0x53564346;  // "SVCF"
constexpr size_t EE_MAX_SENSORS = 2;  // 与双 IMU SENSOR_DESC_LIST 保持一致

constexpr size_t EE_OFF_MAGIC = 16;
constexpr size_t EE_OFF_LAYOUTSIZE = 20;
constexpr size_t EE_OFF_CONFIG = 24;

constexpr size_t eeSensorAddr(size_t i) {
	return EE_OFF_CONFIG + sizeof(DeviceConfig) + i * sizeof(SensorConfig);
}

constexpr size_t eeToggleAddr(size_t i) {
	return eeSensorAddr(EE_MAX_SENSORS) + i * sizeof(SensorToggleValues);
}

constexpr size_t eeTempCalAddr(size_t i) {
	return eeToggleAddr(EE_MAX_SENSORS)
		 + i * sizeof(GyroTemperatureCalibrationConfig);
}

constexpr size_t EE_LAYOUT_USED = eeTempCalAddr(EE_MAX_SENSORS);

static_assert(EE_LAYOUT_USED <= EEPROM_TOTAL_SIZE, "EEPROM config area exceeds 4KB sector");
}  // namespace

void Configuration::setup() {
	if (m_Loaded) {
		return;
	}

	// 幂等：batterymonitor 若先 begin 也是 EEPROM_TOTAL_SIZE
	EEPROM.begin(EEPROM_TOTAL_SIZE);

	uint32_t magic = 0;
	uint32_t layoutSize = 0;
	EEPROM.get(EE_OFF_MAGIC, magic);
	EEPROM.get(EE_OFF_LAYOUTSIZE, layoutSize);

	if (magic != EE_CONFIG_MAGIC || layoutSize != EE_LAYOUT_USED) {
		m_Logger.info("No valid configuration found, creating new one");
		m_Config.version = CURRENT_CONFIGURATION_VERSION;
		m_Sensors.clear();
		m_SensorToggles.clear();
		save();

		m_Loaded = true;
		m_Logger.info("Loaded configuration");
		return;
	}

	EEPROM.get(EE_OFF_CONFIG, m_Config);

	if (m_Config.version < CURRENT_CONFIGURATION_VERSION) {
		m_Logger.debug(
			"Configuration is outdated: v%d < v%d",
			m_Config.version,
			CURRENT_CONFIGURATION_VERSION
		);

		if (!runMigrations(m_Config.version)) {
			m_Logger.error(
				"Failed to migrate configuration from v%d to v%d",
				m_Config.version,
				CURRENT_CONFIGURATION_VERSION
			);
			return;
		}
	} else {
		m_Logger.info("Found up-to-date configuration v%d", m_Config.version);
	}

	loadSensors();

	m_Loaded = true;

	m_Logger.info("Loaded configuration");

#ifdef DEBUG_CONFIGURATION
	print();
#endif
}

void Configuration::save() {
	for (size_t i = 0; i < EE_MAX_SENSORS; i++) {
		SensorConfig config{};
		if (i < m_Sensors.size()) {
			config = m_Sensors[i];
		}

		m_Logger.trace("Saving sensor config data for %d", i);
		EEPROM.put(eeSensorAddr(i), config);

		SensorToggleValues toggleValues{};
		if (i < m_SensorToggles.size()) {
			toggleValues = m_SensorToggles[i].getValues();
		}
		EEPROM.put(eeToggleAddr(i), toggleValues);
	}

	EEPROM.put(EE_OFF_CONFIG, m_Config);
	EEPROM.put(EE_OFF_MAGIC, EE_CONFIG_MAGIC);
	EEPROM.put(EE_OFF_LAYOUTSIZE, (uint32_t)EE_LAYOUT_USED);
	EEPROM.commit();

	m_Logger.debug("Saved configuration");
}

void Configuration::reset() {
	// 仅清配置窗口，保留电池累计时间（[0..15]）
	for (size_t addr = EE_OFF_MAGIC; addr < EE_LAYOUT_USED; addr++) {
		EEPROM.write(addr, 0);
	}

	m_Sensors.clear();
	m_SensorToggles.clear();
	m_Config.version = CURRENT_CONFIGURATION_VERSION;
	save();

	m_Logger.debug("Reset configuration");
}

int32_t Configuration::getVersion() const { return m_Config.version; }

size_t Configuration::getSensorCount() const { return m_Sensors.size(); }

SensorConfig Configuration::getSensor(size_t sensorID) const {
	if (sensorID >= m_Sensors.size()) {
		return {};
	}

	return m_Sensors.at(sensorID);
}

void Configuration::setSensor(size_t sensorID, const SensorConfig& config) {
	size_t currentSensors = m_Sensors.size();

	if (sensorID >= currentSensors) {
		m_Sensors.resize(sensorID + 1);
	}

	m_Sensors[sensorID] = config;
}

SensorToggleState Configuration::getSensorToggles(size_t sensorId) const {
	if (sensorId >= m_SensorToggles.size()) {
		return {};
	}

	return m_SensorToggles.at(sensorId);
}

void Configuration::setSensorToggles(size_t sensorId, SensorToggleState state) {
	size_t currentSensors = m_SensorToggles.size();

	if (sensorId >= currentSensors) {
		m_SensorToggles.resize(sensorId + 1);
	}

	m_SensorToggles[sensorId] = state;
}

void Configuration::eraseSensors() {
	m_Sensors.clear();

	for (size_t i = 0; i < EE_MAX_SENSORS; i++) {
		EEPROM.put(eeSensorAddr(i), SensorConfig{});
	}

	save();
}

void Configuration::loadSensors() {
	for (size_t i = 0; i < EE_MAX_SENSORS; i++) {
		SensorConfig sensorConfig{};
		EEPROM.get(eeSensorAddr(i), sensorConfig);

		if (sensorConfig.type == SensorConfigType::NONE) {
			continue;
		}

		if (sensorConfig.type > SensorConfigType::RUNTIME_CALIBRATION) {
			m_Logger.warn(
				"Skipping sensor calibration slot %d with invalid type=%d",
				i,
				static_cast<int>(sensorConfig.type)
			);
			continue;
		}

		m_Logger.debug(
			"Found sensor calibration for %s at index %d",
			calibrationConfigTypeToString(sensorConfig.type),
			i
		);

		if (sensorConfig.type == SensorConfigType::BNO0XX) {
			SensorToggleState toggles;
			toggles.setToggle(
				SensorToggles::MagEnabled,
				sensorConfig.data.bno0XX.magEnabled
			);
			setSensorToggles(i, toggles);
		}

		setSensor(i, sensorConfig);
	}

	for (size_t i = 0; i < EE_MAX_SENSORS; i++) {
		SensorToggleValues values{};
		EEPROM.get(eeToggleAddr(i), values);
		m_Logger.debug("Found sensor toggle state at index %d", i);
		setSensorToggles(i, SensorToggleState{values});
	}
}

bool Configuration::loadTemperatureCalibration(
	uint8_t sensorId,
	GyroTemperatureCalibrationConfig& config
) {
	if (sensorId >= EE_MAX_SENSORS) {
		return false;
	}

	// 未写过/已擦除的槽位 type 为全 0xFF 或 NONE，类型不匹配即视为无数据
	GyroTemperatureCalibrationConfig stored(config.type, config.sensitivityLSB);
	EEPROM.get(eeTempCalAddr(sensorId), stored);

	if (stored.type != config.type) {
		m_Logger.debug(
			"Found incompatible sensor temperature calibration (expected %s, "
			"found %s) sensorId:%d, skipping",
			calibrationConfigTypeToString(config.type),
			calibrationConfigTypeToString(stored.type),
			sensorId
		);
		return false;
	}

	config = stored;
	m_Logger.debug(
		"Found sensor temperature calibration for %s sensorId:%d",
		calibrationConfigTypeToString(config.type),
		sensorId
	);
	return true;
}

bool Configuration::saveTemperatureCalibration(
	uint8_t sensorId,
	const GyroTemperatureCalibrationConfig& config
) {
	if (config.type == SensorConfigType::NONE) {
		return false;
	}

	if (sensorId >= EE_MAX_SENSORS) {
		return false;
	}

	m_Logger.trace("Saving temperature calibration data for sensorId:%d", sensorId);

	EEPROM.put(eeTempCalAddr(sensorId), config);
	EEPROM.commit();

	m_Logger.debug("Saved temperature calibration data for sensorId:%i", sensorId);
	return true;
}

bool Configuration::runMigrations(int32_t version) { return true; }

void Configuration::print() {
	m_Logger.info("Configuration:");
	m_Logger.info("  Version: %d", m_Config.version);
	m_Logger.info("  %d Sensors:", m_Sensors.size());

	for (size_t i = 0; i < m_Sensors.size(); i++) {
		const SensorConfig& c = m_Sensors[i];
		m_Logger.info("    - [%3d] %s", i, calibrationConfigTypeToString(c.type));

		switch (c.type) {
			case SensorConfigType::NONE:
				break;

			case SensorConfigType::BMI160:
				m_Logger.info(
					"            A_B        : %f, %f, %f",
					UNPACK_VECTOR_ARRAY(c.data.bmi160.A_B)
				);

				m_Logger.info("            A_Ainv     :");
				for (uint8_t i = 0; i < 3; i++) {
					m_Logger.info(
						"                         %f, %f, %f",
						UNPACK_VECTOR_ARRAY(c.data.bmi160.A_Ainv[i])
					);
				}

				m_Logger.info(
					"            G_off      : %f, %f, %f",
					UNPACK_VECTOR_ARRAY(c.data.bmi160.G_off)
				);
				m_Logger.info("            Temperature: %f", c.data.bmi160.temperature);

				break;

			case SensorConfigType::SFUSION:
				m_Logger.info(
					"            A_B        : %f, %f, %f",
					UNPACK_VECTOR_ARRAY(c.data.sfusion.A_B)
				);

				m_Logger.info("            A_Ainv     :");
				for (uint8_t i = 0; i < 3; i++) {
					m_Logger.info(
						"                         %f, %f, %f",
						UNPACK_VECTOR_ARRAY(c.data.sfusion.A_Ainv[i])
					);
				}

				m_Logger.info(
					"            G_off      : %f, %f, %f",
					UNPACK_VECTOR_ARRAY(c.data.sfusion.G_off)
				);
				m_Logger.info(
					"            Temperature: %f",
					c.data.sfusion.temperature
				);
				break;

			case SensorConfigType::ICM20948:
				m_Logger.info(
					"            G: %d, %d, %d",
					UNPACK_VECTOR_ARRAY(c.data.icm20948.G)
				);
				m_Logger.info(
					"            A: %d, %d, %d",
					UNPACK_VECTOR_ARRAY(c.data.icm20948.A)
				);
				m_Logger.info(
					"            C: %d, %d, %d",
					UNPACK_VECTOR_ARRAY(c.data.icm20948.C)
				);

				break;

			case SensorConfigType::MPU9250:
				m_Logger.info(
					"            A_B   : %f, %f, %f",
					UNPACK_VECTOR_ARRAY(c.data.mpu9250.A_B)
				);

				m_Logger.info("            A_Ainv:");
				for (uint8_t i = 0; i < 3; i++) {
					m_Logger.info(
						"                    %f, %f, %f",
						UNPACK_VECTOR_ARRAY(c.data.mpu9250.A_Ainv[i])
					);
				}

				m_Logger.info(
					"            M_B   : %f, %f, %f",
					UNPACK_VECTOR_ARRAY(c.data.mpu9250.M_B)
				);

				m_Logger.info("            M_Ainv:");
				for (uint8_t i = 0; i < 3; i++) {
					m_Logger.info(
						"                    %f, %f, %f",
						UNPACK_VECTOR_ARRAY(c.data.mpu9250.M_Ainv[i])
					);
				}

				m_Logger.info(
					"            G_off  : %f, %f, %f",
					UNPACK_VECTOR_ARRAY(c.data.mpu9250.G_off)
				);

				break;

			case SensorConfigType::MPU6050:
				m_Logger.info(
					"            A_B  : %f, %f, %f",
					UNPACK_VECTOR_ARRAY(c.data.mpu6050.A_B)
				);
				m_Logger.info(
					"            G_off: %f, %f, %f",
					UNPACK_VECTOR_ARRAY(c.data.mpu6050.G_off)
				);

				break;

			case SensorConfigType::BNO0XX:
				m_Logger.info("            magEnabled: %d", c.data.bno0XX.magEnabled);

				break;
			default:
				break;
		}
	}
}
}  // namespace SlimeVR::Configuration
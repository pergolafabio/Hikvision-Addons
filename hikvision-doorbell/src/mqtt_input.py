import json
import asyncio
import os
import base64
import re
import time
from typing import Any, Optional, cast
from config import AppConfig
from pathlib import Path
from doorbell import DeviceType, Doorbell, Registry, sanitize_doorbell_name
from ha_mqtt_discoverable import Settings, Discoverable
from ha_mqtt_discoverable.sensors import Button, ButtonInfo, Text, TextInfo, SensorInfo, Sensor, ImageInfo, Image, SelectInfo, Select, Switch, SwitchInfo, Number, NumberInfo
from ha_mqtt_discoverable.utils import clean_string
from loguru import logger
from mqtt import (
    extract_device_info,
    _register_reconnect_handler,
    get_mqtt_settings,
    format_sdk_error,
    record_activity,
    summarize_payload,
)
from paho.mqtt.client import MQTTMessage
from sdk.hcnetsdk import (NET_DVR_JPEGPARA, NET_DVR_DEVICEINFO_V30)
import xml.etree.ElementTree as ET

from sdk.utils import SDKError, redact_card_numbers
from user_management import UserManager

_current_instance = None

if Path("/data").exists():
    DATA_DIR = Path("/data")       # Home Assistant add-on persistent storage
else:
    DATA_DIR = Path("./data")      # Local VS Code testing
PERSISTENT_DATA_FILE = DATA_DIR / "persistent_data.json"

class MQTTInput():
    _sensors: dict[Doorbell, dict[str, Discoverable[Any]]] = {}
    _last_snapshot_paths: dict[Doorbell, str] = {}

    def __init__(self, config: AppConfig.MQTT, doorbells: Registry) -> None:
        global _current_instance
        _current_instance = self

        self._mqtt_config = config
        self._doorbells = doorbells
        logger.debug("Setting up MQTTInput")

        # Initialize storage
        self._sensors = {}
        self._notice_drafts = {}
        self._scene_sensor_tasks = {}
        self._alarm_sensor_tasks = {}
        self._user_managers: dict[Doorbell, UserManager] = {}

        for doorbell in doorbells.values():
            self.setup_doorbell(doorbell)

    def close(self) -> None:
        """Cancel background scene and alarm polling tasks."""
        for task_dict in (self._scene_sensor_tasks, self._alarm_sensor_tasks):
            for task in list(task_dict.values()):
                task.cancel()
            task_dict.clear()

    def setup_doorbell(self, doorbell: Doorbell) -> None:
        """Create MQTT input entities and polling tasks for a single doorbell."""
        config = self._mqtt_config
        for task_dict in (self._scene_sensor_tasks, self._alarm_sensor_tasks):
            prev_task = task_dict.pop(doorbell, None)
            if prev_task is not None:
                prev_task.cancel()
        for doorbell in (doorbell,):
            self._sensors[doorbell] = {}

            doorbell_name = doorbell._config.name
            mqtt_settings = get_mqtt_settings(config, doorbell)
            device = extract_device_info(doorbell)

            # Remove spaces and - from doorbell name
            sanitized_doorbell_name = sanitize_doorbell_name(doorbell_name)
            
            ###########
            # Reboot button
            button_info = ButtonInfo(
                name="Reboot",
                unique_id=f"{sanitized_doorbell_name}_reboot",
                device_class="restart",
                device=device,
                default_entity_id=f"{sanitized_doorbell_name}_reboot")
            settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
            reboot_button = Button(settings, self._reboot_callback)
            reboot_button.set_availability(True)
            _register_reconnect_handler(reboot_button)
            
            # Consider only indoor units for the next sensors
            # if doorbell._type is not DeviceType.INDOOR:
            #    continue

            ###########
            # Reject call button
            button_info = ButtonInfo(
                name="Reject call",
                unique_id=f"{sanitized_doorbell_name}_reject_call",
                device=device,
                icon="mdi:phone-cancel",
                default_entity_id=f"{sanitized_doorbell_name}_reject_call")
            settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
            reject_button = Button(settings, self._reject_call_callback)
            reject_button.set_availability(True)
            _register_reconnect_handler(reject_button)

            ###########
            # Hangup call button
            button_info = ButtonInfo(
                name="Hangup call",
                unique_id=f"{sanitized_doorbell_name}_hangup_call",
                device=device,
                icon="mdi:phone-cancel",
                default_entity_id=f"{sanitized_doorbell_name}_hangup_call")
            settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
            hangup_button = Button(settings, self._hangup_call_callback)
            hangup_button.set_availability(True)
            _register_reconnect_handler(hangup_button)
            
            ###########
            # Answer call button
            button_info = ButtonInfo(
                name="Answer call",
                unique_id=f"{sanitized_doorbell_name}_answer_call",
                device=device,
                icon="mdi:phone-check",
                default_entity_id=f"{sanitized_doorbell_name}_answer_call")
            settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
            answer_button = Button(settings, self._answer_call_callback)
            answer_button.set_availability(True)
            _register_reconnect_handler(answer_button)

            # Remove obsolete Mute/Unmute buttons from MQTT discovery (replaced by Audio output volume slider)
            if mqtt_settings.client is not None:
                for legacy_name in ("Mute audio output", "Unmute audio output"):
                    legacy_topic = f"{mqtt_settings.discovery_prefix}/button/{clean_string(device.name)}/{clean_string(legacy_name)}/config"
                    mqtt_settings.client.publish(legacy_topic, "", retain=True)

            ###########
            # Audio output & talk volume sliders (for devices supporting AudioOut/channels/1)
            audio_caps = doorbell.get_audio_out_capabilities()
            if audio_caps:
                for tag, key, label, icon in (
                    ("volume", "audio_output_volume", "Audio output volume", "mdi:volume-high"),
                    ("talkVolume", "talk_volume", "Talk volume", "mdi:microphone"),
                ):
                    if tag not in audio_caps:
                        continue
                    cap = audio_caps[tag]
                    number_info = NumberInfo(
                        name=label,
                        unique_id=f"{sanitized_doorbell_name}_{key}",
                        device=device,
                        icon=icon,
                        min=cap["min"],
                        max=cap["max"],
                        step=1,
                        mode="slider",
                        default_entity_id=f"{sanitized_doorbell_name}_{key}",
                    )
                    settings = Settings(mqtt=mqtt_settings, entity=number_info, manual_availability=True, user_data=doorbell)
                    slider = Number(settings, self._volume_callback(tag, key))
                    slider.set_availability(True)
                    initial_val = cap["value"]
                    if not cap["min"] <= initial_val <= cap["max"]:
                        clamped_val = max(cap["min"], min(cap["max"], initial_val))
                        logger.warning(
                            "Initial {} value {} for {} is outside [{}, {}], clamping to {}",
                            label, initial_val, doorbell._config.name, cap["min"], cap["max"], clamped_val,
                        )
                        initial_val = clamped_val
                    slider.set_value(initial_val)
                    _register_reconnect_handler(slider)
                    self._sensors[doorbell][key] = slider
                    logger.info("Initial {} for {}: {} (range {}-{})", label, doorbell._config.name, initial_val, cap["min"], cap["max"])

            ###########
            # ISAPI request input text
            text_info = TextInfo(
                name="ISAPI request",
                unique_id=f"{sanitized_doorbell_name}_isapi_request",
                device=device,
                # enabled_by_default=False,
                # entity_category="diagnostic",
                default_entity_id=f"{sanitized_doorbell_name}_isapi_request")
            settings = Settings(mqtt=mqtt_settings, entity=text_info, manual_availability=True, user_data=doorbell)
            isapi_text = Text(settings, self._isapi_input_callback)
            isapi_text.set_availability(True)
            _register_reconnect_handler(isapi_text)
            self._sensors[doorbell]['isapi_text'] = isapi_text
     
            ###########
            # Caller_info call button
            button_info = ButtonInfo(
                name="Caller info",
                unique_id=f"{sanitized_doorbell_name}_caller_info",
                device=device,
                icon="mdi:phone-log",
                default_entity_id=f"{sanitized_doorbell_name}_caller_info")
            settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
            caller_info_button = Button(settings, self._caller_info_callback)
            caller_info_button.set_availability(True)
            _register_reconnect_handler(caller_info_button)
            self._sensors[doorbell]['caller_info'] = caller_info_button
            
            ###########
            # Call_status button
            button_info = ButtonInfo(
                name="Call status",
                unique_id=f"{sanitized_doorbell_name}_call_status",
                device=device,
                icon="mdi:phone-log",
                default_entity_id=f"{sanitized_doorbell_name}_call_status")
            settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
            call_status_button = Button(settings, self._call_status_callback)
            call_status_button.set_availability(True)
            _register_reconnect_handler(call_status_button)
            self._sensors[doorbell]['call_status'] = call_status_button

            # if not doorbell._type is DeviceType.INDOOR:
            ###########
            # Take_snapshot button
            button_info = ButtonInfo(
                name="Take Snapshot",
                unique_id=f"{sanitized_doorbell_name}_take_snapshot",
                device=device,
                icon="mdi:camera",
                default_entity_id=f"{sanitized_doorbell_name}_take_snapshot")
            settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
            take_snapshot_button = Button(settings, self._take_snapshot_callback)
            take_snapshot_button.set_availability(True)
            _register_reconnect_handler(take_snapshot_button)
            self._sensors[doorbell]['take_snapshot'] = take_snapshot_button

            ###########
            # Snapshot Image entity
            image_info = ImageInfo(
                name="Latest Snapshot",
                unique_id=f"{sanitized_doorbell_name}_snapshot_image",
                device=device,
                image_topic=f"hikvision/{sanitized_doorbell_name}/snapshot/image",
                image_encoding="b64",
                content_type="image/jpeg",
                default_entity_id=f"{sanitized_doorbell_name}_snapshot_image")
            
            settings = Settings(mqtt=mqtt_settings, entity=image_info, manual_availability=True)
            snapshot_image = Image(settings)
            snapshot_image.set_availability(True)
            _register_reconnect_handler(snapshot_image)
            self._sensors[doorbell]['snapshot_image'] = snapshot_image
            
            # Store the image topic for publishing
            if not hasattr(self, '_image_topics'):
                self._image_topics = {}
            self._image_topics[doorbell] = f"hikvision/{sanitized_doorbell_name}/snapshot/image"

            ###########
            # Backlight Control for outdoor stations only
            if doorbell._type is not DeviceType.INDOOR:

                select_info = SelectInfo(
                    name="Backlight Mode",
                    unique_id=f"{sanitized_doorbell_name}_backlight_mode_select",
                    device=device,
                    icon="mdi:brightness-4",
                    options=["on", "off", "auto"],
                    default_entity_id=f"{sanitized_doorbell_name}_backlight_mode_select"
                )

                settings = Settings(mqtt=mqtt_settings, entity=select_info, manual_availability=True, user_data=doorbell)
                mode_select = Select(settings, self._backlight_mode_callback)
                mode_select.set_availability(True)
                _register_reconnect_handler(mode_select)
                self._sensors[doorbell]['backlight_mode'] = mode_select
                initial_mode = self._get_backlight_mode(doorbell)
                if initial_mode in ("on", "off", "auto"):
                    mode_select.select_option(initial_mode)
                    logger.info("Initial backlight mode for {}: {}", doorbell._config.name, initial_mode)

                ###########
                # Motion detection switch & sensitivity slider (outdoor stations supporting motionDetection)
                motion_settings = doorbell.get_motion_detection_settings()
                if isinstance(motion_settings, dict) and "enabled" in motion_settings:
                    initial_motion = motion_settings["enabled"]
                    motion_info = SwitchInfo(
                        name="Motion detection",
                        unique_id=f"{sanitized_doorbell_name}_motion_detection",
                        device=device,
                        icon="mdi:motion-sensor",
                        default_entity_id=f"{sanitized_doorbell_name}_motion_detection",
                    )
                    settings = Settings(mqtt=mqtt_settings, entity=motion_info, manual_availability=True, user_data=doorbell)
                    motion_switch = Switch(settings, self._motion_detection_callback)
                    motion_switch.set_availability(True)
                    (motion_switch.on if initial_motion else motion_switch.off)()
                    _register_reconnect_handler(motion_switch)
                    self._sensors[doorbell]['motion_detection'] = motion_switch
                    logger.info("Initial motion detection for {}: {}", doorbell._config.name, "ON" if initial_motion else "OFF")

                    if "sensitivity" in motion_settings:
                        sens_min = motion_settings["sensitivity_min"]
                        sens_max = motion_settings["sensitivity_max"]
                        sens_info = NumberInfo(
                            name="Motion sensitivity",
                            unique_id=f"{sanitized_doorbell_name}_motion_sensitivity",
                            device=device,
                            icon="mdi:tune-variant",
                            min=sens_min,
                            max=sens_max,
                            step=1,
                            mode="slider",
                            default_entity_id=f"{sanitized_doorbell_name}_motion_sensitivity",
                        )
                        settings = Settings(mqtt=mqtt_settings, entity=sens_info, manual_availability=True, user_data=doorbell)
                        sens_slider = Number(settings, self._motion_sensitivity_callback)
                        sens_slider.set_availability(True)
                        sens_val = motion_settings["sensitivity"]
                        if not sens_min <= sens_val <= sens_max:
                            clamped_sens = max(sens_min, min(sens_max, sens_val))
                            logger.warning(
                                "Initial motion sensitivity {} for {} is outside [{}, {}], clamping to {}",
                                sens_val, doorbell._config.name, sens_min, sens_max, clamped_sens,
                            )
                            sens_val = clamped_sens
                        sens_slider.set_value(sens_val)
                        _register_reconnect_handler(sens_slider)
                        self._sensors[doorbell]['motion_sensitivity'] = sens_slider
                        logger.info("Initial motion sensitivity for {}: {} (range {}-{})",
                                    doorbell._config.name, sens_val, sens_min, sens_max)


            ##################
            # Scene state poll sensor
            # Define scene/alarm buttons for indoor stations: "atHome", "goOut", "goToBed", "custom", and 2 poll sensors for indoor stations only if scenes enabled
            if doorbell._config.scenes is True and doorbell._type is DeviceType.INDOOR:

                scene_sensor_info = SensorInfo(
                    name="Scene",
                    unique_id=f"{device.identifiers}-scene",
                    device=device,
                    default_entity_id=f"{sanitized_doorbell_name}_scene",
                    icon="mdi:shield")

                settings = Settings(mqtt=mqtt_settings, entity=scene_sensor_info, manual_availability=True, user_data=doorbell)
                scene_sensor = Sensor(settings)
                scene_sensor.set_availability(True)
                _register_reconnect_handler(scene_sensor)
                self._sensors[doorbell]['scene_sensor'] = scene_sensor

                scene_state_poll_sec = doorbell._config.scene_state_poll

                if scene_state_poll_sec == 0:
                    logger.warning("scene_state_poll_sec is 0. Automatically setting it to 15 seconds.")
                    scene_state_poll_sec = 15

                async def poll_scene_sensor(d: Doorbell, s: Sensor, poll_interval=scene_state_poll_sec):
                    while True:
                        try:
                            xml_string = d._call_isapi("GET", "/ISAPI/VideoIntercom/scene/nowMode")
                            root = ET.fromstring(xml_string)
                            if len(root) > 0 and root[0].text is not None:
                                element = root[0].text
                                s.set_state(element)
                                logger.info("Polling scene sensor every {} sec, found scene: {}", poll_interval, element)
                            else:
                                raise RuntimeError(f'Unexpected XML response: {xml_string}')
                        except Exception as e:
                            logger.error("Error polling scene sensor for {}: {}", d._config.name, e)
                        
                        await asyncio.sleep(poll_interval)
                
                loop = asyncio.get_event_loop()
                # Store the task using the doorbell as the key
                self._scene_sensor_tasks[doorbell] = loop.create_task(poll_scene_sensor(doorbell, scene_sensor))

                ##################
                # alarm state poll sensor
                alarm_sensor_info = SensorInfo(
                    name="Alarm",
                    unique_id=f"{device.identifiers}-alarm",
                    device=device,
                    default_entity_id=f"{sanitized_doorbell_name}_alarm",
                    icon="mdi:alarm-check")

                settings = Settings(mqtt=mqtt_settings, entity=alarm_sensor_info, manual_availability=True, user_data=doorbell)
                alarm_sensor = Sensor(settings)
                alarm_sensor.set_availability(True)
                _register_reconnect_handler(alarm_sensor)
                self._sensors[doorbell]['alarm_sensor'] = alarm_sensor

                alarm_state_poll_sec = doorbell._config.alarm_state_poll

                if alarm_state_poll_sec == 0:
                    logger.warning("alarm_state_poll_sec is 0. Automatically setting it to 15 seconds.")
                    alarm_state_poll_sec = 15

                async def poll_alarm_sensor(d: Doorbell, a: Sensor, poll_interval=alarm_state_poll_sec):
                    while True:
                        try:
                            xml_string = d._call_isapi("GET", "/ISAPI/SecurityCP/AlarmControlByPhone")
                            root = ET.fromstring(xml_string)
                            if len(root) > 0 and root[0].text is not None:
                                element = root[0].text
                                a.set_state(element)
                                logger.info("Polling alarm sensor every {} sec, found alarm: {}", poll_interval, element)
                            else:
                                raise RuntimeError(f'Unexpected XML response: {xml_string}')
                        except Exception as e:
                            logger.error("Error polling alarm sensor for {}: {}", d._config.name, e)
                        
                        await asyncio.sleep(poll_interval)

                loop = asyncio.get_event_loop()
                # Store the task using the doorbell as the key
                self._alarm_sensor_tasks[doorbell] = loop.create_task(poll_alarm_sensor(doorbell, alarm_sensor))

                ###########
                # atHome Button
                button_info = ButtonInfo(
                    name="At home",
                    unique_id=f"{sanitized_doorbell_name}_at_home",
                    device=device,
                    icon="mdi:shield-home",
                    default_entity_id=f"{sanitized_doorbell_name}_at_home")
                settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
                at_home_button = Button(settings, self._at_home_callback)
                at_home_button.set_availability(True)
                _register_reconnect_handler(at_home_button)

                ###########
                # goOut Button
                button_info = ButtonInfo(
                    name="Go out",
                    unique_id=f"{sanitized_doorbell_name}_go_out",
                    device=device,
                    icon="mdi:shield-lock",
                    default_entity_id=f"{sanitized_doorbell_name}_go_out")
                settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
                go_out_button = Button(settings, self._go_out_callback)
                go_out_button.set_availability(True)
                _register_reconnect_handler(go_out_button)

                ###########
                # goToBed Button
                button_info = ButtonInfo(
                    name="Go to bed",
                    unique_id=f"{sanitized_doorbell_name}_go_to_bed",
                    device=device,
                    icon="mdi:shield-moon",
                    default_entity_id=f"{sanitized_doorbell_name}_go_to_bed")
                settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
                go_to_bed_button = Button(settings, self._go_to_bed_callback)
                go_to_bed_button.set_availability(True)
                _register_reconnect_handler(go_to_bed_button)

                ###########
                # custom Button
                button_info = ButtonInfo(
                    name="Custom",
                    unique_id=f"{sanitized_doorbell_name}_custom",
                    device=device,
                    icon="mdi:shield-star",
                    default_entity_id=f"{sanitized_doorbell_name}_custom")
                settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
                custom_button = Button(settings, self._custom_callback)
                custom_button.set_availability(True)
                _register_reconnect_handler(custom_button)

                ###########
                # setupAlarm Button
                button_info = ButtonInfo(
                    name="Alarm on",
                    unique_id=f"{sanitized_doorbell_name}_setupAlarm",
                    device=device,
                    icon="mdi:alarm",
                    default_entity_id=f"{sanitized_doorbell_name}_setupAlarm")
                settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
                setupAlarm_button = Button(settings, self._setupAlarm_callback)
                setupAlarm_button.set_availability(True)
                _register_reconnect_handler(setupAlarm_button)

                ###########
                # closeAlarm Button
                button_info = ButtonInfo(
                    name="Alarm off",
                    unique_id=f"{sanitized_doorbell_name}_closeAlarm",
                    device=device,
                    icon="mdi:alarm-off",
                    default_entity_id=f"{sanitized_doorbell_name}_closeAlarm")
                settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
                closeAlarm_button = Button(settings, self._closeAlarm_callback)
                closeAlarm_button.set_availability(True)
                _register_reconnect_handler(closeAlarm_button)

            if doorbell._type is DeviceType.INDOOR:

                self._notice_drafts[doorbell] = {"text": "", "image": ""}
                for field, label in (("text", "Notice text"), ("image", "Notice JPEG")):
                    text_info = TextInfo(
                        name=label, unique_id=f"{sanitized_doorbell_name}_notice_{field}",
                        device=device, min=0, max=255, retain=True,
                        default_entity_id=f"{sanitized_doorbell_name}_notice_{field}")
                    settings = Settings(mqtt=mqtt_settings, entity=text_info, manual_availability=True, user_data=doorbell)
                    notice_input = Text(settings, lambda client, userdata, message, target=doorbell, key=field:
                                        self._notice_input_callback(client, target, message, key))
                    self._sensors[doorbell][f"notice_{field}"] = notice_input
                    notice_input.set_availability(True)
                    _register_reconnect_handler(notice_input)

                button_info = ButtonInfo(
                    name="Send notice",
                    unique_id=f"{sanitized_doorbell_name}_send_notice",
                    device=device,
                    icon="mdi:message-text",
                    default_entity_id=f"{sanitized_doorbell_name}_send_notice")
                settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
                notice_button = Button(
                    settings, lambda client, userdata, message, target=doorbell: self._send_notice_callback(client, target, message))
                notice_button.set_availability(True)
                _register_reconnect_handler(notice_button)

                # Call On Button
                button_info = ButtonInfo(
                    name="Call On",
                    unique_id=f"{sanitized_doorbell_name}_call_on",
                    device=device,
                    icon="mdi:bell-ring",
                    default_entity_id=f"{sanitized_doorbell_name}_call_on")
                settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
                call_on_button = Button(settings, self._call_on_callback)
                call_on_button.set_availability(True)
                _register_reconnect_handler(call_on_button)

                # Call Off Button
                button_info = ButtonInfo(
                    name="Call Off",
                    unique_id=f"{sanitized_doorbell_name}_call_off",
                    device=device,
                    icon="mdi:bell-off",
                    default_entity_id=f"{sanitized_doorbell_name}_call_off")
                settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
                call_off_button = Button(settings, self._call_off_callback)
                call_off_button.set_availability(True)
                _register_reconnect_handler(call_off_button)

                # Broadcast On Button
                button_info = ButtonInfo(
                    name="Broadcast On",
                    unique_id=f"{sanitized_doorbell_name}_broadcast_on",
                    device=device,
                    icon="mdi:bell-ring",
                    default_entity_id=f"{sanitized_doorbell_name}_broadcast_on")
                settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
                broadcast_on_button = Button(settings, self._broadcast_on_callback)
                broadcast_on_button.set_availability(True)
                _register_reconnect_handler(broadcast_on_button)

                # Broadcast Off Button
                button_info = ButtonInfo(
                    name="Broadcast Off",
                    unique_id=f"{sanitized_doorbell_name}_broadcast_off",
                    device=device,
                    icon="mdi:bell-off",
                    default_entity_id=f"{sanitized_doorbell_name}_broadcast_off")
                settings = Settings(mqtt=mqtt_settings, entity=button_info, manual_availability=True, user_data=doorbell)
                broadcast_off_button = Button(settings, self._broadcast_off_callback)
                broadcast_off_button.set_availability(True)
                _register_reconnect_handler(broadcast_off_button)

                # Broadcast Audio Path Text Entity
                text_info = TextInfo(
                    name="Broadcast Audio Path",
                    unique_id=f"{sanitized_doorbell_name}_broadcast_audio_path",
                    device=device,
                    icon="mdi:format-text",
                    default_entity_id=f"{sanitized_doorbell_name}_broadcast_audio_path"
                )
                settings = Settings(mqtt=mqtt_settings, entity=text_info, manual_availability=True, user_data=doorbell, retain=True)
                broadcast_audio_path_text = Text(settings, self._broadcast_audio_path_callback)
                broadcast_audio_path_text.set_availability(True)
                _register_reconnect_handler(broadcast_audio_path_text)
                self._sensors[doorbell]['broadcast_audio_path'] = broadcast_audio_path_text

            # User and door-password management: outdoor stations only, in linked child devices
            if doorbell._type is not DeviceType.INDOOR:
                users_supported = UserManager.is_users_supported(doorbell)
                passwords_supported = UserManager.is_passwords_supported(doorbell)
                if users_supported or passwords_supported:
                    self._user_managers[doorbell] = UserManager(
                        doorbell, device, config,
                        users_supported=users_supported,
                        passwords_supported=passwords_supported,
                    )

    def _load_persistent_data(self):
        try:
            if PERSISTENT_DATA_FILE.exists():
                with open(PERSISTENT_DATA_FILE, "r") as f:
                    return json.load(f)
        except Exception as e:
            logger.warning("Failed to load persistent data: {}", e)

        return {}


    def _save_persistent_data(self, data):
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)

            with open(PERSISTENT_DATA_FILE, "w") as f:
                json.dump(data, f, indent=2)

        except Exception as e:
            logger.error("Failed to save persistent data: {}", e)

    def _set_persistent_value(self, doorbell: Doorbell, key: str, value):
        data = self._load_persistent_data()

        device = data.setdefault(doorbell._config.name, {})
        device[key] = value

        logger.debug("Saving persistent value {}={} to {}",key,value,PERSISTENT_DATA_FILE)
        self._save_persistent_data(data)


    def _get_persistent_value(self, doorbell: Doorbell, key: str, default=None):
        data = self._load_persistent_data()

        return (
            data.get(doorbell._config.name, {})
                .get(key, default)
        )

    def _get_doorbell_from_args(self, doorbell, message):
        if isinstance(doorbell, Doorbell):
            return doorbell

        # 1. Clean the whole topic (removes symbols/spaces)
        clean_topic = sanitize_doorbell_name(message.topic)
        # 2. Make it vowel-blind
        vowel_blind_topic = re.sub(r'[aeiou]', '', clean_topic)

        # 3. Try exact match first across all doorbells
        for d in self._doorbells.values():
            clean_name = sanitize_doorbell_name(d._config.name)
            if clean_name and clean_name in clean_topic:
                return d

        # 4. Try vowel-blind match fallback across all doorbells
        for d in self._doorbells.values():
            clean_name = sanitize_doorbell_name(d._config.name)
            vowel_blind_name = re.sub(r'[aeiou]', '', clean_name)
            if vowel_blind_name and vowel_blind_name in vowel_blind_topic:
                return d

        # If we get here, log the failure and return None
        logger.error(f"NO MATCH! Clean Topic: {clean_topic} | Vowel-blind Topic: {vowel_blind_topic}")
        return None

    def _notice_input_callback(self, client, doorbell: Doorbell, message: MQTTMessage, field: str):
        # Retained field commands restore the draft after reconnect; only the button sends.
        if message.dup:
            return
        try:
            value = message.payload.decode("utf-8")
            if len(value) > 255 or "\0" in value:
                raise ValueError()
        except (UnicodeError, ValueError):
            value = None  # A bad edit blocks sending instead of reusing old text or dropping an image.
            logger.error("Invalid notice {} input for {}", field, doorbell._config.name)
        self._notice_drafts[doorbell][field] = value
        entity = self._sensors.get(doorbell, {}).get(f"notice_{field}")
        if entity is not None:
            client.publish(entity.state_topic, value if value is not None else "", retain=True)

    def _send_notice_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        logger.info("Received notice command for {} (retain={}, dup={}, press={})",
                    doorbell._config.name, message.retain, message.dup, message.payload == b"PRESS")
        if message.retain or message.dup or message.payload != b"PRESS":
            return
        self.send_notice(doorbell)

    def send_notice(self, doorbell: Doorbell):
        """Send the current fields, shared by the MQTT button and STDIN command."""
        try:
            draft = dict(self._notice_drafts[doorbell])
            doorbell.send_notice(draft["text"], draft["image"])
            logger.info("Notice accepted by SDK for {}", doorbell._config.name)
            preview = (draft.get("text") or "").strip()
            if preview:
                short = preview if len(preview) <= 80 else f"{preview[:79]}…"
                record_activity(doorbell, f"Notice sent: {short}", level="info")
            else:
                record_activity(doorbell, "Notice sent", level="info")
        except SDKError as err:
            logger.error("Notice failed for {}: {} (no automatic retry)", doorbell._config.name, err)
            record_activity(doorbell, f"Error: Notice failed ({format_sdk_error(err)})", level="error")
        except Exception as err:
            logger.error("Unable to send notice for {}: {}", doorbell._config.name, err)
            record_activity(doorbell, f"Error: Notice failed ({err})", level="error")

    def _reboot_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received reboot command for doorbell: {}", doorbell._config.name)
        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            doorbell.reboot_device()
            record_activity(doorbell, "Reboot command sent", level="info")
        except SDKError as err:
            logger.error("Error while rebooting device: {}", err)
            record_activity(doorbell, f"Error: Reboot failed ({format_sdk_error(err)})", level="error")
        
    def _reject_call_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received reject command for doorbell: {}", doorbell._config.name)

        url = "/ISAPI/VideoIntercom/callSignal?format=json"
        requestBody = {
            "CallSignal": {
                "cmdType": "reject"
            }
        }
        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            doorbell._call_isapi("PUT", url, json.dumps(requestBody))
            record_activity(doorbell, "Call signal 'reject' sent", level="info")
        except SDKError as err:
            # If error code is 23 on some indoor stations, ISAPI failed, fallback to SDK method
            logger.error("Error while rejecting the call with ISAPI: {}", err)
            error_code = err.args[1] if len(err.args) > 1 else None
            if error_code == 23:
                try:
                    logger.debug("Rejecting call failed with ISAPI method, with error {} fallback to SDK method", error_code)
                    doorbell.callsignal(3)
                    record_activity(doorbell, "Call signal 'reject' sent", level="info")
                except SDKError as sdk_err:
                    logger.error("Error while rejecting the call with SDK: {}", sdk_err)
                    record_activity(doorbell, f"Error: Call signal 'reject' rejected ({format_sdk_error(sdk_err)})", level="error")
            else:
                record_activity(doorbell, f"Error: Call signal 'reject' rejected ({format_sdk_error(err)})", level="error")

    def _hangup_call_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received hangup command for doorbell: {}", doorbell._config.name)

        url = "/ISAPI/VideoIntercom/callSignal?format=json"
        requestBody = {
            "CallSignal": {
                "cmdType": "hangUp"
            }
        }
        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            doorbell._call_isapi("PUT", url, json.dumps(requestBody))
            record_activity(doorbell, "Call signal 'hangUp' sent", level="info")
        except SDKError as err:
            # If error code is 23 on some indoor stations, ISAPI failed, fallback to SDK method
            logger.error("Error while Hanging up the call with ISAPI: {}", err)
            error_code = err.args[1] if len(err.args) > 1 else None
            if error_code == 23:
                try:
                    logger.debug("Hangup call failed with ISAPI method, with error {} fallback to SDK method", error_code)
                    doorbell.callsignal(5)
                    record_activity(doorbell, "Call signal 'hangUp' sent", level="info")
                except SDKError as sdk_err:
                    logger.error("Error while hanging up the call with SDK: {}", sdk_err)
                    record_activity(doorbell, f"Error: Call signal 'hangUp' rejected ({format_sdk_error(sdk_err)})", level="error")
            else:
                record_activity(doorbell, f"Error: Call signal 'hangUp' rejected ({format_sdk_error(err)})", level="error")

    def _answer_call_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received answer command for doorbell: {}", doorbell._config.name)

        url = "/ISAPI/VideoIntercom/callSignal?format=json"
        requestBody = {
            "CallSignal": {
                "cmdType": "answer"
            }
        }
        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            doorbell._call_isapi("PUT", url, json.dumps(requestBody))
            record_activity(doorbell, "Call signal 'answer' sent", level="info")
        except SDKError as err:
            # If error code is 23 on some indoor stations, ISAPI failed, fallback to SDK method
            logger.error("Error while answering call with ISAPI: {}", err)
            error_code = err.args[1] if len(err.args) > 1 else None
            if error_code == 23:
                try:
                    logger.debug("Answering call failed with ISAPI method, with error {} fallback to SDK method", error_code)
                    doorbell.callsignal(2)
                    record_activity(doorbell, "Call signal 'answer' sent", level="info")
                except SDKError as sdk_err:
                    logger.error("Error while answering call with SDK: {}", sdk_err)
                    record_activity(doorbell, f"Error: Call signal 'answer' rejected ({format_sdk_error(sdk_err)})", level="error")
            else:
                record_activity(doorbell, f"Error: Call signal 'answer' rejected ({format_sdk_error(err)})", level="error")
           
    def _caller_info_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        
        logger.info("Trying to get caller info for doorbell: {}", doorbell._config.name)
        url = "/ISAPI/VideoIntercom/callerInfo?format=json"
        requestBody = ""
        caller_info_button = cast(Button, self._sensors[doorbell]['caller_info'])
        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            response = doorbell._call_isapi("GET", url, requestBody)
            logger.info("Received caller info: {} and show it as an attribute" , response)
            parsed = json.loads(response)
            caller_info_button.set_attributes(parsed)
            record_activity(doorbell, f"Caller info: {summarize_payload(parsed)}", level="info", details=parsed)
        except SDKError as err:
            logger.error("Error while getting caller info with ISAPI: {}", err)
            attributes = {
                "CallerInfo": "Error while getting caller info with error code: " + str(err.args[1])
            }
            caller_info_button.set_attributes(attributes)
            record_activity(doorbell, f"Error: Caller info failed ({format_sdk_error(err)})", level="error")

    def _call_status_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        
        logger.info("Trying to get call status for doorbell: {}", doorbell._config.name)
        url = "/ISAPI/VideoIntercom/callStatus?format=json"
        requestBody = ""

        call_status_button = cast(Button, self._sensors[doorbell]['call_status'])

        # Get the MQTT handler instance from mqtt.py
        try:
            from mqtt import get_mqtt_handler
            mqtt_handler = get_mqtt_handler()
            if not mqtt_handler:
                logger.warning("MQTT handler not initialized yet")
                mqtt_handler = None
        except ImportError as e:
            logger.error("Could not import mqtt module: {}", e)
            mqtt_handler = None

        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            response = doorbell._call_isapi("GET", url, requestBody)
            logger.info("Received call status: {} and show it as an attribute", response)
            
            # Parse the JSON response
            data = json.loads(response)
            call_status_obj = data.get("CallStatus")
            
            if call_status_obj:
                # 1. Update button attributes with the full JSON
                call_status_button.set_attributes(data)
                
                # 2. Extract call state and update the call sensor from mqtt.py
                call_state = call_status_obj.get("status")
                if call_state:
                    if mqtt_handler and doorbell in mqtt_handler._sensors:
                        call_sensor = mqtt_handler._sensors[doorbell].get('call')
                        if call_sensor:
                            # Update the sensor state
                            call_sensor.set_state(call_state)
                            logger.info("Updated call sensor state to: {}", call_state)
                        else:
                            logger.debug("Call sensor not found in mqtt_handler._sensors")
                    else:
                        logger.debug("MQTT handler not available or doorbell not in sensors")
                else:
                    logger.warning("No call state found in response")
                record_activity(doorbell, f"Call status: {call_state or summarize_payload(data)}", level="info", details=data)
            else:
                logger.warning("No CallStatus object found in response")
                call_status_button.set_attributes(data)
                record_activity(doorbell, f"Call status: {summarize_payload(data)}", level="info", details=data)
            
        except SDKError as err:
            logger.error("Error while getting call status with ISAPI: {}", err)
            attributes = {
                "CallStatus": "Error while getting call status with error code: " + str(err.args[1])
            }
            call_status_button.set_attributes(attributes)
            record_activity(doorbell, f"Error: Call status failed ({format_sdk_error(err)})", level="error")
            
            # Also update the call sensor to error state if available
            if mqtt_handler and doorbell in mqtt_handler._sensors:
                call_sensor = mqtt_handler._sensors[doorbell].get('call')
                if call_sensor:
                    call_sensor.set_state("error")
                    call_sensor.set_attributes(attributes)
        except json.JSONDecodeError as e:
            logger.error("Invalid JSON response from doorbell: {}", e)
            attributes = {
                "CallStatus": f"Invalid JSON response: {str(e)}"
            }
            call_status_button.set_attributes(attributes)
            record_activity(doorbell, f"Error: Call status invalid JSON ({e})", level="error")
            
            if mqtt_handler and doorbell in mqtt_handler._sensors:
                call_sensor = mqtt_handler._sensors[doorbell].get('call')
                if call_sensor:
                    call_sensor.set_state("error")
                    call_sensor.set_attributes(attributes)

    def _take_snapshot_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received take snapshot command, doorbell: {}", doorbell._config.name)
        
        # Take snapshot and get file path
        snapshot_path = doorbell.take_snapshot()
        
        if snapshot_path and os.path.exists(snapshot_path):
            # Store the latest snapshot path
            self._last_snapshot_paths[doorbell] = snapshot_path
            
            # Publish the image to MQTT
            self._publish_snapshot_image(doorbell, snapshot_path)
        else:
            logger.warning("Snapshot failed or file not found for doorbell: {}", doorbell._config.name)
            record_activity(doorbell, "Warning: Snapshot failed", level="warning")

    def _publish_snapshot_image(self, doorbell: Doorbell, image_path: str):
        """Publish snapshot image to MQTT image entity"""
        try:
            with open(image_path, 'rb') as f:
                self.publish_image(doorbell, f.read())
        except Exception as e:
            logger.error("Failed to publish snapshot image: {}", e)
            record_activity(doorbell, f"Error: Failed to publish snapshot ({e})", level="error")

    def publish_image(self, doorbell: Doorbell, image_data: bytes):
        """Publish a JPEG to the Latest Snapshot image entity"""
        try:
            # Encode image to base64
            image_base64 = base64.b64encode(image_data).decode('utf-8')
            
            # Get the image entity
            image_entity = cast(Image, self._sensors[doorbell]['snapshot_image'])
            
            # Publish the image using set_payload (not set_image!)
            image_entity.set_payload(image_base64)
            
            logger.info("Published snapshot image for doorbell: {}", doorbell._config.name)
            size_kb = max(1, round(len(image_data) / 1024))
            record_activity(doorbell, f"Snapshot captured ({size_kb} KB)", level="info")
            
        except Exception as e:
            logger.error("Failed to publish snapshot image: {}", e)
            record_activity(doorbell, f"Error: Failed to publish snapshot ({e})", level="error")

    def _get_backlight_mode(self, doorbell: Doorbell) -> Optional[str]:
        url = "/ISAPI/VideoIntercom/SubModuleBacklight?format=json"
        try:
            response = doorbell._call_isapi("GET", url)
            data = json.loads(response) if response and response.strip() else {}
        except (SDKError, ValueError) as err:
            logger.debug("Unable to fetch initial backlight mode for {}: {}", doorbell._config.name, err)
            return None
        mode = data.get("backlightMode") or (data.get("SubModuleBacklight") or {}).get("backlightMode")
        return str(mode) if mode else None

    def _backlight_mode_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        
        # Decode the selected option from the MQTT message
        command = message.payload.decode("utf-8")
        logger.info("Received mode change to '{}' for doorbell: {}", command, doorbell._config.name)

        url = "/ISAPI/VideoIntercom/SubModuleBacklight?format=json"
        requestBody = {
            "backlightMode": command, 
            "customBacklightTime":{}
            }

        try:
            doorbell._call_isapi("PUT", url, json.dumps(requestBody))
            mode_select = self._sensors.get(doorbell, {}).get('backlight_mode')
            if mode_select is not None and command in ("on", "off", "auto"):
                mode_select.select_option(command)
        except SDKError as err:
            logger.error("Error while updating mode via ISAPI: {}", err)
            record_activity(doorbell, f"Error: Backlight mode failed ({format_sdk_error(err)})", level="error")

    def _motion_detection_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        payload = message.payload.decode("utf-8").strip().upper()
        if payload not in ("ON", "OFF"):
            logger.warning("Invalid motion detection payload '{}' for {}", payload, doorbell._config.name)
            return
        enabled = payload == "ON"
        logger.info("Setting motion detection to {} for doorbell: {}", payload, doorbell._config.name)
        try:
            doorbell.set_motion_detection(enabled)
            motion_switch = self._sensors.get(doorbell, {}).get('motion_detection')
            if motion_switch is not None:
                (cast(Switch, motion_switch).on if enabled else cast(Switch, motion_switch).off)()
        except (SDKError, ValueError) as err:
            logger.error("Error updating motion detection for {}: {}", doorbell._config.name, err)
            record_activity(doorbell, f"Error: Motion detection failed ({format_sdk_error(err)})", level="error")

    def _motion_sensitivity_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        raw = message.payload.decode("utf-8").strip()
        try:
            level = int(float(raw))
        except ValueError:
            logger.warning("Invalid motion sensitivity '{}' for {}", raw, doorbell._config.name)
            return
        logger.info("Setting motion sensitivity to {} for doorbell: {}", level, doorbell._config.name)
        try:
            doorbell.set_motion_sensitivity(level)
            slider = self._sensors.get(doorbell, {}).get('motion_sensitivity')
            if slider is not None:
                cast(Number, slider).set_value(level)
        except (SDKError, ValueError) as err:
            logger.error("Error updating motion sensitivity for {}: {}", doorbell._config.name, err)
            record_activity(doorbell, f"Error: Motion sensitivity failed ({format_sdk_error(err)})", level="error")


    def _at_home_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)

        logger.info("Received at home command for doorbell: {}", doorbell._config.name)

        url = "/ISAPI/VideoIntercom/scene/nowMode"
        requestBody = "<SceneNowMode><nowMode>atHome</nowMode></SceneNowMode>"
        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            doorbell._call_isapi("PUT", url, requestBody)
            scene_sensor = cast(Sensor, self._sensors[doorbell]['scene_sensor'])
            scene_sensor.set_state("atHome")
            record_activity(doorbell, "Scene set to atHome", level="info")
        except SDKError as err:
            logger.error("Error setting scene: {}", err)
            record_activity(doorbell, f"Error: Setting scene 'atHome' failed ({format_sdk_error(err)})", level="error")

    def _go_out_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received go out command for doorbell: {}", doorbell._config.name)

        url = "/ISAPI/VideoIntercom/scene/nowMode"
        requestBody = "<SceneNowMode><nowMode>goOut</nowMode></SceneNowMode>"
        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            doorbell._call_isapi("PUT", url, requestBody)
            scene_sensor = cast(Sensor, self._sensors[doorbell]['scene_sensor'])
            scene_sensor.set_state("goOut")
            record_activity(doorbell, "Scene set to goOut", level="info")
        except SDKError as err:
            logger.error("Error setting scene: {}", err)
            record_activity(doorbell, f"Error: Setting scene 'goOut' failed ({format_sdk_error(err)})", level="error")

    def _go_to_bed_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received go to bed command for doorbell: {}", doorbell._config.name)

        url = "/ISAPI/VideoIntercom/scene/nowMode"
        requestBody = "<SceneNowMode><nowMode>goToBed</nowMode></SceneNowMode>"
        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            doorbell._call_isapi("PUT", url, requestBody)
            scene_sensor = cast(Sensor, self._sensors[doorbell]['scene_sensor'])
            scene_sensor.set_state("goToBed")
            record_activity(doorbell, "Scene set to goToBed", level="info")
        except SDKError as err:
            logger.error("Error setting scene: {}", err)
            record_activity(doorbell, f"Error: Setting scene 'goToBed' failed ({format_sdk_error(err)})", level="error")

    def _custom_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received custom command for doorbell: {}", doorbell._config.name)

        url = "/ISAPI/VideoIntercom/scene/nowMode"
        requestBody = "<SceneNowMode><nowMode>custom</nowMode></SceneNowMode>"
        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            doorbell._call_isapi("PUT", url, requestBody)
            scene_sensor = cast(Sensor, self._sensors[doorbell]['scene_sensor'])
            scene_sensor.set_state("custom")
            record_activity(doorbell, "Scene set to custom", level="info")
        except SDKError as err:
            logger.error("Error setting scene: {}", err)
            record_activity(doorbell, f"Error: Setting scene 'custom' failed ({format_sdk_error(err)})", level="error")

    def _setupAlarm_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received setupAlarm command for doorbell: {}", doorbell._config.name)

        url = "/ISAPI/SecurityCP/AlarmControlByPhone"
        requestBody = "<AlarmControlByPhoneCfg><commandType>setupAlarm</commandType></AlarmControlByPhoneCfg>"
        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            doorbell._call_isapi("PUT", url, requestBody)
            alarm_sensor = cast(Sensor, self._sensors[doorbell]['alarm_sensor'])
            alarm_sensor.set_state("setupAlarm")
            record_activity(doorbell, "Alarm control set to setupAlarm", level="info")
        except SDKError as err:
            logger.error("Error setting scene: {}", err)
            record_activity(doorbell, f"Error: Alarm control 'setupAlarm' failed ({format_sdk_error(err)})", level="error")

    def _closeAlarm_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received closeAlarm command for doorbell: {}", doorbell._config.name)

        url = "/ISAPI/SecurityCP/AlarmControlByPhone"
        requestBody = "<AlarmControlByPhoneCfg><commandType>closeAlarm</commandType></AlarmControlByPhoneCfg>"
        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            doorbell._call_isapi("PUT", url, requestBody)
            alarm_sensor = cast(Sensor, self._sensors[doorbell]['alarm_sensor'])
            alarm_sensor.set_state("closeAlarm")
            record_activity(doorbell, "Alarm control set to closeAlarm", level="info")
        except SDKError as err:
            logger.error("Error setting scene: {}", err)
            record_activity(doorbell, f"Error: Alarm control 'closeAlarm' failed ({format_sdk_error(err)})", level="error")

    def _call_on_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received call on command for doorbell: {}", doorbell._config.name)
        try:
            doorbell.send_call_to_device(building=0,unit=0,floor=0,room=0, dev_index=0 )
            record_activity(doorbell, "Intercom call started", level="info")
        except SDKError as e:
            logger.error("Failed to call doorbell {}: {}", doorbell._config.name,e)
            record_activity(doorbell, f"Error: Intercom call failed ({format_sdk_error(e)})", level="error")
        except Exception as e:
            logger.error("Unexpected error calling the doorbell {}",doorbell._config.name)
            record_activity(doorbell, f"Error: Intercom call failed ({e})", level="error")
        
        '''
        try:
            sip_num = doorbell.get_intercom_sip_id()
            text_entity = cast(Text, self._sensors[doorbell].get('chime_label'))
            custom_text = getattr(doorbell, 'last_chime_text', "")
            if sip_num:
                logger.debug("Sending chime on command for doorbell: {} with sip_num: {} and chime text: {}", doorbell._config.name, sip_num, custom_text)
                doorbell.chime_on(sip_num, custom_text)
            else:
                logger.error("Could not retrieve SIP number, chime skipped.")

        except socket.error as e:
            logger.error("Network error while sending chime on command: {}", e)
        except Exception as e:
            logger.error("Unexpected error while executing chime on: {}", e)
        '''
    def _call_off_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received call off command for doorbell: {}", doorbell._config.name)
        
        try:
            doorbell.stop_voice_talk()
            time.sleep(1)  # Wait for a moment to ensure the call is stopped
            doorbell.stop_call_to_device()
            record_activity(doorbell, "Intercom call stopped", level="info")
        except SDKError as e:
            logger.error("Failed to stop the call doorbell {}: {}", doorbell._config.name,e)
            record_activity(doorbell, f"Error: Stop intercom call failed ({format_sdk_error(e)})", level="error")
        except Exception as e:
            logger.error("Unexpected error stopping call doorbell {}",doorbell._config.name)
            record_activity(doorbell, f"Error: Stop intercom call failed ({e})", level="error")

        '''
        try:
            sip_num = doorbell.get_intercom_sip_id()
            if sip_num:
                doorbell.chime_off(sip_num)
            else:
                logger.error("Could not retrieve SIP number, chime off command aborted.")
        except socket.error as e:
            logger.error("Network error while sending chime off command: {}", e)
        except Exception as e:
            logger.error("Unexpected error while executing chime off: {}", e)
        '''

    def _broadcast_on_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received broadcast on command for doorbell: {}", doorbell._config.name)

        try:
            audio_path = getattr(doorbell, "_custom_broadcast_audio_path", None)

            if not audio_path:
                audio_path = self._get_persistent_value(doorbell,"broadcast_audio_path")

            if audio_path:
                doorbell._custom_broadcast_audio_path = audio_path
                doorbell.start_voice_forwarding(audio_file_path=audio_path)
                record_activity(doorbell, f"Audio broadcast started ({audio_path})", level="info")
            else:
                logger.warning(
                    "No broadcast audio path configured for doorbell: {}. "
                    "Please set a broadcast_audio_path before using the broadcast command.",
                    doorbell._config.name,
                )
                record_activity(doorbell, "Warning: No broadcast audio path configured", level="warning")

        except SDKError as e:
            logger.error("Failed to broadcast to doorbell {}: {}", doorbell._config.name, e)
            record_activity(doorbell, f"Error: Audio broadcast failed ({format_sdk_error(e)})", level="error")

    def _broadcast_off_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received broadcast off command for doorbell: {}", doorbell._config.name)

        try:
            doorbell.stop_voice_talk()
            record_activity(doorbell, "Audio broadcast stopped", level="info")
        except SDKError as e:
            logger.error("Failed to stop the broadcast for doorbell {}: {}", doorbell._config.name,e)
            record_activity(doorbell, f"Error: Stop broadcast failed ({format_sdk_error(e)})", level="error")
        except Exception as e:
            logger.error("Unexpected error stopping broadcast for doorbell {}",doorbell._config.name)
            record_activity(doorbell, f"Error: Stop broadcast failed ({e})", level="error")

    def _broadcast_audio_path_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        text_string = message.payload.decode('utf-8')
        text_entity = cast(Text, self._sensors[doorbell]['broadcast_audio_path'])
        text_entity.set_text(text_string)
        doorbell._custom_broadcast_audio_path = text_string
        self._set_persistent_value(doorbell, "broadcast_audio_path", text_string)
        logger.info("Broadcast audio path updated for {}: {}", doorbell._config.name, text_string)


    def _volume_callback(self, tag: str, key: str):
        def callback(client, doorbell: Doorbell, message: MQTTMessage):
            doorbell = self._get_doorbell_from_args(doorbell, message)
            raw = message.payload.decode("utf-8").strip()
            try:
                level = int(float(raw))
            except ValueError:
                logger.warning("Invalid volume value '{}' for {}", raw, doorbell._config.name)
                return
            logger.info("Setting {} to {} for doorbell: {}", key, level, doorbell._config.name)
            try:
                if tag == "volume":
                    doorbell.set_audio_out_volume(volume=level)
                else:
                    doorbell.set_audio_out_volume(talk_volume=level)
                slider = self._sensors.get(doorbell, {}).get(key)
                if slider is not None:
                    cast(Number, slider).set_value(level)
            except SDKError as err:
                logger.error("Error setting {} for {}: {}", key, doorbell._config.name, err)
                record_activity(doorbell, f"Error: Setting {key} failed ({format_sdk_error(err)})", level="error")
        return callback

    def _isapi_input_callback(self, client, doorbell: Doorbell, message: MQTTMessage):
        doorbell = self._get_doorbell_from_args(doorbell, message)
        logger.info("Received input text for doorbell: {}", doorbell._config.name)

        text_string = message.payload.decode('utf-8')

        text_entity = cast(Text, self._sensors[doorbell]['isapi_text'])
        text_entity.set_text(text_string)
        
        # Decode the HTTP method, URL and request body by splitting the input string.
        # Split only twice, so the body keeps its whitespace (e.g. a name with spaces inside a JSON payload)
        try:
            http_method, url, *request_body = text_string.split(None, 2)
        except ValueError:
            logger.warning(
                "Invalid ISAPI input (expected format: METHOD URL [BODY]): {}",
                text_string if text_string.strip() else "<empty>",
            )
            record_activity(doorbell, "Warning: Invalid ISAPI input (expected METHOD URL [BODY])", level="warning")
            return

        # If the user has not provided a request body, default to an empty string
        if not request_body:
            request_body = [""]

        # Avoid crashing inside the callback, otherwise we lose the MQTT client
        try:
            # Use the first element if it exists, otherwise an empty string
            response = doorbell._call_isapi(http_method, url, request_body[0] if request_body else "")
            logged_response = redact_card_numbers(response) if doorbell._config.privacy_mode is True else response
            logger.info("ISAPI response from {} ({} {}): {}", doorbell._config.name, http_method, url, logged_response)
            attributes = {
                "request": text_string,
                "response": response
            }
            text_entity.set_attributes(attributes)
            compact = summarize_payload(logged_response, max_len=160)
            record_activity(doorbell, f"ISAPI {http_method} {url}: {compact or 'OK'}", level="info")
        except SDKError as err:
            logger.error("Error while invoking ISAPI endpoint: {}", err)
            record_activity(doorbell, f"Error: ISAPI {http_method} {url} failed ({format_sdk_error(err)})", level="error")
        except Exception as err:
            logger.error("Unexpected error while invoking ISAPI endpoint: {}", err)
            record_activity(doorbell, f"Error: ISAPI {http_method} {url} failed ({err})", level="error")

def get_mqtt_input():
    """Get the current MQTTInput instance"""
    global _current_instance
    return _current_instance


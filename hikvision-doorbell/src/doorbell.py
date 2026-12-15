from enum import IntEnum
import re
import unicodedata
import json
import os
import stat
import threading
import requests
from requests.auth import HTTPDigestAuth
from datetime import datetime
import time
from typing import Any, Callable, Optional
from loguru import logger
from config import AppConfig
from aiohikvision.sdk.alarm_frames import PortAlarm
from intercom import IntercomClient
from alarms import serial_identifier
from errors import DeviceError, ErrorNumber
import xml.etree.ElementTree as ET

class DeviceType(IntEnum):
    OUTDOOR = 603
    INDOOR = 602
    VillaVTO = 605
    # K1T502 = 884 (unsupported)
    K1T671MF = 896
    K1T341AM = 10503
    DSKIT6Q = 10509
    K1T341M = 10510
    K1T341BM = 10515
    K1T343 = 10533
    K1T673 = 10534
    K1T342 = 10538
    K1T6QT = 10541
    K1T341 = 10542
    K1T321 = 10549
    K1T670 = 10552
    K1T344 = 10579
    HD = 31
    AccessControlTerminal = 861

# The largest JPEG an indoor station takes in a notice
MAX_NOTICE_IMAGE_BYTES = 512 * 1024

# What the two codecs of a device are called by ffmpeg
FFMPEG_CODECS = {"G.711ulaw": "pcm_mulaw", "G.711alaw": "pcm_alaw"}

def sanitize_doorbell_name(doorbell_name: str) -> str:
    if not doorbell_name:
        return ""
    # Lowercase and normalize unicode
    name = doorbell_name.lower()
    name = unicodedata.normalize('NFD', name)
    # Strip everything except basic alphanumeric characters
    return "".join([c for c in name if c.isalnum()])

class Doorbell():
    """A doorbell device.

    This object manages a connection with the Hikvision door station.
    Call `authenticate` to login in the device, then `listen` to receive its events.

    Call `logout` when you want to stop receiving events.
    """
    _client: Optional[IntercomClient] = None
    '''The connection to the device; None only when the doorbell could not be created'''
    _id: int
    '''Used internally to distinguish between multiple doorbells'''
    _type: DeviceType
    serial_identifier: str
    '''The serial number as the MQTT identifiers have it. Populated after authenticate method is invoked'''
    _previouse_audio_out_volume: str
    '''Used to unmute the doorbell by changing the audio out volume from 0 to the previouse value '''

    def __init__(self, id: int, config: AppConfig.Doorbell):
        """
        Parameters:
            id: ID used internally to reference to this doorbell
        """
        logger.debug("Setting up doorbell: {}", config.name)
        self._config = config
        self._id = id
        self._previouse_audio_out_volume = "5"
        self._client = self._make_client(config.ip)

        '''
        # Add these for SIP chime functionality
        self.sip_call_id = f"doorbell_{id}_{datetime.now().strftime('%H%M%S')}"
        self.sip_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sip_sock.bind(("", 0)) # Bind to OS-assigned port
        '''
        
    def _make_client(self, ip: str) -> IntercomClient:
        """Return a connection to a device that has the account of this one"""
        return IntercomClient(ip, self._config.port or 8000, self._config.username, self._config.password,
                              redact_cards=bool(getattr(self._config, "privacy_mode", False)))

    def authenticate(self):
        '''Authenticate with the remote doorbell'''
        logger.debug("Logging into doorbell")
        identity = self._client.identity()
        if identity is None:
            raise RuntimeError(f"{self._config.name} did not say what device it is")
        self.serial_identifier = serial_identifier(identity.serial)

        try:
            self._type = DeviceType(identity.type_number)
        except KeyError:
            logger.warning("Unknown device type: {}", identity.type_number)

        logger.debug("Doorbell serial number: {}, device type: {}", self.serial_identifier, self._type.name)
        logger.info("Connected to doorbell: {} type: {}", self._config.name, self._type.name)

    def listen(self, on_alarm: Callable[[PortAlarm], None], on_connection: Callable[[bool], None]):
        """Receive events from the doorbell. authenticate() must be called first.

        See `IntercomClient.listen`: both are called in another thread.
        """
        logger.debug("Listening to the events of {}", self._config.name)
        self._client.listen(on_alarm, on_connection)

    def logout(self):
        """Stop the events and end the session on the device"""
        if self._client is not None:
            self._client.close()

    def unlock_com(self, com_id: int):

        url = "/ISAPI/SecurityCP/control/outputs/" + str(com_id) + "?format=json"
        requestBody = {
            "OutputsCtrl": {
                "switch": "open"
            }
        }
        self._call_isapi("PUT", url, json.dumps(requestBody))
        logger.info(" Com {} unlocked by ISAPI", com_id +1)

    def lock_com(self, com_id: int):

        url = "/ISAPI/SecurityCP/control/outputs/" + str(com_id) + "?format=json"
        requestBody = {
            "OutputsCtrl": {
                "switch": "close"
            }
        }
        self._call_isapi("PUT", url, json.dumps(requestBody))
        logger.info(" Com {} locked by ISAPI", com_id +1)

    def unlock_door(self, lock_id: int):
        if self._type is not DeviceType.INDOOR:
            # See #83
            try:
                self._client.open_door(lock_id)
            except DeviceError as err:
                logger.debug("Opening the door failed: {}, trying ISAPI", err)
                self._call_isapi("PUT", f"/ISAPI/AccessControl/RemoteControl/door/{lock_id+1}",
                                 "<RemoteControlDoor><cmd>open</cmd></RemoteControlDoor>")
        else:
                # ISAPI command for indoor
            url = "/ISAPI/AccessControl/RemoteControl/door/" + str(lock_id+1)
            requestBody = "<RemoteControlDoor><channelNo>1</channelNo><cmd>open</cmd><controlType>monitor</controlType></RemoteControlDoor>"

            logger.debug("Opening door {} of the indoor station via ISAPI", lock_id + 1)
            self._call_isapi("PUT", url, requestBody)

        logger.info(" Door {} unlocked", lock_id + 1)

    def get_outdoor_ip(self) -> Optional[str]:
        """Retrieve the IP address of the linked Main Door Station"""
        try:
            ip_address = self._client.linked_door_station()
        except DeviceError as err:
            logger.error("Failed to get intercom config. Error: {}", err)
            return None
        if ip_address is None:
            logger.warning("No related devices found for {}", self._config.name)
            return None
        logger.info("Found linked Door Station IP: {}", ip_address)
        return ip_address

    def take_snapshot(self):

        # --- ISAPI HTTP BLOCK START ---

        filename = None
        # 1. Determine the correct IP to target
        target_ip = self._config.ip
        if self._type == DeviceType.INDOOR:
            logger.debug("Indoor station: resolving outdoor IP for direct ISAPI...")
            target_ip = self.get_outdoor_ip()
            logger.debug("Resolved outdoor IP for direct ISAPI: {}", target_ip)
        
        if target_ip:
            # 2. Try both Main (1) and Sub (101) channels
            for channel in [1, 101]:
                try:
                    url = f"http://{target_ip}/ISAPI/Streaming/channels/{channel}/picture?snapShotImageType=JPEG&videoResolutionWidth=1280&videoResolutionHeight=720&imageQuality=best"
                    ## ISAPI/Streaming/channels/1/picture?snapShotImageType=JPEG&videoResolutionWidth=1280&videoResolutionHeight=7206&imageQuality=best
                    # snapShotImageType picture format, only support JPEG now
                    # videoResolutionWidth videoResolutionHeight picture resolution, if not use this parameter, by default it’s 704*576. Supported resolution 1280*720 704*576 704*480 352*288 352*240 176*144 176*120
                    # imageQuality support best better normal general
                    logger.debug("Attempting direct ISAPI: {}", url)
                    
                    response = requests.get(
                        url, 
                        auth=HTTPDigestAuth(self._config.username, self._config.password),
                        timeout=5
                    )

                    if response.status_code == 200 and len(response.content) > 100:
                        if response.content.startswith(b'\xff\xd8'):
                            filename = self._save_snapshot_result(response.content)
                            logger.info("Snapshot captured via HTTP ISAPI on channel {}", channel)
                            break
                    else:
                        # This catches 404, 401, etc., which are NOT exceptions
                        logger.error("ISAPI channel {} returned status: {} (Length: {})", 
                                     channel, response.status_code, len(response.content))

                except Exception as e:
                    logger.debug("HTTP ISAPI failed for channel {}: {}", channel, e)

        # If HTTP succeeded, we can skip the rest of the logic
        if filename:
            self._notify_snapshot_update(filename)
            return filename
        # --- ISAPI HTTP BLOCK END ---

        return self._take_snapshot_on_port_8000(target_ip)

    def _take_snapshot_on_port_8000(self, target_ip: Optional[str]) -> Optional[str]:
        """Take the snapshot through port 8000; `target_ip` is the station that has the camera"""
        if not target_ip:
            logger.error("Could not find linked outdoor IP for {}", self._config.name)
            return None
        is_linked_station = target_ip != self._config.ip
        camera = self._make_client(target_ip) if is_linked_station else self._client
        try:
            picture = camera.picture()
        except DeviceError as err:
            logger.error("Failed to take a snapshot of {}: {}", self._config.name, err)
            return None
        finally:
            if is_linked_station:
                camera.close()
        filename = self._save_snapshot_result(picture)
        if filename:
            self._notify_snapshot_update(filename)
        return filename

    def _notify_snapshot_update(self, filename: str):
        """Notify that a new snapshot was taken"""
        # You'll need a way to access the MQTTInput instance
        # One option is to store a reference to it in the Doorbell class
        if hasattr(self, '_mqtt_input_ref'):
            self._mqtt_input_ref.update_snapshot_image(self, filename)

    def _save_snapshot_result(self, image_data,):
        """Helper to save snapshot result"""
        try:
            # timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            folder_name = re.sub(r'\s+', '_', self._config.name.lower())
            base_path = "/media" if os.path.isdir("/media") else os.path.expanduser("~")
            output_dir = os.path.join(base_path, folder_name)
            os.makedirs(output_dir, exist_ok=True)
            filename = os.path.join(output_dir, f"snapshot.jpg")
            with open(filename, "wb") as f:
                f.write(image_data)
            logger.info(f"Snapshot saved: {filename}")
            return filename
            
        except Exception as e:
            logger.error(f"Failed to save snapshot: {e}")

    def callsignal(self, cmd_type: int):
        """ Send a signal about the call the device is in.
            command type: 0- Request call, 1- cancel call, 2- answer the call, 3- refuse the call, 4- called timeout, 5- end the call, 6- the device is busy, 7- the device is busy. 
        """
        self._client.send_call_signal(cmd_type)
        logger.info("Callsignal {} sent", cmd_type)

    def send_call_to_device(self,floor=1,room=1,building=1,unit=1,dev_index=0):

        logger.info("Sending call building={} unit={} floor={} room={}", building, unit, floor, room)
        self._client.ring(building=building, unit=unit, floor=floor, room=room, dev_index=dev_index)
        return True

    def stop_call_to_device(self):
        return self._client.stop_ring()

    def start_voice_forwarding(self, audio_file_path=None) -> bool:
        """Open the voice of the device, and play a file in the background when there is one"""
        try:
            codec = self._client.open_voice()
        except DeviceError as err:
            logger.error("The voice of {} did not open: {}", self._config.name, err)
            return False
        logger.info("Voice of {} open, codec {}", self._config.name, codec)
        if audio_file_path:
            threading.Thread(target=self._stream_audio_file, args=(audio_file_path, codec), daemon=True).start()
        return True

    def _stream_audio_file(self, file_path_or_url, codec="G.711ulaw"):
            import io, tempfile
            from pydub import AudioSegment

            target_path = file_path_or_url
            temp_file = None

            try:
                # 1. Handle HTTP/HTTPS URLs
                if file_path_or_url.startswith(("http://", "https://")):
                    logger.info("Downloading audio from URL: {}", file_path_or_url)
                    response = requests.get(file_path_or_url, timeout=15)
                    response.raise_for_status()
                    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".audio")
                    temp_file.write(response.content)
                    temp_file.close()
                    target_path = temp_file.name

                # 2. Handle Home Assistant / Local Paths (e.g., /config/... or /media/...)
                elif os.path.exists(file_path_or_url):
                    logger.info("Using local audio file path: {}", file_path_or_url)
                    target_path = file_path_or_url
                else:
                    logger.error(
                        "Cannot play broadcast audio. The configured audio file is missing or unreachable: {}. "
                        "Update the 'Broadcast Audio Path' entity with a valid file path.",
                        file_path_or_url,
                    )
                    self.stop_voice_talk()
                    return
                

                logger.info("Converting audio for Hikvision {}: {}", codec, target_path)

                audio = AudioSegment.from_file(target_path)
                audio = audio.set_frame_rate(8000).set_channels(1).set_sample_width(2)

                wav_buffer = io.BytesIO()
                audio.export(wav_buffer, format="wav", codec=FFMPEG_CODECS[codec], parameters=["-ar", "8000", "-ac", "1"])
                raw_data = wav_buffer.getvalue()[44:]

                logger.info("Audio converted: {} Hz, {} channel, {} bytes", 8000, 1, len(raw_data))

                self._play(raw_data)
            except Exception as e:
                # Whatever went wrong, the device must not be left with its voice open
                self.stop_voice_talk()
                logger.error(f"Exception during audio streaming: {e}")

            finally:
                if temp_file:
                    try:
                        os.unlink(temp_file.name)
                    except Exception:
                        pass

    def _play(self, sound: bytes):
        """Play sound through the open voice of the device, then close it"""
        try:
            time.sleep(0.5)
            self._client.play(sound)
            logger.info("Audio streaming completed")
            time.sleep(0.2)
        except DeviceError as err:
            logger.error("Audio streaming failed: {}", err)
        finally:
            self.stop_voice_talk()

    def stop_voice_talk(self):
        if self._client.close_voice():
            logger.info("Voice intercom stopped.")

    '''
    def _send_sip_packet(self, data: str):
        # Assumes target SIP server is listening on 5060 at the configured IP
        try:
            self.sip_sock.sendto(data.encode(), (self._config.ip, 5060))
        except Exception as e:
            logger.error("Failed to send SIP packet to {}: {}", self._config.ip, e)

    def chime_on(self, sip_number: str, label: str):
        """Sends the SIP INVITE to trigger the chime using the provided sip_number."""
        sdp = (
            "v=0\r\no=J12345678 0 0 IN IP4 0.0.0.0\r\ns=Talk session\r\n"
            "c=IN IP4 0.0.0.0\r\nt=0 0\r\n"
            "a=doorFloor:0\r\na=responseType:0\r\na=doorType:1\r\na=isSpecialType:0\r\n"
            "m=audio 9654 RTP/AVP 0 8 101\r\na=rtpmap:0 PCMU/8000\r\n"
            "a=rtpmap:8 PCMA/8000\r\na=rtpmap:101 telephone-event/8000\r\n"
            "a=sendrecv\r\n"
        )
        invite = (
            f"INVITE sip:{sip_number}@{self._config.ip}:5060 SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP {self._config.ip}:5060;rport;branch=z9hG4bK{self._id}\r\n"
            f"From: {label}<sip:10010100000@{self._config.ip}>;tag=123456\r\n"
            f"To: <sip:{sip_number}@{self._config.ip}:5060>\r\n"
            f"Call-ID: {self.sip_call_id}\r\n"
            "CSeq: 20 INVITE\r\n"
            "Content-Type: application/sdp\r\n"
            f"Content-Length: {len(sdp)}\r\n\r\n"
            f"{sdp}"
        )
        self._send_sip_packet(invite)

    def chime_off(self, sip_number: str):
        """Sends the SIP CANCEL to stop the chime using the provided sip_number."""
        cancel_packet = (
            f"CANCEL sip:{sip_number}@{self._config.ip}:5060 SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP {self._config.ip}:5060;rport;branch=z9hG4bK{self._id}\r\n"
            f"From: <sip:10010100000@{self._config.ip}>;tag=123456\r\n"
            f"To: <sip:{sip_number}@{self._config.ip}:5060>\r\n"
            f"Call-ID: {self.sip_call_id}\r\n"
            "CSeq: 20 CANCEL\r\n"
            "Content-Length: 0\r\n\r\n"
        )
        self._send_sip_packet(cancel_packet)
    '''
        
    def _load_notice_image(self, image: str) -> bytes:
        """Read the JPEG of a notice from a local path or an HTTP(S) URL"""
        if image.lower().startswith(("https://", "http://")):
            try:
                with requests.get(image, stream=True, timeout=(5, 10)) as response:
                    response.raise_for_status()
                    data = bytearray()
                    for chunk in response.iter_content(chunk_size=8192):
                        if len(data) + len(chunk) > MAX_NOTICE_IMAGE_BYTES:
                            raise ValueError("Notice JPEG exceeds 512 KiB")
                        data.extend(chunk)
                    data = bytes(data)
            except requests.RequestException:
                raise ValueError("Unable to fetch notice JPEG over HTTP(S)") from None
        else:
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(image, flags), "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("Notice JPEG must be a regular file")
                data = stream.read(MAX_NOTICE_IMAGE_BYTES + 1)
        if len(data) > MAX_NOTICE_IMAGE_BYTES or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
            raise ValueError("Notice image must be a JPEG of at most 512 KiB")
        return data

    def send_notice(self, text: str, image: str = ""):
        """Send custom text and one optional JPEG from a local path or HTTP(S) URL."""
        if self._type is not DeviceType.INDOOR:
            raise ValueError("Notices require an indoor station")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Notice text is required")
        title, separator, detail = text.partition("|")
        if separator:
            title, text = title.strip(), detail.strip()
        else:
            title = "Home Assistant"
        theme = title.encode("utf-8")
        if not theme or len(theme) > 63 or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in title):
            raise ValueError("Notice title must be 1-63 UTF-8 bytes without control characters")
        if not text.strip():
            raise ValueError("Notice body is required")
        body = text.encode("utf-8")
        if len(body) > 1023 or any(ord(c) < 32 and c not in "\n\t" or 127 <= ord(c) < 160 for c in text):
            raise ValueError("Notice text exceeds 1023 UTF-8 bytes or contains control characters")
        if not isinstance(image, str) or "\0" in image:
            raise ValueError("Notice JPEG path or URL is invalid")

        picture = self._load_notice_image(image) if image else None
        now = datetime.now()
        number = now.strftime("ha-%Y%m%d%H%M%S%f")
        self._client.notify(title, text, number=number, at=now, picture=picture)

    def reboot_device(self):
        # The device stops answering while it reboots, which is error code 10
        try:
            self._call_isapi("PUT", "/ISAPI/System/reboot")
        except DeviceError as err:
            error_code = err.args[1]
            if error_code != ErrorNumber.NO_ANSWER:
                # It is another kind of error, thrown it
                raise err

    def _call_isapi(self, http_method: str, url: str, requestBody: str = "") -> str:
        """Call the ISAPI endpoints of the device.
 
        Args:
            http_method: HTTP method to use (e.g. GET, POST, PUT)
            url: The URL to invoke. Must start with `/ISAPI`
            requestBody: optional request body
        Returns:
            str: The response message as a string
        """

        return self._client.call(http_method, url, requestBody)

    def get_num_outputs_indoor(self) -> int:
        """
        Get the number of output relays configured for the indoor station
        """

        def user_config() -> int:
            if self._config.output_relays is not None:
                logger.debug("Using the configured number of switches: {}", self._config.output_relays)
                return self._config.output_relays
            logger.debug("No manual config found to define output relays for indoor")
            raise RuntimeError("No user configuration specified")

        def isapi_door_capabilities() -> int:
            io_doors_xml = self._call_isapi("GET", "/ISAPI/AccessControl/RemoteControl/door/capabilities")
            try:
                root = ET.fromstring(io_doors_xml)
                door_number_element = root.find('{*}channelNo')
                if door_number_element is None or door_number_element.text is None:
                    # Print a string representation of the response XML
                    logger.debug("No door relays found for the indoor device")
                    raise RuntimeError(f'Unexpected XML response: {io_doors_xml}')
                logger.debug("We have found {} door relays for the indoor device", door_number_element.text)
                return int(door_number_element.text)
            except ET.ParseError:
                logger.debug("Error parsing: {}", io_doors_xml)
                raise RuntimeError("Error parsing: {}", io_doors_xml)

        # Define the list of available endpoints to try
        available_endpoints: list[Callable] = [user_config, isapi_door_capabilities]
        for endpoint in available_endpoints:
            # Invoke the endpoint, if it errors out try another one
            try:
                return endpoint()
            except RuntimeError:
                # This endpoint failed, try the next one
                pass

        # We have run out of available endpoints to call, dont ro a runtime error, just continue with 0 outputs
        logger.debug("Unable to get the number of doors on the indoor station, please configure the relays manually with this option in the config: output_relays, we will continue with 1 output relay as a fallback")
        return 1
        #raise RuntimeError("Unable to get the number of doors, please configure the relays manually with this option in the config: output_relays")

    def get_num_outputs(self) -> int:
        """
        Get the number of output relays configured for this doorbell.

        Use the following methods, and return the first one that succeeds:
        
        - Manual configuration by the user
        - The abilities of the device
        - /ISAPI/System/IO/outputs
        - /ISAPI/AccessControl/RemoteControl/door/capabilities

        """

        # Define various functions, each using a different method to gather this information
        def user_config() -> int:
            if self._config.output_relays is not None:
                logger.debug("Using the configured number of switches: {}", self._config.output_relays)
                return self._config.output_relays
            raise RuntimeError("No user configuration specified")

        def device_ability() -> int:
            outputs = self._client.count_outputs()
            if outputs is None:
                raise RuntimeError("The device does not say how many outputs it has")
            return outputs

        def isapi_io_outputs() -> int:
            io_outputs_xml = self._call_isapi("GET", "/ISAPI/System/IO/outputs")
            root = ET.fromstring(io_outputs_xml)
            if 'IOOutputPortList' not in root.tag or len(root) == 0:
                # XML does not contain the required tag
                raise RuntimeError(f'Unexpected XML response: {io_outputs_xml}')
            return len(root)

        def isapi_remote_control() -> int:
            door_capabilities_xml = self._call_isapi("GET", "/ISAPI/AccessControl/RemoteControl/door/capabilities")
            root = ET.fromstring(door_capabilities_xml)
            door_number_element = root.find('{*}doorNo')
            # Error out if we don't find attribute `max` inside the `doorNo` element
            if door_number_element is None or 'max' not in door_number_element.attrib:
                # Print a string representation of the response XML
                raise RuntimeError(f'Unexpected XML response: {door_capabilities_xml}')
            return int(door_number_element.attrib['max'])

        def isapi_device_info() -> int:
            electro_lock_xml = self._call_isapi("GET", "/ISAPI/System/deviceInfo")
            logger.debug("Response url for /ISAPI/System/deviceInfo: {}", electro_lock_xml)
            root = ET.fromstring(electro_lock_xml)
            electro_lock_xml_element = root.find('{*}electroLockNum')
            # Error out if we don't find `electroLockNum`
            if electro_lock_xml_element is None or electro_lock_xml_element.text is None:
                # Print a string representation of the response XML
                raise RuntimeError('Cannot find `electroLockNum` node in XML response')
            logger.debug("We have found {} electro locks for the outdoor device", electro_lock_xml_element.text)
            return int(electro_lock_xml_element.text)

        # Define the list of available endpoints to try
        available_endpoints: list[Callable] = [user_config, device_ability, isapi_io_outputs, isapi_remote_control, isapi_device_info]
        for endpoint in available_endpoints:
            # Invoke the endpoint, if it errors out try another one
            try:
                return endpoint()
            except RuntimeError:
                # This endpoint failed, try the next one
                pass
        # We have run out of available endpoints to call, dont ro a runtime error, just continue with 0 outputs
        logger.info("Unable to get the number of doors, please configure the relays manually with this option in the config: output_relays, we will continue with 1 output relay as a fallback")
        return 1
        #raise RuntimeError("Unable to get the number of doors, please configure the relays manually with this option in the config: output_relays")

    def get_num_coms_indoor(self) -> int:
        """
        Get the number of com relays configured for this doorbell.
        We can also use this method: POST /ISAPI/SecurityCP/status/outputStatus?format=json {"OutputCond":{"maxResults":2,"outputModuleNo":0,"searchID":"1","searchResultPosition":0}}

        """

        def isapi_device_info() -> int:
            io_coms_xml = self._call_isapi("GET", "/ISAPI/System/deviceInfo")
            root = ET.fromstring(io_coms_xml)
            com_number_element = root.find('{*}alarmOutNum')
            # Error out if we don't find attribute `max` inside the `doorNo` element
            if com_number_element is None or com_number_element.text is None:
                # Print a string representation of the response XML
                raise RuntimeError('Cannot find `alarmOutNum` node in XML response')
            logger.debug("We have found {} com ports for the indoor device", com_number_element.text)
            return int(com_number_element.text)

        # Define the list of available endpoints to try
        available_endpoints: list[Callable] = [isapi_device_info]
        for endpoint in available_endpoints:
            # Invoke the endpoint, if it errors out try another one
            try:
                return endpoint()
            except RuntimeError:
                # This endpoint failed, try the next one
                pass

        # We have run out of available endpoints to call
        logger.debug("Unable to get the number of coms for the indoor station")
        return 0
        #raise RuntimeError("Unable to get the number of coms")

    def get_device_info(self):
        """Retrieve device information (model, sw version, etc) using the ISAPI endpoint.
        Return the parsed XML document"""
        xml_string = self._call_isapi("GET", "/ISAPI/System/deviceInfo")
        return ET.fromstring(xml_string)

    def get_user_name(self, employee_no: str) -> Optional[str]:
        """Look up the name of the access control user with the given employee number.
        Return None if the device does not support it or the user is not found"""
        request_body = json.dumps({"UserInfoSearchCond": {
            "searchID": "1",
            "searchResultPosition": 0,
            "maxResults": 1,
            "EmployeeNoList": [{"employeeNo": employee_no}]}})
        try:
            response = self._call_isapi("POST", "/ISAPI/AccessControl/UserInfo/Search?format=json", request_body)
            users = json.loads(response)["UserInfoSearch"].get("UserInfo", [])
        except (DeviceError, ValueError, KeyError) as err:
            logger.debug("Unable to look up user {}: {}", employee_no, err)
            return None
        return users[0].get("name") if users else None

    def get_card_employee_no(self, card_no: str) -> Optional[str]:
        """Look up the employee number of the access control user the given card belongs to.
        Return None if the device does not support it or the card is not found"""
        request_body = json.dumps({"CardInfoSearchCond": {
            "searchID": "1",
            "searchResultPosition": 0,
            "maxResults": 1,
            "CardNoList": [{"cardNo": card_no}]}})
        try:
            response = self._call_isapi("POST", "/ISAPI/AccessControl/CardInfo/Search?format=json", request_body)
            cards = json.loads(response)["CardInfoSearch"].get("CardInfo", [])
        except (DeviceError, ValueError, KeyError) as err:
            if getattr(self._config, "privacy_mode", False):
                logger.debug("Unable to look up card: {}", err)
            else:
                logger.debug("Unable to look up card {}: {}", card_no, err)
            return None
        return cards[0].get("employeeNo") if cards else None

    def get_audio_out_settings(self):
        """Retrieve audio output seetings of channel 1 (volume of the output and talk volume) using the ISAPI endpoint.
        Return the parsed XML document"""
        xml_string = self._call_isapi("GET", "/ISAPI/System/Audio/AudioOut/channels/1")
        return ET.fromstring(xml_string)

    def get_audio_out_capabilities(self) -> Optional[dict[str, dict[str, int]]]:
        """Return min/max/current values for `volume` and `talkVolume` on channel 1, or None if unsupported."""
        root = None
        try:
            xml_string = self._call_isapi("GET", "/ISAPI/System/Audio/AudioOut/channels/1/capabilities")
            root = ET.fromstring(xml_string)
        except (DeviceError, ET.ParseError):
            try:
                root = self.get_audio_out_settings()
            except (DeviceError, ET.ParseError) as err:
                logger.debug("Audio output settings not available on {}: {}", self._config.name, err)
                return None

        result: dict[str, dict[str, int]] = {}
        for tag in ("volume", "talkVolume"):
            elem = root.find(f".//{{*}}{tag}")
            if elem is not None and elem.text and elem.text.strip().isdigit():
                min_val = int(elem.attrib["min"]) if elem.attrib.get("min", "").isdigit() else 0
                max_val = int(elem.attrib["max"]) if elem.attrib.get("max", "").isdigit() else 10
                result[tag] = {"value": int(elem.text.strip()), "min": min_val, "max": max_val}
        return result or None

    def set_audio_out_volume(self, volume: Optional[int] = None, talk_volume: Optional[int] = None) -> tuple[int, int]:
        """Update speaker output volume and/or talk volume via ISAPI, preserving the other value."""
        current_volume, current_talk = 7, 7
        try:
            current_settings = self.get_audio_out_settings()
            vol_el = current_settings.find('.//{*}volume')
            if vol_el is not None and vol_el.text and vol_el.text.strip().isdigit():
                current_volume = int(vol_el.text.strip())
            talk_el = current_settings.find('.//{*}talkVolume')
            if talk_el is not None and talk_el.text and talk_el.text.strip().isdigit():
                current_talk = int(talk_el.text.strip())
        except (DeviceError, ET.ParseError):
            pass

        new_volume = current_volume if volume is None else int(volume)
        new_talk = current_talk if talk_volume is None else int(talk_volume)
        url = "/ISAPI/System/Audio/AudioOut/channels/1"
        requestBody = (
            "<AudioOut><id>1</id><AudioOutVolumelist><AudioOutVlome>"
            "<type>audioOutput</type>"
            f"<volume>{new_volume}</volume><talkVolume>{new_talk}</talkVolume>"
            "</AudioOutVlome></AudioOutVolumelist></AudioOut>"
        )
        self._call_isapi("PUT", url, requestBody)
        return new_volume, new_talk

    def get_motion_detection_settings(self) -> Optional[dict[str, Any]]:
        """Return motion detection enabled state and sensitivity (with min/max) on channel 1, or None if unsupported."""
        url = "/ISAPI/System/Video/inputs/channels/1/motionDetection"
        try:
            xml_string = self._call_isapi("GET", url)
            root = ET.fromstring(xml_string)
        except (DeviceError, ET.ParseError) as err:
            logger.debug("Motion detection settings not available on {}: {}", self._config.name, err)
            return None
        enabled_el = root.find("{*}enabled")
        if enabled_el is None or not enabled_el.text:
            return None

        result: dict[str, Any] = {"enabled": enabled_el.text.strip().lower() == "true"}
        sens_el = root.find(".//{*}sensitivityLevel")
        if sens_el is not None and sens_el.text and sens_el.text.strip().isdigit():
            level = int(sens_el.text.strip())
            min_val, max_val = 0, (100 if level > 6 else 6)
            try:
                cap_xml = self._call_isapi("GET", f"{url}/capabilities")
                cap_root = ET.fromstring(cap_xml)
                cap_sens = cap_root.find(".//{*}sensitivityLevel")
                if cap_sens is not None:
                    if cap_sens.attrib.get("min", "").isdigit():
                        min_val = int(cap_sens.attrib["min"])
                    if cap_sens.attrib.get("max", "").isdigit():
                        max_val = int(cap_sens.attrib["max"])
            except (DeviceError, ET.ParseError):
                pass
            result["sensitivity"] = level
            result["sensitivity_min"] = min_val
            result["sensitivity_max"] = max_val
        return result

    def get_motion_detection(self) -> Optional[bool]:
        """Return whether motion detection is enabled on channel 1, or None if unsupported."""
        settings = self.get_motion_detection_settings()
        return settings["enabled"] if settings is not None else None

    def set_motion_detection(self, enabled: bool) -> bool:
        """Enable or disable motion detection on channel 1 while preserving sensitivity and regions."""
        url = "/ISAPI/System/Video/inputs/channels/1/motionDetection"
        xml_string = self._call_isapi("GET", url)
        value = "true" if enabled else "false"
        updated_xml, count = re.subn(
            r"(<enabled\b[^>]*>)(?:true|false)(</enabled>)",
            rf"\g<1>{value}\g<2>",
            xml_string,
            count=1,
            flags=re.IGNORECASE,
        )
        if count == 0:
            raise ValueError("Unable to find <enabled> tag in motionDetection XML")
        self._call_isapi("PUT", url, updated_xml)
        return enabled

    def set_motion_sensitivity(self, level: int) -> int:
        """Update motion detection sensitivityLevel on channel 1 while preserving enabled state and regions."""
        url = "/ISAPI/System/Video/inputs/channels/1/motionDetection"
        xml_string = self._call_isapi("GET", url)
        updated_xml, count = re.subn(
            r"(<sensitivityLevel\b[^>]*>)\d+(</sensitivityLevel>)",
            rf"\g<1>{int(level)}\g<2>",
            xml_string,
            count=1,
            flags=re.IGNORECASE,
        )
        if count == 0:
            raise ValueError("Unable to find <sensitivityLevel> tag in motionDetection XML")
        self._call_isapi("PUT", url, updated_xml)
        return int(level)

    def mute_audio_output(self):
        try:
            current_settings = self.get_audio_out_settings()
            currentTalkVolume = current_settings.find('.//{*}talkVolume')
            if currentTalkVolume is None or currentTalkVolume.text is None:
                talkVolume = "7"
                logger.debug("Current talk volume not found, using 7 as default")
            else:
                talkVolume = currentTalkVolume.text
                logger.debug("Current talk volume found: {}", talkVolume)

            currentVolume = current_settings.find('.//{*}volume')
            if currentVolume is None or currentVolume.text is None or currentVolume.text == "0":
                self._previouse_audio_out_volume = 7
                logger.debug("Current volume not found, using 7 as default")
            else:
                # remember current audio out volume for the unmute of the doorbell
                self._previouse_audio_out_volume = int(currentVolume.text)
                logger.debug("Current volume found: {}", self._previouse_audio_out_volume)

        except DeviceError:
            # Cannot get current audio out settings use default values
            talkVolume = "7"
            self._previouse_audio_out_volume = "7"

        url = "/ISAPI/System/Audio/AudioOut/channels/1"
        # mute audio out by changing the audio out volume to 0
        requestBody = """<AudioOut><id>1</id><AudioOutVolumelist><AudioOutVlome><type>audioOutput</type>
                         <volume>0</volume><talkVolume>{}</talkVolume>
                         </AudioOutVlome></AudioOutVolumelist></AudioOut>""".format(talkVolume)

        self._call_isapi("PUT", url, requestBody)

    def unmute_audio_output(self):
        try:
            current_settings = self.get_audio_out_settings()
            currentTalkVolume = current_settings.find('.//{*}talkVolume')
            if currentTalkVolume is None or currentTalkVolume.text is None:
                talkVolume = "7"
                logger.debug("Current talk volume not found, using 7 as default")
            else:
                talkVolume = currentTalkVolume.text
                logger.debug("Current talk volume found: {}", talkVolume)
        except DeviceError:
            # Cannot get current audio out settings use default values
            talkVolume = "7"

        url = "/ISAPI/System/Audio/AudioOut/channels/1"

        # unmute audio out by changing the audio out volume back to the previouse volume
        requestBody = """<AudioOut><id>1</id><AudioOutVolumelist><AudioOutVlome><type>audioOutput</type>
                         <volume>{}</volume><talkVolume>{}</talkVolume>
                         </AudioOutVlome></AudioOutVolumelist></AudioOut>""".format(self._previouse_audio_out_volume, talkVolume)

        self._call_isapi("PUT", url, requestBody)

    def get_call_status(self) -> int:
        """Get the current status of the call."""
        return self._client.call_status()

    def __del__(self):
        self.logout()


class Registry(dict[int, Doorbell]):

    def getFirstIndoor(self) -> Optional[Doorbell]:
        """Return the first indoor unit, if found in the registry"""
        for _, doorbell in self.items():
            if doorbell._type is DeviceType.INDOOR:
                return doorbell

    def getByName(self, name: str) -> Optional[Doorbell]:
        """Return the unit based on the input name, if found in the registry.
        The name is matched against the lowercase version with underscore instead of spaces"""
        for _, doorbell in self.items():
            # Lowercase the name, then substitute any whitespace with _
            sanitized_name = re.sub(r'\s', '_', doorbell._config.name.lower())
            if sanitized_name == name:
                return doorbell

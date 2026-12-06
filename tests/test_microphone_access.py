"""No system permission prompt, privacy setting or microphone is touched."""
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from microphone_access import (MicrophoneAccessRequired, check_mac_microphone_access,
                               request_microphone_access)
from windows_microphone import check


class MicrophoneAccessTests(unittest.TestCase):
    def test_native_permission_error_belongs_to_the_failed_operation(self):
        with self.assertRaisesRegex(MicrophoneAccessRequired, "activate microphone.*0x80070005"):
            check(-2147024891, "activate microphone", "Fixture input")
        for code in (0x88890004, 0x8889000A, 0x80070490):
            with self.subTest(code=code), self.assertRaises(ValueError) as raised:
                check(code - 2**32, "open microphone in shared mode", "Fixture input")
            self.assertNotIsInstance(raised.exception, MicrophoneAccessRequired)
        check(0, "open microphone in shared mode", "Fixture input")

    def test_windows_action_opens_only_the_microphone_privacy_page(self):
        with patch("microphone_access.sys.platform", "win32"), patch("microphone_access.os.startfile", create=True) as start:
            self.assertIn("Windows Settings", request_microphone_access())
            start.assert_called_once_with("ms-settings:privacy-microphone")

    def test_mac_permission_request_and_previously_denied_paths(self):
        device = Mock()
        av = SimpleNamespace(AVCaptureDevice=device, AVMediaTypeAudio="audio",
                             AVAuthorizationStatusNotDetermined=0, AVAuthorizationStatusRestricted=1,
                             AVAuthorizationStatusAuthorized=3)
        with patch.dict(sys.modules, {"AVFoundation": av}), patch("microphone_access.sys.platform", "darwin"), \
                patch("microphone_access.subprocess.run") as settings:
            device.authorizationStatusForMediaType_.return_value = 0
            with self.assertRaises(MicrophoneAccessRequired):
                check_mac_microphone_access()
            device.requestAccessForMediaType_completionHandler_.assert_not_called()
            self.assertIn("prompt", request_microphone_access())
            self.assertEqual(device.requestAccessForMediaType_completionHandler_.call_args.args[0], "audio")
            settings.assert_not_called()
            device.authorizationStatusForMediaType_.return_value = 2
            self.assertIn("System Settings", request_microphone_access())
            settings.assert_called_once()
            device.authorizationStatusForMediaType_.return_value = 1
            self.assertIn("restricted", request_microphone_access())
            device.authorizationStatusForMediaType_.return_value = 3
            check_mac_microphone_access()
            self.assertIn("allows", request_microphone_access())
            device.requestAccessForMediaType_completionHandler_.assert_called_once()

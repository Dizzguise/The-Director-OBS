"""Permission handling for the process that owns direct microphone capture."""
import os
import subprocess
import sys


class MicrophoneAccessRequired(PermissionError):
    pass


def windows_permission_help():
    return ("In Windows Settings > Microphone, check Microphone access and "
            "Let desktop apps access your microphone. If both are on, report the WASAPI step and error code.")


def check_mac_microphone_access():
    import AVFoundation as av
    status = av.AVCaptureDevice.authorizationStatusForMediaType_(av.AVMediaTypeAudio)
    if status == av.AVAuthorizationStatusNotDetermined:
        raise MicrophoneAccessRequired("Allow microphone access to use direct voice switching.")
    if status == av.AVAuthorizationStatusRestricted:
        raise MicrophoneAccessRequired("Microphone access is restricted by macOS policy.")
    if status != av.AVAuthorizationStatusAuthorized:
        raise MicrophoneAccessRequired("Allow microphone access in System Settings > Privacy & Security > Microphone.")


def request_microphone_access():
    """Only invoked by a user's click. Opening settings does not imply consent."""
    if sys.platform == "win32":
        os.startfile("ms-settings:privacy-microphone")
        return windows_permission_help()
    if sys.platform == "darwin":
        import AVFoundation as av
        device, audio = av.AVCaptureDevice, av.AVMediaTypeAudio
        status = device.authorizationStatusForMediaType_(audio)
        if status == av.AVAuthorizationStatusNotDetermined:
            device.requestAccessForMediaType_completionHandler_(audio, lambda granted: None)
            return "Choose whether to allow microphone access in the macOS prompt."
        if status == av.AVAuthorizationStatusAuthorized:
            return "macOS allows microphone access. The Director will retry the selected input."
        if status == av.AVAuthorizationStatusRestricted:
            return "Microphone access is restricted by macOS policy. Contact the administrator of this Mac."
        subprocess.run(["/usr/bin/open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"],
                       check=True, timeout=5)
        return "Allow microphone access in System Settings > Privacy & Security > Microphone."
    raise ValueError("This platform has no microphone permission action.")

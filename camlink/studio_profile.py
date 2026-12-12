"""Persist Studio preferences separately from system-managed Wi-Fi credentials."""

import importlib
import json
import os
import sys
import tempfile

from .util import data_dir

SERVICE = "OsmoCam Studio Wi-Fi"
FIELDS = ("mode", "network", "address", "interface", "camera_ip", "ssid",
          "rtmp_address", "resolution", "bitrate", "virtual_camera", "password_saved", "remember_password")


def system_vault():
    module, name = {
        "win32": ("Windows", "WinVaultKeyring"),
        "darwin": ("macOS", "Keyring"),
    }.get(sys.platform, ("SecretService", "Keyring"))
    return getattr(importlib.import_module(f"keyring.backends.{module}"), name)()


class StudioProfile:
    def __init__(self, path=None):
        self.path = path or data_dir() / "studio.json"

    def load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {key: data[key] for key in FIELDS if key in data} if isinstance(data, dict) else {}

    def save(self, data):
        settings = {key: data[key] for key in FIELDS if key in data}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False,
                                         dir=self.path.parent, prefix=".studio-") as file:
            name = file.name
            json.dump(settings, file, ensure_ascii=False, indent=2)
        try:
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def password(self, ssid):
        return system_vault().get_password(SERVICE, ssid)

    def store_password(self, ssid, password):
        vault = system_vault()
        if password is not None:
            vault.set_password(SERVICE, ssid, password)
        elif vault.get_password(SERVICE, ssid) is not None:
            vault.delete_password(SERVICE, ssid)

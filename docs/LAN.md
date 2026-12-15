# Experimental LAN mode

The PC can use Ethernet while the camera joins the router over Wi-Fi. Bluetooth is still required for pairing. Station mode is not yet hardware-validated on Action 4.

## Windows

Close DJI Mimo and other camera clients. Use a non-isolated WPA2 or WPA2/WPA3 network. Find or reserve the camera IPv4 address in your router DHCP settings. If necessary, use the router client list after an initial join attempt.

```powershell
.\osmocam.bat --network-mode lan --camera-ip 192.168.1.50 --ssid MyNetwork --no-vcam --seconds 60
```

Replace the example IP and SSID. The router password defaults to a hidden interactive prompt. For automation, set the process environment variable `OSMOCAM_WIFI_PASSWORD` or pass `--password`. Precedence is CLI, environment, then prompt. CLI passwords may appear in shell history and process listings; environment variables may be inherited by child processes. Clear the variable after use. Never commit real credentials. If the camera is already on the LAN, omit `--ssid`. When provisioning was requested, shutdown attempts to restore the camera's own access point over BLE; restoration is best effort. If it fails, reset the camera wireless connection using its settings.

Check the preview at http://127.0.0.1:8090/ and the frame/decode statistics. Remove `--no-vcam` to test the virtual camera. The CLI requires `--camera-ip` in LAN mode. In Studio on Windows, leave **Camera IP address** blank to try automatic discovery. Do not expose camera ports to the Internet.

Validation required: Windows without WLAN adapter, Action 4 station join, correct DHCP IP, video frames, virtual camera, shutdown and direct-mode regression.

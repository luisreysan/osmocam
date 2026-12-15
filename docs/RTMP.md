# Experimental Action 4 RTMP

This opt-in path uses the Action 4 binary livestream sequence reported by
[Osmosis](VIDEO_QUALITY_RESEARCH.md), FFmpeg as a single-publisher RTMP listener,
and PyAV for decoding. It does not need Mimo during normal operation or a PC
Wi-Fi adapter. It has not been validated with this fork on a physical camera.
Live View remains the default. RTMP currently requires an identified Action 4,
LAN mode, and the router SSID; the documented sequence sends the Wi-Fi join even
when the camera is already connected. On exit OsmoCam attempts to stop the
stream and restore the camera's own access point. If restoration fails, restore
it using the camera menu. The host's Wi-Fi settings are not touched in LAN mode.

## Windows setup and validation

1. Install OBS Studio and FFmpeg, and ensure `ffmpeg -version` works in
   PowerShell. Install a supported Python version as described in the
   [requirements](../README.md#requirements). The camera and PC must
   be on a mutually reachable LAN; 2.4 GHz is sufficient if it carries the
   selected bitrate. Note the camera's DHCP address and the PC's Ethernet IPv4
   address, for example using `ipconfig`. Use the actual addresses below.
2. Close Mimo and other clients. Run the existing automated checks:

   ```powershell
   .\osmocam.bat --help
   if ($LASTEXITCODE -eq 0) {
       & "$env:LOCALAPPDATA\osmo-pc\venv-cam\Scripts\python.exe" -m unittest discover -s tests -v
   }
   ```

3. On a trusted private network, allow inbound TCP 1935 on the **private**
   Windows firewall profile for FFmpeg. Do not configure router port forwarding.
   The listener binds only the selected private interface but has no RTMP
   authentication; other hosts able to reach it can publish to it. Remove the
   firewall rule when it is no longer needed. The browser preview is loopback-only.
4. Provision the router password for this PowerShell session, then run:

   ```powershell
   $env:OSMOCAM_WIFI_PASSWORD = Read-Host 'Router Wi-Fi password' -AsSecureString | ConvertFrom-SecureString -AsPlainText
   .\osmocam.bat --network-mode lan --camera-ip 192.168.1.50 --ssid 'YOUR-ROUTER-SSID' --stream-mode rtmp --rtmp-address 192.168.1.10 --resolution 1080p --bitrate 6000 --vcam-resolution 1080p --fps 30 --preview-quality 95
   Remove-Item Env:OSMOCAM_WIFI_PASSWORD
   ```

   Replace both example IP addresses and the SSID. Windows PowerShell 5.1 does
   not support `ConvertFrom-SecureString -AsPlainText`; on that version omit
   the first and last lines and OsmoCam prompts without echoing the password.
   Alternatively omit the environment variable and use that prompt in any
   PowerShell version. Avoid `--password` because process arguments may be visible.
5. Approve pairing on the camera if prompted. Read the log: requested camera
   settings are separate from the decoded dimensions, codec, pixel format,
   measured decoded rate and received video-packet bitrate. The receiver startup
   time includes Bluetooth pairing and configuration. RTMP has no measured
   capture-to-display latency in this implementation. The virtual camera reports
   its output dimensions and advertised `--fps`; it may scale the input, so its
   size is not evidence of native camera resolution. `--preview-quality` affects
   only JPEG browser preview, not Discord. Compare browser preview and OBS Virtual
   Camera in Discord, and select OBS Virtual Camera in Discord's video settings.
6. Stop with Ctrl+C. Confirm the listener has disappeared with
   `Get-NetTCPConnection -LocalPort 1935 -ErrorAction SilentlyContinue` and
   confirm the camera access point has returned. Repeat a start/stop cycle.
   To compare with the existing low-latency path, run the established LAN
   command without `--stream-mode rtmp` after the camera rejoins your LAN.

If startup fails, check FFmpeg, the address assigned to Ethernet, the private
firewall rule, router client isolation, the camera's Wi-Fi connection, and that
the port is unused. A timeout ends the session and attempts cleanup; RTMP does
not yet reconnect automatically. Try 720p at 6000 kbit/s if the network or
receiver cannot sustain the request. The source documents hardware experiments
at 6000 and 10000 kbit/s; other values are protocol-encodable but unverified.
The camera's codec and successful handling of these settings are not guaranteed.
The listener drops audio, has no source authentication, and is intended only for
a trusted LAN. Do not use the reported Live View packet-to-output time as an
end-to-end camera latency measurement.

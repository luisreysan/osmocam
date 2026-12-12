"""Identify a selected Osmo on the directly connected IPv4 LAN."""

import ipaddress
import json
import os
import socket
import subprocess
import time

from . import wifi
from .protocol import POKE_PORT

PRIVATE_LANS = tuple(ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def windows_neighbors(host):
    command = (
        f"$a=Get-NetIPAddress -AddressFamily IPv4 -IPAddress '{ipaddress.IPv4Address(host)}' "
        "-ErrorAction Stop | Select-Object -First 1; "
        "$n=@(Get-NetNeighbor -AddressFamily IPv4 -InterfaceIndex $a.InterfaceIndex "
        "| Select-Object IPAddress,LinkLayerAddress,@{n='State';e={$_.State.ToString()}}); "
        "@{prefix=$a.PrefixLength;neighbors=$n} | ConvertTo-Json -Compress -Depth 4"
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, text=True, timeout=6, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(result.stdout)


def matching_ip(neighbors, address, model_id, network, fresh):
    try:
        compact = address.replace(":", "").replace("-", "")
        if len(compact) != 12:
            return None
        bluetooth = int(compact, 16)
    except (AttributeError, ValueError):
        return None
    valid_macs = {bluetooth}
    # On the tested Action 4, Wi-Fi uses the preceding address in the same OUI.
    if model_id == 0x14 and bluetooth & 0xFFFFFF:
        valid_macs.add(bluetooth - 1)
    matches = set()
    for entry in neighbors:
        if entry.get("State") not in ({"Reachable", "Delay", "Probe"} if fresh else
                                      {"Reachable", "Stale", "Delay", "Probe", "Unreachable"}):
            continue
        try:
            ip = ipaddress.IPv4Address(entry["IPAddress"])
            mac = int(entry["LinkLayerAddress"].replace("-", "").replace(":", ""), 16)
        except (AttributeError, KeyError, ValueError):
            continue
        if mac in valid_macs and ip in network and ip not in {network.network_address, network.broadcast_address}:
            matches.add(ip)
    return str(matches.pop()) if len(matches) == 1 else None


def accepts_camera_connection(host, address):
    try:
        with socket.create_connection((address, POKE_PORT), timeout=0.8, source_address=(host, 0)):
            return True
    except OSError:
        return False


def find_camera(address, model_id, *, active=False, local_ip=""):
    """Read Windows LAN neighbors, refreshing a bounded subnet when requested."""
    if os.name != "nt" or not address:
        return None
    host = local_ip or wifi.local_ip_towards("192.0.2.1")
    try:
        if not host or not any(ipaddress.IPv4Address(host) in private for private in PRIVATE_LANS):
            return None
        snapshot = windows_neighbors(host)
        network = ipaddress.IPv4Network(f"{host}/{snapshot['prefix']}", strict=False)
        found = matching_ip(snapshot["neighbors"], address, model_id, network, active)
        if not active or (found and accepts_camera_connection(host, found)):
            return found

        # A local datagram provokes ARP even when the device has no UDP service there.
        # Limit the refresh to the host's /24 on larger networks.
        probe_network = network if network.prefixlen >= 24 else ipaddress.IPv4Network(f"{host}/24", strict=False)
        cached = matching_ip(snapshot["neighbors"], address, model_id, network, False)
        targets = {str(ip) for ip in probe_network.hosts()}
        if cached:
            targets.add(cached)
        targets.discard(host)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((host, 0))
            for target in targets:
                try:
                    sock.sendto(b"\x00", (target, 9))
                except OSError:
                    continue
        for _ in range(2):
            time.sleep(0.7)
            neighbors = windows_neighbors(host)["neighbors"]
            candidate = matching_ip(neighbors, address, model_id, network, False)
            if candidate and accepts_camera_connection(host, candidate):
                refreshed = windows_neighbors(host)["neighbors"]
                if matching_ip(refreshed, address, model_id, network, True) == candidate:
                    return candidate
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None
    return None

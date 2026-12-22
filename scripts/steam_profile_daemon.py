#!/usr/bin/env python3
"""
Master Steam Game RGB Profile Auto-Detection Daemon
- Monitors running processes every 1.5s for launched Steam games.
- Matches executables and AppIDs to JSON profiles in ~/.config/steam_rgb_profiles/.
- Applies ambient base colors across Wooting 60HE, Corsair RAM, and B550 Motherboard.
- Overlays functional keys (WASD, Interact, Flashlight/Torch, Sprint, Crouch, Tab, Space, Esc, Special).
- Smoothly transitions between game profiles and reverts to default.json (Pantone 7548 C #FFC600).
- Zero USB packet flooding: pushes static frames once upon reaching target color.
- Listens on UDP port 54321 for live in-game event triggers:
    • Tales of Fear: FLASHLIGHT_ON / FLASHLIGHT_OFF, CREATURE_ALERT, JUMPSCARE, OBJECTIVE_UPDATE
    • Static Dread: DOOR_KNOCK_HIT / RESOLVED, LIGHTNING_STRIKE, TORCH_ON / OFF, GENERATOR_FAILURE, etc.
    • Common: GAME_PAUSED, GAME_RESUMED, PLAYER_DEATH, PLAYER_SLEEP, SHIFT_START
"""

import glob
import json
import math
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import openrgb
from openrgb.utils import RGBColor

PROFILES_DIR = Path(os.path.expanduser("~/.config/steam_rgb_profiles"))
STATE_FILE = Path(os.path.expanduser("~/.config/OpenRGB/.current_profile"))
UDP_PORT = 54321
POLL_INTERVAL = 1.5

RUNNING = True

def sig_handler(signum, frame):
    global RUNNING
    RUNNING = False

signal.signal(signal.SIGTERM, sig_handler)
signal.signal(signal.SIGINT, sig_handler)

# Normalized coordinates for Wooting 60HE (67 LEDs) in key units (U)
KEY_COORDS_U = [
    (0.00, 0.0), (1.00, 0.0), (2.00, 0.0), (3.00, 0.0), (4.00, 0.0),
    (5.00, 0.0), (6.00, 0.0), (7.00, 0.0), (8.00, 0.0), (9.00, 0.0),
    (10.00, 0.0), (11.00, 0.0), (12.00, 0.0), (13.75, 0.0),
    (0.00, 1.0), (1.50, 1.0), (2.50, 1.0), (3.50, 1.0), (4.50, 1.0),
    (5.50, 1.0), (6.50, 1.0), (7.50, 1.0), (8.50, 1.0), (9.50, 1.0),
    (10.50, 1.0), (11.50, 1.0), (12.50, 1.0), (13.75, 1.0),
    (0.00, 2.0), (1.75, 2.0), (2.75, 2.0), (3.75, 2.0), (4.75, 2.0), # 32 = F key (Torch)
    (5.75, 2.0), (6.75, 2.0), (7.75, 2.0), (8.75, 2.0), (9.75, 2.0),
    (10.75, 2.0), (11.75, 2.0), (12.75, 2.0), (14.00, 2.0),
    (0.00, 3.0), (1.25, 3.0), (2.25, 3.0), (3.25, 3.0), (4.25, 3.0),
    (5.25, 3.0), (6.25, 3.0), (7.25, 3.0), (8.25, 3.0), (9.25, 3.0),
    (10.25, 3.0), (11.25, 3.0), (13.50, 3.0),
    (0.00, 4.0), (1.25, 4.0), (2.50, 4.0),
    (5.50, 4.0), (6.50, 4.0), (7.50, 4.0), (8.50, 4.0), (9.50, 4.0), # Spacebar 58-62
    (11.75, 4.0), (12.75, 4.0), (13.75, 4.0), (14.75, 4.0)
]

# Outer edge keys for perimeter pulse effects (Door Knock / Creature Alert)
OUTER_EDGE_KEYS = [i for i, (kx, ky) in enumerate(KEY_COORDS_U) if kx <= 0.05 or kx >= 13.4 or ky <= 0.05 or ky >= 3.95]
FUNCTION_ROW_KEYS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]

def hex_to_rgb(hex_str):
    if not hex_str:
        return RGBColor(0, 0, 0)
    hex_str = hex_str.lstrip("#")
    if len(hex_str) == 3:
        hex_str = "".join(c * 2 for c in hex_str)
    try:
        val = int(hex_str, 16)
        r = (val >> 16) & 0xFF
        g = (val >> 8) & 0xFF
        b = val & 0xFF
        return RGBColor(r, g, b)
    except Exception:
        return RGBColor(255, 198, 0)

def lerp_color(c1, c2, t):
    t = max(0.0, min(1.0, t))
    return RGBColor(
        int(c1.red + (c2.red - c1.red) * t),
        int(c1.green + (c2.green - c1.green) * t),
        int(c1.blue + (c2.blue - c1.blue) * t)
    )

def scale_color(c, factor):
    return RGBColor(
        max(0, min(255, int(c.red * factor))),
        max(0, min(255, int(c.green * factor))),
        max(0, min(255, int(c.blue * factor)))
    )

class SteamProfileDaemon:
    def __init__(self):
        self.lock = threading.Lock()
        self.wake_render = threading.Event()

        # Profiles
        self.profiles = {}
        self.default_profile = None
        self.load_profiles()

        # Detection state
        self.active_profile_name = "default.json"
        self.detected_game_name = "Desktop"
        self.manual_override = None

        # Live Dynamic Event state (UDP 54321)
        self.door_knock_intensity = 0.0
        self.door_knock_start_t = 0.0
        self.lightning_intensity = 0.0
        self.lightning_start_t = 0.0
        self.creature_alert_start_t = 0.0
        self.jumpscare_start_t = 0.0
        self.objective_pulse_start_t = 0.0
        self.torch_toggle = None  # None = profile default, True = white/boost, False = off/dim
        self.game_paused = False
        self.generator_tripped = False
        self.radio_transmitting = False
        self.player_dead = False
        self.death_strobe_frames = 0
        self.player_sleeping = False
        self.sleep_fade_start = 0.0

        # OpenRGB connection & device handles
        self.client = None
        self.wooting_dev = None
        self.ram_devs = []
        self.mb_dev = None

        # Render buffers
        self.current_kb = [RGBColor(255, 198, 0)] * 67
        self.current_ram = [[RGBColor(255, 198, 0)] * 10, [RGBColor(255, 198, 0)] * 10]
        self.current_mb = RGBColor(255, 198, 0)

        self.is_dirty = True
        self.last_wal_mtime = 0.0
        self.last_dtos_state = False
        self.screen_sync_colors = None

    def is_dtos_profile(self):
        """Return True ONLY when running in dtos-original or dtos-pywal (Qtile/Awesome, not Hyprland)."""
        try:
            if subprocess.run(["pgrep", "-x", "Hyprland"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                return False
            wm_running = (
                subprocess.run(["pgrep", "-x", "qtile"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0 or
                subprocess.run(["pgrep", "-x", "awesome"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
            )
            if not wm_running:
                return False
            qtile_cfg = os.path.realpath(os.path.expanduser("~/.config/qtile"))
            if any(p in qtile_cfg for p in ("dtos-original", "dtos-pywal", "dtos-wallust")):
                return True
            active_file = Path.home() / ".config/profiles/.active"
            if active_file.exists():
                act = active_file.read_text().strip().lower()
                if act in ("dtos-original", "dtos-pywal", "dtos-wallust"):
                    return True
        except Exception:
            pass
        return False

    def get_pywal_rgb(self):
        """Extract vibrant pywal accent color from ~/.cache/wal/colors.json for OpenRGB LEDs."""
        import colorsys
        wal_file = Path.home() / ".cache/wal/colors.json"
        if not wal_file.exists():
            return RGBColor(255, 198, 0)
        try:
            data = json.loads(wal_file.read_text())
            colors = data.get("colors", {})
            best_rgb = (255, 198, 0)
            best_score = -1.0
            for k in ("color1", "color2", "color3", "color4", "color5", "color6"):
                val = colors.get(k, "")
                if not val or not val.startswith("#") or len(val) < 7:
                    continue
                h = val.lstrip("#")
                r, g, b = [int(h[i:i+2], 16) / 255.0 for i in (0, 2, 4)]
                hue, s, v = colorsys.rgb_to_hsv(r, g, b)
                score = s * (0.4 + 0.6 * v)
                if score > best_score:
                    best_score = score
                    s_b = min(1.0, s * 1.65) if s > 0.08 else s
                    v_b = max(0.95, v)
                    rb, gb, bb = [int(x * 255) for x in colorsys.hsv_to_rgb(hue, s_b, v_b)]
                    best_rgb = (rb, gb, bb)
            return RGBColor(*best_rgb)
        except Exception:
            return RGBColor(255, 198, 0)

    def load_profiles(self):
        PROFILES_DIR.mkdir(parents=True, exist_ok=True)
        files = list(PROFILES_DIR.glob("*.json"))
        loaded = {}
        for p in files:
            try:
                with open(p, "r") as f:
                    data = json.load(f)
                    loaded[p.name] = data
            except Exception as ex:
                print(f"[SteamProfileDaemon] Error loading {p.name}: {ex}")
        
        self.profiles = loaded
        if "default.json" in loaded:
            self.default_profile = loaded["default.json"]
        else:
            self.default_profile = {
                "name": "Pantone 7548 C",
                "theme": "Pantone 7548 C (Solid Static Gold #FFC600)",
                "ambient": {
                    "keyboard": "#FFC600",
                    "ram_stick_0": "#FFC600",
                    "ram_stick_1": "#FFC600",
                    "motherboard": "#FFC600"
                },
                "key_overrides": {}
            }
        print(f"[SteamProfileDaemon] Loaded {len(self.profiles)} game profiles from {PROFILES_DIR}")

    def connect_openrgb(self):
        while RUNNING:
            try:
                self.client = openrgb.OpenRGBClient(name="SteamProfileDaemon", address="127.0.0.1", port=6742)
                self.ram_devs = []
                self.wooting_dev = None
                self.mb_dev = None

                for dev in self.client.devices:
                    name_lower = dev.name.lower()
                    type_lower = str(dev.type).lower()
                    if "wooting" in name_lower or "keyboard" in type_lower:
                        self.wooting_dev = dev
                    elif "corsair" in name_lower or "vengeance" in name_lower or "dram" in type_lower:
                        self.ram_devs.append(dev)
                    elif "motherboard" in type_lower or "b550" in name_lower:
                        self.mb_dev = dev
                        
                    # Force Direct mode for all devices to ensure real-time updates work
                    try:
                        dev.set_mode('Direct')
                    except Exception:
                        pass

                print(f"[SteamProfileDaemon] Connected to OpenRGB. Devices found:")
                print(f"  Keyboard: {self.wooting_dev.name if self.wooting_dev else 'None'}")
                print(f"  RAM Sticks: {[d.name for d in self.ram_devs]}")
                print(f"  Motherboard: {self.mb_dev.name if self.mb_dev else 'None'}")
                
                if not self.wooting_dev or not self.mb_dev:
                    print("[SteamProfileDaemon] Critical devices missing (Keyboard or Motherboard). Retrying in 5s...")
                    time.sleep(5)
                    continue

                self.is_dirty = True
                self.wake_render.set()
                return True
            except Exception as ex:
                print(f"[SteamProfileDaemon] OpenRGB connection retry in 2s: {ex}")
                time.sleep(2.0)
        return False

    def scan_running_game(self):
        """Scans /proc/*/cmdline and Hyprland active clients for running game processes."""
        if self.manual_override:
            return self.manual_override, self.profiles.get(self.manual_override, {}).get("name", "Manual Override")

        # 1. Scan /proc
        my_pid = str(os.getpid())
        running_cmdlines = []
        try:
            for pid in os.listdir("/proc"):
                if not pid.isdigit() or pid == my_pid:
                    continue
                try:
                    with open(f"/proc/{pid}/cmdline", "rb") as f:
                        cmd = f.read().replace(b"\0", b" ").lower()
                        if not cmd:
                            continue
                        if b"steam.sh" in cmd or b"ubuntu12_32" in cmd or b"steam_profile_daemon" in cmd:
                            continue
                        running_cmdlines.append(cmd)
                except (FileNotFoundError, PermissionError):
                    continue
        except Exception:
            pass

        # 2. Check Hyprland clients (class and title)
        window_classes = []
        try:
            res = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=0.3)
            if res.returncode == 0 and res.stdout.strip():
                clients = json.loads(res.stdout)
                for c in clients:
                    cls = c.get("class", "").lower()
                    in_cls = c.get("initialClass", "").lower()
                    title = c.get("title", "").lower()
                    window_classes.append(f"{cls} {in_cls} {title}".encode())
        except Exception:
            pass

        all_evidence = running_cmdlines + window_classes

        # Match profiles (excluding default.json)
        # PASS 1: Strict AppID Matching
        for fname, prof in self.profiles.items():
            if fname == "default.json":
                continue
            appid = str(prof.get("appid") or "").strip()
            if not appid:
                continue
            for ev in all_evidence:
                if f"steam_app_{appid}".encode() in ev or f"/{appid}/".encode() in ev:
                    return fname, prof.get("name", fname)
        
        # PASS 2: Fallback Executable Matching
        for fname, prof in self.profiles.items():
            if fname == "default.json":
                continue
            binaries = [b.lower().encode() for b in prof.get("binaries", [])]
            pnames = [p.lower().encode() for p in prof.get("process_names", [])]
            for ev in all_evidence:
                for b in binaries:
                    if b in ev:
                        return fname, prof.get("name", fname)
                for p in pnames:
                    if p in ev:
                        return fname, prof.get("name", fname)

        return "default.json", "Desktop"

    def process_scanner_thread(self):
        """Polls processes every 1.5s."""
        last_matched = None
        scan_counter = 0
        while RUNNING:
            try:
                # Periodic profile reload check every 10 cycles (15s)
                scan_counter += 1
                if scan_counter % 10 == 0:
                    self.load_profiles()

                matched_fname, game_name = self.scan_running_game()
                is_dtos = self.is_dtos_profile()
                wal_file = Path.home() / ".cache/wal/colors.json"
                wal_mtime = wal_file.stat().st_mtime if wal_file.exists() else 0.0

                if matched_fname == "default.json" and (is_dtos != self.last_dtos_state or (is_dtos and wal_mtime != self.last_wal_mtime)):
                    with self.lock:
                        self.last_dtos_state = is_dtos
                        self.last_wal_mtime = wal_mtime
                        self.is_dirty = True
                    self.wake_render.set()

                if matched_fname != last_matched:
                    with self.lock:
                        self.active_profile_name = matched_fname
                        self.detected_game_name = game_name
                        self.last_dtos_state = is_dtos
                        self.last_wal_mtime = wal_mtime
                        self.is_dirty = True
                    last_matched = matched_fname

                    if matched_fname == "default.json":
                        if is_dtos:
                            print("[SteamProfileDaemon] No Steam game detected (DTOS active) -> Syncing RGB with Pywal palette")
                        else:
                            print(f"[SteamProfileDaemon] No Steam game detected -> Reverting to 'default.json' ({self.default_profile.get('theme', 'Pantone 7548 C')})")
                        try:
                            STATE_FILE.write_text("pantone")
                        except Exception:
                            pass
                    elif ("poppy" in matched_fname.lower() or "static_dread" in matched_fname.lower()) and not self.manual_override:
                        print(f"[SteamProfileDaemon] Detected '{game_name}' -> Handing off to lighthouse-rgb.service for multi-state dynamic RGB...")
                        try:
                            STATE_FILE.write_text(matched_fname.replace(".json", ""))
                        except Exception:
                            pass
                        subprocess.Popen(["systemctl", "--user", "start", "lighthouse-rgb.service"])
                        time.sleep(1.0)
                        return
                    else:
                        print(f"[SteamProfileDaemon] Detected game: '{game_name}' -> Activating profile '{matched_fname}'")
                        try:
                            STATE_FILE.write_text(matched_fname.replace(".json", ""))
                        except Exception:
                            pass
                    self.wake_render.set()

            except Exception as e:
                print(f"[SteamProfileDaemon] Scanner error: {e}")

            time.sleep(POLL_INTERVAL)

    def udp_listener_thread(self):
        """UDP Port 54321 Listener for live in-game dynamic event triggers."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except AttributeError:
            pass

        try:
            sock.bind(("0.0.0.0", UDP_PORT))
            sock.settimeout(0.5)
            print(f"[SteamProfileDaemon] Live UDP listener active on 0.0.0.0:{UDP_PORT}")
        except Exception as ex:
            print(f"[SteamProfileDaemon] Could not bind UDP 54321 ({ex}). Dynamic triggers disabled.")
            return

        while RUNNING:
            try:
                data, addr = sock.recvfrom(2048)
                msg_str = data.decode("utf-8", errors="ignore").strip()
                if not msg_str:
                    continue

                with self.lock:
                    now = time.time()
                    if msg_str.startswith("{") and msg_str.endswith("}"):
                        try:
                            payload = json.loads(msg_str)
                            ev = str(payload.get("event", "")).upper()
                            if ev in ("DOOR_KNOCK_HIT", "KNOCK_HIT", "DOOR_KNOCK_IMPACT", "KNOCK_IMPACT", "DOOR_KNOCK_START"):
                                self.door_knock_intensity = 1.0
                                self.door_knock_start_t = now
                            elif ev in ("DOOR_KNOCK_RESOLVED", "KNOCK_RESOLVED", "DOOR_OPEN"):
                                self.door_knock_intensity = 0.0
                            elif ev in ("LIGHTNING_STRIKE", "LIGHTNING"):
                                self.lightning_intensity = 1.0
                                self.lightning_start_t = now
                            elif ev == "CREATURE_ALERT":
                                self.creature_alert_start_t = now
                            elif ev == "JUMPSCARE":
                                self.jumpscare_start_t = now
                            elif ev == "OBJECTIVE_UPDATE":
                                self.objective_pulse_start_t = now
                            elif ev == "FLASHLIGHT_ON":
                                self.torch_toggle = True
                            elif ev == "FLASHLIGHT_OFF":
                                self.torch_toggle = False
                            elif "torch" in payload:
                                self.torch_toggle = bool(payload["torch"])
                            elif ev in ("GAME_PAUSED", "PAUSE"):
                                self.game_paused = True
                            elif ev in ("GAME_RESUMED", "RESUME"):
                                self.game_paused = False
                            elif ev in ("GENERATOR_FAILURE", "GEN_TRIP"):
                                self.generator_tripped = True
                            elif ev in ("GENERATOR_RESTORED", "GEN_OK"):
                                self.generator_tripped = False
                            elif ev in ("PLAYER_DEATH", "DEATH"):
                                self.player_dead = True
                                self.death_strobe_frames = 2
                            elif ev in ("PLAYER_SLEEP", "SLEEP"):
                                self.player_sleeping = True
                                self.sleep_fade_start = now
                            elif ev in ("SHIFT_START", "WAKE_UP", "RESPAWN"):
                                self.player_dead = False
                                self.player_sleeping = False
                                self.death_strobe_frames = 0
                            elif "profile" in payload:
                                prof_target = str(payload["profile"]).strip()
                                if not prof_target.endswith(".json"):
                                    prof_target += ".json"
                                if prof_target in self.profiles:
                                    self.manual_override = prof_target
                        except Exception as e:
                            print(f"[SteamProfileDaemon] JSON parse error: {e}")
                    else:
                        cmd = msg_str.upper()
                        if cmd in ("DOOR_KNOCK_HIT", "KNOCK_HIT", "DOOR_KNOCK_IMPACT", "KNOCK_IMPACT", "DOOR_KNOCK_START"):
                            self.door_knock_intensity = 1.0
                            self.door_knock_start_t = now
                        elif cmd in ("DOOR_KNOCK_RESOLVED", "KNOCK_RESOLVED", "DOOR_OPEN"):
                            self.door_knock_intensity = 0.0
                        elif cmd in ("LIGHTNING_STRIKE", "LIGHTNING"):
                            self.lightning_intensity = 1.0
                            self.lightning_start_t = now
                        elif cmd in ("CREATURE_ALERT", "CREATURE_WARNING"):
                            self.creature_alert_start_t = now
                        elif cmd in ("JUMPSCARE", "JUMP_SCARE"):
                            self.jumpscare_start_t = now
                        elif cmd in ("OBJECTIVE_UPDATE", "OBJECTIVE", "NOTEBOOK_UPDATE"):
                            self.objective_pulse_start_t = now
                        elif cmd in ("FLASHLIGHT_ON", "TORCH_ON"):
                            self.torch_toggle = True
                        elif cmd in ("FLASHLIGHT_OFF", "TORCH_OFF"):
                            self.torch_toggle = False
                        elif cmd in ("GAME_PAUSED", "PAUSE"):
                            self.game_paused = True
                        elif cmd in ("GAME_RESUMED", "RESUME"):
                            self.game_paused = False
                        elif cmd in ("GENERATOR_FAILURE", "GEN_TRIP"):
                            self.generator_tripped = True
                        elif cmd in ("GENERATOR_RESTORED", "GEN_OK"):
                            self.generator_tripped = False
                        elif cmd in ("PLAYER_DEATH", "DEATH"):
                            self.player_dead = True
                            self.death_strobe_frames = 2
                        elif cmd in ("PLAYER_SLEEP", "SLEEP"):
                            self.player_sleeping = True
                            self.sleep_fade_start = now
                        elif cmd in ("SHIFT_START", "WAKE_UP", "RESPAWN"):
                            self.player_dead = False
                            self.player_sleeping = False
                            self.death_strobe_frames = 0
                        elif cmd.startswith("PROFILE:"):
                            pname = msg_str.split(":", 1)[1].strip()
                            if not pname.endswith(".json"):
                                pname += ".json"
                            if pname in self.profiles:
                                self.manual_override = pname
                                print(f"[SteamProfileDaemon] UDP Manual override -> {pname}")
                        elif cmd == "PROFILE_AUTO":
                            self.manual_override = None
                        elif cmd == "PING":
                            resp = json.dumps({
                                "pong": True,
                                "active_profile": self.active_profile_name,
                                "detected_game": self.detected_game_name
                            }).encode()
                            sock.sendto(resp, addr)

                    self.is_dirty = True
                self.wake_render.set()

            except socket.timeout:
                continue
            except Exception as ex:
                if RUNNING:
                    print(f"[SteamProfileDaemon] UDP error: {ex}")

        sock.close()

    def build_target_frame(self, cur_time):
        """Constructs target colors for Keyboard, RAM, and Motherboard based on active profile and dynamic layers."""
        with self.lock:
            prof_name = self.active_profile_name
            prof = self.profiles.get(prof_name, self.default_profile)

            door_knock_t = self.door_knock_start_t
            lightning_t = self.lightning_start_t
            creature_alert_t = self.creature_alert_start_t
            jumpscare_t = self.jumpscare_start_t
            objective_t = self.objective_pulse_start_t
            torch = self.torch_toggle
            paused = self.game_paused
            dead = self.player_dead
            strobe_cnt = self.death_strobe_frames
            sleeping = self.player_sleeping
            sleep_t = self.sleep_fade_start
            gen_tripped = self.generator_tripped

        num_keys = len(self.wooting_dev.leds) if self.wooting_dev else 67

        # 1. Base Ambient
        kb_grid = None
        if prof.get("screen_sync", False) and self.screen_sync_colors is not None:
            kb_grid, ram0_base, ram1_base, mb_base = self.screen_sync_colors
            kb_base = mb_base
        elif prof_name == "default.json" and self.last_dtos_state:
            wal_col = self.get_pywal_rgb()
            kb_base = wal_col
            ram0_base = wal_col
            ram1_base = wal_col
            mb_base = wal_col
        else:
            amb = prof.get("ambient", {})
            kb_base = hex_to_rgb(amb.get("keyboard", "#FFC600"))
            ram0_base = hex_to_rgb(amb.get("ram_stick_0", "#FFC600"))
            ram1_base = hex_to_rgb(amb.get("ram_stick_1", "#FFC600"))
            mb_base = hex_to_rgb(amb.get("motherboard", "#FFC600"))

        # Ambient Breathing (e.g. Tales of Fear 0.5Hz slow breathing)
        breathing = prof.get("breathing", {})
        ambient_scale = 1.0
        if breathing.get("enabled", False):
            freq = float(breathing.get("frequency", 0.5))
            depth = float(breathing.get("depth", 0.35))
            ambient_scale = (1.0 - depth) + depth * (0.5 + 0.5 * math.sin(cur_time * 2.0 * math.pi * freq))
        
        # Flashlight ON ambient boost: +15%
        if torch is True:
            ambient_scale += 0.15

        if ambient_scale != 1.0:
            kb_base = scale_color(kb_base, ambient_scale)
            ram0_base = scale_color(ram0_base, ambient_scale)
            ram1_base = scale_color(ram1_base, ambient_scale)
            mb_base = scale_color(mb_base, ambient_scale)

        target_kb = list(kb_grid[:num_keys]) if kb_grid and len(kb_grid) >= num_keys else [kb_base] * num_keys
        target_ram = [
            [ram0_base] * (len(self.ram_devs[0].leds) if len(self.ram_devs) > 0 else 10),
            [ram1_base] * (len(self.ram_devs[1].leds) if len(self.ram_devs) > 1 else 10)
        ]
        target_mb = mb_base

        # Dynamic profile atmospheric effects
        pname_low = prof_name.lower()

        # 1. MECCHA CHAMELEON: Smooth chromatic iridescent color wave
        if "chameleon" in pname_low:
            import colorsys
            hue_t = (cur_time * 0.15) % 1.0
            r0, g0, b0 = colorsys.hsv_to_rgb(hue_t, 0.90, 0.95)
            r1, g1, b1 = colorsys.hsv_to_rgb((hue_t + 0.33) % 1.0, 0.90, 0.95)
            rmb, gmb, bmb = colorsys.hsv_to_rgb((hue_t + 0.66) % 1.0, 0.90, 0.95)
            c_morph_0 = RGBColor(int(r0 * 255), int(g0 * 255), int(b0 * 255))
            c_morph_1 = RGBColor(int(r1 * 255), int(g1 * 255), int(b1 * 255))
            c_mb = RGBColor(int(rmb * 255), int(gmb * 255), int(bmb * 255))
            if len(target_ram) > 0:
                target_ram[0] = [c_morph_0] * len(target_ram[0])
            if len(target_ram) > 1:
                target_ram[1] = [c_morph_1] * len(target_ram[1])
            target_mb = c_mb

        # 1.5 Police Chief Simulator: RAM and Motherboard Alternate Red/Blue (Roof Lightbar & Grille)
        if "police" in pname_low or "dispatch" in pname_low:
            roof_t = (cur_time * 2.0) % 2.0
            if roof_t < 1.0:
                ram_c0 = RGBColor(255, 0, 0)
                ram_c1 = RGBColor(0, 0, 0)
                target_mb = RGBColor(255, 0, 0)
            else:
                ram_c0 = RGBColor(0, 0, 0)
                ram_c1 = RGBColor(0, 0, 255)
                target_mb = RGBColor(0, 0, 255)
            
            if len(target_ram) > 0:
                target_ram[0] = [ram_c0] * len(target_ram[0])
            if len(target_ram) > 1:
                target_ram[1] = [ram_c1] * len(target_ram[1])

        # 2. Flashing Dark / Detective Rainy Night: Periodic atmospheric lightning
        if "lightning" in pname_low or "flashing_dark" in pname_low or "rainy_night" in pname_low:
            if not hasattr(self, "_next_storm_bolt"):
                self._next_storm_bolt = cur_time + 3.0
            if cur_time >= self._next_storm_bolt:
                self.lightning_start_t = cur_time
                self.lightning_intensity = 1.0
                self._next_storm_bolt = cur_time + random.uniform(2.8, 5.5)

        # 3. Cyberpunk 2077: Sandevistan supercharge surge across the spacebar
        if "cyberpunk" in pname_low:
            sande_t = (cur_time * 1.2) % 2.0
            if sande_t < 1.0:
                pos = sande_t * 5.0
                c_sande = RGBColor(0, 240, 255) # Kiroshi Cyan
                for s_i, sp_idx in enumerate([58, 59, 60, 61, 62]):
                    if sp_idx < num_keys:
                        dist = abs(s_i - pos)
                        if dist < 1.5:
                            s = max(0.0, 1.0 - (dist / 1.5))
                            target_kb[sp_idx] = lerp_color(target_kb[sp_idx], c_sande, s * 0.9)

        # 4. Police Chief Simulator: Sweeping Patrol Lightbar on Spacebar
        if "police" in pname_low or "dispatch" in pname_low:
            patrol_t = (cur_time * 2.0) % 2.0
            pos = patrol_t * 5.0 if patrol_t < 1.0 else 5.0 - ((patrol_t - 1.0) * 5.0)
            c_red = RGBColor(255, 0, 0)
            c_blue = RGBColor(0, 0, 255)
            for s_i, sp_idx in enumerate([58, 59, 60, 61, 62]):
                if sp_idx < num_keys:
                    dist = abs(s_i - pos)
                    if dist < 1.5:
                        s = max(0.0, 1.0 - (dist / 1.5))
                        col = c_red if s_i < 2.5 else c_blue
                        target_kb[sp_idx] = lerp_color(target_kb[sp_idx], col, s * 0.9)

        # 2. Key Overrides Layer (skipped in screen_sync mode for seamless full-keyboard Ambilight)
        overrides = {} if prof.get("screen_sync", False) else prof.get("key_overrides", {})
        if "wasd" in overrides:
            c = hex_to_rgb(overrides["wasd"])
            for idx in [16, 29, 30, 31]:
                if idx < num_keys: target_kb[idx] = c
        if "interact" in overrides:
            idx = 17
            if idx < num_keys: target_kb[idx] = hex_to_rgb(overrides["interact"])
        if "flashlight" in overrides:
            idx = 32
            if idx < num_keys:
                if torch is True:
                    target_kb[idx] = RGBColor(255, 255, 255) # #FFFFFF
                elif torch is False:
                    target_kb[idx] = RGBColor(0x25, 0x25, 0x28) # FLASHLIGHT_OFF dim #252528
                else:
                    target_kb[idx] = hex_to_rgb(overrides["flashlight"])
        if "sprint" in overrides:
            idx = 42
            if idx < num_keys: target_kb[idx] = hex_to_rgb(overrides["sprint"])
        if "crouch" in overrides:
            c = hex_to_rgb(overrides["crouch"])
            for idx in [46, 55]:
                if idx < num_keys: target_kb[idx] = c
        if "tab" in overrides:
            idx = 14
            if idx < num_keys: target_kb[idx] = hex_to_rgb(overrides["tab"])
        if "space" in overrides:
            c = hex_to_rgb(overrides["space"])
            for idx in [58, 59, 60, 61, 62]:
                if idx < num_keys: target_kb[idx] = c
        if "esc" in overrides:
            idx = 0
            if idx < num_keys: target_kb[idx] = hex_to_rgb(overrides["esc"])

        # Special custom key bindings (e.g. Q=15, R=18, Enter=41)
        for k_idx_str, col_hex in overrides.get("special", {}).items():
            try:
                idx = int(k_idx_str)
                if idx < num_keys:
                    target_kb[idx] = hex_to_rgb(col_hex)
            except Exception:
                pass

        # 3. Dynamic Events
        # A. Generator Trip (breathing red pulse across keyboard and case)
        if gen_tripped:
            pulse = 0.3 + 0.7 * (0.5 + 0.5 * math.sin(cur_time * 3.0))
            red_pulse = RGBColor(int(139 * pulse), 0, 0)
            target_kb = [lerp_color(k, red_pulse, 0.7) for k in target_kb]
            target_mb = red_pulse
            target_ram = [[red_pulse] * len(r) for r in target_ram]

        # B. Door Knock Alert: Outer perimeter flash Amber (#FF8C00) with ~150ms sharp decay
        knock_elapsed = cur_time - door_knock_t
        if knock_elapsed < 0.250:
            knock_intensity = max(0.0, 1.0 - (knock_elapsed / 0.150))
            col_amber = RGBColor(255, 140, 0)
            for idx in OUTER_EDGE_KEYS:
                if idx < num_keys:
                    target_kb[idx] = lerp_color(target_kb[idx], col_amber, knock_intensity)

        # C. Creature Alert: Perimeter pulse to Purple (#9900FF) with 300ms decay
        creature_elapsed = cur_time - creature_alert_t
        if creature_elapsed < 0.300:
            c_int = max(0.0, 1.0 - (creature_elapsed / 0.300))
            col_creature = RGBColor(0x99, 0x00, 0xFF)
            for idx in OUTER_EDGE_KEYS:
                if idx < num_keys:
                    target_kb[idx] = lerp_color(target_kb[idx], col_creature, c_int)

        # D. Objective Update: Tab key pulse (#00D2D3)
        obj_elapsed = cur_time - objective_t
        if obj_elapsed < 0.500:
            obj_intensity = 0.5 + 0.5 * math.sin(obj_elapsed * math.pi * 4.0)
            col_tab = RGBColor(0x00, 0xD2, 0xD3)
            if 14 < num_keys:
                target_kb[14] = lerp_color(target_kb[14], col_tab, obj_intensity)

        # E. Lightning Strike: Blazing white strike across keyboard & RAM, decaying over 200ms
        lightning_elapsed = cur_time - lightning_t
        if lightning_elapsed < 0.300:
            l_int = max(0.0, 1.0 - (lightning_elapsed / 0.200))
            white = RGBColor(255, 255, 255)
            target_kb = [lerp_color(k, white, l_int) for k in target_kb]
            target_ram = [[lerp_color(c, white, l_int) for c in r] for r in target_ram]
            target_mb = lerp_color(target_mb, white, l_int)

        # F. Jumpscare: Full-board strobe (#FFFFFF -> #DC282D -> decay 1.0s)
        jump_elapsed = cur_time - jumpscare_t
        if jump_elapsed < 1.0:
            if jump_elapsed < 0.08:
                j_col = RGBColor(255, 255, 255)
            elif jump_elapsed < 0.20:
                j_col = RGBColor(220, 40, 45) # #DC282D
            else:
                decay = max(0.0, 1.0 - ((jump_elapsed - 0.20) / 0.80))
                j_col = scale_color(RGBColor(220, 40, 45), decay)
            
            blend_fac = max(0.0, min(1.0, 1.0 - jump_elapsed))
            target_kb = [lerp_color(k, j_col, blend_fac) for k in target_kb]
            target_ram = [[lerp_color(c, j_col, blend_fac) for c in r] for r in target_ram]
            target_mb = lerp_color(target_mb, j_col, blend_fac)

        # G. Game Pause: Dims keyboard to Nautical Slate (#0A1218), functional keys to 20%, Esc slow red pulse
        if paused:
            slate = RGBColor(10, 18, 24)
            paused_kb = [slate] * num_keys
            for idx in [14, 16, 17, 29, 30, 31, 32, 42, 46, 55, 58, 59, 60, 61, 62]:
                if idx < num_keys:
                    paused_kb[idx] = scale_color(target_kb[idx], 0.20)
            esc_pulse = 0.25 + 0.75 * (0.5 + 0.5 * math.sin(cur_time * 2.2))
            paused_kb[0] = scale_color(RGBColor(220, 40, 45), esc_pulse)
            target_kb = paused_kb
            target_ram = [[slate] * len(r) for r in target_ram]
            target_mb = slate

        # H. Player Sleep: Smooth 1.5s fade to black
        if sleeping:
            sleep_elapsed = cur_time - sleep_t
            sleep_prog = min(1.0, sleep_elapsed / 1.5)
            black = RGBColor(0, 0, 0)
            target_kb = [lerp_color(k, black, sleep_prog) for k in target_kb]
            target_ram = [[lerp_color(c, black, sleep_prog) for c in r] for r in target_ram]
            target_mb = lerp_color(target_mb, black, sleep_prog)

        # I. Player Death: Violent 2-frame strobe then black
        if dead:
            if strobe_cnt > 0:
                strobe_col = RGBColor(255, 0, 0) if (strobe_cnt % 2 == 0) else RGBColor(255, 255, 255)
                with self.lock:
                    self.death_strobe_frames = max(0, self.death_strobe_frames - 1)
                target_kb = [strobe_col] * num_keys
                target_ram = [[strobe_col] * len(r) for r in target_ram]
                target_mb = strobe_col
            else:
                black = RGBColor(0, 0, 0)
                target_kb = [black] * num_keys
                target_ram = [[black] * len(r) for r in target_ram]
                target_mb = black

        return target_kb, target_ram, target_mb

    def render_thread(self):
        """Dedicated thread interfacing with OpenRGB SDK at ~30 FPS during dynamic events or smooth crossfade."""
        while RUNNING:
            if not self.client:
                time.sleep(0.5)
                continue

            cur_t = time.time()
            target_kb, target_ram, target_mb = self.build_target_frame(cur_t)

            # Check dynamic animation requirements
            # Check dynamic animation requirements
            with self.lock:
                prof_obj = self.profiles.get(self.active_profile_name, {})
                prof_breathing = prof_obj.get("breathing", {}).get("enabled", False)
                prof_screen_sync = prof_obj.get("screen_sync", False)
                pname_low = self.active_profile_name.lower()
                is_dynamic_game = (
                    prof_breathing or
                    prof_screen_sync or
                    "chameleon" in pname_low or
                    "lightning" in pname_low or
                    "flashing_dark" in pname_low or
                    "rainy_night" in pname_low or
                    "cyberpunk" in pname_low
                )
                has_active_anim = (
                    is_dynamic_game or
                    (cur_t - self.door_knock_start_t < 0.250) or
                    (cur_t - self.lightning_start_t < 0.300) or
                    (cur_t - self.creature_alert_start_t < 0.300) or
                    (cur_t - self.jumpscare_start_t < 1.0) or
                    (cur_t - self.objective_pulse_start_t < 0.500) or
                    self.game_paused or
                    self.generator_tripped or
                    self.player_dead or
                    (self.player_sleeping and (cur_t - self.sleep_fade_start < 1.6))
                )

            # Smooth Crossfade Interpolation
            blend_rate = 0.40 if has_active_anim else 0.25

            # Interpolate Keyboard
            num_keys = len(target_kb)
            if len(self.current_kb) != num_keys:
                self.current_kb = list(target_kb)

            kb_diff = 0
            for i in range(num_keys):
                old = self.current_kb[i]
                tgt = target_kb[i]
                diff = abs(old.red - tgt.red) + abs(old.green - tgt.green) + abs(old.blue - tgt.blue)
                kb_diff += diff
                if diff > 1:
                    self.current_kb[i] = lerp_color(old, tgt, blend_rate)
                else:
                    self.current_kb[i] = tgt

            # Interpolate RAM
            ram_diff = 0
            for s_idx, r_tgt in enumerate(target_ram):
                if s_idx >= len(self.current_ram):
                    self.current_ram.append(list(r_tgt))
                for i in range(len(r_tgt)):
                    if i < len(self.current_ram[s_idx]):
                        old = self.current_ram[s_idx][i]
                        tgt = r_tgt[i]
                        diff = abs(old.red - tgt.red) + abs(old.green - tgt.green) + abs(old.blue - tgt.blue)
                        ram_diff += diff
                        if diff > 1:
                            self.current_ram[s_idx][i] = lerp_color(old, tgt, blend_rate)
                        else:
                            self.current_ram[s_idx][i] = tgt

            # Interpolate MB
            mb_diff = abs(self.current_mb.red - target_mb.red) + abs(self.current_mb.green - target_mb.green) + abs(self.current_mb.blue - target_mb.blue)
            if mb_diff > 1:
                self.current_mb = lerp_color(self.current_mb, target_mb, blend_rate)
            else:
                self.current_mb = target_mb

            # Push to OpenRGB devices
            needs_push = (kb_diff > 1 or ram_diff > 1 or mb_diff > 1 or has_active_anim or self.is_dirty)

            if needs_push:
                try:
                    if self.wooting_dev:
                        self.wooting_dev.set_colors(self.current_kb)
                    for r_idx, rdev in enumerate(self.ram_devs):
                        if r_idx < len(self.current_ram):
                            rdev.set_colors(self.current_ram[r_idx])
                    if self.mb_dev:
                        self.mb_dev.set_color(self.current_mb)
                except Exception as ex:
                    print(f"[SteamProfileDaemon] Push error: {ex}")
                    self.connect_openrgb()

                with self.lock:
                    if not has_active_anim and kb_diff <= 1 and ram_diff <= 1 and mb_diff <= 1:
                        self.is_dirty = False

            # Frame rate cap: ~33ms (30 FPS) if animated or crossfading
            if has_active_anim or kb_diff > 1 or ram_diff > 1 or mb_diff > 1:
                time.sleep(0.033)
            else:
                # Idle on desktop: wait for wake event or timeout (zero USB packet flooding)
                self.wake_render.wait(timeout=0.10)
                self.wake_render.clear()

    def _boost_vibrancy(self, r, g, b):
        """Boost saturation and keep a minimum brightness floor for immersive LED output."""
        import colorsys
        h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
        s = min(1.0, s * 1.55 + (0.20 if s > 0.06 else 0.0))
        v = max(0.15, min(1.0, v * 1.30))
        nr, ng, nb = colorsys.hsv_to_rgb(h, s, v)
        return RGBColor(int(nr * 255), int(ng * 255), int(nb * 255))

    def _dominant_vibrant(self, region):
        """Pick vibrancy-weighted average RGB from a numpy (H, W, 3) region, ignoring white HUD/subtitles."""
        import numpy as np
        flat = region.reshape(-1, 3)
        chroma = flat.max(axis=1) - flat.min(axis=1)
        bright = flat.mean(axis=1)
        is_white_text = (chroma < 28.0) & (bright > 165.0)
        weights = np.where(is_white_text, 0.01, (chroma / 255.0) ** 1.6 + 0.06)
        weighted = (flat * weights[:, None]).sum(axis=0) / weights.sum()
        return self._boost_vibrancy(weighted[0], weighted[1], weighted[2])

    def _suppress_subtitles(self, arr):
        """Replace bright white subtitle/HUD pixels in bottom-center strip with scene color just above."""
        import numpy as np
        out = arr.copy()
        sub_region = out[13:18, 6:26]
        chroma = sub_region.max(axis=2) - sub_region.min(axis=2)
        bright = sub_region.mean(axis=2)
        mask = (chroma < 32.0) & (bright > 160.0)
        if mask.any():
            fallback_row = np.broadcast_to(out[12:13, 6:26], sub_region.shape)
            sub_region[mask] = fallback_row[mask]
            out[13:18, 6:26] = sub_region
        return out

    def _pick_screen_geometry(self, game_name):
        """Pick the 1920x1080 monitor containing the game (or video browser during preview)."""
        try:
            res = subprocess.run(["wmctrl", "-lG"], capture_output=True, text=True, timeout=0.3)
            if res.returncode == 0 and res.stdout:
                g_key = (game_name or "").split(":")[0].strip().lower()
                fallback_geom = None
                for line in res.stdout.splitlines():
                    parts = line.split(None, 7)
                    if len(parts) < 8:
                        continue
                    x, w, title = int(parts[2]), int(parts[4]), parts[7].lower()
                    cx = x + w // 2
                    geom = "1920x1080+1920+0" if cx >= 1920 else "1920x1080+0+0"
                    if g_key and g_key in title:
                        return geom
                    if any(k in title for k in ("youtube", "chrome", "chromium", "firefox", "brave", "mpv", "vlc")):
                        fallback_geom = geom
                if fallback_geom:
                    return fallback_geom
        except Exception:
            pass
        return "1920x1080+0+0"

    def screen_sync_thread(self):
        """Streams 20 FPS screen colors via persistent ffmpeg x11grab when screen_sync is enabled."""
        import numpy as np
        from PIL import Image

        proc = None
        proc_geom = None
        frame_bytes = 32 * 18 * 3
        last_geom_check = 0.0

        def stop_proc():
            nonlocal proc, proc_geom
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                proc = None
                proc_geom = None

        while RUNNING:
            with self.lock:
                prof = self.profiles.get(self.active_profile_name, {})
                enabled = bool(prof.get("screen_sync", False))
                game_name = self.detected_game_name

            if not enabled:
                stop_proc()
                time.sleep(0.5)
                continue

            now = time.time()
            if proc is None or (now - last_geom_check > 1.5):
                last_geom_check = now
                geom = self._pick_screen_geometry(game_name)
                if geom != proc_geom or proc is None or proc.poll() is not None:
                    stop_proc()
                    offset = "+1920,0" if "+1920+0" in geom else "+0,0"
                    cmd = [
                        "ffmpeg", "-loglevel", "error",
                        "-f", "x11grab", "-framerate", "20",
                        "-video_size", "1920x1080", "-i", f":0.0{offset}",
                        "-vf", "scale=32:18", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"
                    ]
                    try:
                        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                        proc_geom = geom
                    except Exception:
                        proc = None
                        time.sleep(0.5)
                        continue

            try:
                raw = proc.stdout.read(frame_bytes)
                if not raw or len(raw) < frame_bytes:
                    stop_proc()
                    time.sleep(0.2)
                    continue

                arr = np.frombuffer(raw, dtype=np.uint8).reshape((18, 32, 3)).astype(np.float32)
                arr = self._suppress_subtitles(arr)

                grid_img = Image.fromarray(arr.astype(np.uint8)).resize((16, 5), Image.BILINEAR)
                grid_arr = np.asarray(grid_img, dtype=np.float32)
                kb_grid = []
                for kx, ky in KEY_COORDS_U:
                    gx = min(15, max(0, int(round((kx / 14.75) * 15))))
                    gy = min(4, max(0, int(round((ky / 4.0) * 4))))
                    px = grid_arr[gy, gx]
                    kb_grid.append(self._boost_vibrancy(px[0], px[1], px[2]))

                mb_col = self._dominant_vibrant(arr)
                ram0_col = self._dominant_vibrant(arr[:, :11])
                ram1_col = self._dominant_vibrant(arr[:, 21:])
                with self.lock:
                    self.screen_sync_colors = (kb_grid, ram0_col, ram1_col, mb_col)
                    self.is_dirty = True
                self.wake_render.set()
            except Exception:
                stop_proc()
                time.sleep(0.2)

        stop_proc()

    def run(self):
        print("[SteamProfileDaemon] Starting OpenRGB interface...")
        self.connect_openrgb()

        # Start background threads
        scanner_t = threading.Thread(target=self.process_scanner_thread, name="ScannerThread", daemon=True)
        scanner_t.start()

        udp_t = threading.Thread(target=self.udp_listener_thread, name="UdpListenerThread", daemon=True)
        udp_t.start()

        screen_t = threading.Thread(target=self.screen_sync_thread, name="ScreenSyncThread", daemon=True)
        screen_t.start()

        print("[SteamProfileDaemon] Daemon running. Press Ctrl+C to terminate.")
        self.render_thread()

if __name__ == "__main__":
    daemon = SteamProfileDaemon()
    daemon.run()

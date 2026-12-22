# -*- coding: utf-8 -*-
import json
import os
import socket
import subprocess
from pathlib import Path
import shutil

os.environ["PATH"] = os.pathsep.join([
    os.environ.get("PATH", ""),
    os.path.expanduser("~/.local/bin"),
])

from libqtile import qtile, layout, bar, widget, hook
from libqtile.config import Click, Drag, DropDown, Group, KeyChord, Key, Match, ScratchPad, Screen
from libqtile.lazy import lazy
from libqtile.log_utils import logger
from typing import List  # noqa: F401

try:
    import psutil  # noqa: F401
    HAS_PSUTIL = True
except Exception:
    HAS_PSUTIL = False

try:
    # Wayland-only: used to set keyboard layout without setxkbmap
    from libqtile.backend.wayland import InputConfig
except Exception:
    InputConfig = None

# ---------- Startup hooks ----------

def is_wayland():
    try:
        return qtile.core.name == "wayland"
    except Exception:
        return bool(os.environ.get("WAYLAND_DISPLAY"))

# Refresh X11 key grabs after KeyboardLayout widget finishes configuring setxkbmap
@hook.subscribe.startup
def refresh_x11_keys():
    if not is_wayland():
        def _regrab():
            try:
                qtile.core.conn.refresh_keymap()
                qtile.grab_keys()
                qtile.core.conn.conn.flush()
            except Exception:
                pass
        qtile.call_later(0.2, _regrab)

# Run autostart script once (your dtos autostart.sh)
@hook.subscribe.startup_once
def start_once():
    home = os.path.expanduser("~")
    subprocess.call([os.path.join(home, ".config", "qtile", "autostart.sh")])


# ---------- Basic settings ----------

mod = "mod4"              # SUPER/WIN
myTerm = "alacritty" if shutil.which("alacritty") else "xterm"
myBrowser = "firefox"
myVirt = "virt-manager"
myOffice = "libreoffice"
myPrime = "primevideo"
myNetflix = "netflix"
myDisney = "disneyplus"
myYouTube = "youtube"
myYTMusic = "youtube-music-desktop-app"
myReddit = "reddit-desktop-bin"
myChat = "whatsapp-for-linux"

# Wayland input rules (ignored on X11). Keeps keyboard layout in sync without setxkbmap.
wl_input_rules = {}
if InputConfig is not None:
    wl_input_rules = {"type:keyboard": InputConfig(kb_layout="gb")}

# Toggle Wayland tray (StatusNotifier). Enabled now that dbus-fast is installed.
ENABLE_STATUS_NOTIFIER = True


# ---------- Helper window move functions ----------

def window_to_prev_group(qtile):
    if qtile.current_window is not None:
        i = qtile.groups.index(qtile.current_group)
        qtile.current_window.togroup(qtile.groups[i - 1].name)


def window_to_next_group(qtile):
    if qtile.current_window is not None:
        i = qtile.groups.index(qtile.current_group)
        qtile.current_window.togroup(qtile.groups[i + 1].name)


def window_to_previous_screen(qtile):
    i = qtile.screens.index(qtile.current_screen)
    if i != 0:
        group = qtile.screens[i - 1].group.name
        qtile.current_window.togroup(group)


def window_to_next_screen(qtile):
    i = qtile.screens.index(qtile.current_screen)
    if i + 1 != len(qtile.screens):
        group = qtile.screens[i + 1].group.name
        qtile.current_window.togroup(group)


def switch_screens(qtile):
    i = qtile.screens.index(qtile.current_screen)
    group = qtile.screens[i - 1].group
    qtile.current_screen.set_group(group)


def total_updates_count():
    """Count repo updates (pacman/Pamac) plus AUR updates (yay/paru)."""
    def _count(cmd):
        try:
            result = subprocess.run(
                cmd,
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except FileNotFoundError:
            return None
        lines = []
        for line in result.stdout.splitlines():
            stripped = line.strip()
            # Only count lines that look like package entries, skip pacman candy art.
            if not stripped or not stripped[0].isalnum():
                continue
            lines.append(stripped)
        return len(lines)

    repo = _count(["checkupdates"])
    if repo is None:
        repo = _count(["pamac", "checkupdates", "--no-aur", "--quiet"])
    repo = repo or 0

    aur = _count(["yay", "-Qua"])
    if aur is None:
        aur = _count(["paru", "-Qua"])
    aur = aur or 0

    return str(repo + aur)

# Workspace helpers: per-screen group names and focus helpers
BASE_GROUPS = ["DEV", "WWW", "SYS", "DOC", "VBOX", "CHAT", "MUS", "VID", "GAME", "GFX"]
# Use letter tags to keep group names unique per screen without showing numbers.
SCREEN_TAGS = ["A", "B"]  # Extend if you add more monitors
NUM_SCREENS = len(SCREEN_TAGS)


def group_name(base, screen_index):
    return f"{base}-{SCREEN_TAGS[screen_index]}"


def focus_group_on_screen(base, screen_index=None):
    def _inner(qtile):
        target_screen = screen_index if screen_index is not None else qtile.current_screen.index
        name = group_name(base, target_screen)
        qtile.to_screen(target_screen)
        qtile.groups_map[name].toscreen(target_screen)

    return _inner


def move_window_to_group(base, screen_index=None):
    """Move focused window to the group on the given (or current) screen."""
    def _inner(qtile):
        target_screen = screen_index if screen_index is not None else qtile.current_screen.index
        name = group_name(base, target_screen)
        if qtile.current_window:
            qtile.current_window.togroup(name)

    return _inner


def detect_primary_interface():
    """Return a best-guess network interface (non-loopback) or None."""
    def _pick(candidates):
        for prefix in ("en", "eth", "wl", "wlp"):
            for name in candidates:
                if name.startswith(prefix):
                    return name
        return candidates[0]

    try:
        entries = []
        for entry in os.scandir("/sys/class/net"):
            if not entry.is_dir() or entry.name == "lo":
                continue
            state = None
            try:
                with open(os.path.join(entry.path, "operstate")) as f:
                    state = f.read().strip()
            except Exception:
                pass
            entries.append((entry.name, state))
    except Exception:
        entries = []

    if not entries:
        return None

    # Prefer an interface that is up; fall back to any non-loopback interface.
    up = sorted([name for name, state in entries if state == "up"])
    if up:
        return _pick(up)

    names = sorted([name for name, _ in entries])
    return _pick(names)


def build_net_widget(foreground, background):
    iface = detect_primary_interface()
    if HAS_PSUTIL and iface:
        return widget.Net(
            interface=iface,
            format="Net: {down} ↓↑ {up}",
            foreground=foreground,
            background=background,
            padding=5,
        )
    text = "Net: N/A" if iface else "Net: no iface"
    return widget.TextBox(text=text, foreground=foreground, background=background, padding=5)


def build_memory_widget(foreground, background):
    if HAS_PSUTIL:
        return widget.Memory(
            foreground=foreground,
            background=background,
            mouse_callbacks={"Button1": lambda: qtile.spawn(myTerm + " -e htop")},
            measure_mem="G",
            format="{MemUsed:.1f}/{MemTotal:.1f}",
            fmt="Mem: {}",
            padding=5,
        )
    return widget.TextBox(text="Mem: N/A", foreground=foreground, background=background, padding=5)


def build_temp_widget(foreground, background):
    """Show internal sensor temperature when available; degrade to text."""
    try:
        return widget.ThermalSensor(
            foreground=foreground,
            background=background,
            fmt="Temp: {}",
            padding=5,
        )
    except Exception as err:
        logger.warning("Thermal sensor unavailable: %s", err)
        return widget.TextBox(text="Temp: N/A", foreground=foreground, background=background, padding=5)


# Systray helper
def build_tray_widget(background):
    """Return a tray widget or None when unavailable to avoid error placeholders."""
    on_wayland = is_wayland()
    if on_wayland:
        if not ENABLE_STATUS_NOTIFIER:
            return None
        if not hasattr(widget, "StatusNotifier"):
            return None
        # Requires dbus-next; skip cleanly if missing.
        try:
            import dbus_next  # noqa: F401
        except Exception as err:
            logger.warning("StatusNotifier skipped (dbus-next missing): %s", err)
            return None
        try:
            return widget.StatusNotifier(background=background, padding=5)
        except Exception as err:
            logger.warning("StatusNotifier unavailable: %s", err)
            return None
    else:
        return widget.Systray(background=background, padding=5)

# Qtile cannot restart under Wayland; reload the config there instead.
restart_binding = lazy.reload_config() if is_wayland() else lazy.restart()

# ---------- Keybindings ----------

keys = [
    # The essentials
    Key([mod, "shift"], "Return", lazy.spawn("dm-run"), desc="Run Launcher"),
    Key([mod, "shift"], "d", lazy.spawn("dtos-switch --toggle"), desc="Toggle DTOS Profile (Original / Pywal)"),
    Key([mod], "s", lazy.spawn("dm-maim"), desc="Take screenshot"),
    Key([], "Print", lazy.spawn("dm-maim"), desc="Take screenshot"),
    Key([mod, "shift"], "r", restart_binding,
        desc="Reload config (Wayland) / Restart Qtile (X11)"),
    Key([mod, "shift"], "q", lazy.shutdown(), desc="Shutdown Qtile"),
    Key([mod, "shift"], "e", lazy.spawn("emacsclient -c -a emacs"), desc="Doom Emacs"),
    Key([mod], "t", lazy.spawn("thunar"), desc="Thunar file manager"),
    Key([mod], "k", lazy.spawn("kernel-switcher"), desc="Kernel Switcher"),
    Key([mod], "Tab", lazy.next_layout(), desc="Toggle through layouts"),
    Key([mod], "q", lazy.window.kill(), desc="Kill active window"),

    # My app keybindings
    Key([mod], "Return",
        lazy.function(focus_group_on_screen("DEV")),
        lazy.spawn(myTerm),
        desc="Launch terminal (DEV workspace)"),
    Key([mod], "b",
        lazy.function(focus_group_on_screen("WWW")),
        lazy.spawn(myBrowser),
        desc="Firefox"),
    Key([mod], "v",
        lazy.function(focus_group_on_screen("VBOX")),
        lazy.spawn(myVirt),
        desc="virt-manager"),
    Key([mod], "o",
        lazy.function(focus_group_on_screen("DOC")),
        lazy.spawn(myOffice),
        desc="LibreOffice"),
    Key([mod], "a",
        lazy.function(focus_group_on_screen("VID")),
        lazy.spawn(myPrime),
        desc="Prime Video"),
    Key([mod, "shift"], "n",
        lazy.function(focus_group_on_screen("VID")),
        lazy.spawn(myNetflix),
        desc="Netflix"),
    Key([mod], "d",
        lazy.function(focus_group_on_screen("VID")),
        lazy.spawn(myDisney),
        desc="Disney+"),
    Key([mod], "c",
        lazy.function(focus_group_on_screen("CHAT")),
        lazy.spawn(myChat),
        desc="WhatsApp"),
    Key([mod], "m",
        lazy.function(focus_group_on_screen("MUS")),
        lazy.spawn(myYTMusic),
        desc="YouTube Music"),
    Key([mod], "y",
        lazy.function(focus_group_on_screen("VID")),
        lazy.spawn(myYouTube),
        desc="YouTube"),

    # Focus specific monitor (0,1,2)
    Key([mod], "w", lazy.to_screen(0), desc="Focus monitor 1"),
    Key([mod, "control"], "e", lazy.to_screen(1), desc="Focus monitor 2"),
    Key([mod], "r", lazy.to_screen(2), desc="Focus monitor 3"),

    # Cycle monitors
    Key([mod], "period", lazy.next_screen(), desc="Focus next monitor"),
    Key([mod], "comma", lazy.prev_screen(), desc="Focus previous monitor"),

    # Move focused window to previous/next monitor and follow it
    Key([mod, "shift"], "comma",
        lazy.function(window_to_previous_screen),
        lazy.prev_screen(),
        desc="Move window to previous monitor and follow"),

    Key([mod, "shift"], "period",
        lazy.function(window_to_next_screen),
        lazy.next_screen(),
        desc="Move window to next monitor and follow"),

    # Treetab controls
    Key([mod, "shift"], "h", lazy.layout.move_left(), desc="TreeTab move left"),
    Key([mod, "shift"], "l", lazy.layout.move_right(), desc="TreeTab move right"),

    # Window controls
    Key([mod], "Down", lazy.layout.down(), desc="Focus down"),
    Key([mod], "Up", lazy.layout.up(), desc="Focus up"),
    Key([mod], "Left", lazy.layout.left(), desc="Focus left"),
    Key([mod], "Right", lazy.layout.right(), desc="Focus right"),

    Key([mod, "shift"], "Up",
        lazy.layout.shuffle_up(), lazy.layout.section_up(),
        desc="Move window up"),
    Key([mod, "shift"], "Down",
        lazy.layout.shuffle_down(), lazy.layout.section_down(),
        desc="Move window down"),
    Key([mod, "shift"], "Left",
        lazy.layout.shuffle_left(), lazy.layout.section_left(),
        desc="Move window left"),
    Key([mod, "shift"], "Right",
        lazy.layout.shuffle_right(), lazy.layout.section_right(),
        desc="Move window right"),

    Key([mod], "h",
        lazy.layout.shrink(), lazy.layout.decrease_nmaster(),
        desc="Shrink window / decrease master count"),
    Key([mod], "l",
        lazy.layout.grow(), lazy.layout.increase_nmaster(),
        desc="Grow window / increase master count"),
    Key([mod, "shift"], "m", lazy.layout.maximize(), desc="Maximize / restore window"),
    Key([mod], "n", lazy.layout.normalize(), desc="Normalize window sizes"),
    Key([mod, "shift"], "f", lazy.window.toggle_floating(), desc="Toggle floating"),
    Key([mod], "f", lazy.window.toggle_fullscreen(), desc="Toggle fullscreen"),

    # Stack controls
    Key([mod, "shift"], "Tab",
        lazy.layout.rotate(), lazy.layout.flip(),
        desc="Rotate stack / flip layout"),
    Key([mod], "space", lazy.layout.next(), desc="Move focus to other pane(s)"),
    Key([mod, "shift"], "space", lazy.layout.toggle_split(),
        desc="Toggle split / unsplit stack"),

    # Emacs key chord: SUPER + e then key
    KeyChord([mod], "e", [
        Key([], "e",
            lazy.spawn("emacsclient -c -a 'emacs'"),
            desc="Emacsclient Dashboard"),
        Key([], "a",
            lazy.spawn("emacsclient -c -a 'emacs' --eval '(emms)' "
                       "--eval '(emms-play-directory-tree \"~/Music/\")'"),
            desc="EMMS music"),
        Key([], "b",
            lazy.spawn("emacsclient -c -a 'emacs' --eval '(ibuffer)'"),
            desc="Emacs Ibuffer"),
        Key([], "d",
            lazy.spawn("emacsclient -c -a 'emacs' --eval '(dired nil)'"),
            desc="Emacs Dired"),
        Key([], "i",
            lazy.spawn("emacsclient -c -a 'emacs' --eval '(erc)'"),
            desc="Emacs ERC"),
        Key([], "n",
            lazy.spawn("emacsclient -c -a 'emacs' --eval '(elfeed)'"),
            desc="Emacs Elfeed"),
        Key([], "s",
            lazy.spawn("emacsclient -c -a 'emacs' --eval '(eshell)'"),
            desc="Emacs Eshell"),
        Key([], "v",
            lazy.spawn("emacsclient -c -a 'emacs' --eval '(+vterm/here nil)'"),
            desc="Emacs Vterm"),
        Key([], "w",
            lazy.spawn("emacsclient -c -a 'emacs' --eval "
                       "'(doom/window-maximize-buffer(eww \"distro.tube\"))'"),
            desc="Emacs EWW browser"),
    ]),

    # Dmenu scripts key chord: SUPER + p then key
    KeyChord([mod], "p", [
        Key([], "h", lazy.spawn("dm-hub"), desc="List all dmscripts"),
        Key([], "a", lazy.spawn("dm-sounds"), desc="Choose ambient sound"),
        Key([], "b", lazy.spawn("dm-setbg"), desc="Set background"),
        Key([], "c", lazy.spawn("dtos-colorscheme"), desc="Color scheme"),
        Key([], "d", lazy.spawn("dtos-switch"), desc="Switch DTOS profile"),
        Key([], "e", lazy.spawn("dm-confedit"), desc="Edit config file"),
        Key([], "i", lazy.spawn("dm-maim"), desc="Take screenshot"),
        Key([], "k", lazy.spawn("dm-kill"), desc="Kill processes"),
        Key([], "m", lazy.spawn("dm-man"), desc="View manpages"),
        Key([], "n", lazy.spawn("dm-note"), desc="Notes"),
        Key([], "o", lazy.spawn("dm-bookman"), desc="Browser bookmarks"),
        Key([], "p", lazy.spawn("passmenu -p 'Pass: '"), desc="Pass menu"),
        Key([], "q", lazy.spawn("dm-logout"), desc="Logout menu"),
        Key([], "r", lazy.spawn("dm-radio"), desc="Online radio"),
        Key([], "s", lazy.spawn("dm-websearch"), desc="Web search"),
        Key([], "t", lazy.spawn("dm-translate"), desc="Translate text"),
    ]),
]


# ---------- Groups ----------

def build_screen_groups(screen_index):
    return [
        Group(
            name=group_name(base, screen_index),
            label=base,
            layout="max" if base == "GAME" else ("floating" if base == "GFX" else "bsp"),
        )
        for base in BASE_GROUPS
    ]


screen_groups = {index: build_screen_groups(index) for index in range(NUM_SCREENS)}
groups = [grp for screen_list in screen_groups.values() for grp in screen_list]
groups.append(
    ScratchPad(
        "scratchpad",
        [
            DropDown(
                "steam",
                "steam",
                width=0.82,
                height=0.85,
                x=0.09,
                y=0.075,
                on_focus_lost_hide=False,
            )
        ],
    )
)

# Use custom bindings below instead of simple_key_binder to keep groups pinned per screen
dgroups_key_binder = None

# Group keybindings: mod+number follows the currently focused monitor
for index, base in enumerate(BASE_GROUPS, start=1):
    if index > 10:
        break
    key_name = "0" if index == 10 else str(index)
    keys.extend([
        Key([mod], key_name,
            lazy.function(focus_group_on_screen(base)),
            desc=f"Focus {base} on current monitor"),
        Key([mod, "shift"], key_name,
            lazy.function(move_window_to_group(base)),
            desc=f"Move window to {base} on current monitor"),
    ])

def _is_steam_window(win):
    try:
        wm_classes = win.get_wm_class() or []
    except Exception:
        return False
    return any(c.lower() in ("steam", "steamwebhelper") for c in wm_classes)


def toggle_steam(qtile):
    steam_wins = [
        w for grp in qtile.groups for w in grp.windows
        if _is_steam_window(w)
    ]
    if not steam_wins:
        qtile.spawn("steam")
        return

    current = qtile.current_group
    on_current = [w for w in steam_wins if w.group == current]
    if on_current:
        for w in on_current:
            if "scratchpad" in qtile.groups_map:
                w.togroup("scratchpad", switch_group=False)
    else:
        win = steam_wins[0]
        win.togroup(current.name, switch_group=False)
        win.floating = True
        scr = qtile.current_screen
        w_width = int(scr.width * 0.82)
        w_height = int(scr.height * 0.85)
        win.set_size_floating(w_width, w_height)
        win.set_position_floating(
            scr.x + (scr.width - w_width) // 2,
            scr.y + (scr.height - w_height) // 2,
        )
        win.bring_to_front()
        win.focus(warp=True)


keys.append(
    Key([mod], "g", lazy.function(toggle_steam), desc="Toggle Steam window")
)


# After restart, force BSP as the default layout (GFX stays floating)
@hook.subscribe.startup_complete
def set_default_layouts():
    for grp in qtile.groups_map.values():
        base = grp.name.split("-")[0]
        if base == "GFX":
            grp.setlayout("floating")
        elif base == "GAME":
            grp.setlayout("max")
        else:
            grp.setlayout("bsp")


def _has_steam_game_env(client):
    try:
        pid = client.get_pid()
        if not pid:
            return False
        with open(f"/proc/{pid}/environ", "rb") as env_file:
            env_data = env_file.read()
        return b"SteamAppId=" in env_data or b"SteamGameId=" in env_data
    except Exception:
        return False


def _hide_steam_windows():
    if "scratchpad" not in qtile.groups_map:
        return
    for grp in list(qtile.groups):
        if grp.name == "scratchpad":
            continue
        for w in list(grp.windows):
            if _is_steam_window(w):
                w.togroup("scratchpad", switch_group=False)


@hook.subscribe.setgroup
@hook.subscribe.current_screen_change
def hide_steam_on_switch():
    current_grp = qtile.current_group
    if not current_grp:
        return
    for grp in list(qtile.groups):
        if grp.name == "scratchpad":
            continue
        if grp.name.startswith("GAME-") or grp != current_grp:
            for w in list(grp.windows):
                if _is_steam_window(w):
                    w.togroup("scratchpad", switch_group=False)


@hook.subscribe.client_new
def route_steam_windows(client):
    wm_classes = [c.lower() for c in (client.get_wm_class() or [])]
    screen_index = qtile.current_screen.index if qtile.current_screen else 0

    is_steam_client = any(c in ("steam", "steamwebhelper") for c in wm_classes)
    is_steam_game = any(
        c.startswith("steam_app_") or c == "gamescope" for c in wm_classes
    ) or (not is_steam_client and _has_steam_game_env(client))

    if is_steam_game:
        _hide_steam_windows()
        target = group_name("GAME", screen_index)
        if target in qtile.groups_map:
            client.togroup(target, switch_group=True)
    elif is_steam_client:
        current_grp = qtile.current_group
        if current_grp and current_grp.name.startswith("GAME-") and "scratchpad" in qtile.groups_map:
            client.togroup("scratchpad", switch_group=False)
            return
        client.floating = True
        scr = qtile.current_screen
        if scr:
            w_width = int(scr.width * 0.82)
            w_height = int(scr.height * 0.85)
            client.set_size_floating(w_width, w_height)
            client.set_position_floating(
                scr.x + (scr.width - w_width) // 2,
                scr.y + (scr.height - w_height) // 2,
            )


# ---------- Colors ----------

FALLBACK_COLORS = [
    ["#282c34", "#282c34"],
    ["#1c1f24", "#1c1f24"],
    ["#dfdfdf", "#dfdfdf"],
    ["#ff6c6b", "#ff6c6b"],
    ["#98be65", "#98be65"],
    ["#da8548", "#da8548"],
    ["#51afef", "#51afef"],
    ["#c678dd", "#c678dd"],
    ["#46d9ff", "#46d9ff"],
    ["#a9a1e1", "#a9a1e1"],
]


def load_wal_colors():
    """Pull colors from pywal cache; fall back to a static palette."""
    cache_file = Path.home() / ".cache" / "wal" / "colors.json"
    if not cache_file.exists():
        return FALLBACK_COLORS

    try:
        with cache_file.open() as f:
            wal = json.load(f)
        palette = wal.get("colors", {})
        special = wal.get("special", {})

        def pick(key, fallback):
            return palette.get(key, fallback)

        background = special.get("background", pick("color0", FALLBACK_COLORS[0][0]))
        foreground = special.get("foreground", pick("color7", FALLBACK_COLORS[2][0]))

        return [
            [background, background],
            [pick("color0", FALLBACK_COLORS[1][0])] * 2,
            [foreground, foreground],
            [pick("color1", FALLBACK_COLORS[3][0])] * 2,
            [pick("color2", FALLBACK_COLORS[4][0])] * 2,
            [pick("color3", FALLBACK_COLORS[5][0])] * 2,
            [pick("color4", FALLBACK_COLORS[6][0])] * 2,
            [pick("color5", FALLBACK_COLORS[7][0])] * 2,
            [pick("color6", FALLBACK_COLORS[8][0])] * 2,
            [pick("color7", FALLBACK_COLORS[9][0])] * 2,
        ]
    except Exception as err:
        logger.warning("Falling back to default colors (wal load failed): %s", err)
        return FALLBACK_COLORS


colors = load_wal_colors()


@hook.subscribe.user("recolor_bar")
def recolor_bar_in_place():
    """Update top bar widgets and window borders in-place without unmapping the bar (zero flicker)."""
    try:
        qtile_cfg = os.path.realpath(os.path.expanduser("~/.config/qtile"))
        if "dtos-original" in qtile_cfg:
            raw_colors = FALLBACK_COLORS
        else:
            raw_colors = load_wal_colors()
        c = [x[0] if isinstance(x, list) else x for x in raw_colors]

        for screen in qtile.screens:
            bar_obj = screen.top
            if not bar_obj or not hasattr(bar_obj, "widgets"):
                continue
            bar_obj.background = c[0]
            wlist = bar_obj.widgets[:-14]
            rlist = bar_obj.widgets[-14:]

            if len(wlist) >= 6:
                wlist[0].background = c[0]
                wlist[0].foreground = c[2]

                gb = wlist[1]
                gb.background = c[0]
                gb.foreground = c[2]
                gb.active = c[2]
                gb.inactive = c[7]
                gb.highlight_color = [c[1], c[1]]
                gb.this_current_screen_border = c[6]
                gb.this_screen_border = c[4]
                gb.other_current_screen_border = c[6]
                gb.other_screen_border = c[4]

                wlist[2].background = c[0]
                wlist[3].foreground = c[2]
                wlist[3].background = c[0]
                wlist[4].background = c[0]
                wlist[5].foreground = c[6]
                wlist[5].background = c[0]
                for extra_w in wlist[6:]:
                    extra_w.background = c[0]

            for idx, c_idx in enumerate(range(3, 10)):
                pl = rlist[idx * 2]
                st = rlist[idx * 2 + 1]
                prev_c = c[0] if c_idx == 3 else c[c_idx - 1]
                pl.background = prev_c
                pl.foreground = c[c_idx]
                st.foreground = c[1]
                st.background = c[c_idx]

            for w in bar_obj.widgets:
                try:
                    if hasattr(w, "layout") and w.layout is not None and hasattr(w, "foreground"):
                        w.layout.colour = w.foreground
                    w.draw()
                except Exception:
                    pass
            bar_obj.draw()

        for grp in qtile.groups:
            for lay in grp.layouts:
                if hasattr(lay, "border_focus"):
                    lay.border_focus = c[6]
                if hasattr(lay, "border_normal"):
                    lay.border_normal = c[1]
            if grp.screen:
                grp.layout_all()
    except Exception as err:
        logger.warning("In-place bar recolor failed: %s", err)



# ---------- Layouts ----------

layout_theme = dict(
    border_width=2,
    margin=8,
    border_focus=colors[6][0],
    border_normal=colors[1][0],
)

layouts = [
    layout.Bsp(**layout_theme),
    layout.MonadWide(**layout_theme),
    layout.Columns(**layout_theme),
    layout.RatioTile(**layout_theme),
    layout.Tile(shift_windows=True, **layout_theme),
    layout.VerticalTile(**layout_theme),
    layout.Matrix(**layout_theme),
    layout.Zoomy(**layout_theme),
    layout.MonadTall(**layout_theme),
    layout.Max(**layout_theme),
    layout.TreeTab(
        font="Ubuntu",
        fontsize=10,
        sections=["FIRST", "SECOND", "THIRD", "FOURTH"],
        section_fontsize=10,
        border_width=2,
        bg_color="1c1f24",
        active_bg="c678dd",
        active_fg="000000",
        inactive_bg="a9a1e1",
        inactive_fg="1c1f24",
        padding_left=0,
        padding_x=0,
        padding_y=5,
        section_top=10,
        section_bottom=20,
        level_shift=8,
        vspace=3,
        panel_width=200,
    ),
    layout.Floating(**layout_theme),
]


prompt = "{0}@{1}: ".format(os.environ["USER"], socket.gethostname())

widget_defaults = dict(
    font="Ubuntu Bold",
    fontsize=10,
    padding=2,
    background=colors[0],
)
extension_defaults = widget_defaults.copy()


# ---------- Bar / Widgets ----------

def init_widgets_list(visible_groups, include_systray=True):
    # Helper to create powerline-style separators
    def powerline(bg, fg):
        return widget.TextBox(
            text="",
            font="Ubuntu Mono",
            fontsize=40,
            padding=-6,
            background=bg,
            foreground=fg,
        )

    widgets = [
        widget.Sep(
            linewidth=0,
            padding=6,
            foreground=colors[2],
            background=colors[0],
        ),
        widget.GroupBox(
            font="Ubuntu Bold",
            fontsize=9,
            margin_y=3,
            margin_x=0,
            padding_y=5,
            padding_x=3,
            borderwidth=3,
            active=colors[2],
            inactive=colors[7],
            rounded=False,
            highlight_color=colors[1],
            highlight_method="line",
            visible_groups=visible_groups,
            this_current_screen_border=colors[6],
            this_screen_border=colors[4],
            other_current_screen_border=colors[6],
            other_screen_border=colors[4],
            foreground=colors[2],
            background=colors[0],
        ),
        widget.TextBox(
            text="|",
            font="Ubuntu Mono",
            background=colors[0],
            foreground="#474747",
            padding=2,
            fontsize=14,
        ),
        widget.CurrentLayout(
            foreground=colors[2],
            background=colors[0],
            padding=5,
        ),
        widget.TextBox(
            text="|",
            font="Ubuntu Mono",
            background=colors[0],
            foreground="#474747",
            padding=2,
            fontsize=14,
        ),
        widget.WindowName(
            foreground=colors[6],
            background=colors[0],
            padding=0,
        ),
    ]

    # Qtile only supports one systray; avoid adding it to every monitor
    if include_systray:
        tray = build_tray_widget(colors[0])
        if tray:
            widgets.append(tray)

    widgets += [
        widget.Sep(
            linewidth=0,
            padding=6,
            foreground=colors[0],
            background=colors[0],
        ),

        # Right side status with powerline separators
        powerline(colors[0], colors[3]),
        build_net_widget(colors[1], colors[3]),
        powerline(colors[3], colors[4]),
        build_temp_widget(colors[1], colors[4]),
        powerline(colors[4], colors[5]),
        widget.GenPollText(
            update_interval=1800,
            func=total_updates_count,
            fmt="Updates: {} ",
            foreground=colors[1],
            background=colors[5],
            mouse_callbacks={
                "Button1": lambda: qtile.spawn(myTerm + " -e yay -Syu")
            },
            padding=5,
        ),
        powerline(colors[5], colors[6]),
        build_memory_widget(colors[1], colors[6]),
        powerline(colors[6], colors[7]),
        widget.Volume(
            foreground=colors[1],
            background=colors[7],
            fmt="Vol: {}",
            padding=5,
        ),
        powerline(colors[7], colors[8]),
        widget.KeyboardLayout(
            foreground=colors[1],
            background=colors[8],
            configured_keyboards=["gb"],
            fmt="KB: {}",
            padding=5,
        ),
        powerline(colors[8], colors[9]),
        widget.Clock(
            foreground=colors[1],
            background=colors[9],
            format="%A, %B %d - %H:%M:%S ",
        ),
    ]

    return widgets


def init_widgets_screen1():
    return init_widgets_list([g.name for g in screen_groups[0]], include_systray=True)


def init_widgets_screen2():
    return init_widgets_list([g.name for g in screen_groups[1]], include_systray=False)


def init_screens():
    return [
        Screen(top=bar.Bar(widgets=init_widgets_screen1(), opacity=1.0, size=20)),
        Screen(top=bar.Bar(widgets=init_widgets_screen2(), opacity=1.0, size=20)),
    ]


screens = init_screens()


# ---------- Mouse, floating, general behaviour ----------

mouse = [
    Drag(
        [mod],
        "Button1",
        lazy.window.set_position_floating(),
        start=lazy.window.get_position(),
    ),
    Drag(
        [mod],
        "Button3",
        lazy.window.set_size_floating(),
        start=lazy.window.get_size(),
    ),
    Click([mod], "Button2", lazy.window.bring_to_front()),
]

dgroups_app_rules: List = []  # type: ignore
follow_mouse_focus = True
bring_front_click = False
cursor_warp = False

floating_layout = layout.Floating(
    float_rules=[
        *layout.Floating.default_float_rules,
        Match(title="Confirmation"),
        Match(title="Qalculate!"),
        Match(wm_class="kdenlive"),
        Match(wm_class="pinentry-gtk-2"),
    ]
)

auto_fullscreen = True
focus_on_window_activation = "smart"
reconfigure_screens = True
auto_minimize = True

wmname = "LG3D"

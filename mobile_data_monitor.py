"""
GlassPulse — Liquid Glass Mobile Data Monitor for Windows
-------------------------------------------------------
Displays a compact, translucent "liquid glass" overlay at the top of the screen
showing elapsed connection time, total data consumed, and live throughput speed
while connected to a mobile network (cellular WWAN, USB tethering, or metered
Wi-Fi hotspot).

When the mobile connection disconnects, the overlay closes (hides) smoothly and
automatically reopens the next time a mobile network connects. A tiny low-CPU
watcher stays in the Windows system tray so it can detect reconnects.

Requirements:
    pip install PyQt6 psutil
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import psutil
from PyQt6.QtCore import (
    QEasingCurve,
    QLockFile,
    QPoint,
    QPropertyAnimation,
    QRectF,
    Qt,
    QThread,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QFont,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PyQt6.QtWidgets import (
    QApplication,
    QGraphicsDropShadowEffect,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

# ---------------------------------------------------------------------------
# Constants & Config
# ---------------------------------------------------------------------------

APP_NAME = "GlassPulse"
CONFIG_PATH = Path.home() / ".glasspulse_config.json"

DEFAULT_CONFIG = {
    "track_metered_wifi": True,
    "track_usb_tether": True,
    "poll_interval_ms": 3000,
    "dark_mode": True,
    "taskbar_mode": True,
    "custom_x": None,
    "custom_y": None,
}

# Hide spawned PowerShell / console windows on Windows
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

MOBILE_KEYWORDS = (
    "wwan",
    "cellular",
    "mobile broadband",
    "lte",
    "5g",
    "4g",
    "hspa",
    "gprs",
    "umts",
    "cdma",
    "gsm",
    "sierra",
    "quectel",
    "fibocom",
    "telit",
    "intel(r) xmm",
    "qualcomm snapdragon x",
)

USB_TETHER_KEYWORDS = (
    "remote ndis",
    "rndis",
    "usb ethernet",
    "apple mobile device",
    "iphone",
    "ipad",
    "android",
    "tether",
    "usbrndis",
)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        if CONFIG_PATH.exists():
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
    except Exception:
        pass
    return cfg


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Label Readability Shadow (for completely translucent glass over any bg)
# ---------------------------------------------------------------------------


def add_soft_text_shadow(label: QLabel, blur: float = 8.0, alpha: int = 190) -> None:
    shadow = QGraphicsDropShadowEffect(label)
    shadow.setBlurRadius(blur)
    shadow.setOffset(0.0, 1.0)
    shadow.setColor(QColor(255, 255, 255, alpha))
    label.setGraphicsEffect(shadow)


# ---------------------------------------------------------------------------
# Windows Startup Helper
# ---------------------------------------------------------------------------


def get_startup_shortcut_path() -> Optional[Path]:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return (
        Path(appdata)
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
        / f"{APP_NAME}.lnk"
    )


def is_autostart_enabled() -> bool:
    p = get_startup_shortcut_path()
    return bool(p and p.exists())


def set_autostart(enabled: bool) -> bool:
    """Create or remove a shortcut in the current user's Windows Startup folder."""
    if sys.platform != "win32":
        return False
    shortcut = get_startup_shortcut_path()
    if shortcut is None:
        return False
    try:
        if not enabled:
            if shortcut.exists():
                shortcut.unlink()
            return True

        script_path = Path(__file__).resolve()
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        target = str(pythonw if pythonw.exists() else sys.executable)
        ps_cmd = (
            f"$s=(New-Object -COM WScript.Shell).CreateShortcut('{shortcut}');"
            f"$s.TargetPath='{target}';"
            f"$s.Arguments='\"{script_path}\"';"
            f"$s.WorkingDirectory='{script_path.parent}';"
            f"$s.Description='{APP_NAME} Mobile Data Monitor';"
            "$s.Save()"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
            check=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=10,
        )
        return shortcut.exists()
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Mobile Network Detection
# ---------------------------------------------------------------------------


@dataclass
class NetworkStatus:
    is_mobile: bool
    connection_label: str  # e.g. "Cellular", "Metered Wi-Fi", "USB Tether", "Offline"
    profile_name: str
    interface_names: tuple[str, ...]  # matching psutil interface names


_WIN_PROBE_BODY = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType = WindowsRuntime] | Out-Null

function Get-NetProbeJson {
    $result = @{
        is_wwan = $false
        is_metered = $false
        profile_name = ''
        default_alias = ''
        active_adapters = @()
    }
    try {
        $profile = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
        if ($null -ne $profile) {
            $result.profile_name = [string]$profile.ProfileName
            $result.is_wwan = [bool]$profile.IsWwanConnectionProfile
            $cost = $profile.GetConnectionCost()
            if ($null -ne $cost) {
                $ct = [string]$cost.NetworkCostType
                if ($ct -eq 'Fixed' -or $ct -eq 'Variable') {
                    $result.is_metered = $true
                }
            }
            $na = $profile.NetworkAdapter
            if ($null -ne $na) {
                $guid = [string]$na.NetworkAdapterId
                if ($guid) {
                    $adapter = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() |
                        Where-Object { $_.Id -and ($_.Id.ToLower().Trim('{}') -eq $guid.ToLower().Trim('{}')) } |
                        Select-Object -First 1
                    if ($null -ne $adapter) {
                        $result.default_alias = [string]$adapter.Name
                    }
                }
            }
        }
    } catch {}

    # Fast .NET adapter enumeration (no slow Get-NetAdapter / Get-NetRoute CIM cold start)
    try {
        $nis = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() |
            Where-Object { $_.OperationalStatus -eq 'Up' -and $_.NetworkInterfaceType -ne 'Loopback' }
        foreach ($ni in $nis) {
            $result.active_adapters += @{
                name = [string]$ni.Name
                desc = [string]$ni.Description
                media = [string]$ni.NetworkInterfaceType
            }
        }
    } catch {}

    return ($result | ConvertTo-Json -Compress -Depth 4)
}

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line -or $line -eq 'EXIT') { break }
    [Console]::Out.WriteLine((Get-NetProbeJson))
    [Console]::Out.Flush()
}
"""


def _parse_probe_json(
    raw: str,
    stats: dict,
    up_ifaces: list[str],
    track_metered_wifi: bool,
    track_usb_tether: bool,
) -> NetworkStatus:
    if not raw:
        return NetworkStatus(False, "Unknown", "", tuple(up_ifaces))

    data = json.loads(raw)
    is_wwan = bool(data.get("is_wwan", False))
    is_metered = bool(data.get("is_metered", False))
    profile_name = str(data.get("profile_name", "") or "").strip()
    default_alias = str(data.get("default_alias", "") or "").strip()
    adapters = data.get("active_adapters", [])
    if isinstance(adapters, dict):
        adapters = [adapters]

    matched_cellular: list[str] = []
    matched_usb: list[str] = []
    matched_wifi: list[str] = []

    for ad in adapters:
        name = str(ad.get("name", ""))
        desc = str(ad.get("desc", "")).lower()
        media = str(ad.get("media", "")).lower()
        combined = f"{name.lower()} {desc} {media}"

        if any(k in combined for k in MOBILE_KEYWORDS) or "wwan" in media or "wireless80211" not in media and "cellular" in combined:
            matched_cellular.append(name)
        elif any(k in combined for k in USB_TETHER_KEYWORDS):
            matched_usb.append(name)
        elif "wireless80211" in media or "802.11" in media or "wi-fi" in combined or "wireless" in combined:
            matched_wifi.append(name)

    def _valid_psutil(names: list[str]) -> tuple[str, ...]:
        if default_alias and default_alias in stats and stats[default_alias].isup:
            return (default_alias,)
        picked = [n for n in names if n in stats and stats[n].isup]
        if picked:
            return (picked[0],)
        skip = ("vethernet", "wsl", "hyper-v", "vmware", "virtualbox", "loopback", "bluetooth")
        filtered = [n for n in up_ifaces if not any(s in n.lower() for s in skip)]
        return (filtered[0],) if filtered else tuple(up_ifaces[:1])

    if is_wwan or matched_cellular:
        return NetworkStatus(
            True,
            "Cellular",
            profile_name or "Mobile Network",
            _valid_psutil(matched_cellular),
        )

    if track_usb_tether and matched_usb:
        return NetworkStatus(
            True,
            "USB Tether",
            profile_name or "Mobile Hotspot",
            _valid_psutil(matched_usb),
        )

    if track_metered_wifi and is_metered:
        target = matched_wifi if matched_wifi else [a.get("name", "") for a in adapters]
        return NetworkStatus(
            True,
            "Metered",
            profile_name or "Metered Hotspot",
            _valid_psutil([t for t in target if t]),
        )

    return NetworkStatus(False, "Wi-Fi / LAN", profile_name, tuple(up_ifaces))


class NetworkWatcherWorker(QThread):
    """Fast persistent background watcher (~10ms per poll after initial start)."""

    status_updated = pyqtSignal(object)  # NetworkStatus

    def __init__(self, config: dict, parent=None) -> None:
        super().__init__(parent)
        self._config = config
        self._running = True
        self._proc: Optional[subprocess.Popen] = None

    def stop(self) -> None:
        self._running = False
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write("EXIT\n")
                    proc.stdin.flush()
                proc.terminate()
            except Exception:
                pass
        self.wait(2500)

    def _start_ps(self) -> Optional[subprocess.Popen]:
        if sys.platform != "win32":
            return None
        try:
            return subprocess.Popen(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle",
                    "Hidden",
                    "-Command",
                    _WIN_PROBE_BODY,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            return None

    def _query_once(self) -> NetworkStatus:
        stats = psutil.net_if_stats()
        up_ifaces = [name for name, st in stats.items() if st.isup and "loopback" not in name.lower()]
        if not up_ifaces:
            return NetworkStatus(False, "Offline", "", ())
        if sys.platform != "win32":
            return NetworkStatus(False, "Desktop", "Non-Windows", tuple(up_ifaces))

        if self._proc is None or self._proc.poll() is not None:
            self._proc = self._start_ps()
        if self._proc is None or not self._proc.stdin or not self._proc.stdout:
            return NetworkStatus(False, "Unknown", "", tuple(up_ifaces))

        try:
            self._proc.stdin.write("CHECK\n")
            self._proc.stdin.flush()
            raw = self._proc.stdout.readline().strip()
            return _parse_probe_json(
                raw,
                stats,
                up_ifaces,
                bool(self._config.get("track_metered_wifi", True)),
                bool(self._config.get("track_usb_tether", True)),
            )
        except Exception:
            try:
                self._proc.terminate()
            except Exception:
                pass
            self._proc = None
            return NetworkStatus(False, "Unknown", "", tuple(up_ifaces))

    def run(self) -> None:
        # Check immediately on launch
        last_up: tuple[str, ...] = ()
        while self._running:
            status = self._query_once()
            self.status_updated.emit(status)

            # Sleep up to 1.5s, but wake instantly if any interface goes Up or Down
            for _ in range(15):
                if not self._running:
                    break
                time.sleep(0.1)
                stats = psutil.net_if_stats()
                cur_up = tuple(
                    sorted(n for n, st in stats.items() if st.isup and "loopback" not in n.lower())
                )
                if cur_up != last_up:
                    last_up = cur_up
                    break


# ---------------------------------------------------------------------------
# Formatting Helpers
# ---------------------------------------------------------------------------


def format_bytes(num_bytes: float) -> tuple[str, str]:
    """Return (value_str, unit_str) in decimal SI units (matches mobile carriers/phones)."""
    if num_bytes < 1024:
        return f"{int(num_bytes)}", "B"
    if num_bytes < 1024**2:
        return f"{num_bytes / 1024:.1f}", "KB"
    if num_bytes < 1024**3:
        val = num_bytes / (1024**2)
        return (f"{val:.1f}" if val < 100 else f"{val:.0f}"), "MB"
    return f"{num_bytes / (1024**3):.2f}", "GB"


def format_speed(bytes_per_sec: float) -> str:
    if bytes_per_sec < 1024:
        return f"{int(bytes_per_sec)} B/s"
    if bytes_per_sec < 1024**2:
        return f"{bytes_per_sec / 1024:.0f} KB/s"
    return f"{bytes_per_sec / (1024**2):.1f} MB/s"


def format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def build_tray_icon() -> QIcon:
    """Create a sleek liquid-glass inspired droplet/pulse icon programmatically."""
    size = 64
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)

    grad = QLinearGradient(8, 6, 56, 58)
    grad.setColorAt(0.0, QColor(125, 211, 252, 245))
    grad.setColorAt(0.55, QColor(56, 189, 248, 240))
    grad.setColorAt(1.0, QColor(129, 140, 248, 240))

    p.setBrush(QBrush(grad))
    p.setPen(QPen(QColor(255, 255, 255, 190), 2.5))
    p.drawRoundedRect(QRectF(8, 8, 48, 48), 16, 16)

    gloss = QLinearGradient(0, 10, 0, 34)
    gloss.setColorAt(0.0, QColor(255, 255, 255, 160))
    gloss.setColorAt(1.0, QColor(255, 255, 255, 0))
    p.setBrush(QBrush(gloss))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(QRectF(12, 11, 40, 20), 10, 10)

    p.setBrush(QBrush(QColor(255, 255, 255, 240)))
    p.drawRoundedRect(QRectF(19, 36, 6, 11), 2, 2)
    p.drawRoundedRect(QRectF(29, 29, 6, 18), 2, 2)
    p.drawRoundedRect(QRectF(39, 22, 6, 25), 2, 2)

    p.end()
    return QIcon(pix)


# ---------------------------------------------------------------------------
# Compac Overlay
# ---------------------------------------------------------------------------



def system_prefers_dark() -> bool:
    """Read the Windows app theme preference, falling back to the Qt palette."""
    if sys.platform == "win32":
        try:
            import winreg
            key_path = r"Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                apps_use_light, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(apps_use_light) == 0
        except (OSError, ImportError, ValueError):
            pass
    app = QApplication.instance()
    if app is not None:
        return app.palette().color(QPalette.ColorRole.Window).lightness() < 128
    return True


def is_fullscreen_or_presentation_active() -> bool:
    """Return whether Windows reports a fullscreen app or presentation mode."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        state = ctypes.c_int()
        result = ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state))
        # QUNS_BUSY, QUNS_RUNNING_D3D_FULL_SCREEN, QUNS_PRESENTATION_MODE
        return result == 0 and state.value in (2, 3, 4)
    except Exception:
        return False



def pin_window_to_all_virtual_desktops(hwnd: int) -> bool:
    """Best-effort pinning through Windows' undocumented VirtualDesktop COM API.

    Windows exposes no supported public API for pinning a window to every
    virtual desktop. This uses the same private Shell interfaces used by
    desktop-management utilities and may need adjustment after Windows updates.
    """
    if sys.platform != "win32" or not hwnd:
        return False

    import ctypes
    import uuid

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    def make_guid(value: str) -> GUID:
        return GUID.from_buffer_copy(uuid.UUID(value).bytes_le)

    def method(ptr, index, restype, argtypes):
        vtable = ctypes.cast(
            ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
        ).contents
        return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[index])

    def release(ptr):
        if ptr and ptr.value:
            method(ptr, 2, ctypes.c_ulong, [])(ptr)

    shell = ctypes.c_void_p()
    view_collection = ctypes.c_void_p()
    pinned_apps = ctypes.c_void_p()
    app_view = ctypes.c_void_p()
    initialized = False

    clsid_immersive_shell = make_guid("C2F03A33-21F5-47FA-B4BB-156362A2F239")
    clsid_pinned_apps = make_guid("B5A399E7-1C87-46B8-88E9-FC5747B171BD")
    iid_service_provider = make_guid("6D5140C1-7436-11CE-8034-00AA006009FA")
    iid_view_collection = make_guid("1841C6D7-4F9D-42C0-AF41-8747538F10E5")
    iid_pinned_apps = make_guid("4CE81583-1E4C-4632-A621-07A53543148F")

    ole32 = ctypes.OleDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_uint,
        ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long

    def check(hr):
        if hr < 0:
            raise OSError(f"Windows virtual desktop COM call failed: 0x{hr & 0xFFFFFFFF:08X}")

    try:
        hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        initialized = hr >= 0
        # RPC_E_CHANGED_MODE means COM is already initialized on this thread;
        # the existing apartment can still be used.
        if hr < 0 and (hr & 0xFFFFFFFF) != 0x80010106:
            check(hr)

        check(ole32.CoCreateInstance(
            ctypes.byref(clsid_immersive_shell), None, 0x1 | 0x4,
            ctypes.byref(iid_service_provider), ctypes.byref(shell)
        ))

        query_service = method(
            shell, 3, ctypes.c_long,
            [ctypes.POINTER(GUID), ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        )

        check(query_service(
            shell, ctypes.byref(iid_view_collection),
            ctypes.byref(iid_view_collection), ctypes.byref(view_collection)
        ))
        check(query_service(
            shell, ctypes.byref(clsid_pinned_apps),
            ctypes.byref(iid_pinned_apps), ctypes.byref(pinned_apps)
        ))

        get_view = method(
            view_collection, 6, ctypes.c_long,
            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        )
        check(get_view(view_collection, ctypes.c_void_p(hwnd), ctypes.byref(app_view)))

        is_pinned = method(
            pinned_apps, 6, ctypes.c_long,
            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        )
        already_pinned = ctypes.c_int(0)
        check(is_pinned(pinned_apps, app_view, ctypes.byref(already_pinned)))

        if not already_pinned.value:
            pin_view = method(
                pinned_apps, 7, ctypes.c_long, [ctypes.c_void_p]
            )
            check(pin_view(pinned_apps, app_view))

        return True
    except Exception:
        return False
    finally:
        release(app_view)
        release(pinned_apps)
        release(view_collection)
        release(shell)
        if initialized:
            ole32.CoUninitialize()


def dock_to_taskbar(widget: QWidget) -> bool:
    """Place the widget over the taskbar, just left of the system tray."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    u = ctypes.windll.user32
    u.FindWindowW.restype = u.FindWindowExW.restype = wintypes.HWND
    u.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]

    bar = u.FindWindowW("Shell_TrayWnd", None)
    tray = u.FindWindowExW(bar, None, "TrayNotifyWnd", None) if bar else None
    if not tray:
        return False
    hwnd = int(widget.winId())
    b, t, me = wintypes.RECT(), wintypes.RECT(), wintypes.RECT()
    u.GetWindowRect(bar, ctypes.byref(b))
    u.GetWindowRect(tray, ctypes.byref(t))
    u.GetWindowRect(hwnd, ctypes.byref(me))
    if b.bottom - b.top > b.right - b.left:  # vertical taskbar: stay floating
        return False

    def setting(name: str, default: int) -> int:
        import winreg

        try:
            key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                return winreg.QueryValueEx(k, name)[0]
        except OSError:
            return default

    if setting("TaskbarAl", 1) == 0:  # left-aligned icons own that corner: sit by the tray
        x = t.left - (me.right - me.left) - 6
    else:  # far left corner of the taskbar
        x = b.left + round(4 * widget.devicePixelRatioF())
    y = b.top + ((b.bottom - b.top) - (me.bottom - me.top)) // 2
    # Fullscreen handling is managed by the overlay so it can fade as one unit.
    if is_fullscreen_or_presentation_active():
        return True
    # HWND_TOPMOST, SWP_NOSIZE | SWP_NOACTIVATE
    u.SetWindowPos(hwnd, -1, x, y, 0, 0, 0x0001 | 0x0010)
    return True


class LiquidGlassOverlay(QWidget):
    request_toggle_taskbar = pyqtSignal(bool)
    request_reset = pyqtSignal()
    request_hide_manual = pyqtSignal()
    request_snap_top = pyqtSignal()
    request_toggle_metered = pyqtSignal(bool)
    request_toggle_usb = pyqtSignal(bool)
    request_toggle_autostart = pyqtSignal(bool)
    request_quit = pyqtSignal()

    def __init__(self, config: dict) -> None:
        super().__init__()
        self._config = config
        self._drag_offset: Optional[QPoint] = None
        self._pulse_phase = 0.0
        self._system_dark = system_prefers_dark()

        # Displayed metric state (drawn directly in paintEvent for crisp transparency)
        self._time_text = "00:00:00"
        self._net_sub_text = "Waiting…"
        self._data_val_text = "0.0"
        self._data_unit_text = "MB"
        self._speed_text = "↓ 0 B/s"
        self._up_text = "0 B/s"

        self.setWindowTitle(APP_NAME)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        # Pure per-pixel transparency (no opaque Win32 blur box behind corners)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(*((256, 40) if self._docked() else (236, 46)))

        # Use native windowOpacity instead of QGraphicsOpacityEffect so nothing clips
        self._fade_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade_anim.setDuration(140)
        self._fade_anim.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self._fade_anim.finished.connect(self._on_fade_finished)
        self._hiding = False
        self._fullscreen_suppressed = False

        self._pulse_timer = QTimer(self)
        self._pulse_timer.timeout.connect(self._advance_pulse)
        self._pulse_timer.start(80)
        self._theme_timer = QTimer(self)
        self._theme_timer.timeout.connect(self._check_system_theme)
        self._theme_timer.start(1500)

        self._build_hover_buttons()
        self.snap_or_restore_position()

        # The taskbar raises itself when clicked, so keep re-asserting our place
        self._dock_timer = QTimer(self)
        self._dock_timer.timeout.connect(self._keep_docked)
        self._dock_timer.start(200)

        # Retry until Windows accepts the all-desktops pin (for example, if
        # the native window handle was not ready during the first show).
        self._desktop_pin_succeeded = False
        self._desktop_pin_timer = QTimer(self)
        self._desktop_pin_timer.timeout.connect(self._ensure_all_desktops_pin)
        self._desktop_pin_timer.start(2500)

    def _docked(self) -> bool:
        return sys.platform == "win32" and bool(self._config.get("taskbar_mode", True))

    def _keep_docked(self) -> None:
        if not self._docked() or QApplication.activePopupWidget() is not None:
            return

        fullscreen = is_fullscreen_or_presentation_active()
        if fullscreen:
            if not self._fullscreen_suppressed:
                self._fullscreen_suppressed = True
                self.smooth_hide()
            return

        if self._fullscreen_suppressed:
            self._fullscreen_suppressed = False
            self.smooth_show()
            return

        if self.isVisible():
            dock_to_taskbar(self)

    def _ensure_all_desktops_pin(self) -> None:
        if self._desktop_pin_succeeded or not self.isVisible():
            return
        try:
            self._desktop_pin_succeeded = pin_window_to_all_virtual_desktops(
                int(self.winId())
            )
            if self._desktop_pin_succeeded:
                self._desktop_pin_timer.stop()
        except Exception:
            # Pinning is best-effort; normal overlay behavior remains intact.
            pass

    def apply_mode(self) -> None:
        self.setFixedSize(*((256, 40) if self._docked() else (236, 46)))
        for b in (self.btn_close, self.btn_reset):
            b.setVisible(False)
        self.snap_or_restore_position()
        self.update()

    def _paint_docked(self) -> None:
        from PyQt6.QtGui import QCursor

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Alpha 1 keeps the gaps between modules clickable
        p.fillRect(self.rect(), QColor(255, 255, 255, 1))
        cursor = self.mapFromGlobal(QCursor.pos()).toPointF()

        def font(px, bold=False, families=("Segoe UI Variable Text", "Segoe UI")):
            f = QFont()
            f.setFamilies(list(families))
            f.setPixelSize(px)
            if bold:
                f.setWeight(QFont.Weight.DemiBold)
            return f

        def module(x, w):
            r = QRectF(x + 0.5, 1.5, w - 1, self.height() - 3)
            hot = r.contains(cursor)
            if self._is_dark():
                p.setPen(QColor(255, 255, 255, 85 if hot else 55))
                p.setBrush(QColor("#1e1e1e"))
            else:
                p.setPen(QColor(40, 48, 60, 105 if hot else 75))
                p.setBrush(QColor("#f2f4f7"))
            p.drawRoundedRect(r, 4, 4)

        def text(x, y, w, value, f, alpha=255, rgb=None):
            p.setFont(f)
            if rgb is None:
                rgb = (255, 255, 255) if self._is_dark() else (28, 36, 48)
            p.setPen(QColor(*rgb, alpha))
            value = p.fontMetrics().elidedText(value, Qt.TextElideMode.ElideRight, w)
            flags = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
            p.drawText(QRectF(x, y, w, 16), int(flags), value)

        value, small = font(12, True), font(11)
        icon = font(10, families=("Segoe Fluent Icons", "Segoe MDL2 Assets"))

        module(0, 76)
        text(9, 5, 62, f"{self._data_val_text} {self._data_unit_text}", value)
        text(9, 20, 62, "Data used", small, 197)

        module(80, 92)
        text(88, 5, 12, "\uE74B", icon, rgb=(96, 205, 255))
        text(103, 5, 66, self._speed_text[2:], font(12))
        text(88, 20, 12, "\uE74A", icon, rgb=(96, 205, 255))
        text(103, 20, 66, self._up_text, small, 197)

        module(176, 80)
        text(185, 5, 66, self._time_text, value)
        text(185, 20, 66, self._net_sub_text, small, 197)
        p.end()

    def _is_dark(self) -> bool:
        return self._system_dark

    def _apply_button_theme(self) -> None:
        if self._is_dark():
            style = """
                QPushButton {
                    background: rgba(45, 55, 72, 210);
                    color: #E2E8F0;
                    border: 1px solid rgba(148, 163, 184, 80);
                    border-radius: 0px;
                    font-size: 9px;
                    font-weight: 700;
                }
                QPushButton:hover {
                    background: rgba(71, 85, 105, 235);
                    color: #F8FAFC;
                }
            """
        else:
            style = """
                QPushButton {
                    background: rgba(241, 245, 249, 225);
                    color: #1E293B;
                    border: 1px solid rgba(100, 116, 139, 100);
                    border-radius: 0px;
                    font-size: 9px;
                    font-weight: 700;
                }
                QPushButton:hover {
                    background: #FFFFFF;
                    color: #0F172A;
                }
            """
        for button in (self.btn_close, self.btn_reset):
            button.setStyleSheet(style)

    def _build_hover_buttons(self) -> None:
        self.btn_close = QPushButton("×", self)
        self.btn_close.setFixedSize(14, 14)
        self.btn_close.move(219, 2)
        self.btn_close.setToolTip("Hide until next reconnect")
        self.btn_close.clicked.connect(self.request_hide_manual.emit)
        self.btn_close.setVisible(False)

        self.btn_reset = QPushButton("↺", self)
        self.btn_reset.setFixedSize(14, 14)
        self.btn_reset.move(219, 16)
        self.btn_reset.setToolTip("Reset session counter")
        self.btn_reset.clicked.connect(self.request_reset.emit)
        self.btn_reset.setVisible(False)
        self._apply_button_theme()

    def refresh_theme(self) -> None:
        self._apply_button_theme()
        self.update()

    def _check_system_theme(self) -> None:
        dark = system_prefers_dark()
        if dark != self._system_dark:
            self._system_dark = dark
            self.refresh_theme()

    def _advance_pulse(self) -> None:
        import math

        if self.isVisible():
            self._pulse_phase = (self._pulse_phase + 0.14) % (2 * math.pi)
            self.update()

    def update_metrics(
        self,
        elapsed_seconds: float,
        total_bytes: float,
        dl_bps: float,
        ul_bps: float,
        label: str,
        profile: str,
    ) -> None:
        self._time_text = format_duration(elapsed_seconds)
        val, unit = format_bytes(total_bytes)
        self._data_val_text = val
        self._data_unit_text = unit
        self._speed_text = f"↓ {format_speed(dl_bps)}"
        self._up_text = format_speed(ul_bps)

        sub = label
        if profile and profile.lower() not in label.lower():
            short = profile if len(profile) <= 10 else profile[:9] + "…"
            sub = f"{label} · {short}"
        self._net_sub_text = sub
        self.update()

    def smooth_show(self) -> None:
        if self._fullscreen_suppressed:
            return
        self._hiding = False
        self.snap_or_restore_position()
        if not self.isVisible():
            self.setWindowOpacity(0.0)
            self.show()
        self._ensure_all_desktops_pin()
        self.raise_()
        self._keep_docked()
        self._fade_anim.stop()
        self._fade_anim.setStartValue(self.windowOpacity())
        self._fade_anim.setEndValue(1.0)
        self._fade_anim.start()

    def smooth_hide(self) -> None:
        if not self.isVisible() or self._hiding:
            return
        self._hiding = True
        self._fade_anim.stop()
        self._fade_anim.setStartValue(self.windowOpacity())
        self._fade_anim.setEndValue(0.0)
        self._fade_anim.start()

    def _on_fade_finished(self) -> None:
        if self._hiding:
            self._hiding = False
            self.hide()

    def snap_or_restore_position(self) -> None:
        if self._docked() and dock_to_taskbar(self):
            return
        screen = QApplication.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        cx = self._config.get("custom_x")
        cy = self._config.get("custom_y")
        if (
            isinstance(cx, int)
            and isinstance(cy, int)
            and geo.left() <= cx <= geo.right() - self.width()
            and geo.top() <= cy <= geo.bottom() - self.height()
        ):
            self.move(cx, cy)
        else:
            x = geo.left() + (geo.width() - self.width()) // 2
            y = geo.top() + 10
            self.move(x, y)

    def snap_to_top_center(self) -> None:
        self._config["custom_x"] = None
        self._config["custom_y"] = None
        save_config(self._config)
        self.snap_or_restore_position()

    def _draw_text(
        self,
        painter: QPainter,
        rect: QRectF,
        flags: int,
        text: str,
        color: QColor,
    ) -> None:
        """Draw pure black text with no shadow or halo."""
        painter.setPen(color)
        painter.drawText(rect, flags, text)

    # Sharp-edged comfortable dark/light translucent widget painting
    def paintEvent(self, event) -> None:
        import math

        if self._docked():
            self._paint_docked()
            return

        dark = self._is_dark()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)

        # 1. Sharp translucent background with comfortable slate tones
        if dark:
            base_grad = QLinearGradient(0, 0, self.width(), self.height())
            base_grad.setColorAt(0.0, QColor(24, 30, 41, 212))
            base_grad.setColorAt(0.5, QColor(19, 24, 33, 204))
            base_grad.setColorAt(1.0, QColor(22, 27, 38, 214))
            border_color = QColor(148, 163, 184, 95)
            divider_color = QColor(148, 163, 184, 65)
            ink_main = QColor(232, 237, 243, 255)
            ink_sub = QColor(168, 179, 194, 240)
            dot_color = QColor(110, 210, 155, 250)
            dot_halo = QColor(110, 210, 155)
            sheen_top = QColor(255, 255, 255, 16)
        else:
            base_grad = QLinearGradient(0, 0, self.width(), self.height())
            base_grad.setColorAt(0.0, QColor(248, 250, 252, 210))
            base_grad.setColorAt(0.5, QColor(241, 245, 249, 200))
            base_grad.setColorAt(1.0, QColor(244, 247, 251, 212))
            border_color = QColor(71, 85, 105, 105)
            divider_color = QColor(100, 116, 139, 75)
            ink_main = QColor(24, 30, 40, 255)
            ink_sub = QColor(71, 85, 105, 240)
            dot_color = QColor(34, 156, 104, 250)
            dot_halo = QColor(34, 156, 104)
            sheen_top = QColor(255, 255, 255, 65)

        painter.fillRect(rect, base_grad)

        # Subtle top edge sheen inside sharp rectangle
        sheen = QLinearGradient(0, 1, 0, self.height() * 0.42)
        sheen.setColorAt(0.0, sheen_top)
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.fillRect(QRectF(1, 1, self.width() - 2, self.height() * 0.42), sheen)

        # 3. Crisp vertical divider
        painter.setPen(QPen(divider_color, 1.0))
        painter.drawLine(116, 10, 116, 36)

        # 4. Crisp metrics drawn directly
        font_val = QFont("Segoe UI Variable Display", 11, QFont.Weight.Bold)
        font_val.setStyleHint(QFont.StyleHint.SansSerif)
        font_sub = QFont("Segoe UI", 7, QFont.Weight.Medium)
        font_unit = QFont("Segoe UI", 8, QFont.Weight.Bold)

        left_align = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        # Left column: Elapsed time + network label
        painter.setFont(font_val)
        self._draw_text(
            painter, QRectF(23, 6, 90, 21), left_align, self._time_text, ink_main
        )
        painter.setFont(font_sub)
        self._draw_text(
            painter, QRectF(23, 25, 90, 14), left_align, self._net_sub_text, ink_sub
        )

        # Right column: Data consumed + unit + live download speed
        painter.setFont(font_val)
        fm_val = painter.fontMetrics()
        val_width = fm_val.horizontalAdvance(self._data_val_text)
        self._draw_text(
            painter, QRectF(124, 6, 86, 21), left_align, self._data_val_text, ink_main
        )
        painter.setFont(font_unit)
        self._draw_text(
            painter,
            QRectF(124 + val_width + 3, 7, 36, 19),
            left_align,
            self._data_unit_text,
            ink_sub,
        )
        painter.setFont(font_sub)
        self._draw_text(
            painter, QRectF(124, 25, 86, 14), left_align, self._speed_text, ink_sub
        )

        # 5. Crisp sharp 1px outer border
        painter.setPen(QPen(border_color, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(rect)

        painter.end()

    # Hover controls
    def enterEvent(self, event) -> None:
        self.btn_close.setVisible(not self._docked())
        self.btn_reset.setVisible(not self._docked())
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self.btn_close.setVisible(False)
        self.btn_reset.setVisible(False)
        super().leaveEvent(event)

    # Dragging & double-click snap
    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and not self._docked():
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
        elif event.button() == Qt.MouseButton.RightButton:
            self._show_context_menu(event.globalPosition().toPoint())
            event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag_offset is not None:
            pos = self.pos()
            self._config["custom_x"] = pos.x()
            self._config["custom_y"] = pos.y()
            save_config(self._config)
            self._drag_offset = None
            event.accept()

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and not self._docked():
            self.request_snap_top.emit()
            event.accept()

    def _show_context_menu(self, global_pos: QPoint) -> None:
        # Native menu appearance follows the Windows system theme.
        menu = QMenu(self)
        act_reset = menu.addAction("Reset Session Counter")
        act_reset.triggered.connect(self.request_reset.emit)

        act_bar = menu.addAction("Dock in Taskbar")
        act_bar.setCheckable(True)
        act_bar.setChecked(self._docked())
        act_bar.toggled.connect(self.request_toggle_taskbar.emit)

        menu.addSeparator()
        act_hide = menu.addAction("Hide Until Next Reconnect")
        act_hide.triggered.connect(self.request_hide_manual.emit)
        act_quit = menu.addAction("Quit GlassPulse")
        act_quit.triggered.connect(self.request_quit.emit)
        menu.exec(global_pos)


# Main Application Controller (Watcher + Session Meter + System Tray)
# ---------------------------------------------------------------------------


class GlassPulseController:
    def __init__(self, app: QApplication) -> None:
        self.app = app
        self.app.setQuitOnLastWindowClosed(False)
        self.config = load_config()

        self._connected_mobile = False
        self._manually_hidden = False
        self._preview_mode = False
        self._disconnect_misses = 0
        self._current_status = NetworkStatus(False, "Offline", "", ())
        self._session_start_mono: Optional[float] = None
        self._session_bytes_total = 0.0
        self._last_counters: dict[str, tuple[int, int]] = {}
        self._last_sample_mono = time.monotonic()

        self.overlay = LiquidGlassOverlay(self.config)
        self.overlay.request_reset.connect(self.reset_session)
        self.overlay.request_hide_manual.connect(self._manual_hide)
        self.overlay.request_snap_top.connect(self.overlay.snap_to_top_center)
        self.overlay.request_toggle_metered.connect(self._set_track_metered)
        self.overlay.request_toggle_usb.connect(self._set_track_usb)
        self.overlay.request_toggle_autostart.connect(self._set_autostart)
        self.overlay.request_quit.connect(self.quit)
        self.overlay.request_toggle_taskbar.connect(self._set_taskbar_mode)

        self._build_tray()

        self.meter_timer = QTimer()
        self.meter_timer.timeout.connect(self._sample_usage)
        self.meter_timer.start(1000)

        # Re-assert overlay position & visibility when display wakes up / changes geometry
        screen = self.app.primaryScreen()
        if screen is not None:
            screen.availableGeometryChanged.connect(self._on_screen_changed)
        self.app.screenAdded.connect(lambda _s: self._on_screen_changed())

        self.watcher = NetworkWatcherWorker(self.config)
        self.watcher.status_updated.connect(self._on_network_status)
        self.watcher.start()

    def _on_screen_changed(self, *_args) -> None:
        self.overlay.snap_or_restore_position()
        if (self._connected_mobile or self._preview_mode) and not self._manually_hidden:
            if not self.overlay.isVisible():
                self.overlay.smooth_show()
            self.overlay.raise_()

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(build_tray_icon(), self.app)
        self.tray.setToolTip(f"{APP_NAME} — Waiting for mobile network")

        menu = QMenu()
        self.act_preview = QAction("Preview Overlay (Test Mode)", menu)
        self.act_preview.setCheckable(True)
        self.act_preview.toggled.connect(self._toggle_preview)
        menu.addAction(self.act_preview)

        act_reset = QAction("Reset Session Counter", menu)
        act_reset.triggered.connect(self.reset_session)
        menu.addAction(act_reset)

        act_snap = QAction("Snap to Top Center", menu)
        act_snap.triggered.connect(self.overlay.snap_to_top_center)
        menu.addAction(act_snap)
        self.act_snap = act_snap
        act_snap.setEnabled(not self.overlay._docked())

        self.act_taskbar = QAction("Dock in Taskbar", menu)
        self.act_taskbar.setCheckable(True)
        self.act_taskbar.setChecked(self.overlay._docked())
        self.act_taskbar.toggled.connect(self._set_taskbar_mode)
        menu.addAction(self.act_taskbar)

        menu.addSeparator()

        self.act_metered = QAction("Include Metered Wi-Fi Hotspots", menu)
        self.act_metered.setCheckable(True)
        self.act_metered.setChecked(bool(self.config.get("track_metered_wifi", True)))
        self.act_metered.toggled.connect(self._set_track_metered)
        menu.addAction(self.act_metered)

        self.act_usb = QAction("Include USB Tethering", menu)
        self.act_usb.setCheckable(True)
        self.act_usb.setChecked(bool(self.config.get("track_usb_tether", True)))
        self.act_usb.toggled.connect(self._set_track_usb)
        menu.addAction(self.act_usb)

        self.act_autostart = QAction("Start with Windows", menu)
        self.act_autostart.setCheckable(True)
        self.act_autostart.setChecked(is_autostart_enabled())
        self.act_autostart.toggled.connect(self._set_autostart)
        menu.addAction(self.act_autostart)

        menu.addSeparator()

        act_quit = QAction(f"Quit {APP_NAME}", menu)
        act_quit.triggered.connect(self.quit)
        menu.addAction(act_quit)

        self.tray.setContextMenu(menu)
        self.tray.show()

    def _on_network_status(self, status: NetworkStatus) -> None:
        self._current_status = status

        if self._preview_mode:
            if not self.overlay.isVisible():
                self.overlay.smooth_show()
            return

        if status.is_mobile:
            self._disconnect_misses = 0
            if not self._connected_mobile:
                self._connected_mobile = True
                self._manually_hidden = False
                self._start_new_session(status.interface_names)
                self.overlay.smooth_show()
            elif not self._manually_hidden:
                if not self.overlay.isVisible():
                    self.overlay.smooth_show()
                self.overlay.raise_()
            self.tray.setToolTip(
                f"{APP_NAME} — {status.connection_label} connected"
            )
        else:
            # Ignore transient probe failures during screen-off / Modern Standby
            if status.connection_label == "Unknown":
                return
            if self._connected_mobile:
                self._disconnect_misses += 1
                # Require 3 consecutive confirmed non-mobile polls (~9s) before closing
                if self._disconnect_misses < 3:
                    return
                self._disconnect_misses = 0
                self._connected_mobile = False
                self._manually_hidden = False
                self._session_start_mono = None
                self._session_bytes_total = 0.0
                self._last_counters.clear()
                self.overlay.smooth_hide()
            self.tray.setToolTip(f"{APP_NAME} — Waiting for mobile network")

    def _start_new_session(self, interface_names: tuple[str, ...]) -> None:
        self._session_start_mono = time.monotonic()
        self._session_bytes_total = 0.0
        self._last_sample_mono = time.monotonic()
        self._last_counters = self._read_counters(interface_names)

    def _read_counters(self, interface_names: tuple[str, ...]) -> dict[str, tuple[int, int]]:
        all_io = psutil.net_io_counters(pernic=True)
        out: dict[str, tuple[int, int]] = {}
        names = interface_names if interface_names else tuple(all_io.keys())
        for name in names:
            if name in all_io:
                io = all_io[name]
                out[name] = (io.bytes_recv, io.bytes_sent)
        return out

    def _sample_usage(self) -> None:
        active = self._connected_mobile or self._preview_mode
        if not active or self._session_start_mono is None:
            return

        now = time.monotonic()
        dt = max(0.1, now - self._last_sample_mono)
        self._last_sample_mono = now

        ifaces = self._current_status.interface_names
        if self._preview_mode and not ifaces:
            ifaces = tuple(psutil.net_io_counters(pernic=True).keys())

        current = self._read_counters(ifaces)
        delta_dl = 0
        delta_ul = 0

        for name, (rx, tx) in current.items():
            if name in self._last_counters:
                prev_rx, prev_tx = self._last_counters[name]
                d_rx = rx - prev_rx
                d_tx = tx - prev_tx
                if d_rx > 0:
                    delta_dl += d_rx
                if d_tx > 0:
                    delta_ul += d_tx

        self._last_counters = current
        self._session_bytes_total += delta_dl + delta_ul

        elapsed = now - self._session_start_mono
        label = (
            "Preview"
            if (self._preview_mode and not self._connected_mobile)
            else self._current_status.connection_label
        )
        profile = self._current_status.profile_name

        self.overlay.update_metrics(
            elapsed_seconds=elapsed,
            total_bytes=self._session_bytes_total,
            dl_bps=delta_dl / dt,
            ul_bps=delta_ul / dt,
            label=label,
            profile=profile,
        )

    def reset_session(self) -> None:
        self._start_new_session(self._current_status.interface_names)
        self.overlay.update_metrics(
            elapsed_seconds=0.0,
            total_bytes=0.0,
            dl_bps=0.0,
            ul_bps=0.0,
            label=(
                "Preview"
                if (self._preview_mode and not self._connected_mobile)
                else self._current_status.connection_label
            ),
            profile=self._current_status.profile_name,
        )

    def _manual_hide(self) -> None:
        if self._preview_mode:
            self.act_preview.setChecked(False)
        else:
            self._manually_hidden = True
            self.overlay.smooth_hide()

    def _toggle_preview(self, enabled: bool) -> None:
        self._preview_mode = enabled
        if enabled:
            if self._session_start_mono is None:
                self._start_new_session(self._current_status.interface_names)
            self.overlay.smooth_show()
        elif not self._connected_mobile:
            self._session_start_mono = None
            self._session_bytes_total = 0.0
            self._last_counters.clear()
            self.overlay.smooth_hide()

    def _set_taskbar_mode(self, enabled: bool) -> None:
        self.config["taskbar_mode"] = bool(enabled)
        save_config(self.config)
        self.act_taskbar.blockSignals(True)
        self.act_taskbar.setChecked(bool(enabled))
        self.act_taskbar.blockSignals(False)
        self.act_snap.setEnabled(not enabled)
        self.overlay.apply_mode()

    def _set_track_metered(self, enabled: bool) -> None:
        self.config["track_metered_wifi"] = enabled
        save_config(self.config)
        self.act_metered.setChecked(enabled)

    def _set_track_usb(self, enabled: bool) -> None:
        self.config["track_usb_tether"] = enabled
        save_config(self.config)
        self.act_usb.setChecked(enabled)

    def _set_autostart(self, enabled: bool) -> None:
        ok = set_autostart(enabled)
        self.act_autostart.blockSignals(True)
        self.act_autostart.setChecked(is_autostart_enabled() if not ok else enabled)
        self.act_autostart.blockSignals(False)

    def quit(self) -> None:
        self.meter_timer.stop()
        self.watcher.stop()
        self.tray.hide()
        self.app.quit()


def main() -> int:
    # Single-instance guard so running the script/bat twice never spawns duplicates
    lock_path = str(Path.home() / ".glasspulse.lock")
    lock = QLockFile(lock_path)
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):
        return 0

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    _controller = GlassPulseController(app)
    exit_code = app.exec()
    lock.unlock()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
# GlassPulse

A compact Windows overlay that tracks your mobile data usage while you're on cellular, USB tethering or a metered Wi-Fi hotspot.

<!-- Add a screenshot: save it as screenshot.png in the repo, then uncomment the next line -->
<!-- ![GlassPulse screenshot](screenshot.png) -->

## Features

- **Live stats:** data used this session, transfer speed and connection time
- **Automatic detection:** appears on a mobile connection and hides after it disconnects
- **Two layouts:** docked in the taskbar (default) or a draggable floating widget
- **Light and dark:** follows the Windows app theme
- **Stays out of the way:** hides during fullscreen apps and presentations
- **System tray menu:** preview mode, session reset, detection options and Start with Windows

## Requirements

- Windows 10 or 11
- [Python](https://www.python.org/downloads/) 3.9 or newer, added to PATH
- [PyQt6](https://pypi.org/project/PyQt6/) 6.6+ and [psutil](https://pypi.org/project/psutil/) 5.9+

## Installation

```bash
git clone https://github.com/khelilokba67/data-monitor.git
cd data-monitor
```

### Quick start

Double-click `install_and_run_bat.bat`. It installs the dependencies and launches GlassPulse in the background.

### Manual setup

```bash
python -m pip install "PyQt6>=6.6.0" "psutil>=5.9.0"
pythonw mobile_data_monitor.py
```

Use `python` instead of `pythonw` to see error messages in the terminal.

## Usage

GlassPulse runs in the system tray. The overlay appears when a mobile network is detected. To test it without one, right-click the tray icon and choose **Preview Overlay (Test Mode)**.

| Action | How |
|---|---|
| Open the full menu | Right-click the tray icon |
| Reset the session counter | Right-click the overlay or tray icon |
| Hide until the next reconnect | Right-click the overlay |
| Switch layout | Toggle **Dock in Taskbar** |
| Move the floating widget | Drag it |
| Snap back to top center | Double-click the floating widget |
| Run at login | Tick **Start with Windows** in the tray menu |

## Configuration

Settings are saved to `%USERPROFILE%\.glasspulse_config.json`.

| Key | Default | Description |
|---|---|---|
| `track_metered_wifi` | `true` | Count metered Wi-Fi as mobile |
| `track_usb_tether` | `true` | Count USB tethering as mobile |
| `taskbar_mode` | `true` | Dock the overlay in the taskbar |
| `custom_x`, `custom_y` | `null` | Saved position of the floating widget |

## How it works

A background PowerShell process asks Windows about the current connection (cellular, metered or adapter type). `psutil` reads the byte counters of the matching network adapter, and PyQt6 draws the overlay.

## Limitations

- Usage is counted per session and isn't saved between sessions. Check your carrier for billing figures.
- Units are binary (1 MB = 1,048,576 bytes).
- Pinning to all virtual desktops relies on an undocumented Windows API and may stop working after updates.
- Taskbar docking doesn't apply to vertical taskbars.

## Troubleshooting

- **Nothing appears:** check the tray (including hidden icons), then enable Preview mode.
- **Hotspot not detected:** in Windows Wi-Fi settings, turn on **Metered connection** for that network.
- **`python` not recognized:** reinstall Python and tick **Add python.exe to PATH**.

## Contributing

Issues and pull requests are welcome. Fork the repo, create a branch, commit your changes and open a pull request.

## License

No license has been chosen yet.

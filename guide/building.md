---
description: "Build NetSpeedTray from source on Windows: Python setup, running from source, the tests and the build scripts."
---

# Building from source

## Prerequisites

- [Python 3.13](https://www.python.org/downloads/) - what the release is built and tested with. 3.12 also
  works for running from source; 3.11 no longer does (numpy 2.5 needs 3.12).
- [Git](https://git-scm.com/downloads/)
- [Inno Setup 6](https://jrsoftware.org/isinfo.php) for `build.bat` (`build-exe-only.bat` works without
  it)

## Steps

```powershell
# 1. Clone
git clone https://github.com/erez-c137/NetSpeedTray.git
cd NetSpeedTray

# 2. Virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 3. Dependencies
pip install -r dev-requirements.txt

# 4. Run from source
python src/monitor.py

# 5. Run the tests - point pytest at the tests folder, never the repo root
python -m pytest src/netspeedtray/tests/unit -q

# 6. Build
.\build\build.bat            # installer + portable zip + checksums (unsigned; releases are signed in CI)
.\build\build-exe-only.bat   # exe only (faster iteration)
```

Output lands in `dist/`. On a Python newer than 3.13, if a stable wheel isn't out yet, add `--pre` to the
pip install.

## This guide

The guide is built with [Zensical](https://zensical.org/) from the `guide/` folder and `mkdocs.yml`:

```powershell
pip install -r requirements-docs.txt
zensical serve    # live preview at http://localhost:8000
```

## Built on

[PyQt6](https://www.riverbankcomputing.com/software/pyqt/), [matplotlib](https://matplotlib.org/),
[psutil](https://github.com/giampaolo/psutil), [numpy](https://numpy.org/),
[pywin32](https://github.com/mhammond/pywin32), [PyWinRT](https://github.com/pywinrt/pywinrt),
[LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) (when available) and
[Inno Setup](https://jrsoftware.org/isinfo.php).

## License

NetSpeedTray is licensed under the [GNU GPL v3.0](https://github.com/erez-c137/NetSpeedTray/blob/main/LICENSE).
The app ships with its license (`LICENSE.txt`) and the licenses of everything it bundles
(`THIRD-PARTY-NOTICES.txt`) next to `NetSpeedTray.exe`.

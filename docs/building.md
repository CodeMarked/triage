# Building the Windows installer

PyInstaller freeze + Inno Setup. From repo root, with `.venv` active:

```powershell
pip install -e ".[package]" -c requirements-freeze.txt
.\scripts\build_release.ps1
```

**Output**

- Primary: `dist\installer\Triage_Setup_<version>.exe` (+ `.sha256`)
- Secondary: `dist\installer\Triage_<version>_portable.zip` (+ `.sha256`) — still needs system VLC + FFmpeg

Do not ship `dist\Triage\` alone as the main download. Default ship is unsigned; the `.sha256` sidecar is the integrity check. Optional later: `.\scripts\build_release.ps1 -Sign <cert-thumbprint>`.

**Also**

- Icons: `src/triage/resources/icon.ico` (Inno) and `icon.png`
- Pins: `requirements-freeze.txt` (refresh before bumping deps)
- Reuse freeze: `.\scripts\build_release.ps1 -SkipFreeze`

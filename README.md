# Triage

Local video, audio, and still triage for documentary selects. Windows 10/11.

Playback needs **VLC**. Waveforms, crops, and DNxHR need **FFmpeg**. Originals are never modified.

```powershell
winget install --id VideoLAN.VLC -e
winget install --id Gyan.FFmpeg -e

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
triage
```

Create or open a catalog folder. Linked media stays where it is. Selects land in `export/selects/`. DNxHR in `export/dnxhr/hero|keep/`.

Official build: GitHub Releases — `Triage_Setup_*.exe` plus the `.sha256` sidecar. Unsigned; SmartScreen may warn. Verify the hash. [SECURITY.md](SECURITY.md). Build: [docs/building.md](docs/building.md).

Proprietary — [LICENSE](LICENSE). Third-party: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

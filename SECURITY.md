# Security

Triage is a **local desktop** app (Windows). No network service, no telemetry.

**Trust notes**

- Official `Triage_Setup_*.exe` may be **unsigned**. Check the SHA-256 sidecar. SmartScreen may warn.
- Playback/encode use **VLC** and **FFmpeg** from PATH (a poisoned PATH is outside app control).
- With confirmation, Triage may run **winget** to install those tools (accepts winget package/source agreements for that install).
- Catalogs are local SQLite — treat `.db` / `.db-wal` / `.db-shm` like other project files.

**Reporting**

Use GitHub **private vulnerability reporting** on this repository. No bug bounty.

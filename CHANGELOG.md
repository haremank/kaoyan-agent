# Changelog

All notable public milestones for `kaoyan-agent` are documented here following [Keep a Changelog](https://keepachangelog.com/) and [Semantic Versioning](https://semver.org/).

## [1.0.0] - 2027-01-01
### Added
- Clean, history-isolated public showcase release combining the Python FastAPI/LangGraph AI plane (`kaoyan-agent/`), Spring Boot 3.3.6 control plane (`kaoyan-backend-java/`), React 18/Vite/AntD 5 frontend (`dist-public`/`dist-admin` physical split), and cross-language contracts (`contracts/`).
- Pure-text synthetic demo database generator (`demo/generate_demo_db.py`) and mock fixtures requiring zero real databases or API keys.
- Flyway `V1`–`V3` schema migrations verified against MySQL 8.0 and shared `sliding_window.lua` contract verified against Redis 7.4.
- `ARCHITECTURE.md` documenting dual-Redis fault isolation, RS256 JWKS auth, and the `forecast.db` symlink-parity postmortem.

### Security
- Upgraded `org.bouncycastle:bcprov-jdk18on` from `1.79` to `1.85` (resolves `CVE-2025-14813` and `CVE-2026-8763`).
- Fixed `verifier.py` so 18-character ID strings ending in `X`/`x` are never bypassed by the pure-digit article-ID check.
- Regenerated clean cross-platform `package-lock.json` enabling reproducible `npm ci`.

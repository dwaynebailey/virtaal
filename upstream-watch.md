# Upstream CAT tool watch

Virtaal's TM and terminology plugins read files and formats produced by other
desktop CAT tools (see `virtaal/plugins/tm/models/`,
`virtaal/plugins/terminology/models/` and `virtaal/plugins/migration.py`,
which imports settings and translation memory from Poedit and Lokalize).
This file tracks the latest stable release of the upstream tools we
interoperate with, so that a TM/terminology storage format change or a
notable new import/interop feature doesn't go unnoticed. It is checked and
updated by a monthly automated review; when a tracked tool ships a new
release, that review investigates whether anything here needs updating and
opens a PR with its findings.

| Tool | Latest tracked version | Date checked | Notes |
| --- | --- | --- | --- |
| Poedit | 3.10 | 2026-11-01 | New release (14 Oct 2026): initial XLIFF 2.2 support, gettext 1.0 support, macOS 27 compat fixes. No changes to the settings file format or keys (`last_file_path`/`translator_name`/`translator_email`) that `migration.py`'s `poedit_settings_import()` reads; Poedit's own TM import was already removed from Virtaal (Python 2 bsddb only). No action needed. |
| Lokalize (KDE) | 26.12.0 | 2027-01-01 | KDE Gear 26.12.0 shipped stable (10 Dec 2026). Lokalize's only changelog entry is a fix for an invalid URL (bug 522814), unrelated to TM/terminology. `migration.py`'s `do_lokalize_tm_import()` still matches Lokalize's TM schema (`tm_config`/`main`/`source_strings`/`target_strings`, from `src/tm/jobs.cpp` upstream) - unchanged. Watch item: a GSoC 2026 project reworked the TM Tab backend to query across multiple selected TMs (merge request `!346` on invent.kde.org); per the Nov 2026 GSoC conclusion post it was still unmerged and not part of 26.12.0. It touches `jobs.cpp` query code, not the on-disk schema, so no action now, but re-check once/if it lands. |
| OmegaT | 6.1.1 | 2026-11-01 | No newer stable release. |

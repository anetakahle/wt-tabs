---
name: wt-tabs
description: >-
  Manage Windows Terminal tabs (list, rename, recolor, batch organize, unlock,
  rollback) using the local hybrid tool at %USERPROFILE%\tools\wt-tabs\wt_tabs.py.
  Use whenever the user asks to rename or color terminal tabs, clean up tab chaos,
  apply AKOS area colors, prefix tabs with provider/status (AGY/CX/CLA ✅/❌),
  or manage automatic agy tab coloring hooks.
---

# Windows Terminal Tab Manager (`wt-tabs`)

Tool directory: `%USERPROFILE%\tools\wt-tabs\`
- CLI: `python -X utf8 %USERPROFILE%\tools\wt-tabs\wt_tabs.py`
- Config & palette: `%USERPROFILE%\tools\wt-tabs\config.json`
- Automatic `agy` hook: `%USERPROFILE%\tools\wt-tabs\agy_hook.py` (registered in `~/.gemini/config/hooks.json` as `wt-tabs-auto`)
- Backups (for rollback): `%USERPROFILE%\tools\wt-tabs\backups\`

## Two Layers

1. **Layer B (`--layer persistent`, default for `set`/`batch`)**:
   - Uses native Windows Terminal actions (`setTabColor`, `openTabRenamer`, `renameTab` bound to `ctrl+alt+shift+f13..f24` and `alt+shift+f23..f24`) + UI Automation.
   - **Persists across restarts** (saved in `state.json` and backed up by `wt-session-restore`).
   - **Overrides previously locked manual names/colors** and **cannot be overwritten by `chrome-devtools-mcp`, `agy`, `claude`, or `codex`**.
   - Briefly focuses the Windows Terminal window and restores the previous tab & window focus when done.
   - Always saves an automatic rollback backup before applying changes.

2. **Layer A (`--layer vt`)**:
   - Silent background update via Win32 `AttachConsole(shell_pid)` + `CONOUT$` (`OSC 0` + `OSC 4;264;rgb:RR/GG/BB`).
   - Zero focus steal, supports any 24-bit `#RRGGBB`, used automatically by `agy_hook.py` for live status colors (`SessionStart` / `PreInvocation` / `Stop`).
   - Respects Layer B locks (does not override manually/persistently renamed or colored tabs).

## AKOS Naming & Color Rules (from task #535 & `life_areas`)

### Naming format
`<PROVIDER> <STATUS> <Name>` (e.g., `CX ✅ Reels`, `AGY ✅ AKOS`, `CLA ❌ Docs`)
- Providers: `CX` (Codex), `AGY` (Antigravity), `CLA` (Claude). Plain shells get no fake provider prefix.
- Status: `✅` (live, recently used session) or `❌` (ended, rate-limited, or long inactive).
- No double prefixes (strip old `CX`/`AGY`/`CLA`/`✳`/`✅`/`❌` before prepending).
- Preserve existing user-entered tab titles verbatim when adding a prefix; replace generic titles (`Windows PowerShell`, `cmd.exe`, `chrome-devtools-mcp`) with verified topic/area.
- Always use `AKOS` (never `PP2` or `App2`) for new titles. Never guess unclear tabs.

### Official AKOS Palette
| Preset | Area | Hex |
|---|---|---|
| `reels` | Obsah & Reels | `#FF9ED2` |
| `career` | Kariéra & ML | `#F6D08A` |
| `akos` | Osobní projekty & AKOS | `#93B8FF` |
| `timewise` | Byznys & TimeWise | `#C8A8FF` |
| `health` | Zdraví & Život | `#8CE0A8` |
| `other` | Ostatní / mimo téma | `#808080` |
| `orange` / `cyan` / `purple` / `red` | Legacy/utility | `#FF8C00` / `#00FFFF` / `#8A2BE2` / `#DC2626` |
| `clear` | Reset color to default | `null` |

## Common Commands

```powershell
# 1. Inspect all live tabs (index, provider, lock status, color, PID, UIA title, CWD)
python -X utf8 "$env:USERPROFILE\tools\wt-tabs\wt_tabs.py" list

# 2. Permanently rename & color the current tab (Layer B)
python -X utf8 "$env:USERPROFILE\tools\wt-tabs\wt_tabs.py" set --tab current --title "AGY ✅ AKOS" --color akos

# 3. Permanently rename & color tab #7 by 1-based index
python -X utf8 "$env:USERPROFILE\tools\wt-tabs\wt_tabs.py" set --tab 7 --title "AGY ✅ Reels" --color reels

# 4. Silent background update on an unlocked tab (Layer A)
python -X utf8 "$env:USERPROFILE\tools\wt-tabs\wt_tabs.py" set --tab current --layer vt --title "AGY ✅ Test" --color "#93B8FF"

# 5. Batch organize multiple tabs in one fast pass (auto-saves backup first)
python -X utf8 "$env:USERPROFILE\tools\wt-tabs\wt_tabs.py" batch C:\path\to\plan.json

# 6. Unlock a tab so automatic agy hook status colors/titles show again
python -X utf8 "$env:USERPROFILE\tools\wt-tabs\wt_tabs.py" unlock --tab 14

# 7. Roll back the last change
python -X utf8 "$env:USERPROFILE\tools\wt-tabs\wt_tabs.py" rollback
```

### Batch Plan JSON Format
```json
{
  "tabs": [
    {
      "tab_num": 14,
      "title": "AGY ✅ WT Tabs",
      "color": "akos",
      "preserve_existing_color": true,
      "layer": "persistent"
    }
  ]
}
```

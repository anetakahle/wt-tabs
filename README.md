# wt-tabs — Hybrid Windows Terminal Tab Manager

Programmatic tab renaming & coloring for **Windows Terminal** (multi-window, Unicode/emoji-safe, persistent across restarts, plus silent background `agy` lifecycle hooks).

## Architecture (2 Layers)

1. **Layer B (`--layer persistent`, default for `set` / `batch`):**
   - Registers zero-conflict `User.wtTabs.*` actions (`setTabColor`, `openTabRenamer`, `renameTab`) on `F13`–`F24` chords in Windows Terminal `settings.json`.
   - Uses Windows UI Automation (`TabListView` fast walk + `SelectionItemPattern` + `ValuePattern`) and Win32 `SendInput` across **all open Windows Terminal windows** (targeted by `HWND`).
   - Persists in `state.json` (compatible with `wt-session-restore`), overrides previously locked manual titles/colors, and **cannot be overwritten** by MCP servers (`chrome-devtools-mcp`) or CLIs.
   - Automatically saves a rollback snapshot before every change (`backups/tabs-backup-*.json`).

2. **Layer A (`--layer vt` & `agy_hook.py`):**
   - Silent background Win32 `AttachConsole(shell_pid)` → `CONOUT$` emitting `OSC 0` (title) and `DECAC 2` + `OSC 4;264;rgb:RR/GG/BB` (24-bit tab background color).
   - Zero focus stealing; respects Layer B locks.
   - Powers `agy_hook.py` (`SessionStart` / `PreInvocation` / `Stop`) for automatic status coloring on unlocked Antigravity CLI tabs.

## AKOS Color Palette (`config.json`)

| Preset | Area | Hex |
|---|---|---|
| `reels` | Obsah & Reels | `#FF9ED2` |
| `career` | Kariéra & ML | `#F6D08A` |
| `akos` | Osobní projekty & AKOS | `#93B8FF` |
| `timewise` | Byznys & TimeWise | `#C8A8FF` |
| `health` | Zdraví & Život | `#8CE0A8` |
| `other` | Ostatní / mimo téma | `#808080` |
| `orange` / `cyan` / `purple` / `red` | Legacy / utility | `#FF8C00` / `#00FFFF` / `#8A2BE2` / `#DC2626` |
| `clear` | Reset color | `null` |

## Setup (New PC)

```powershell
# 1. Clone to C:\Users\<you>\tools\wt-tabs
# 2. Register Windows Terminal actions & keybindings (backs up settings.json first)
python -X utf8 .\wt_tabs.py setup-wt

# 3. Optional: install agy hook + skill automatically
pwsh -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

## Usage

```powershell
# List all tabs across all Windows Terminal windows
python -X utf8 .\wt_tabs.py list

# Permanently rename & color a tab (1-based index or 'current')
python -X utf8 .\wt_tabs.py set --tab current --title "AGY ✅ AKOS" --color akos

# Silent background VT update (unlocked tabs only)
python -X utf8 .\wt_tabs.py set --tab current --layer vt --title "AGY ✅ Working" --color "#F6D08A"

# Batch organize multiple tabs from JSON (saves rollback backup first)
python -X utf8 .\wt_tabs.py batch .\plan.json

# Unlock manual title/color lock on a tab
python -X utf8 .\wt_tabs.py unlock --tab 14

# Roll back the last change
python -X utf8 .\wt_tabs.py rollback
```

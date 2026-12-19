<#
.SYNOPSIS
  Install wt-tabs on a Windows PC: registers Windows Terminal actions,
  copies the wt-tabs skill into ~/.gemini/skills/wt-tabs, and registers the
  wt-tabs-auto lifecycle hook in ~/.gemini/config/hooks.json.
#>
$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "[1/3] Registering Windows Terminal actions..." -ForegroundColor Cyan
python -X utf8 (Join-Path $RepoDir "wt_tabs.py") setup-wt

Write-Host "[2/3] Installing wt-tabs skill..." -ForegroundColor Cyan
$skillSrc = Join-Path $RepoDir "skill\SKILL.md"
$skillDstDir = Join-Path $env:USERPROFILE ".gemini\skills\wt-tabs"
if (Test-Path $skillSrc) {
    New-Item -ItemType Directory -Force -Path $skillDstDir | Out-Null
    Copy-Item $skillSrc (Join-Path $skillDstDir "SKILL.md") -Force
}

Write-Host "[3/3] Registering wt-tabs-auto hook in ~/.gemini/config/hooks.json..." -ForegroundColor Cyan
$hooksPath = Join-Path $env:USERPROFILE ".gemini\config\hooks.json"
$hookPy = (Join-Path $RepoDir "agy_hook.py") -replace '\\', '/'
$pyCode = @"
import json
from pathlib import Path
p = Path(r"$hooksPath")
p.parent.mkdir(parents=True, exist_ok=True)
data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
cmd = 'python -X utf8 "$hookPy"'
data["wt-tabs-auto"] = {
    "enabled": True,
    "SessionStart": [{"type": "command", "command": cmd, "timeout": 3}],
    "PreInvocation": [{"type": "command", "command": cmd, "timeout": 3}],
    "Stop": [{"type": "command", "command": cmd, "timeout": 3}],
}
p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print("Updated", p)
"@
$pyCode | python -X utf8 -
Write-Host "Done! Run 'python -X utf8 `"$RepoDir\wt_tabs.py`" list' to verify." -ForegroundColor Green

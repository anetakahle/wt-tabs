#!/usr/bin/env python3
"""Hybrid Windows Terminal tab manager (Layer A silent VT + Layer B persistent UIA/actions).

Supports:
  - list [--json]            Inspect all live Windows Terminal tabs, PIDs, agents, colors, locks
  - setup-wt                 Install User.wtTabs.* actions & F13-F24 keybindings into WT settings.json
  - set ...                  Set title and/or color on a single tab (Layer A VT or Layer B persistent)
  - batch <plan.json>        Apply multi-tab changes in one pass with automatic rollback backup
  - rollback [backup.json]   Restore titles & colors from backup
  - unlock ...               Clear manual/persistent runtime title and/or color lock on a tab
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
BACKUPS_DIR = BASE_DIR / "backups"
UIA_HELPER = BASE_DIR / "uia_layer_b.ps1"

WT_LOCAL_STATE = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / (
    r"Packages\Microsoft.WindowsTerminal_8wekyb3d8bbwe\LocalState"
)
WT_SETTINGS_JSON = WT_LOCAL_STATE / "settings.json"
WT_STATE_JSON = WT_LOCAL_STATE / "state.json"

# Win32 constants
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

ntdll = ctypes.WinDLL("ntdll")
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# Configure signatures
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.ReadProcessMemory.argtypes = [
    wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)
]
kernel32.ReadProcessMemory.restype = wintypes.BOOL
kernel32.FreeConsole.argtypes = []
kernel32.FreeConsole.restype = wintypes.BOOL
kernel32.AttachConsole.argtypes = [wintypes.DWORD]
kernel32.AttachConsole.restype = wintypes.BOOL
kernel32.GetConsoleTitleW.argtypes = [wintypes.LPWSTR, wintypes.DWORD]
kernel32.GetConsoleTitleW.restype = wintypes.DWORD
kernel32.SetConsoleTitleW.argtypes = [wintypes.LPCWSTR]
kernel32.SetConsoleTitleW.restype = wintypes.BOOL
kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE
]
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetConsoleMode.restype = wintypes.BOOL
kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.SetConsoleMode.restype = wintypes.BOOL
kernel32.WriteFile.argtypes = [
    wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p
]
kernel32.WriteFile.restype = wintypes.BOOL


class PROCESS_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("Reserved1", ctypes.c_void_p),
        ("PebBaseAddress", ctypes.c_void_p),
        ("Reserved2", ctypes.c_void_p * 2),
        ("UniqueProcessId", ctypes.c_void_p),
        ("Reserved3", ctypes.c_void_p),
    ]


def load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def normalize_guid(g: str | None) -> str:
    if not g:
        return ""
    return g.strip().strip("{}").lower()


def _read_mem(handle: int, addr: int, size: int) -> bytes | None:
    if not addr or size <= 0:
        return None
    buf = ctypes.create_string_buffer(size)
    read = ctypes.c_size_t(0)
    ok = kernel32.ReadProcessMemory(handle, ctypes.c_void_p(addr), buf, size, ctypes.byref(read))
    if not ok or read.value == 0:
        return None
    return buf.raw[: read.value]


def inspect_peb(pid: int) -> tuple[str | None, str | None]:
    """Read live CurrentDirectory and WT_SESSION GUID from a same-user 64-bit process PEB."""
    h = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, int(pid))
    if not h:
        return None, None
    try:
        pbi = PROCESS_BASIC_INFORMATION()
        ret_len = wintypes.ULONG(0)
        st = ntdll.NtQueryInformationProcess(h, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret_len))
        if st != 0 or not pbi.PebBaseAddress:
            return None, None
        # PEB + 0x20 -> ProcessParameters (64-bit)
        pp_raw = _read_mem(h, pbi.PebBaseAddress + 0x20, 8)
        if not pp_raw or len(pp_raw) < 8:
            return None, None
        pp = struct.unpack("<Q", pp_raw)[0]
        if not pp:
            return None, None

        # CurrentDirectory.DosPath UNICODE_STRING at ProcessParameters + 0x38
        cwd = None
        us_raw = _read_mem(h, pp + 0x38, 16)
        if us_raw and len(us_raw) == 16:
            length, _max_len, buf_ptr = struct.unpack("<HH4xQ", us_raw)
            if length > 0 and length < 4096 and buf_ptr:
                s_raw = _read_mem(h, buf_ptr, length)
                if s_raw:
                    cwd = s_raw.decode("utf-16le", errors="ignore").rstrip("\\")

        # Environment pointer at ProcessParameters + 0x80, EnvironmentSize at + 0x3F0
        wt_session = None
        env_ptr_raw = _read_mem(h, pp + 0x80, 8)
        env_size_raw = _read_mem(h, pp + 0x3F0, 8)
        if env_ptr_raw and len(env_ptr_raw) == 8:
            env_ptr = struct.unpack("<Q", env_ptr_raw)[0]
            env_size = struct.unpack("<Q", env_size_raw)[0] if (env_size_raw and len(env_size_raw) == 8) else 65536
            env_size = min(max(env_size, 4096), 262144)
            if env_ptr:
                env_raw = _read_mem(h, env_ptr, env_size)
                if env_raw:
                    env_txt = env_raw.decode("utf-16le", errors="ignore")
                    for entry in env_txt.split("\x00"):
                        if not entry:
                            break
                        if entry.upper().startswith("WT_SESSION="):
                            wt_session = normalize_guid(entry.split("=", 1)[1])
                            break
        return cwd, wt_session
    finally:
        kernel32.CloseHandle(h)


def vt_apply_to_pid(pid: int, title: str | None = None, color_hex: str | None = None, reset_color: bool = False) -> dict[str, Any]:
    """Layer A: Silently attach to a tab's console PID and emit VT sequences directly to CONOUT$."""
    res: dict[str, Any] = {"ok": False, "pid": pid, "layer": "vt"}
    # Note: FreeConsole detaches our own console (pipes stay intact because stdio handles are separate)
    kernel32.FreeConsole()
    if not kernel32.AttachConsole(int(pid)):
        err = ctypes.get_last_error()
        res["error"] = f"AttachConsole({pid}) failed (win32 err {err})"
        return res
    try:
        seq_parts: list[str] = []
        if title is not None:
            kernel32.SetConsoleTitleW(title)
            seq_parts.append(f"\x1b]0;{title}\x07")
        if reset_color:
            seq_parts.append("\x1b[2;263;264,|\x1b]104;264\x1b\\")
        elif color_hex:
            hx = color_hex.strip().lstrip("#")
            if len(hx) == 6 and all(c in "0123456789abcdefABCDEF" for c in hx):
                r, g, b = hx[0:2], hx[2:4], hx[4:6]
                seq_parts.append(f"\x1b[2;263;264,|\x1b]4;264;rgb:{r}/{g}/{b}\x1b\\")
            else:
                res["error"] = f"Invalid hex color: {color_hex}"
                return res

        if seq_parts:
            h = kernel32.CreateFileW(
                "CONOUT$", GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                None, OPEN_EXISTING, 0, None
            )
            if h == INVALID_HANDLE_VALUE or not h:
                err = ctypes.get_last_error()
                res["error"] = f"CreateFileW(CONOUT$) failed (win32 err {err})"
                return res
            try:
                mode = wintypes.DWORD(0)
                if kernel32.GetConsoleMode(h, ctypes.byref(mode)):
                    if not (mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING):
                        kernel32.SetConsoleMode(h, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING)
                payload = "".join(seq_parts).encode("utf-8")
                written = wintypes.DWORD(0)
                ok = kernel32.WriteFile(h, payload, len(payload), ctypes.byref(written), None)
                if not ok:
                    err = ctypes.get_last_error()
                    res["error"] = f"WriteFile(CONOUT$) failed (win32 err {err})"
                    return res
                res["bytes_written"] = written.value
            finally:
                kernel32.CloseHandle(h)

        res["ok"] = True
        return res
    finally:
        kernel32.FreeConsole()


def read_console_title(pid: int) -> str | None:
    kernel32.FreeConsole()
    if not kernel32.AttachConsole(int(pid)):
        return None
    try:
        buf = ctypes.create_unicode_buffer(512)
        n = kernel32.GetConsoleTitleW(buf, 512)
        return buf.value if n > 0 else ""
    finally:
        kernel32.FreeConsole()


def get_process_table() -> list[dict[str, Any]]:
    ps = (
        "try { $OutputEncoding = [System.Text.UTF8Encoding]::new($false); [Console]::OutputEncoding = $OutputEncoding } catch {}; "
        "Get-CimInstance Win32_Process | "
        "Select-Object ProcessId,ParentProcessId,Name,CommandLine,CreationDate | "
        "ConvertTo-Json -Compress"
    )
    out = subprocess.check_output(
        ["powershell.exe", "-NoProfile", "-Command", ps],
        stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="ignore"
    )
    data = json.loads(out) if out.strip() else []
    if isinstance(data, dict):
        data = [data]
    return data


def get_uia_tabs() -> list[dict[str, Any]]:
    """Return list of all top-level Windows Terminal windows with hwnd and ordered TabItems (EnumWindows + TabListView)."""
    ps = r"""
try { $OutputEncoding = [System.Text.UTF8Encoding]::new($false); [Console]::OutputEncoding = $OutputEncoding } catch {}
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$enumCode = @"
using System;
using System.Text;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public static class WtWinFinder {
    public delegate bool EnumProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr lParam);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr hWnd, StringBuilder sb, int max);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    public static long[] FindWtHwnds() {
        var list = new List<long>();
        EnumWindows((h, l) => {
            if (IsWindowVisible(h)) {
                var sb = new StringBuilder(64);
                GetClassName(h, sb, 64);
                if (sb.ToString() == "CASCADIA_HOSTING_WINDOW_CLASS") list.Add(h.ToInt64());
            }
            return true;
        }, IntPtr.Zero);
        return list.ToArray();
    }
}
"@
Add-Type -TypeDefinition $enumCode
$aidCond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::AutomationIdProperty,
    "TabListView"
)
$tabCond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::TabItem
)
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$hwnds = [WtWinFinder]::FindWtHwnds()
$winObjs = @()
foreach ($hwnd in $hwnds) {
    try {
        $winEl = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$hwnd)
        if (-not $winEl) { continue }
        $tlv = $null
        $ch = $walker.GetFirstChild($winEl)
        while ($ch) {
            if ($ch.Current.ClassName -like "*InputSite*") {
                $tv = $walker.GetFirstChild($ch)
                while ($tv) {
                    if ($tv.Current.AutomationId -eq "TabView") {
                        $tlv = $tv.FindFirst([System.Windows.Automation.TreeScope]::Children, $aidCond)
                        break
                    }
                    $tv = $walker.GetNextSibling($tv)
                }
                if ($tlv) { break }
            }
            $ch = $walker.GetNextSibling($ch)
        }
        $list = @()
        if ($tlv) {
            $tabs = $tlv.FindAll([System.Windows.Automation.TreeScope]::Children, $tabCond)
            for ($i = 0; $i -lt $tabs.Count; $i++) {
                $sel = $false
                try {
                    $sp = $tabs[$i].GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern)
                    $sel = [bool]$sp.Current.IsSelected
                } catch {}
                $list += @{ index = $i; name = $tabs[$i].Current.Name; selected = $sel }
            }
        }
        $winObjs += @{ hwnd = [int64]$hwnd; pid = [int]$winEl.Current.ProcessId; title = $winEl.Current.Name; tabs = $list }
    } catch {}
}
@{ windows = $winObjs } | ConvertTo-Json -Depth 6 -Compress
"""
    try:
        out = subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="ignore"
        )
        raw = json.loads(out) if out.strip() else {}
        wins = raw.get("windows") or []
        if isinstance(wins, dict):
            wins = [wins]
        out_wins: list[dict[str, Any]] = []
        for w in wins:
            t = w.get("tabs") or []
            if isinstance(t, dict):
                t = [t]
            out_wins.append({
                "hwnd": int(w.get("hwnd") or 0),
                "pid": int(w.get("pid") or 0),
                "title": w.get("title") or "",
                "tabs": t,
            })
        return out_wins
    except Exception:
        return []


def parse_state_json() -> list[list[dict[str, Any]]]:
    """Parse Windows Terminal state.json persistedWindowLayouts -> ordered tabs per window."""
    if not WT_STATE_JSON.exists():
        return []
    data = json.loads(WT_STATE_JSON.read_text(encoding="utf-8"))
    windows_out: list[list[dict[str, Any]]] = []
    for win in data.get("persistedWindowLayouts", []):
        tabs: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None
        for act in win.get("tabLayout", []):
            a = act.get("action")
            if a == "newTab":
                current = {
                    "index": len(tabs),
                    "session_id": normalize_guid(act.get("sessionId")),
                    "starting_directory": act.get("startingDirectory"),
                    "runtime_title": None,
                    "runtime_color": None,
                }
                tabs.append(current)
            elif a == "setTabColor" and current is not None:
                current["runtime_color"] = act.get("color")
            elif a == "renameTab" and current is not None:
                current["runtime_title"] = act.get("title")
        windows_out.append(tabs)
    return windows_out


def detect_agent_in_subtree(root_pid: int, children_map: dict[int, list[dict[str, Any]]]) -> dict[str, Any]:
    """Inspect descendant processes of a tab shell to detect AGY / CLA / CX."""
    queue = list(children_map.get(root_pid, []))
    seen = {root_pid}
    found: list[tuple[str, int, str]] = []
    while queue:
        p = queue.pop(0)
        pid = int(p["ProcessId"])
        if pid in seen:
            continue
        seen.add(pid)
        name = (p.get("Name") or "").lower()
        cmd = p.get("CommandLine") or ""
        if name == "agy.exe":
            found.append(("AGY", pid, cmd))
        elif name == "claude.exe":
            found.append(("CLA", pid, cmd))
        elif name == "codex.exe":
            found.append(("CX", pid, cmd))
        queue.extend(children_map.get(pid, []))

    if not found:
        return {"provider": "SHELL", "agent_pid": None, "agent_cmd": None}
    prov, apid, acmd = found[0]
    return {"provider": prov, "agent_pid": apid, "agent_cmd": acmd}


def collect_tabs() -> list[dict[str, Any]]:
    """Build complete unified view of all live Windows Terminal tabs."""
    procs = get_process_table()
    children_map: dict[int, list[dict[str, Any]]] = {}
    wt_pids: list[int] = []
    for p in procs:
        ppid = int(p.get("ParentProcessId") or 0)
        children_map.setdefault(ppid, []).append(p)
        if (p.get("Name") or "").lower() == "windowsterminal.exe":
            wt_pids.append(int(p["ProcessId"]))

    # Map WT_SESSION -> shell process info
    session_to_shell: dict[str, dict[str, Any]] = {}
    for wt_pid in wt_pids:
        for child in children_map.get(wt_pid, []):
            cname = (child.get("Name") or "").lower()
            if cname in ("powershell.exe", "pwsh.exe", "cmd.exe", "wsl.exe", "ubuntu.exe"):
                spid = int(child["ProcessId"])
                cwd, wt_sess = inspect_peb(spid)
                agent_info = detect_agent_in_subtree(spid, children_map)
                info = {
                    "shell_pid": spid,
                    "shell_name": child.get("Name"),
                    "cwd": cwd,
                    "wt_session": wt_sess,
                    **agent_info,
                }
                if wt_sess:
                    session_to_shell[wt_sess] = info

    state_wins = parse_state_json()
    uia_wins = get_uia_tabs()

    # Match each UIA window to the best state.json layout (by tab count & runtime_title overlap)
    used_state: set[int] = set()
    matched_pairs: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    # Sort UIA windows by tab count descending so main multi-tab window is window_index 0
    uia_wins.sort(key=lambda w: len(w["tabs"]), reverse=True)
    for uwin in uia_wins:
        u_tabs = uwin["tabs"]
        best_si = None
        best_score = -1
        for si, s_tabs in enumerate(state_wins):
            if si in used_state:
                continue
            score = 0
            if len(s_tabs) == len(u_tabs):
                score += 100
            for i in range(min(len(s_tabs), len(u_tabs))):
                rt = s_tabs[i].get("runtime_title")
                if rt and rt == u_tabs[i].get("name"):
                    score += 10
            if score > best_score and (len(s_tabs) == len(u_tabs) or score >= 10):
                best_score = score
                best_si = si
        if best_si is not None:
            used_state.add(best_si)
            matched_pairs.append((uwin, state_wins[best_si]))
        else:
            matched_pairs.append((uwin, []))

    result: list[dict[str, Any]] = []
    for w, (uwin, s_tabs) in enumerate(matched_pairs):
        u_tabs = uwin["tabs"]
        t_count = max(len(s_tabs), len(u_tabs))
        for i in range(t_count):
            st = s_tabs[i] if i < len(s_tabs) else {}
            ut = u_tabs[i] if i < len(u_tabs) else {}
            sid = st.get("session_id") or ""
            shell = session_to_shell.get(sid, {})
            result.append({
                "window_index": w,
                "hwnd": uwin["hwnd"],
                "tab_index": i,          # 0-based
                "tab_num": i + 1,        # 1-based human
                "session_id": sid,
                "selected": bool(ut.get("selected", False)),
                "uia_title": ut.get("name"),
                "runtime_title": st.get("runtime_title"),
                "runtime_color": st.get("runtime_color"),
                "title_locked": bool(st.get("runtime_title")),
                "color_locked": bool(st.get("runtime_color")),
                "shell_pid": shell.get("shell_pid"),
                "cwd": shell.get("cwd") or st.get("starting_directory"),
                "provider": shell.get("provider", "UNKNOWN"),
                "agent_pid": shell.get("agent_pid"),
                "agent_cmd": shell.get("agent_cmd"),
            })
    return result


def resolve_color(color_arg: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """Resolve preset name, alias, or hex code to {name, hex, vk, mods, is_clear}."""
    val = color_arg.strip()
    low = val.lower()
    palette = cfg["akos_palette"]

    # Direct preset name or alias
    for pname, pinfo in palette.items():
        if low == pname.lower() or low in [a.lower() for a in pinfo.get("aliases", [])]:
            return {
                "preset": pname,
                "hex": pinfo.get("hex"),
                "vk": pinfo["vk"],
                "mods": pinfo["mods"],
                "is_clear": pname == "clear",
            }

    # Exact hex match against palette
    norm_hex = ("#" + val.lstrip("#")).upper()
    if re.fullmatch(r"#[0-9A-F]{6}", norm_hex):
        for pname, pinfo in palette.items():
            if (pinfo.get("hex") or "").upper() == norm_hex:
                return {
                    "preset": pname,
                    "hex": norm_hex,
                    "vk": pinfo["vk"],
                    "mods": pinfo["mods"],
                    "is_clear": False,
                }
        # Custom hex not in presets -> works in Layer A directly; in Layer B snap to nearest preset
        def hex_rgb(h: str) -> tuple[int, int, int]:
            return int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16)
        tr, tg, tb = hex_rgb(norm_hex)
        best_name, best_info, best_dist = None, None, 10**9
        for pname, pinfo in palette.items():
            ph = pinfo.get("hex")
            if not ph:
                continue
            pr, pg, pb = hex_rgb(ph)
            d = (tr - pr) ** 2 + (tg - pg) ** 2 + (tb - pb) ** 2
            if d < best_dist:
                best_name, best_info, best_dist = pname, pinfo, d
        return {
            "preset": None,
            "hex": norm_hex,
            "nearest_preset": best_name,
            "vk": best_info["vk"] if best_info else None,
            "mods": best_info["mods"] if best_info else None,
            "is_clear": False,
        }

    raise ValueError(f"Unknown color '{color_arg}'. Use a preset ({', '.join(palette.keys())}) or #RRGGBB.")


def format_akos_title(raw_title: str, provider: str | None = None, live: bool = True) -> str:
    """Format '<PROVIDER> <✅|❌> <Title>' cleanly with zero duplicate prefixes."""
    clean = raw_title.strip()
    # Strip any existing CX/AGY/CLA + status emoji + Claude leading ✳ prefix
    clean = re.sub(r"^(?:(?:CX|AGY|CLA)\s+)?(?:[✅❌✳]\s*)+", "", clean).strip()
    if not provider or provider in ("SHELL", "UNKNOWN"):
        return clean
    status = "✅" if live else "❌"
    return f"{provider} {status} {clean}" if clean else f"{provider} {status}"


def setup_wt_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    """Idempotently register User.wtTabs.* actions & F13-F24 keybindings in Windows Terminal settings.json."""
    if not WT_SETTINGS_JSON.exists():
        raise FileNotFoundError(f"Windows Terminal settings.json not found at {WT_SETTINGS_JSON}")

    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = BACKUPS_DIR / f"settings.json.{ts}.bak"
    shutil.copy2(WT_SETTINGS_JSON, bak)

    data = json.loads(WT_SETTINGS_JSON.read_text(encoding="utf-8"))
    actions = [a for a in data.get("actions", []) if not str(a.get("id", "")).startswith("User.wtTabs.")]
    keybindings = [k for k in data.get("keybindings", []) if not str(k.get("id", "")).startswith("User.wtTabs.")]

    # Add palette color actions
    for pname, pinfo in cfg["akos_palette"].items():
        cmd: dict[str, Any] = {"action": "setTabColor", "color": pinfo["hex"]}
        actions.append({
            "id": pinfo["action_id"],
            "name": f"WT Tabs: {pinfo['label']}",
            "command": cmd,
        })
        keybindings.append({
            "id": pinfo["action_id"],
            "keys": pinfo["keys"],
        })

    # Add utility actions
    util = cfg["utility_actions"]
    actions.append({
        "id": util["open_renamer"]["action_id"],
        "name": "WT Tabs: Open Tab Renamer",
        "command": "openTabRenamer",
    })
    keybindings.append({
        "id": util["open_renamer"]["action_id"],
        "keys": util["open_renamer"]["keys"],
    })

    actions.append({
        "id": util["reset_title"]["action_id"],
        "name": "WT Tabs: Reset Tab Title",
        "command": {"action": "renameTab", "title": ""},
    })
    keybindings.append({
        "id": util["reset_title"]["action_id"],
        "keys": util["reset_title"]["keys"],
    })

    actions.append({
        "id": util["open_color_picker"]["action_id"],
        "name": "WT Tabs: Open Tab Color Picker",
        "command": "openTabColorPicker",
    })
    keybindings.append({
        "id": util["open_color_picker"]["action_id"],
        "keys": util["open_color_picker"]["keys"],
    })

    data["actions"] = actions
    data["keybindings"] = keybindings
    WT_SETTINGS_JSON.write_text(json.dumps(data, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "settings_path": str(WT_SETTINGS_JSON),
        "backup_path": str(bak),
        "actions_installed": len(cfg["akos_palette"]) + 3,
    }


def run_layer_b_ops(ops: list[dict[str, Any]], cfg: dict[str, Any], keep_focus: bool = False) -> dict[str, Any]:
    """Execute one or more persistent Layer B operations via uia_layer_b.ps1."""
    payload = {
        "ops": ops,
        "keep_focus": keep_focus,
        "open_renamer_action": cfg["utility_actions"]["open_renamer"],
        "reset_title_action": cfg["utility_actions"]["reset_title"],
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
        json.dump(payload, tf, ensure_ascii=False)
        tmp_path = tf.name
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(UIA_HELPER), "-OpsJsonPath", tmp_path],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=45
        )
        if proc.returncode != 0:
            return {"ok": False, "error": proc.stderr.strip() or proc.stdout.strip()}
        out = proc.stdout.strip()
        return json.loads(out) if out else {"ok": False, "error": "Empty output from uia_layer_b.ps1"}
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def save_rollback_backup(tabs: list[dict[str, Any]], label: str = "manual") -> Path:
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = BACKUPS_DIR / f"tabs-backup-{ts}-{label}.json"
    snapshot = {
        "created_at": dt.datetime.now().isoformat(),
        "label": label,
        "tabs": [
            {
                "window_index": t["window_index"],
                "tab_index": t["tab_index"],
                "tab_num": t["tab_num"],
                "session_id": t["session_id"],
                "uia_title": t["uia_title"],
                "runtime_title": t["runtime_title"],
                "runtime_color": t["runtime_color"],
                "shell_pid": t["shell_pid"],
            }
            for t in tabs
        ],
    }
    path.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def find_target_tab(tabs: list[dict[str, Any]], tab_arg: str | None, session: str | None, pid: int | None, match: str | None, window: int = 0) -> dict[str, Any]:
    if session:
        ns = normalize_guid(session)
        for t in tabs:
            if t["session_id"] == ns:
                return t
        raise ValueError(f"No tab found with session_id={session}")
    if pid is not None:
        for t in tabs:
            if t["shell_pid"] == pid or t["agent_pid"] == pid:
                return t
        raise ValueError(f"No tab found with pid={pid}")
    if match:
        m = match.lower()
        for t in tabs:
            if m in (t.get("uia_title") or "").lower() or m in (t.get("runtime_title") or "").lower():
                return t
        raise ValueError(f"No tab matching '{match}'")
    if not tab_arg or tab_arg.lower() == "current":
        env_sess = normalize_guid(os.environ.get("WT_SESSION"))
        if env_sess:
            for t in tabs:
                if t["session_id"] == env_sess:
                    return t
        for t in tabs:
            if t["selected"] and t["window_index"] == window:
                return t
        raise ValueError("Could not determine current tab")
    idx = int(tab_arg) - 1  # 1-based user input -> 0-based
    for t in tabs:
        if t["window_index"] == window and t["tab_index"] == idx:
            return t
    raise ValueError(f"Tab #{tab_arg} not found in window {window}")


def cmd_list(args: argparse.Namespace) -> int:
    tabs = collect_tabs()
    if args.json:
        print(json.dumps(tabs, indent=2, ensure_ascii=False))
        return 0
    print(f"{'#':>2} {'Win':>3} {'Sel':>3} {'Prov':<5} {'Lock':<4} {'Color':<9} {'PID':>6}  {'UIA Title':<38}  {'CWD'}")
    print("-" * 115)
    for t in tabs:
        sel = "*" if t["selected"] else ""
        lock = ("T" if t["title_locked"] else "-") + ("C" if t["color_locked"] else "-")
        col = t["runtime_color"] or "-"
        pid = str(t["shell_pid"] or "-")
        title = (t["uia_title"] or "")[:38]
        cwd = t["cwd"] or ""
        print(f"{t['tab_num']:>2} {t['window_index']:>3} {sel:>3} {t['provider']:<5} {lock:<4} {col:<9} {pid:>6}  {title:<38}  {cwd}")
    return 0


def cmd_setup_wt(_args: argparse.Namespace) -> int:
    cfg = load_config()
    res = setup_wt_settings(cfg)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    cfg = load_config()
    tabs = collect_tabs()
    target = find_target_tab(tabs, args.tab, args.session, args.pid, args.match, args.window)

    color_info = resolve_color(args.color, cfg) if args.color else None
    title_val = args.title
    if title_val and args.akos_prefix:
        title_val = format_akos_title(title_val, provider=args.provider or target["provider"], live=not args.dead)

    layer = args.layer
    if layer == "auto":
        # Prefer persistent when tab is already locked or user explicitly wants permanent setup
        layer = "persistent"

    if layer == "vt":
        if not target["shell_pid"]:
            print(json.dumps({"ok": False, "error": "Target tab has no live shell_pid for Layer A VT"}))
            return 1
        res = vt_apply_to_pid(
            target["shell_pid"],
            title=title_val,
            color_hex=color_info["hex"] if (color_info and not color_info["is_clear"]) else None,
            reset_color=bool(color_info and color_info["is_clear"]),
        )
        warnings = []
        if title_val and target["title_locked"]:
            warnings.append("Tab has a locked runtime_title; Layer A title will stay hidden until unlocked or set with --layer persistent.")
        if color_info and target["color_locked"]:
            warnings.append("Tab has a locked runtime_color; Layer A color will stay hidden until unlocked or set with --layer persistent.")
        if warnings:
            res["warnings"] = warnings
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    # Layer B persistent
    backup_path = save_rollback_backup(tabs, label=f"tab{target['tab_num']}")
    op: dict[str, Any] = {
        "window_index": target["window_index"],
        "hwnd": target.get("hwnd", 0),
        "tab_index": target["tab_index"],
    }
    if args.unlock_title:
        op["reset_title"] = True
    elif title_val is not None:
        op["title"] = title_val
    if color_info:
        op["color_vk"] = color_info["vk"]
        op["color_mods"] = color_info["mods"]

    res = run_layer_b_ops([op], cfg, keep_focus=args.keep_focus)
    res["backup"] = str(backup_path)
    if color_info and color_info.get("preset") is None and color_info.get("nearest_preset"):
        res["note"] = f"Custom hex {color_info['hex']} mapped to nearest Layer B preset '{color_info['nearest_preset']}'. Use --layer vt for exact arbitrary RGB."
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def cmd_batch(args: argparse.Namespace) -> int:
    cfg = load_config()
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    tabs = collect_tabs()
    backup_path = save_rollback_backup(tabs, label="batch")

    layer_b_ops: list[dict[str, Any]] = []
    vt_results: list[dict[str, Any]] = []

    for item in plan.get("tabs", []):
        target = find_target_tab(
            tabs,
            str(item["tab_num"]) if "tab_num" in item else None,
            item.get("session_id"),
            item.get("pid"),
            item.get("match"),
            int(item.get("window_index", 0)),
        )
        layer = item.get("layer", "persistent")
        title = item.get("title")
        color_arg = item.get("color")
        preserve_color = bool(item.get("preserve_existing_color", False))
        if preserve_color and target["color_locked"]:
            color_arg = None
        color_info = resolve_color(color_arg, cfg) if color_arg else None

        if layer == "vt":
            if target["shell_pid"]:
                vt_results.append(vt_apply_to_pid(
                    target["shell_pid"],
                    title=title,
                    color_hex=color_info["hex"] if (color_info and not color_info["is_clear"]) else None,
                    reset_color=bool(color_info and color_info["is_clear"]),
                ))
        else:
            op: dict[str, Any] = {
                "window_index": target["window_index"],
                "hwnd": target.get("hwnd", 0),
                "tab_index": target["tab_index"],
            }
            if item.get("unlock_title"):
                op["reset_title"] = True
            elif title is not None:
                op["title"] = title
            if color_info:
                op["color_vk"] = color_info["vk"]
                op["color_mods"] = color_info["mods"]
            if len(op) > 2:
                layer_b_ops.append(op)

    b_res = run_layer_b_ops(layer_b_ops, cfg) if layer_b_ops else {"ok": True, "results": []}
    out = {
        "ok": b_res.get("ok", True),
        "backup": str(backup_path),
        "layer_b": b_res,
        "layer_a": vt_results,
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if out["ok"] else 1


def cmd_rollback(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.backup:
        bpath = Path(args.backup)
    else:
        baks = sorted(BACKUPS_DIR.glob("tabs-backup-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not baks:
            print(json.dumps({"ok": False, "error": "No tab backups found"}))
            return 1
        bpath = baks[0]
    snap = json.loads(bpath.read_text(encoding="utf-8"))
    live_tabs = collect_tabs()
    by_sid = {t["session_id"]: t for t in live_tabs if t["session_id"]}

    ops: list[dict[str, Any]] = []
    for old in snap.get("tabs", []):
        cur = by_sid.get(old.get("session_id") or "")
        if not cur:
            continue
        op: dict[str, Any] = {"window_index": cur["window_index"], "hwnd": cur.get("hwnd", 0), "tab_index": cur["tab_index"]}
        if old.get("runtime_title") != cur.get("runtime_title"):
            if old.get("runtime_title"):
                op["title"] = old["runtime_title"]
            else:
                op["reset_title"] = True
        if old.get("runtime_color") != cur.get("runtime_color"):
            col_arg = old.get("runtime_color") or "clear"
            ci = resolve_color(col_arg, cfg)
            op["color_vk"] = ci["vk"]
            op["color_mods"] = ci["mods"]
        if len(op) > 2:
            ops.append(op)

    res = run_layer_b_ops(ops, cfg) if ops else {"ok": True, "results": [], "note": "Nothing differed from backup"}
    res["restored_from"] = str(bpath)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def cmd_unlock(args: argparse.Namespace) -> int:
    cfg = load_config()
    tabs = collect_tabs()
    target = find_target_tab(tabs, args.tab, args.session, args.pid, args.match, args.window)
    backup_path = save_rollback_backup(tabs, label=f"unlock-tab{target['tab_num']}")
    op: dict[str, Any] = {"window_index": target["window_index"], "hwnd": target.get("hwnd", 0), "tab_index": target["tab_index"]}
    if args.title or (not args.title and not args.color):
        op["reset_title"] = True
    if args.color or (not args.title and not args.color):
        ci = resolve_color("clear", cfg)
        op["color_vk"] = ci["vk"]
        op["color_mods"] = ci["mods"]
    res = run_layer_b_ops([op], cfg)
    res["backup"] = str(backup_path)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Hybrid Windows Terminal tab manager (Layer A + Layer B)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List all live Windows Terminal tabs")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_setup = sub.add_parser("setup-wt", help="Install User.wtTabs.* actions into WT settings.json")
    p_setup.set_defaults(func=cmd_setup_wt)

    p_set = sub.add_parser("set", help="Set title and/or color on a tab")
    p_set.add_argument("--tab", default="current", help="1-based tab number or 'current'")
    p_set.add_argument("--window", type=int, default=0)
    p_set.add_argument("--session", help="Target WT_SESSION GUID")
    p_set.add_argument("--pid", type=int, help="Target shell or agent PID")
    p_set.add_argument("--match", help="Substring match against current tab title")
    p_set.add_argument("--title", help="New tab title")
    p_set.add_argument("--color", help="Preset name (reels/career/akos/timewise/health/other/orange/cyan/purple/red/clear) or #RRGGBB")
    p_set.add_argument("--layer", choices=["auto", "vt", "persistent"], default="auto")
    p_set.add_argument("--akos-prefix", action="store_true", help="Format title as '<PROVIDER> <✅|❌> <Title>'")
    p_set.add_argument("--provider", choices=["AGY", "CX", "CLA", "SHELL"], help="Override detected provider for --akos-prefix")
    p_set.add_argument("--dead", action="store_true", help="Use ❌ instead of ✅ with --akos-prefix")
    p_set.add_argument("--unlock-title", action="store_true", help="Reset/unlock persistent title")
    p_set.add_argument("--keep-focus", action="store_true", help="Do not restore previous window/tab focus")
    p_set.set_defaults(func=cmd_set)

    p_batch = sub.add_parser("batch", help="Apply a JSON batch plan with automatic rollback backup")
    p_batch.add_argument("plan", help="Path to plan JSON file")
    p_batch.set_defaults(func=cmd_batch)

    p_rb = sub.add_parser("rollback", help="Restore tab names/colors from a backup")
    p_rb.add_argument("backup", nargs="?", help="Optional backup file path (defaults to latest)")
    p_rb.set_defaults(func=cmd_rollback)

    p_un = sub.add_parser("unlock", help="Unlock manual runtime title and/or color on a tab")
    p_un.add_argument("--tab", default="current")
    p_un.add_argument("--window", type=int, default=0)
    p_un.add_argument("--session")
    p_un.add_argument("--pid", type=int)
    p_un.add_argument("--match")
    p_un.add_argument("--title", action="store_true", help="Unlock title only")
    p_un.add_argument("--color", action="store_true", help="Unlock color only")
    p_un.set_defaults(func=cmd_unlock)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

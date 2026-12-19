#!/usr/bin/env python3
"""Ultra-fast Layer A lifecycle hook for Antigravity CLI (`agy`).

Silently updates the current Windows Terminal tab via CONOUT$ (no focus steal,
no window flash, never overrides manually locked Layer B tabs):
  - SessionStart:  sets title `AGY ✅ <folder>` (fixes chrome-devtools-mcp hijack) + start color
  - PreInvocation: on invocationNum==0 sets working color (#F6D08A) + refreshes title from prompt/folder
  - Stop:          sets done/waiting color (#8CE0A8) (or error #DC2626) + refreshes title

Always emits `{}` on stdout and exits 0 so it can NEVER block or slow down `agy`.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import sys

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_CACHE_DIR = BASE_DIR / "hook-state"

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


def _emit_vt_to_current_console(title: str | None, color_hex: str | None) -> None:
    if not os.environ.get("WT_SESSION"):
        return
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetConsoleMode.restype = wintypes.BOOL
    k32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.SetConsoleMode.restype = wintypes.BOOL
    k32.WriteFile.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p
    ]
    k32.WriteFile.restype = wintypes.BOOL
    k32.SetConsoleTitleW.argtypes = [wintypes.LPCWSTR]
    k32.SetConsoleTitleW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    parts: list[str] = []
    if title:
        try:
            k32.SetConsoleTitleW(title)
        except Exception:
            pass
        parts.append(f"\x1b]0;{title}\x07")
    if color_hex:
        hx = color_hex.strip().lstrip("#")
        if len(hx) == 6:
            parts.append(f"\x1b[2;263;264,|\x1b]4;264;rgb:{hx[0:2]}/{hx[2:4]}/{hx[4:6]}\x1b\\")
    if not parts:
        return

    h = k32.CreateFileW(
        "CONOUT$", GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
        None, OPEN_EXISTING, 0, None,
    )
    if h == INVALID_HANDLE_VALUE or not h:
        return
    try:
        mode = wintypes.DWORD(0)
        if k32.GetConsoleMode(h, ctypes.byref(mode)):
            if not (mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING):
                k32.SetConsoleMode(h, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING)
        data = "".join(parts).encode("utf-8")
        written = wintypes.DWORD(0)
        k32.WriteFile(h, data, len(data), ctypes.byref(written), None)
    finally:
        k32.CloseHandle(h)


def _derive_topic(payload: dict) -> str:
    conv_id = str(payload.get("conversationId") or "")
    cache_file = STATE_CACHE_DIR / f"{conv_id}.txt" if conv_id else None

    # Prefer cached concise topic from first meaningful user input
    last_input = str(payload.get("lastUserInput") or "").strip()
    if last_input and len(last_input) >= 4 and not re.fullmatch(r"[\d\s.,!?]+", last_input):
        cleaned = re.sub(r"\s+", " ", last_input)
        cleaned = re.sub(r"\b(PP2|App2)\b", "AKOS", cleaned, flags=re.I)
        topic = cleaned[:30].rstrip(" ,.;:-")
        if cache_file:
            try:
                STATE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                if not cache_file.exists():
                    cache_file.write_text(topic, encoding="utf-8")
                else:
                    topic = cache_file.read_text(encoding="utf-8").strip() or topic
            except Exception:
                pass
        return topic

    if cache_file and cache_file.exists():
        try:
            cached = cache_file.read_text(encoding="utf-8").strip()
            if cached:
                return cached
        except Exception:
            pass

    cwd = str(payload.get("cwd") or "")
    if cwd:
        name = Path(cwd).name
        user = os.environ.get("USERNAME", "").lower()
        if name and name.lower() not in (user, "administrator", "users"):
            return name
    return "AKOS"


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not CONFIG_PATH.exists():
            print("{}")
            return 0
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("agy_hook", {})
        if not cfg.get("enabled", True):
            print("{}")
            return 0

        event = str(payload.get("hookEventName") or "")
        colors = cfg.get("status_colors", {})
        provider = cfg.get("prefix_provider", "AGY")
        emoji = "✅" if cfg.get("use_live_emoji", True) else ""
        prefix = f"{provider} {emoji} ".strip() + " "

        if event == "PreInvocation":
            # Only fire on turn start (invocationNum == 0) to keep tool loops ultra-fast
            if int(payload.get("invocationNum") or 0) != 0:
                print("{}")
                return 0
            topic = _derive_topic(payload)
            _emit_vt_to_current_console(f"{prefix}{topic}", colors.get("working"))
        elif event == "SessionStart":
            topic = _derive_topic(payload)
            _emit_vt_to_current_console(f"{prefix}{topic}", colors.get("start"))
        elif event == "Stop":
            topic = _derive_topic(payload)
            term = str(payload.get("terminationReason") or "")
            col = colors.get("error") if term == "ERROR" else colors.get("done")
            _emit_vt_to_current_console(f"{prefix}{topic}", col)
    except Exception:
        pass
    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

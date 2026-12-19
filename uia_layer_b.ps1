param(
    [Parameter(Mandatory=$true)]
    [string]$OpsJsonPath
)

$ErrorActionPreference = "Stop"
try { $OutputEncoding = [System.Text.UTF8Encoding]::new($false); [Console]::OutputEncoding = $OutputEncoding } catch {}
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName System.Windows.Forms

$win32Code = @"
using System;
using System.Runtime.InteropServices;

public static class WtNativeInput {
    [StructLayout(LayoutKind.Sequential)]
    public struct INPUT {
        public uint type;
        public INPUTUNION u;
    }
    [StructLayout(LayoutKind.Explicit)]
    public struct INPUTUNION {
        [FieldOffset(0)] public KEYBDINPUT ki;
        [FieldOffset(0)] public MOUSEINPUT mi;
    }
    [StructLayout(LayoutKind.Sequential)]
    public struct KEYBDINPUT {
        public ushort wVk;
        public ushort wScan;
        public uint dwFlags;
        public uint time;
        public IntPtr dwExtraInfo;
    }
    [StructLayout(LayoutKind.Sequential)]
    public struct MOUSEINPUT {
        public int dx;
        public int dy;
        public uint mouseData;
        public uint dwFlags;
        public uint time;
        public IntPtr dwExtraInfo;
    }

    public const uint INPUT_KEYBOARD = 1;
    public const uint KEYEVENTF_KEYUP = 0x0002;

    [DllImport("user32.dll", SetLastError=true)]
    public static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);

    [DllImport("user32.dll")]
    public static extern bool SetForegroundWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

    [DllImport("user32.dll")]
    public static extern bool IsIconic(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

    [DllImport("kernel32.dll")]
    public static extern uint GetCurrentThreadId();

    [DllImport("user32.dll")]
    public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);

    [DllImport("user32.dll")]
    public static extern bool BringWindowToTop(IntPtr hWnd);

    public static bool ForceForeground(IntPtr hWnd) {
        if (hWnd == IntPtr.Zero) return false;
        if (IsIconic(hWnd)) ShowWindow(hWnd, 9); // SW_RESTORE
        IntPtr fg = GetForegroundWindow();
        if (fg == hWnd) return true;
        uint curTid = GetCurrentThreadId();
        uint dummy;
        uint fgTid = GetWindowThreadProcessId(fg, out dummy);
        uint targetTid = GetWindowThreadProcessId(hWnd, out dummy);
        bool attachedFg = false;
        bool attachedTarget = false;
        try {
            if (fgTid != 0 && fgTid != curTid) attachedFg = AttachThreadInput(curTid, fgTid, true);
            if (targetTid != 0 && targetTid != curTid) attachedTarget = AttachThreadInput(curTid, targetTid, true);
            BringWindowToTop(hWnd);
            SetForegroundWindow(hWnd);
        } finally {
            if (attachedTarget) AttachThreadInput(curTid, targetTid, false);
            if (attachedFg) AttachThreadInput(curTid, fgTid, false);
        }
        return GetForegroundWindow() == hWnd;
    }

    private static INPUT MakeKey(ushort vk, bool keyUp) {
        return new INPUT {
            type = INPUT_KEYBOARD,
            u = new INPUTUNION {
                ki = new KEYBDINPUT {
                    wVk = vk,
                    wScan = 0,
                    dwFlags = keyUp ? KEYEVENTF_KEYUP : 0,
                    time = 0,
                    dwExtraInfo = IntPtr.Zero
                }
            }
        };
    }

    public static void SendChord(ushort[] mods, ushort vk) {
        var list = new System.Collections.Generic.List<INPUT>();
        foreach (var m in mods) list.Add(MakeKey(m, false));
        list.Add(MakeKey(vk, false));
        list.Add(MakeKey(vk, true));
        for (int i = mods.Length - 1; i >= 0; i--) list.Add(MakeKey(mods[i], true));
        SendInput((uint)list.Count, list.ToArray(), Marshal.SizeOf(typeof(INPUT)));
    }

    public delegate bool EnumProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr lParam);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr hWnd, System.Text.StringBuilder sb, int max);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);

    public static long[] FindWtHwnds() {
        var list = new System.Collections.Generic.List<long>();
        EnumWindows((h, l) => {
            if (IsWindowVisible(h)) {
                var sb = new System.Text.StringBuilder(64);
                GetClassName(h, sb, 64);
                if (sb.ToString() == "CASCADIA_HOSTING_WINDOW_CLASS") list.Add(h.ToInt64());
            }
            return true;
        }, IntPtr.Zero);
        return list.ToArray();
    }

    public static void SendKey(ushort vk) {
        SendChord(new ushort[0], vk);
    }
}
"@
Add-Type -TypeDefinition $win32Code

function Get-ModVks($mods) {
    $out = New-Object System.Collections.Generic.List[uint16]
    foreach ($m in $mods) {
        switch ($m.ToLower()) {
            "ctrl"  { $out.Add(0x11) }
            "alt"   { $out.Add(0x12) }
            "shift" { $out.Add(0x10) }
        }
    }
    return $out.ToArray()
}

function Get-TabItemsFast($winRoot) {
    $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
    $aidCond = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::AutomationIdProperty,
        "TabListView"
    )
    $tabCond = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
        [System.Windows.Automation.ControlType]::TabItem
    )
    # Walk only InputSite -> TabView -> TabListView (never enters TermControl!)
    $child = $walker.GetFirstChild($winRoot)
    $tlv = $null
    while ($child) {
        if ($child.Current.ClassName -like "*InputSite*") {
            $tv = $walker.GetFirstChild($child)
            while ($tv) {
                if ($tv.Current.AutomationId -eq "TabView") {
                    $tlv = $tv.FindFirst([System.Windows.Automation.TreeScope]::Children, $aidCond)
                    break
                }
                $tv = $walker.GetNextSibling($tv)
            }
            if ($tlv) { break }
        }
        $child = $walker.GetNextSibling($child)
    }
    if (-not $tlv) { return @() }
    $col = $tlv.FindAll([System.Windows.Automation.TreeScope]::Children, $tabCond)
    $arr = New-Object System.Collections.Generic.List[System.Windows.Automation.AutomationElement]
    for ($i = 0; $i -lt $col.Count; $i++) { $arr.Add($col[$i]) }
    return ,$arr
}

function Select-TabItem($tabItem) {
    try {
        $sp = $tabItem.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern)
        $sp.Select()
        return $true
    } catch {
        return $false
    }
}

function Set-TabRenameText($title, $renamerMods, $renamerVk) {
    [WtNativeInput]::SendChord($renamerMods, [uint16]$renamerVk)
    $edit = $null
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        Start-Sleep -Milliseconds 35
        try {
            $focused = [System.Windows.Automation.AutomationElement]::FocusedElement
            if ($focused -and $focused.Current.ControlType -eq [System.Windows.Automation.ControlType]::Edit) {
                $edit = $focused
                break
            }
        } catch {}
    }
    if (-not $edit) {
        [WtNativeInput]::SendKey(0x1B)
        return $false
    }

    $usedValuePattern = $false
    try {
        $vp = $edit.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
        $vp.SetValue($title)
        $usedValuePattern = $true
    } catch {}

    if (-not $usedValuePattern) {
        $oldClip = $null
        try {
            if ([System.Windows.Forms.Clipboard]::ContainsText()) {
                $oldClip = [System.Windows.Forms.Clipboard]::GetText()
            }
        } catch {}
        [System.Windows.Forms.Clipboard]::SetText($title)
        [WtNativeInput]::SendChord([uint16[]]@(0x11), 0x41) # Ctrl+A
        Start-Sleep -Milliseconds 20
        [WtNativeInput]::SendChord([uint16[]]@(0x11), 0x56) # Ctrl+V
        Start-Sleep -Milliseconds 30
        if ($null -ne $oldClip) {
            try { [System.Windows.Forms.Clipboard]::SetText($oldClip) } catch {}
        }
    }

    Start-Sleep -Milliseconds 40
    [WtNativeInput]::SendKey(0x0D) # VK_RETURN
    Start-Sleep -Milliseconds 70
    return $true
}

$spec = Get-Content $OpsJsonPath -Raw -Encoding UTF8 | ConvertFrom-Json
$prevFg = [WtNativeInput]::GetForegroundWindow()

# Enumerate all visible Windows Terminal windows via Win32 EnumWindows (never blocks on unrelated desktop windows)
$wtHwnds = [WtNativeInput]::FindWtHwnds()
if ($wtHwnds.Count -eq 0) {
    @{ ok = $false; error = "No WindowsTerminal window found" } | ConvertTo-Json -Compress
    exit 1
}

$winByHwnd = @{}
$winList = @()
foreach ($h in $wtHwnds) {
    try {
        $el = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$h)
        if ($el) {
            $winByHwnd[[int64]$h] = $el
            $winList += $el
        }
    } catch {}
}

$results = @()
$groups = $spec.ops | Group-Object -Property { if ($null -ne $_.hwnd -and [int64]$_.hwnd -ne 0) { "hwnd:" + [int64]$_.hwnd } else { "idx:" + $(if ($null -ne $_.window_index) { $_.window_index } else { 0 }) } }

foreach ($g in $groups) {
    $key = $g.Name
    $root = $null
    if ($key.StartsWith("hwnd:")) {
        $h = [int64]$key.Substring(5)
        if ($winByHwnd.ContainsKey($h)) { $root = $winByHwnd[$h] }
    } else {
        $wi = [int]$key.Substring(4)
        if ($wi -ge 0 -and $wi -lt $winList.Count) { $root = $winList[$wi] }
    }
    if (-not $root) {
        $results += @{ key = $key; ok = $false; error = "Target WT window not found" }
        continue
    }

    $hwnd = [IntPtr]([int64]$root.Current.NativeWindowHandle)
    $tabs = Get-TabItemsFast $root

    # Remember originally selected tab
    $origSelectedIdx = -1
    for ($i = 0; $i -lt $tabs.Count; $i++) {
        try {
            $sp = $tabs[$i].GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern)
            if ($sp.Current.IsSelected) { $origSelectedIdx = $i; break }
        } catch {}
    }

    [WtNativeInput]::ForceForeground($hwnd) | Out-Null
    Start-Sleep -Milliseconds 90

    foreach ($op in $g.Group) {
        $tabIdx = [int]$op.tab_index
        if ($tabIdx -lt 0 -or $tabIdx -ge $tabs.Count) {
            $results += @{ tab_index = $tabIdx; hwnd = [int64]$hwnd; ok = $false; error = "Tab index out of range ($($tabs.Count) tabs)" }
            continue
        }

        Select-TabItem $tabs[$tabIdx] | Out-Null
        Start-Sleep -Milliseconds 130

        $opRes = @{
            hwnd = [int64]$hwnd
            tab_index = $tabIdx
            ok = $true
            renamed = $false
            colored = $false
            title_after = $null
        }

        # Apply color FIRST (before openTabRenamer) so XAML focus never races with TabRenamer closing
        if ($null -ne $op.color_vk) {
            $cMods = Get-ModVks $op.color_mods
            [WtNativeInput]::SendChord($cMods, [uint16]$op.color_vk)
            Start-Sleep -Milliseconds 120
            $opRes.colored = $true
        }

        if ($op.reset_title -eq $true) {
            $rMods = Get-ModVks $spec.reset_title_action.mods
            [WtNativeInput]::SendChord($rMods, [uint16]$spec.reset_title_action.vk)
            Start-Sleep -Milliseconds 100
            $opRes.renamed = $true
        } elseif ($null -ne $op.title -and $op.title -ne "") {
            $oMods = Get-ModVks $spec.open_renamer_action.mods
            $okRename = Set-TabRenameText -title $op.title -renamerMods $oMods -renamerVk $spec.open_renamer_action.vk
            $opRes.renamed = $okRename
            if (-not $okRename) { $opRes.ok = $false; $opRes.error = "TabRenamer Edit control did not open" }
        }

        try {
            $freshTabs = Get-TabItemsFast $root
            if ($tabIdx -lt $freshTabs.Count) {
                $opRes.title_after = $freshTabs[$tabIdx].Current.Name
            }
        } catch {}

        $results += $opRes
    }

    if ($origSelectedIdx -ge 0 -and $origSelectedIdx -lt $tabs.Count -and -not ($spec.keep_focus -eq $true)) {
        try {
            $freshTabs = Get-TabItemsFast $root
            if ($origSelectedIdx -lt $freshTabs.Count) {
                Select-TabItem $freshTabs[$origSelectedIdx] | Out-Null
            }
        } catch {}
    }
}

if ($prevFg -ne [IntPtr]::Zero -and -not ($spec.keep_focus -eq $true)) {
    [WtNativeInput]::ForceForeground($prevFg) | Out-Null
}

@{ ok = $true; results = $results } | ConvertTo-Json -Depth 5 -Compress

$ErrorActionPreference = "Stop"

function ConvertTo-VbsAsciiExpr {
    param([string]$Text)
    $parts = @()
    $buf = New-Object System.Text.StringBuilder
    foreach ($ch in $Text.ToCharArray()) {
        $code = [int][char]$ch
        if ($code -ge 32 -and $code -le 126 -and $ch -ne '"') {
            [void]$buf.Append($ch)
        } elseif ($ch -eq '"') {
            [void]$buf.Append('""')
        } else {
            if ($buf.Length -gt 0) {
                $parts += '"' + $buf.ToString() + '"'
                $buf.Clear() | Out-Null
            }
            $parts += "ChrW($code)"
        }
    }
    if ($buf.Length -gt 0) {
        $parts += '"' + $buf.ToString() + '"'
    }
    return ($parts -join " & ")
}

$projectDir = Split-Path -Parent $PSScriptRoot
$pythonwCmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
$pythonwExe = if ($pythonwCmd) { $pythonwCmd.Source } else { "pythonw.exe" }

$startupDir = [Environment]::GetFolderPath("Startup")
$vbsDest = Join-Path $startupDir "ViralVideoPanel.vbs"

$baseDirExpr = ConvertTo-VbsAsciiExpr $projectDir
$pyExeExpr = ConvertTo-VbsAsciiExpr $pythonwExe

$vbsContent = @"
Set shell = CreateObject("WScript.Shell")
baseDir = $baseDirExpr
pythonwExe = $pyExeExpr
shell.CurrentDirectory = baseDir
shell.Run """" & pythonwExe & """ """ & baseDir & "\watchdog.py""", 0, False
"@

[System.IO.File]::WriteAllText($vbsDest, $vbsContent, [System.Text.Encoding]::ASCII)
Write-Output "AUTOSTART_VBS=$vbsDest"

$watchdogPy = Join-Path $projectDir "watchdog.py"
$runCmd = "`"$pythonwExe`" `"$watchdogPy`""
$regPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"

New-ItemProperty -Path $regPath -Name "ViralVideoPanel" -Value $runCmd -PropertyType String -Force | Out-Null
Write-Output "AUTOSTART_REG=$runCmd"

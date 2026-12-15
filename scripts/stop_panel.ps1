$ErrorActionPreference = "SilentlyContinue"
$projectDir = Split-Path -Parent $PSScriptRoot
$dataDir = Join-Path $projectDir "data"

foreach ($pidFile in @("watchdog.pid", "server.pid")) {
    $full = Join-Path $dataDir $pidFile
    if (Test-Path $full) {
        $procId = (Get-Content $full -Raw).Trim()
        if ($procId -match '^\d+$') {
            Stop-Process -Id ([int]$procId) -Force
            Write-Output "STOPPED_$pidFile=$procId"
        }
        Remove-Item $full -Force
    }
}

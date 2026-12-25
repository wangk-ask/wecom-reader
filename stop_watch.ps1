$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PidFile = Join-Path $ProjectRoot 'watch.pid'
$SupervisorPidFile = Join-Path $ProjectRoot 'watch-supervisor.pid'
$StopFile = Join-Path $ProjectRoot 'watch.stop'

Set-Content -LiteralPath $StopFile -Value (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')

$currentProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $PID" -ErrorAction SilentlyContinue
$protectedProcessIds = @($PID, $currentProcess.ParentProcessId)
$processes = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object {
        $_.ProcessId -notin $protectedProcessIds -and
        $_.CommandLine -and (
            $_.CommandLine -match 'wecom_reader\.cli.+watch' -or
            $_.CommandLine -match 'watch_wecom\.ps1'
        )
    }
foreach ($process in $processes) {
    Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
}

Remove-Item $PidFile, $SupervisorPidFile -Force -ErrorAction SilentlyContinue
Write-Output ("watch stopped ({0} process(es))" -f @($processes).Count)

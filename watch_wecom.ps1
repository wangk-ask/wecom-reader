param(
    [int]$Interval = 1,
    [int]$Timeout = 120
)

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$DbDir = $env:WECOM_DB_DIR
if (-not $DbDir) {
    $WXWorkRoot = $env:WECOM_WXWORK_ROOT
    if (-not $WXWorkRoot) {
        $WXWorkRoot = Join-Path $env:USERPROFILE 'Documents\WXWork'
    }
    $DbDir = Get-ChildItem -LiteralPath $WXWorkRoot -Directory -ErrorAction Stop |
        Where-Object { $_.Name -match '^\d{10,}$' } |
        ForEach-Object {
            $Candidate = Join-Path $_.FullName 'Data'
            $MessageDb = Join-Path $Candidate 'message.db'
            if (Test-Path -LiteralPath $MessageDb) {
                [pscustomobject]@{
                    DataDirectory = $Candidate
                    LastWriteTime = (Get-Item -LiteralPath $MessageDb).LastWriteTime
                }
            }
        } |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1 -ExpandProperty DataDirectory
}
if (-not $DbDir) {
    throw 'Could not find a WeCom account Data directory. Set WECOM_DB_DIR to its full path.'
}

Set-Location $ProjectRoot
$StopFile = Join-Path $ProjectRoot 'watch.stop'
$SupervisorPidFile = Join-Path $ProjectRoot 'watch-supervisor.pid'
$PidFile = Join-Path $ProjectRoot 'watch.pid'
$SupervisorLog = Join-Path $ProjectRoot 'watch-supervisor.log'
$RuntimeLog = Join-Path $ProjectRoot 'watch-runtime.log'
$RuntimeErrorLog = Join-Path $ProjectRoot 'watch-runtime-error.log'
Remove-Item -LiteralPath $StopFile -Force -ErrorAction SilentlyContinue
Set-Content -LiteralPath $SupervisorPidFile -Value $PID
Set-Content -LiteralPath $PidFile -Value $PID

$Python = (Get-Command python -ErrorAction Stop).Source
$Arguments = @(
    '-m', 'wecom_reader.cli',
    '--db-dir', $DbDir,
    '--decrypted-dir', '.\wxwork_decrypted',
    'watch', '--interval', $Interval, '--timeout', $Timeout
)

try {
    Add-Content -LiteralPath $SupervisorLog -Value ("watch_supervisor_started {0} db={1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $DbDir)
    Add-Content -LiteralPath $RuntimeLog -Value ("watch_process_started {0} db={1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $DbDir)
    while (-not (Test-Path -LiteralPath $StopFile)) {
        $startedAt = Get-Date
        & $Python @Arguments 1>> $RuntimeLog 2>> $RuntimeErrorLog
        $exitCode = $LASTEXITCODE
        if (Test-Path -LiteralPath $StopFile) { break }
        Add-Content -LiteralPath $SupervisorLog -Value ("watcher_exited code={0} at={1}; restarting in 5 seconds" -f $exitCode, (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'))
        Start-Sleep -Seconds 5
    }
}
finally {
    Add-Content -LiteralPath $SupervisorLog -Value ("watch_supervisor_stopped {0}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'))
    Remove-Item -LiteralPath $SupervisorPidFile, $PidFile -Force -ErrorAction SilentlyContinue
}

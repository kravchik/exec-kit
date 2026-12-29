# Windows PowerShell 5.1 and PowerShell 7 use the same CRT quoting here.
$ErrorActionPreference = 'Stop'

function ConvertTo-ExecKitWindowsArgument([AllowEmptyString()][string] $Value) {
    $escapedQuotes = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
    $escapedTrailingSlashes = [regex]::Replace($escapedQuotes, '(\\+)$', '$1$1')
    return '"' + $escapedTrailingSlashes + '"'
}

if ($env:EXEC_KIT_PYTHON) {
    $python = Get-Item -LiteralPath $env:EXEC_KIT_PYTHON -ErrorAction SilentlyContinue
} else {
    $python = Get-Command python.exe -CommandType Application -All -ErrorAction SilentlyContinue |
        ForEach-Object { Get-Item -LiteralPath $_.Source -ErrorAction SilentlyContinue } |
        Where-Object { $_.Length -gt 0 } |
        Select-Object -First 1
}

if (-not $python -or $python.PSIsContainer -or $python.Length -eq 0) {
    Write-Output 'run-command: error [python_unavailable]: a Windows Python 3.13+ executable is required'
    Write-Output 'run-command: fix: add python.exe to PATH or set EXEC_KIT_PYTHON to its full path'
    exit 126
}

$start = [Diagnostics.ProcessStartInfo]::new()
$start.FileName = $python.FullName
$start.UseShellExecute = $false
$start.WorkingDirectory = (Get-Location -PSProvider FileSystem).ProviderPath
$runnerArguments = @('-I', '-X', 'utf8', (Join-Path $PSScriptRoot 'run-command.py')) + $args
$start.Arguments = ($runnerArguments | ForEach-Object {
    ConvertTo-ExecKitWindowsArgument $_
}) -join ' '

try {
    $process = [Diagnostics.Process]::Start($start)
} catch {
    Write-Output 'run-command: error [python_unavailable]: Python could not be started'
    Write-Output 'run-command: fix: verify EXEC_KIT_PYTHON or use another Python 3.13+ executable'
    exit 126
}

try {
    $process.WaitForExit()
    $exitCode = $process.ExitCode
} finally {
    if (-not $process.HasExited) {
        $process.Kill()
    }
    $process.Dispose()
}
exit $exitCode

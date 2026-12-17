[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$NewExe,
    [Parameter(Mandatory = $true)][string]$InstallPath,
    [string]$ServiceName = "",
    [string[]]$RestartArguments = @(),
    [int]$LockTimeoutSeconds = 30
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

function Write-Result([bool]$Ok, [string]$Stage, [string]$Message) {
    [pscustomobject]@{
        ok = $Ok
        stage = $Stage
        message = $Message
        install_path = $script:Installed
        timestamp = [DateTimeOffset]::Now.ToString("o")
    } | ConvertTo-Json -Compress
}

function Get-Sha256Hex([string]$Path) {
    $stream = [IO.File]::OpenRead($Path)
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = $sha.ComputeHash($stream)
        return ([BitConverter]::ToString($bytes)).Replace("-", "")
    } finally {
        $sha.Dispose()
        $stream.Dispose()
    }
}

$script:Installed = [IO.Path]::GetFullPath($InstallPath)
$source = [IO.Path]::GetFullPath($NewExe)
$backup = "$script:Installed.bak"
$staged = "$script:Installed.new"
$stage = "preflight"

try {
    if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
        throw "New executable does not exist: $source"
    }
    if ($source -eq $script:Installed) {
        throw "NewExe and InstallPath must differ."
    }
    if ($ServiceName) {
        $stage = "stop_service"
        Stop-Service -Name $ServiceName -Force -ErrorAction Stop
    }

    $stage = "stop_processes"
    $processes = Get-CimInstance Win32_Process | Where-Object {
        $_.ExecutablePath -and ([IO.Path]::GetFullPath($_.ExecutablePath) -ieq $script:Installed)
    }
    foreach ($process in $processes) {
        Stop-Process -Id $process.ProcessId -Force -ErrorAction Stop
    }

    $stage = "wait_for_exe_release"
    $deadline = [DateTimeOffset]::Now.AddSeconds($LockTimeoutSeconds)
    while (Test-Path -LiteralPath $script:Installed) {
        try {
            $stream = [IO.File]::Open($script:Installed, "Open", "ReadWrite", "None")
            $stream.Dispose()
            break
        } catch [IO.IOException] {
            if ([DateTimeOffset]::Now -ge $deadline) { throw }
            Start-Sleep -Milliseconds 250
        }
    }

    $stage = "install"
    if (Test-Path -LiteralPath $script:Installed) {
        Copy-Item -LiteralPath $script:Installed -Destination $backup -Force
    }
    Copy-Item -LiteralPath $source -Destination $staged -Force
    Move-Item -LiteralPath $staged -Destination $script:Installed -Force
    $sourceHash = Get-Sha256Hex $source
    $installedHash = Get-Sha256Hex $script:Installed
    if ($sourceHash -ne $installedHash) { throw "Installed executable hash mismatch." }

    $stage = "restart"
    if ($ServiceName) {
        Start-Service -Name $ServiceName -ErrorAction Stop
    } else {
        Start-Process -FilePath $script:Installed -ArgumentList $RestartArguments -ErrorAction Stop | Out-Null
    }
    Write-Result $true "complete" "Upgrade installed and restarted."
    exit 0
} catch {
    $failure = $_
    if ((Test-Path -LiteralPath $backup) -and -not (Test-Path -LiteralPath $script:Installed)) {
        Copy-Item -LiteralPath $backup -Destination $script:Installed -Force
    }
    Write-Result $false $stage $failure.Exception.Message
    exit 1
} finally {
    Remove-Item -LiteralPath $staged -Force -ErrorAction SilentlyContinue
}

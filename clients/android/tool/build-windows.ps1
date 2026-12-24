param([string]$Output = 'dist')
$ErrorActionPreference = 'Stop'

function Assert-Exit([string]$Step) {
    if ($LASTEXITCODE -ne 0) { throw "$Step failed (exit $LASTEXITCODE)." }
}

$outputPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Output)
$client = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$repo = (Resolve-Path (Join-Path $client '../..')).Path
$release = Join-Path $client 'build/windows/x64/runner/Release'

Push-Location $client
try {
    flutter pub get
    Assert-Exit 'Flutter pub get'
    flutter build windows --release
    Assert-Exit 'Flutter Windows build'
} finally {
    Pop-Location
}

Push-Location (Join-Path $repo 'backend')
try {
    go build -ldflags '-H windowsgui' -o (Join-Path $release 'deck-extras.exe') ./cmd/panel-extras
    Assert-Exit 'Windows helper build'
} finally {
    Pop-Location
}

$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
$vs = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
Assert-Exit 'Visual Studio lookup'
if (-not $vs) { throw 'Visual Studio C++ build tools were not found.' }
$msvc = Join-Path $vs 'VC/Redist/MSVC'
$crt = Get-ChildItem $msvc -Directory | Where-Object { $_.Name -match '^\d+(\.\d+){1,3}$' } |
    Sort-Object { [version]$_.Name } -Descending |
    ForEach-Object {
        Get-ChildItem (Join-Path $_.FullName 'x64') -Directory -Filter 'Microsoft.VC*.CRT' -ErrorAction SilentlyContinue
    } | Select-Object -First 1
if (-not $crt) { throw 'The x64 Visual C++ redistributable DLLs were not found.' }
Copy-Item (Join-Path $crt.FullName '*.dll') $release

# Exercise the complete daemon → Windows AF_UNIX → helper pipe path with
# an isolated demo, with the device listener disabled.
$fixture = Join-Path ([IO.Path]::GetTempPath()) ('agents-panel-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory $fixture | Out-Null
$previousData = $env:AGENTSTERM_HOME
$daemon = $null
try {
    Push-Location (Join-Path $repo 'backend')
    try {
        go build -o (Join-Path $fixture 'agentctl.exe') ./cmd/agentctl
        Assert-Exit 'Demo daemon build'
    } finally {
        Pop-Location
    }
    $env:AGENTSTERM_HOME = $fixture
    '{"localAddr":"127.0.0.1:0","deviceAddr":""}' | Set-Content (Join-Path $fixture 'config.json') -Encoding ascii
    $daemon = Start-Process (Join-Path $fixture 'agentctl.exe') -ArgumentList 'serve','--demo','--still' -PassThru -WindowStyle Hidden
    $connected = $false
    for ($attempt = 0; $attempt -lt 16 -and -not $connected; $attempt++) {
        $capture = Join-Path $fixture 'capture.json'
        $helper = Start-Process (Join-Path $release 'deck-extras.exe') -PassThru -Wait -RedirectStandardOutput $capture
        if ($helper.ExitCode -ne 0) { throw 'The Windows helper exited with an error.' }
        $reply = Get-Content $capture -Raw -Encoding utf8 | ConvertFrom-Json
        $connected = $reply.state.agents.Count -gt 0
        if (-not $connected) { Start-Sleep -Milliseconds 250 }
    }
    if (-not $connected -or -not $reply.extras.mac.mem.total -or -not $reply.extras.mac.disk.total -or $null -eq $reply.extras.mac.cpu) {
        throw 'Windows smoke test failed to read agents or PC metrics.'
    }
    if ($null -eq $reply.extras.mac.worked.seconds -or -not $reply.extras.accounts) {
        throw 'Windows smoke test failed to read work time or accounts.'
    }
    $request = Join-Path $fixture 'request.json'
    '{"path":"/v1/projects"}' | Set-Content $request -Encoding ascii
    $helper = Start-Process (Join-Path $release 'deck-extras.exe') -ArgumentList 'request' -Wait -PassThru -RedirectStandardInput $request -RedirectStandardOutput $capture
    $projects = Get-Content $capture -Raw -Encoding utf8 | ConvertFrom-Json
    if ($helper.ExitCode -ne 0 -or $projects.error -or -not ($projects.PSObject.Properties.Name -contains 'projects')) {
        throw 'Windows smoke test failed to request the project picker data.'
    }
} finally {
    if ($daemon -and -not $daemon.HasExited) { Stop-Process -Id $daemon.Id }
    $env:AGENTSTERM_HOME = $previousData
    Remove-Item -Recurse -Force $fixture
}

$notes = @'
Agents Panel for Windows 11 (x64)

Extract the entire ZIP and open agents_panel.exe.
Start your existing agentctl serve in the same Windows user account.
The panel reads its local Unix socket and displays agents, PC metrics and
Claude limits when agentctl has received them. It needs no programming tools
on the PC. New agent and Continue a session open a Windows console.
Chat reads Claude transcripts and sends to a verified idle Windows console.
Claude Code or Codex must be installed and available on PATH to start them.
'@
Set-Content (Join-Path $release 'README.txt') $notes -Encoding ascii
New-Item -ItemType Directory -Force $outputPath | Out-Null
Compress-Archive -Path (Join-Path $release '*') -DestinationPath (Join-Path $outputPath 'Agents-Panel-Windows-x64.zip') -Force

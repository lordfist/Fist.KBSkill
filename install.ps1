# Install Fist KB into one project (Windows; on macOS and Linux use install.sh).
#
# From a checkout:  powershell -ExecutionPolicy Bypass -File install.ps1 [PROJECT] [installer options]
# From GitHub:      & ([scriptblock]::Create((irm https://raw.githubusercontent.com/lordfist/Fist.KBSkill/main/install.ps1))) [PROJECT] [options]
#
# PROJECT defaults to the current directory. Options are passed to scripts\install_project.py
# (--with-mcp, --with-viewer, --no-hook, --allow-writes, --dry-run, --uninstall, ...; see --help).
# Uses Python 3.11+ (FIST_KB_PYTHON, the py launcher, or python on PATH). Without one, it prepares a private
# Python with uv inside PROJECT\.fist-kb, downloading uv there first if uv is not on PATH. Nothing is installed
# outside the project. FIST_KB_REPO (owner/name) and FIST_KB_REF (branch or tag) choose what is downloaded when
# not run from a checkout. Only the installer uses PowerShell; the installed project does not.
$ErrorActionPreference = 'Stop'
$repo = if ($env:FIST_KB_REPO) { $env:FIST_KB_REPO } else { 'lordfist/Fist.KBSkill' }
$ref = if ($env:FIST_KB_REF) { $env:FIST_KB_REF } else { 'main' }
$uvVersion = '0.13.5'

$rest = @($args)
$project = '.'
if ($rest.Count -gt 0 -and -not ([string]$rest[0]).StartsWith('-')) {
    $project = $rest[0]
    $rest = @($rest | Select-Object -Skip 1)
}
$project = (Resolve-Path -LiteralPath $project).ProviderPath

$temporary = $null
$code = 1
# Restore the caller's session afterwards: this script may run inside an interactive PowerShell.
$savedEnv = @{}
foreach ($name in 'UV_UNMANAGED_INSTALL', 'UV_PYTHON_INSTALL_DIR', 'UV_CACHE_DIR') {
    $savedEnv[$name] = [Environment]::GetEnvironmentVariable($name)
}
try {
    $source = $null
    if ($PSCommandPath) {
        $here = Split-Path -Parent $PSCommandPath
        if (Test-Path -LiteralPath (Join-Path $here 'scripts\install_project.py')) { $source = $here }
    }
    function Test-Python([string[]]$Command) {
        try {
            $exe = $Command[0]
            $prefix = @($Command | Select-Object -Skip 1)
            & $exe @prefix -I -B -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>$null | Out-Null
            return $LASTEXITCODE -eq 0
        } catch { return $false }
    }

    $private = Join-Path $project '.fist-kb'
    $savedPython = $null
    $marker = Join-Path $private 'python\.fist-kb-interpreter'
    if (Test-Path -LiteralPath $marker -PathType Leaf) {
        $entry = Get-Content -LiteralPath $marker -TotalCount 1
        if ($entry) {
            $candidatePath = [IO.Path]::GetFullPath((Join-Path (Join-Path $private 'python') $entry))
            if ($candidatePath.StartsWith(([IO.Path]::GetFullPath((Join-Path $private 'python')) + '\'), [StringComparison]::OrdinalIgnoreCase)) { $savedPython = $candidatePath }
        }
    }
    $python = $null
    foreach ($candidate in @(@($env:FIST_KB_PYTHON), @($savedPython), @('py', '-3'), @('python'))) {
        if ($candidate[0] -and (Test-Python $candidate)) { $python = $candidate; break }
    }

    if (($rest -contains '--dry-run') -and (-not $python -or -not $source)) {
        throw 'A detailed dry run needs a local checkout and Python 3.11+. No download or project change was made.'
    }
    if (-not $python -and ($rest -contains '--uninstall')) {
        throw 'Uninstall needs Python 3.11+. No software was downloaded.'
    }
    if (-not $source) {
        $temporary = Join-Path ([IO.Path]::GetTempPath()) ('fist-kb-' + [Guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $temporary | Out-Null
        [Console]::Error.WriteLine("Fist KB: downloading $repo@$ref")
        $archive = Join-Path $temporary 'source.zip'
        Invoke-WebRequest -UseBasicParsing -Uri "https://codeload.github.com/$repo/zip/$ref" -OutFile $archive
        Expand-Archive -LiteralPath $archive -DestinationPath $temporary
        $source = (Get-ChildItem -LiteralPath $temporary -Directory | Select-Object -First 1).FullName
    }

    if (-not $python) {
        if ((Test-Path -LiteralPath $private) -and ((Get-Item -LiteralPath $private).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'Cannot bootstrap into a linked .fist-kb directory.'
        }
        foreach ($name in 'python','bin') {
            if (Test-Path -LiteralPath (Join-Path $private $name)) { throw "Preserved existing .fist-kb/$name. Supply a Python 3.11+ interpreter." }
        }
        foreach ($hostFolder in '.claude/skills', '.agents/skills') {
            foreach ($skill in 'fist-kb', 'fist-kb-setup') {
                if (Test-Path -LiteralPath (Join-Path $project "$hostFolder/$skill/SKILL.md")) { throw 'Existing project skill found. Use an existing Python to preview and install.' }
            }
        }
        $uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
        if (-not $uv) {
            [Console]::Error.WriteLine("Fist KB: no Python 3.11+ or uv found; downloading uv $uvVersion into $private\bin")
            # Unmanaged: no receipt in %LOCALAPPDATA%\uv, no PATH changes.
            $env:UV_UNMANAGED_INSTALL = Join-Path $private 'bin'
            $installer = Invoke-RestMethod -UseBasicParsing -Uri "https://astral.sh/uv/$uvVersion/install.ps1"
            & ([scriptblock]::Create($installer)) | Out-Host
            $uv = Join-Path $private 'bin\uv.exe'
        }
        [Console]::Error.WriteLine("Fist KB: preparing a private Python in $private\python")
        $env:UV_PYTHON_INSTALL_DIR = Join-Path $private 'python'
        if (-not $temporary) {
            $temporary = Join-Path ([IO.Path]::GetTempPath()) ('fist-kb-' + [Guid]::NewGuid().ToString('N'))
            New-Item -ItemType Directory -Path $temporary | Out-Null
        }
        # A temporary cache, removed at the end, keeps uv from creating %LOCALAPPDATA%\uv\cache.
        $env:UV_CACHE_DIR = Join-Path $temporary 'uv-cache'
        & $uv python install --no-bin 3.12 | Out-Host
        if ($LASTEXITCODE -ne 0) { throw 'uv could not install Python.' }
        # Look on disk instead of reading the path uv prints: PowerShell decodes that text with the console's code
        # page, which garbles a non-ASCII project path.
        $installed = @(Get-ChildItem -LiteralPath (Join-Path $private 'python') -Directory |
            Where-Object { $_.Name -like 'cpython-3.12.*' -and (Test-Path -LiteralPath (Join-Path $_.FullName 'python.exe') -PathType Leaf) })
        if ($installed.Count -ne 1) { throw "Expected one private Python 3.12 in $private\python, found $($installed.Count)." }
        $python = @(Join-Path $installed[0].FullName 'python.exe')
        if (-not (Test-Python $python)) { throw "The private Python does not start: $($python[0])" }
        [IO.File]::WriteAllText($marker, (Join-Path $installed[0].Name 'python.exe'))
    }

    $exe = $python[0]
    $prefix = @($python | Select-Object -Skip 1)
    & $exe @prefix (Join-Path $source 'scripts\install_project.py') $project @rest
    $code = $LASTEXITCODE
} finally {
    foreach ($name in $savedEnv.Keys) { [Environment]::SetEnvironmentVariable($name, $savedEnv[$name]) }
    if ($temporary -and (Test-Path -LiteralPath $temporary)) { Remove-Item -LiteralPath $temporary -Recurse -Force }
}
# Run as a file, report the installer's exit code; run as a script block, leave the caller's session open.
if ($PSCommandPath) { exit $code }

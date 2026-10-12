[CmdletBinding()]
param(
    [string]$OutputDirectory = (Join-Path $PSScriptRoot "..\dist\GLI-Flow")
)

$ErrorActionPreference = "Stop"
$repoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
$outputRoot = [System.IO.Path]::GetFullPath($OutputDirectory)
$repoDrive = [System.IO.Path]::GetPathRoot($repoRoot)
$outputDrive = [System.IO.Path]::GetPathRoot($outputRoot)
if ($repoDrive -ne $outputDrive) {
    throw "Choose a package output directory on $repoDrive so packaging stays off C:."
}
if ($outputRoot -eq $repoRoot) {
    throw "The package output directory cannot be the source project root."
}

$pythonCommand = Get-Command python.exe -ErrorAction Stop
$python = $pythonCommand.Source
$workRoot = Join-Path $repoRoot ".package_work_$PID"
$tempRoot = Join-Path $workRoot "temp"
$dependencies = Join-Path $workRoot "python_packages"
$buildOutput = Join-Path $workRoot "frozen_app"
$oldTemp = $env:TEMP
$oldTmp = $env:TMP
$oldPythonPath = $env:PYTHONPATH
$oldPyInstallerConfig = $env:PYINSTALLER_CONFIG_DIR
$oldPythonNoBytecode = $env:PYTHONDONTWRITEBYTECODE

try {
    New-Item -ItemType Directory -Path $tempRoot -Force | Out-Null
    New-Item -ItemType Directory -Path $dependencies -Force | Out-Null
    $env:TEMP = $tempRoot
    $env:TMP = $tempRoot
    $env:PYTHONPATH = "$dependencies;$repoRoot"
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $workRoot "pyinstaller_config"
    $env:PYTHONDONTWRITEBYTECODE = "1"

    & $python -m pip install --disable-pip-version-check --no-cache-dir --target $dependencies "pyinstaller==6.22.3"
    if ($LASTEXITCODE -ne 0) {
        throw "Could not install the pinned Windows packaging tool into the temporary D: workspace."
    }

    & $python -m PyInstaller `
        --noconfirm `
        --clean `
        --onedir `
        --windowed `
        --name "GLI-Flow" `
        --hidden-import=src.gui.monaco_editor `
        --distpath $buildOutput `
        --workpath (Join-Path $workRoot "pyinstaller_work") `
        --specpath $workRoot `
        --paths $repoRoot `
        (Join-Path $repoRoot "gli_timing_closure_gui.py")
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed to create GLI-Flow.exe."
    }

    New-Item -ItemType Directory -Path $outputRoot -Force | Out-Null
    $frozenAppDirectory = Join-Path $buildOutput "GLI-Flow"
    if (-not (Test-Path -LiteralPath $frozenAppDirectory -PathType Container)) {
        throw "PyInstaller did not create the GLI-Flow onedir bundle."
    }
    Get-ChildItem -LiteralPath $frozenAppDirectory -Force |
        Copy-Item -Destination $outputRoot -Recurse -Force

    foreach ($relativeRoot in @("src", "examples", "configs", "docs")) {
        $sourceRoot = Join-Path $repoRoot $relativeRoot
        $destinationRoot = Join-Path $outputRoot $relativeRoot
        Get-ChildItem -LiteralPath $sourceRoot -Recurse -File |
            Where-Object {
                $_.Extension -ne ".pyc" -and
                $_.FullName -notmatch "[\\/](?:__pycache__|\.pytest_cache|\.ruff_cache|\.venv|venv|node_modules|build|dist)[\\/]"
            } |
            ForEach-Object {
                $relativePath = [System.IO.Path]::GetRelativePath($sourceRoot, $_.FullName)
                $targetPath = Join-Path $destinationRoot $relativePath
                $targetParent = Split-Path -Parent $targetPath
                New-Item -ItemType Directory -Path $targetParent -Force | Out-Null
                Copy-Item -LiteralPath $_.FullName -Destination $targetPath -Force
            }
    }

    foreach ($relativeFile in @("gli_flow.py", "pyproject.toml", "setup_openroad.sh", "README.md", "GLI_FLOW_Technical_Specification.md", "GLI_FLOW_Benchmark_Test_Protocol.md")) {
        Copy-Item -LiteralPath (Join-Path $repoRoot $relativeFile) -Destination $outputRoot -Force
    }
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot "GETTING_STARTED.md") -Destination $outputRoot -Force

    $editorSource = Join-Path $repoRoot "editor"
    $editorDestination = Join-Path $outputRoot "editor"
    $editorBuildSource = Join-Path $editorSource "build"
    if (-not (Test-Path -LiteralPath (Join-Path $editorBuildSource "app.bundle.js") -PathType Leaf)) {
        throw "Monaco editor assets are missing. Build the editor before packaging GLI-Flow."
    }
    New-Item -ItemType Directory -Path $editorDestination -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $editorSource "index.html") -Destination $editorDestination -Force
    Copy-Item -LiteralPath (Join-Path $editorSource "MONACO-LICENSE.txt") -Destination $editorDestination -Force
    Copy-Item -LiteralPath (Join-Path $editorSource "MONACO-THIRD-PARTY-NOTICES.txt") -Destination $editorDestination -Force
    Get-ChildItem -LiteralPath $editorBuildSource -Recurse -File | ForEach-Object {
        $relativePath = [System.IO.Path]::GetRelativePath($editorBuildSource, $_.FullName)
        $targetPath = Join-Path (Join-Path $editorDestination "build") $relativePath
        $targetParent = Split-Path -Parent $targetPath
        New-Item -ItemType Directory -Path $targetParent -Force | Out-Null
        Copy-Item -LiteralPath $_.FullName -Destination $targetPath -Force
    }

    @'
@echo off
start "" "%~dp0GLI-Flow.exe"
'@ | Set-Content -LiteralPath (Join-Path $outputRoot "Start_GLI_Flow.bat") -Encoding ASCII

    @'
@echo off
setlocal
for /f "delims=" %%P in ('wsl.exe --exec wslpath -u "%~dp0"') do set "GLI_WSL_DIR=%%P"
if not defined GLI_WSL_DIR (
    echo WSL could not translate this package path.
    pause
    exit /b 1
)
wsl.exe --cd "%GLI_WSL_DIR%" --exec bash ./setup_openroad.sh
if errorlevel 1 pause
'@ | Set-Content -LiteralPath (Join-Path $outputRoot "Setup_GLI_WSL.bat") -Encoding ASCII

    foreach ($requiredRelativePath in @("GLI-Flow.exe", "_internal\python312.dll", "src\gui\wsl_bridge.py", "examples\closure_scenarios\pass\constraints\timing.sdc", "examples\closure_scenarios\fail\constraints\timing.sdc", "editor\index.html", "editor\MONACO-LICENSE.txt", "editor\MONACO-THIRD-PARTY-NOTICES.txt", "editor\build\app.bundle.js", "editor\build\editor.worker.bundle.js", "setup_openroad.sh")) {
        if (-not (Test-Path -LiteralPath (Join-Path $outputRoot $requiredRelativePath) -PathType Leaf)) {
            throw "Package is missing required runtime file: $requiredRelativePath"
        }
    }
    if ((Test-Path -LiteralPath (Join-Path $frozenAppDirectory ".env")) -or (Test-Path -LiteralPath (Join-Path $frozenAppDirectory ".venv"))) {
        throw "The newly built app payload must not contain API keys or a development virtual environment."
    }

    Get-Item -LiteralPath (Join-Path $outputRoot "GLI-Flow.exe") |
        Select-Object FullName, Length
    Write-Host "Portable package created at $outputRoot"
}
finally {
    $env:TEMP = $oldTemp
    $env:TMP = $oldTmp
    $env:PYTHONPATH = $oldPythonPath
    $env:PYINSTALLER_CONFIG_DIR = $oldPyInstallerConfig
    $env:PYTHONDONTWRITEBYTECODE = $oldPythonNoBytecode

    $workRootFull = [System.IO.Path]::GetFullPath($workRoot)
    $expectedWorkRoot = [System.IO.Path]::GetFullPath((Join-Path $repoRoot ".package_work_$PID"))
    $workspacePrefix = $repoRoot.TrimEnd([System.IO.Path]::DirectorySeparatorChar) + [System.IO.Path]::DirectorySeparatorChar
    if (
        $workRootFull -eq $expectedWorkRoot -and
        $workRootFull.StartsWith($workspacePrefix, [System.StringComparison]::OrdinalIgnoreCase) -and
        (Test-Path -LiteralPath $workRootFull)
    ) {
        Remove-Item -LiteralPath $workRootFull -Recurse -Force
    }
}

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$releaseRoot = Join-Path $projectRoot "release"
$buildRoot = Join-Path $projectRoot "build\pyinstaller"
$portableRoot = Join-Path $releaseRoot "便携版"
$portableArchive = Join-Path $releaseRoot "自动答题助手-便携版.zip"
$packagesRoot = Join-Path $releaseRoot "方案分享包"
$profilesPath = Join-Path $projectRoot "quiz_automator_profiles.json"

if (-not $IsWindows -and $env:OS -ne "Windows_NT") {
    throw "此构建脚本只能在 Windows 上运行。"
}
$pythonBits = python -c "import struct; print(struct.calcsize('P') * 8)"
if ($LASTEXITCODE -ne 0 -or $pythonBits -ne "64") {
    throw "请使用 64 位 Python 构建 Windows x64 便携版。"
}

Push-Location $projectRoot
try {
    python -m pip install -r requirements.txt -r requirements-build.txt
    if ($LASTEXITCODE -ne 0) { throw "安装 Python 构建依赖失败。" }

    New-Item -ItemType Directory -Force -Path $releaseRoot, $buildRoot | Out-Null
    $pythonPrefix = python -c "import sys; print(sys.prefix)"
    if ($LASTEXITCODE -ne 0) { throw "无法定位当前 Python 环境。" }
    $binaryArgs = @()
    foreach ($dllName in @("ffi.dll", "libmpdec-4.dll", "tcl86t.dll", "tk86t.dll")) {
        $dllPath = $null
        foreach ($candidate in @(
            (Join-Path $pythonPrefix "Library\bin\$dllName"),
            (Join-Path $pythonPrefix "DLLs\$dllName"),
            (Join-Path $pythonPrefix "bin\$dllName")
        )) {
            if (Test-Path -LiteralPath $candidate) {
                $dllPath = $candidate
                break
            }
        }
        if ($dllPath) {
            $binaryArgs += @("--add-binary", "$dllPath;.")
        }
    }
    $pyinstallerArgs = @(
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "自动答题助手",
        "--distpath", $releaseRoot,
        "--workpath", $buildRoot,
        "--specpath", $buildRoot,
        "--add-data", "$projectRoot\windows_ocr.ps1;."
    ) + $binaryArgs + @("quiz_automator.py")
    python -m PyInstaller @pyinstallerArgs
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 构建失败。" }

    $portableFull = [System.IO.Path]::GetFullPath($portableRoot)
    $releaseFull = [System.IO.Path]::GetFullPath($releaseRoot).TrimEnd('\') + '\'
    if (-not $portableFull.StartsWith($releaseFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "便携发行目录超出 release 目录，已停止清理。"
    }
    if (Test-Path -LiteralPath $portableRoot) {
        Remove-Item -LiteralPath $portableRoot -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path (Join-Path $portableRoot "templates") | Out-Null
    Copy-Item -LiteralPath (Join-Path $releaseRoot "自动答题助手.exe") -Destination $portableRoot -Force
    foreach ($configName in @("quiz_automator_profiles.json", "quiz_automator.json")) {
        $configPath = Join-Path $projectRoot $configName
        if (Test-Path -LiteralPath $configPath -PathType Leaf) {
            Copy-Item -LiteralPath $configPath -Destination $portableRoot -Force
        }
    }
    Copy-Item -LiteralPath (Join-Path $projectRoot "README.md") -Destination $portableRoot -Force
    $portableTemplates = Join-Path $portableRoot "templates"
    $sourceTemplates = Join-Path $projectRoot "templates"
    if (Test-Path -LiteralPath $sourceTemplates -PathType Container) {
        Get-ChildItem -LiteralPath $sourceTemplates -Force | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination $portableTemplates -Recurse -Force
        }
    }
    $portableArchiveFull = [System.IO.Path]::GetFullPath($portableArchive)
    if (-not $portableArchiveFull.StartsWith($releaseFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "便携版 ZIP 路径超出 release 目录。"
    }
    if (Test-Path -LiteralPath $portableArchive) {
        Remove-Item -LiteralPath $portableArchive -Force
    }
    Compress-Archive -Path (Join-Path $portableRoot "*") -DestinationPath $portableArchive -CompressionLevel Optimal

    if (Test-Path -LiteralPath $packagesRoot) {
        $packagesFull = [System.IO.Path]::GetFullPath($packagesRoot)
        if (-not $packagesFull.StartsWith($releaseFull, [System.StringComparison]::OrdinalIgnoreCase)) {
            throw "方案分享包目录超出 release 目录，已停止清理。"
        }
        Remove-Item -LiteralPath $packagesRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $profilesPath -PathType Leaf) {
        python (Join-Path $projectRoot "profile_packages.py") `
            --profiles $profilesPath `
            --project $projectRoot `
            --output $packagesRoot
        if ($LASTEXITCODE -ne 0) { throw "生成方案分享包失败。" }
    }

    Write-Host "构建完成："
    Write-Host (Join-Path $releaseRoot "自动答题助手.exe")
    Write-Host $portableRoot
    Write-Host $portableArchive
    if (Test-Path -LiteralPath $packagesRoot -PathType Container) {
        Write-Host $packagesRoot
    }
}
finally {
    Pop-Location
}

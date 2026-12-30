#Requires -Version 5.1
<#
.SYNOPSIS
  DaFeiYu-Box 无损一键升级脚本（仅替换 engine/ 与文档启动器，严格保留 userdata/ 与 runtime/）
.DESCRIPTION
  支持两种升级方式：
    1) ZIP 离线升级：把新下载的 DaFeiYu-Box-vX.Y.Z-win64.zip 拖到 upgrade.cmd 上，或传入 -ZipPath。
    2) Git 源码升级：如果当前目录是通过 git clone 获取的，直接双击运行 upgrade.cmd 即可 git pull --ff-only。
  升级前自动将旧版 engine/ 备份至 userdata\backups\engine-bak-<时间戳>\，确保随时可回滚。
.EXAMPLE
  .\upgrade.ps1 -ZipPath D:\Downloads\DaFeiYu-Box-v0.2.0-win64.zip
  .\upgrade.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [string]$ZipPath = "",
    [switch]$SkipDeps,
    [switch]$DryRun,
    [switch]$GlobalPyPI,
    [string]$PyPIMirror = "https://pypi.tuna.tsinghua.edu.cn/simple"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

$BoxRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PyExe = Join-Path $BoxRoot "runtime\python\Scripts\python.exe"
if (-not (Test-Path $PyExe)) {
    $PyExe = Join-Path $BoxRoot "runtime\python\python.exe"
}

$RootUpgradeFiles = @(
    "LICENSE",
    "THIRD_PARTY_NOTICES.md",
    "README.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "pyproject.toml",
    ".gitignore",
    "start.cmd",
    "start-hidden.vbs",
    "install.cmd",
    "install.ps1",
    "upgrade.cmd",
    "upgrade.ps1"
)

Write-Host "============================================================" -ForegroundColor Blue
Write-Host "   DaFeiYu-Box 无损引擎升级器（严格保护 userdata\ 与 runtime\）" -ForegroundColor Blue
Write-Host "============================================================" -ForegroundColor Blue

# 若既未传 ZipPath 也非 Git 仓库，引导用户输入或拖拽 ZIP
$isGit = Test-Path (Join-Path $BoxRoot ".git")
if (-not $ZipPath -and -not $isGit) {
    Write-Host "当前目录为便携压缩包部署，请先从 GitHub Releases 下载新版 DaFeiYu-Box-v*-win64.zip。" -ForegroundColor Cyan
    Write-Host "提示：可直接把新版 ZIP 文件拖拽到本窗口后回车，或直接拖到 upgrade.cmd 图标上运行。" -ForegroundColor Gray
    $inputZip = Read-Host "请输入新版 Release ZIP 路径"
    $ZipPath = $inputZip.Trim().Trim('"')
    if (-not $ZipPath) {
        Write-Host "未提供 ZIP 路径，已安全退出。" -ForegroundColor Yellow
        exit 0
    }
}

$ts = Get-Date -Format "yyyyMMdd-HHmmss"
$bakDir = Join-Path $BoxRoot "userdata\backups\engine-bak-$ts"

if ($ZipPath) {
    if (-not (Test-Path $ZipPath)) {
        throw "指定的 ZIP 文件不存在: $ZipPath"
    }
    Write-Host "==> 正在校验新版压缩包: $ZipPath" -ForegroundColor Cyan
    $tmpDir = Join-Path $env:TEMP ("dafeiyu-upgrade-" + [Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $tmpDir | Out-Null
    try {
        Expand-Archive -Path $ZipPath -DestinationPath $tmpDir -Force
        # 兼容顶层包含 DaFeiYu-Box-v*/ 目录或直接平铺
        $pkgRoot = $tmpDir
        $subDirs = @(Get-ChildItem -Path $tmpDir -Directory)
        if ($subDirs.Count -eq 1 -and (Test-Path (Join-Path $subDirs[0].FullName "engine"))) {
            $pkgRoot = $subDirs[0].FullName
        }
        $newEngine = Join-Path $pkgRoot "engine"
        if (-not (Test-Path $newEngine)) {
            throw "无效的 DaFeiYu-Box 发行包：未找到 engine\ 目录。"
        }

        if ($DryRun) {
            Write-Host "[DryRun] 校验通过！将备份旧 engine\ 到 $bakDir，并替换 engine\、docs\ 及根目录启动脚本（绝不触碰 userdata\ 与 runtime\）。" -ForegroundColor Green
            exit 0
        }

        Write-Host "==> 备份当前 engine\ 至 $bakDir" -ForegroundColor Cyan
        New-Item -ItemType Directory -Force -Path $bakDir | Out-Null
        Copy-Item -Path (Join-Path $BoxRoot "engine") -Destination (Join-Path $bakDir "engine") -Recurse -Force

        Write-Host "==> 正在无损替换 engine\ 与 docs\..." -ForegroundColor Cyan
        Remove-Item -Path (Join-Path $BoxRoot "engine") -Recurse -Force
        Copy-Item -Path $newEngine -Destination (Join-Path $BoxRoot "engine") -Recurse -Force

        $newDocs = Join-Path $pkgRoot "docs"
        if (Test-Path $newDocs) {
            $dstDocs = Join-Path $BoxRoot "docs"
            if (Test-Path $dstDocs) { Remove-Item -Path $dstDocs -Recurse -Force }
            Copy-Item -Path $newDocs -Destination $dstDocs -Recurse -Force
        }

        foreach ($rf in $RootUpgradeFiles) {
            $srcFile = Join-Path $pkgRoot $rf
            if (Test-Path $srcFile) {
                Copy-Item -Path $srcFile -Destination (Join-Path $BoxRoot $rf) -Force
            }
        }
        Write-Host "[OK] 引擎源码与启动器已更新完成（userdata\ 与 runtime\ 完整保留）。" -ForegroundColor Green
    } finally {
        Remove-Item -Path $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }
} elseif ($isGit) {
    Write-Host "==> 检测到 Git 仓库，准备执行快速无损拉取 (git pull --ff-only)..." -ForegroundColor Cyan
    if ($DryRun) {
        Write-Host "[DryRun] 将在 $BoxRoot 执行 git pull --ff-only 并重新同步插件（绝不触碰 userdata\）。" -ForegroundColor Green
        exit 0
    }
    Push-Location $BoxRoot
    try {
        git pull --ff-only
        if ($LASTEXITCODE -ne 0) {
            throw "git pull --ff-only 失败（可能存在本地修改或未配置远程分支），请手动检查 git status。"
        }
    } finally {
        Pop-Location
    }
}

# 刷新依赖 & 重新同步 12 个插件 & 体检
if (Test-Path $PyExe) {
    if (-not $SkipDeps) {
        $IndexUrl = if ($GlobalPyPI) { "https://pypi.org/simple" } else { $PyPIMirror }
        $uvLocal = Join-Path $BoxRoot "runtime\uv\uv.exe"
        if (Test-Path $uvLocal) {
            Write-Host "==> 使用便携 uv 同步依赖变更..." -ForegroundColor Cyan
            & $uvLocal pip install --python $PyExe --index-url $IndexUrl -e "${BoxRoot}[tray]"
        }
    }
    Write-Host "==> 重新同步 12 个解耦插件并编译 SSOT 配置..." -ForegroundColor Cyan
    $env:PYTHONPATH = $BoxRoot
    $env:DAFEIYU_BOX_ROOT = $BoxRoot
    & $PyExe (Join-Path $BoxRoot "engine\scripts\dfy_box.py") setup
    & $PyExe (Join-Path $BoxRoot "engine\scripts\dfy_box.py") doctor
}

Write-Host ""
Write-Host "[OK] 升级完成！请重启运行中的 DaFeiYu-Box（双击 start.cmd 或 start-hidden.vbs）。" -ForegroundColor Green

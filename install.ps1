#Requires -Version 5.1
<#
.SYNOPSIS
  DaFeiYu-Box 零前置一键安装器（基于 uv 便携拉取隔离 Python 3.12 + 核心依赖 + AstrBot）
.DESCRIPTION
  无需预装 Python 或 Conda，自动在当前目录 runtime\ 下构建完全隔离的运行环境，不污染系统全局环境。
  默认启用国内加速镜像（清华 PyPI + hf-mirror），海外网络可传入 -GlobalPyPI。
.EXAMPLE
  .\install.ps1
  .\install.ps1 -GlobalPyPI
  .\install.ps1 -Launch
#>
[CmdletBinding()]
param(
    [switch]$GlobalPyPI,
    [switch]$SkipAstrBot,
    [switch]$Launch,
    [switch]$NonInteractive,
    [string]$PyPIMirror = "https://pypi.tuna.tsinghua.edu.cn/simple",
    [string]$HFEndpoint = "https://hf-mirror.com"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

$BoxRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$RuntimeDir = Join-Path $BoxRoot "runtime"
$UvDir = Join-Path $RuntimeDir "uv"
$UvExeLocal = Join-Path $UvDir "uv.exe"
$VenvDir = Join-Path $RuntimeDir "python"
$PyExe = Join-Path $VenvDir "Scripts\python.exe"

function Write-Step([string]$Msg) {
    Write-Host ""
    Write-Host "==> $Msg" -ForegroundColor Cyan
}

function Write-WarnBox([string]$Msg) {
    Write-Host "[警告] $Msg" -ForegroundColor Yellow
}

function Write-Ok([string]$Msg) {
    Write-Host "[OK] $Msg" -ForegroundColor Green
}

Write-Host "============================================================" -ForegroundColor Blue
Write-Host "   DaFeiYu-Box 零前置便携安装器 (Windows x64 / uv 隔离环境)" -ForegroundColor Blue
Write-Host "   安装目录: $BoxRoot" -ForegroundColor Blue
Write-Host "============================================================" -ForegroundColor Blue

# 1. 路径安全体检（中文 / 空格 / 路径长度）
Write-Step "1/6 路径与系统环境体检"
$hasNonAscii = ($BoxRoot -match '[^\x00-\x7F]')
$hasSpace = ($BoxRoot -match '\s')
if ($hasNonAscii -or $hasSpace) {
    Write-WarnBox "检测到当前路径包含中文字符或空格: $BoxRoot"
    Write-WarnBox "Python C 扩展、llama.cpp 与 AstrBot 在含中文/空格路径下可能出现异常，强烈建议解压到纯英文短路径（例如 D:\DaFeiYu-Box）。"
    if (-not $NonInteractive) {
        $ans = Read-Host "是否仍继续在此路径安装？(输入 y 继续，直接回车取消)"
        if ($ans -notin @("y", "Y", "yes", "YES")) {
            Write-Host "已取消安装，请移动到纯英文目录后再双击 install.cmd。" -ForegroundColor Yellow
            exit 2
        }
    }
} else {
    Write-Ok "安装路径为纯英文无空格路径。"
}

try {
    $lp = (Get-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" -Name "LongPathsEnabled" -ErrorAction SilentlyContinue).LongPathsEnabled
    if ($lp -ne 1) {
        Write-WarnBox "Windows 长路径支持 (LongPathsEnabled) 未开启，如后续依赖路径过深，建议将黑盒放在根目录如 D:\DaFeiYu-Box。"
    }
} catch {}

New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null
New-Item -ItemType Directory -Force -Path $UvDir | Out-Null

# 2. 镜像环境变量配置
$IndexUrl = if ($GlobalPyPI) { "https://pypi.org/simple" } else { $PyPIMirror }
$env:UV_INDEX_URL = $IndexUrl
$env:UV_PYTHON_INSTALL_DIR = Join-Path $RuntimeDir "uv-python"
$env:UV_CACHE_DIR = Join-Path $RuntimeDir "uv-cache"
$env:PYTHONUTF8 = "1"
$env:DAFEIYU_BOX_ROOT = $BoxRoot
if (-not $GlobalPyPI) {
    $env:HF_ENDPOINT = $HFEndpoint
}
Write-Ok "PyPI 源: $IndexUrl"
if (-not $GlobalPyPI) {
    Write-Ok "HuggingFace 镜像: $HFEndpoint"
}

# 3. 查找或自动下载便携 uv.exe
Write-Step "2/6 检查 / 获取便携 uv 工具"
$UvExe = $null
if (Test-Path $UvExeLocal) {
    $UvExe = $UvExeLocal
    Write-Ok "已检测到便携 uv: $UvExe"
} else {
    $cmdUv = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmdUv) {
        $UvExe = $cmdUv.Source
        Write-Ok "已检测到系统 uv: $UvExe"
    }
}

if (-not $UvExe) {
    $uvZip = Join-Path $env:TEMP "dafeiyu-uv-x86_64.zip"
    $uvUrls = @(
        "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip"
    )
    if (-not $GlobalPyPI) {
        $uvUrls = @(
            "https://ghfast.top/https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip",
            "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip"
        )
    }

    $downloaded = $false
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    foreach ($u in $uvUrls) {
        try {
            Write-Host "正在下载便携 uv: $u"
            Invoke-WebRequest -Uri $u -OutFile $uvZip -UseBasicParsing -TimeoutSec 60
            if ((Test-Path $uvZip) -and ((Get-Item $uvZip).Length -gt 1000000)) {
                $downloaded = $true
                break
            }
        } catch {
            Write-WarnBox "通道失败，尝试下一个镜像源: $($_.Exception.Message)"
        }
    }

    if ($downloaded) {
        $extractTmp = Join-Path $env:TEMP ("dafeiyu-uv-unpack-" + [Guid]::NewGuid().ToString("N"))
        Expand-Archive -Path $uvZip -DestinationPath $extractTmp -Force
        $foundUv = Get-ChildItem -Path $extractTmp -Filter "uv.exe" -Recurse | Select-Object -First 1
        if (-not $foundUv) {
            throw "uv 压缩包中未找到 uv.exe"
        }
        Copy-Item -Path $foundUv.FullName -Destination $UvExeLocal -Force
        Remove-Item -Path $extractTmp -Recurse -Force -ErrorAction SilentlyContinue
        Remove-Item -Path $uvZip -Force -ErrorAction SilentlyContinue
        $UvExe = $UvExeLocal
        Write-Ok "便携 uv 已就位: $UvExe"
    } else {
        throw "自动下载 uv 失败。请手动安装 uv（winget install astral-sh.uv 或 pip install uv）后重新双击 install.cmd。"
    }
}

# 4. 使用 uv 自动拉取 Python 3.12 并创建隔离环境 runtime\python
Write-Step "3/6 构建独立隔离 Python 3.12 运行环境 (runtime\python)"
if (-not (Test-Path $PyExe)) {
    & $UvExe python install 3.12
    if ($LASTEXITCODE -ne 0) { throw "uv python install 3.12 失败 (exit=$LASTEXITCODE)" }
    & $UvExe venv --python 3.12 --seed $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "uv venv 创建失败 (exit=$LASTEXITCODE)" }
    Write-Ok "独立 Python 3.12 虚拟环境创建成功: $VenvDir"
} else {
    Write-Ok "检测到已有隔离 Python 环境，直接复用: $PyExe"
}

# 5. 安装 DaFeiYu-Box 核心依赖与 AstrBot 底座
Write-Step "4/6 安装核心依赖与 AstrBot 4.x 底座"
& $UvExe pip install --python $PyExe --index-url $IndexUrl -e "${BoxRoot}[tray]"
if ($LASTEXITCODE -ne 0) { throw "核心依赖安装失败 (exit=$LASTEXITCODE)" }

if (-not $SkipAstrBot) {
    Write-Host "正在安装 AstrBot 4.x 底座..."
    & $UvExe pip install --python $PyExe --index-url $IndexUrl "astrbot>=4.20,<5.0"
    if ($LASTEXITCODE -ne 0) {
        Write-WarnBox "AstrBot 自动安装失败（exit=$LASTEXITCODE），你仍可先启动 3091 控制台体验无污染实验室，后续重试 .\install.ps1。"
    } else {
        Write-Ok "AstrBot 4.x 已安装至隔离环境。"
    }
}

# 6. 同步 12 个插件 + 初始化空壳 userdata + 体检
Write-Step "5/6 同步 12 个解耦插件并初始化空壳 userdata/"
$env:PYTHONPATH = $BoxRoot
& $PyExe (Join-Path $BoxRoot "engine\scripts\dfy_box.py") setup
if ($LASTEXITCODE -ne 0) { throw "dfy_box setup 失败 (exit=$LASTEXITCODE)" }

Write-Step "6/6 运行 8 项 Doctor 系统与安全体检"
& $PyExe (Join-Path $BoxRoot "engine\scripts\dfy_box.py") doctor
# Doctor may report WARN before user enters API keys in Wizard; never abort on WARN.

Write-Host ""
Write-Host "============================================================" -ForegroundColor Green
Write-Host "   DaFeiYu-Box 安装完成！" -ForegroundColor Green
Write-Host "   下一步：" -ForegroundColor Green
Write-Host "   1. 双击 start.cmd（或 start-hidden.vbs 静默无黑窗）启动 3091 控制台" -ForegroundColor Green
Write-Host "   2. 首次打开自动进入【开箱向导】，填入 API Key 与角色设定即可使用" -ForegroundColor Green
Write-Host "   3. 如需本地 CPU 检索/语音/视频扩展包，运行：" -ForegroundColor Green
Write-Host "      runtime\python\Scripts\python.exe engine\scripts\dfy_box.py install-pack --list" -ForegroundColor Green
Write-Host "============================================================" -ForegroundColor Green

if ($Launch) {
    Write-Host "正在启动 DaFeiYu-Box 控制与调试中心..." -ForegroundColor Cyan
    & (Join-Path $BoxRoot "start.cmd")
}

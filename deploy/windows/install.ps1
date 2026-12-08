#Requires -RunAsAdministrator
<#
oc-gov 服务端安装脚本（Windows Server 2016 / 2019 / 2022 或 Win10/11）

    powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1
    ... -InstallDir D:\oc-gov -Port 8090        # 换目录/端口
    ... -WithEmbeddings                          # 额外装 fastembed（语义检索）
    ... -NoStart                                 # 只准备，不启动

可重复执行：代码覆盖成新版本，data\ 与 config\local.env 保留。

为什么用「计划任务」而不是 Windows 服务：
  把控制台程序注册成服务需要一个包装器（NSSM / winsw），政务内网往往下不下来，
  也过不了软件白名单。计划任务的「计算机启动时」触发器 + SYSTEM 账户等效于
  开机自启，且不依赖任何第三方 exe。
#>

param(
    [string]$InstallDir = "C:\oc-gov",
    [int]$Port = 8090,
    [string]$TaskName = "oc-gov",
    [switch]$WithEmbeddings,
    [switch]$NoStart
)

$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Src = (Resolve-Path (Join-Path $Here "..\..")).Path

function Ok($m)   { Write-Host "[ok] $m" -ForegroundColor Green }
function Info($m) { Write-Host "[..] $m" -ForegroundColor Cyan }
function Warn($m) { Write-Host "[!] $m" -ForegroundColor Yellow }
function Die($m)  { Write-Host "[x] $m" -ForegroundColor Red; exit 1 }

# ---------------------------------------------------------------- 前置检查
$isAdmin = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()
).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { Die "需要管理员权限：右键 PowerShell -> 以管理员身份运行" }

$PyExe = $null
$PyArgs = @()
# 探测期间把错误流静默掉：py.exe 在没有注册运行时的时候会往 stderr 写
# "No suitable Python runtime found"，PowerShell 5.1 会把它渲染成红色的 NativeCommandError，
# 看着像安装失败，其实只是这条路走不通。
$probePref = $ErrorActionPreference
$ErrorActionPreference = "SilentlyContinue"
foreach ($cand in @("py", "python")) {
    foreach ($minor in @("3.13", "3.12", "3.11")) {
        $tryArgs = if ($cand -eq "py") { @("-$minor") } else { @() }
        if ($cand -eq "python" -and $minor -ne "3.13") { continue }  # python 只有一个版本，试一次即可
        try {
            $out = & $cand @tryArgs -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" 2>$null
            if ($LASTEXITCODE -eq 0 -and $out) {
                $ver = [version]("" + $out)
                if ($ver -ge [version]"3.11") {
                    $PyExe = $cand; $PyArgs = $tryArgs
                    Ok "Python $out ($cand $($tryArgs -join ' '))"
                    break
                }
            }
        } catch { }
    }
    if ($PyExe) { break }
}
$ErrorActionPreference = $probePref
if (-not $PyExe) {
    Die "需要 Python 3.11+：到 python.org 下载安装，安装时勾选 Add python.exe to PATH，然后重开这个窗口"
}

# 端口占用检查
$busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($busy) { Die "端口 $Port 已被占用（PID $($busy[0].OwningProcess)）。换一个：-Port 8091" }

# ---------------------------------------------------------------- 铺代码
Info "复制程序到 $InstallDir ..."
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
$excludeDirs = @(".venv", "__pycache__", ".git", ".workbuddy")
# robocopy 的退出码 0-7 都算成功（1 = 有文件被复制）
$rc = 1
& robocopy $Src $InstallDir /E /NFL /NDL /NJH /NJS /XD @excludeDirs /XF *.pyc | Out-Null
$rc = $LASTEXITCODE
if ($rc -ge 8) { Die "复制失败（robocopy 退出码 $rc）" }
Ok "代码就位"

# ---------------------------------------------------------------- venv 与依赖
$VenvPy = Join-Path $InstallDir ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    Info "创建虚拟环境 ..."
    & $PyExe @PyArgs -m venv (Join-Path $InstallDir ".venv")
    if (-not (Test-Path $VenvPy)) { Die "创建 venv 失败" }
}
& $VenvPy -m pip install --upgrade pip --quiet
Ok ("venv：" + (& $VenvPy -V))

Info "安装 PDF 解析（pypdfium2）..."
& $VenvPy -m pip install --quiet "pypdfium2==5.15.2"
if ($LASTEXITCODE -eq 0) {
    Ok "pypdfium2 已装，支持上传 PDF"
} else {
    Warn "pypdfium2 装不上（可能无外网）。程序照常运行，PDF 会被拒收。"
}

if ($WithEmbeddings) {
    Info "安装 fastembed（语义检索）..."
    & $VenvPy -m pip install --quiet "fastembed==0.9.1"
    if ($LASTEXITCODE -eq 0) {
        Ok "fastembed 已装"
        $hf = Join-Path $InstallDir "models\hf"
        New-Item -ItemType Directory -Force -Path $hf | Out-Null
        Warn "还差模型权重：把 bge-small-zh-v1.5 放到 $hf\bge-small-zh-v1.5\"
        Warn "否则仍走关键词检索（功能照常，召回差一些）。"
    } else {
        Warn "fastembed 装不上，退回关键词检索。"
    }
}

# ---------------------------------------------------------------- 铺知识库
Info "导入知识库素材 ..."
& $VenvPy (Join-Path $InstallDir "deploy\seed_kb.py") --src (Join-Path $InstallDir "seed") --dst (Join-Path $InstallDir "data")

# ---------------------------------------------------------------- 配置文件
$envFile = Join-Path $InstallDir "config\local.env"
if (-not (Test-Path $envFile)) {
    $lines = @(
        "# 模型服务配置（OpenAI 兼容接口）。不配也能跑：问数退回规则解析。",
        "# 也可以不改这个文件，登录后在页面右上角「模型配置」里填。",
        "# OCTOP_LLM_BASE_URL=https://api.deepseek.com/v1",
        "# OCTOP_LLM_MODEL=deepseek-chat",
        "# OCTOP_LLM_API_KEY=sk-your-key-here",
        "",
        "# 监听地址：保持 127.0.0.1，由 Nginx 反代对外",
        "OCGOV_HOST=127.0.0.1",
        "OCGOV_PORT=$Port"
    )
    Set-Content -Path $envFile -Value $lines -Encoding ASCII
    Ok "已生成 config\local.env"
} else {
    Ok "保留已有 config\local.env"
}

if ($WithEmbeddings) {
    Add-Content -Path $envFile -Value "HF_HOME=$(Join-Path $InstallDir 'models\hf')" -Encoding ASCII
}

# 含 API key，限制目录权限：只有 SYSTEM 和管理员可读。
# 用 SID 而不是 "Administrators"：中文版 Windows 上组名会被本地化，写名字会失败。
& icacls (Join-Path $InstallDir "config") /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" | Out-Null

# ---------------------------------------------------------------- 计划任务
Info "注册开机自启（计划任务 $TaskName）..."
$cmd = Join-Path $InstallDir "deploy\windows\start-server.cmd"
# 显式走 cmd.exe：部分系统上直接把 .cmd 当 action 会报「不是有效的 Win32 应用」
$action = New-ScheduledTaskAction -Execute "cmd.exe" `
    -Argument "/c `"$cmd`"" -WorkingDirectory $InstallDir
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings | Out-Null
Ok "已注册：计算机启动时以 SYSTEM 运行"

if ($NoStart) {
    Warn "按 -NoStart 未启动。手动启动：Start-ScheduledTask -TaskName $TaskName"
    exit 0
}

Start-ScheduledTask -TaskName $TaskName
Info "等待服务就绪 ..."
$ready = $false
for ($i = 0; $i -lt 40; $i++) {
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/api/health" -UseBasicParsing -TimeoutSec 2
        if ($r.StatusCode -eq 200) { $ready = $true; break }
    } catch { }
    Start-Sleep -Seconds 1
}

$log = Join-Path $InstallDir "logs\server.log"
Write-Host ""
if ($ready) { Ok "服务已就绪：http://127.0.0.1:$Port/api/health" }
else { Warn "40 秒内没起来。查看日志：$log" }

Write-Host "---------------------------------------------------------------"
Write-Host "首次启动生成的登录口令（只打印这一次，请立刻记录）："
Write-Host ""
if (Test-Path $log) {
    Select-String -Path $log -Pattern "已生成登录口令|首次启动|新身份补口令" -Encoding UTF8 |
        ForEach-Object { $_.Line }
} else {
    Warn "还没生成日志，稍等几秒后执行：Get-Content `"$log`" -Tail 40"
}
Write-Host ""
Write-Host "---------------------------------------------------------------"
Write-Host "下一步（对外提供 HTTPS 访问）："
Write-Host "  1. 装 nginx for Windows，解压到 C:\nginx"
Write-Host "  2. 把 deploy\windows\nginx-oc-gov.conf 复制到 C:\nginx\conf\conf.d\（并在 nginx.conf 的 http{} 里 include）"
Write-Host "  3. 证书放 C:\nginx\conf\certs\，改配置里的域名与路径"
Write-Host "  4. 防火墙放行 443：New-NetFirewallRule -DisplayName 'oc-gov HTTPS' -Direction Inbound -LocalPort 443 -Protocol TCP -Action Allow"
Write-Host ""
Write-Host "常用运维："
Write-Host "  启动  Start-ScheduledTask -TaskName $TaskName"
Write-Host "  停止  Stop-ScheduledTask  -TaskName $TaskName"
Write-Host "  日志  Get-Content `"$log`" -Tail 60 -Wait"
Write-Host "  备份  Compress-Archive -Path '$InstallDir\data','$InstallDir\config' -DestinationPath 'D:\backup\oc-gov.zip'"
Write-Host "---------------------------------------------------------------"

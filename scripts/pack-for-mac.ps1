# 把 git 里没有、但开发必需的本地文件打成一个包，带到另一台电脑（Mac）上用。
# 用法（在仓库根目录的 PowerShell 里）：  .\scripts\pack-for-mac.ps1
# 产物：仓库根目录下的 fitproof-local-files.tgz（已在 .gitignore 里，不会被提交）
#
# 包里有：
#   repo/backend/.env              所有密钥（包里含密钥，传完记得删掉中转的那份）
#   repo/frontend/.env.local       前端连本地后端的配置（有就带）
#   repo/backend/evidence/cache/   证据库向量缓存（不带的话首次启动要重算几分钟）
#   repo/backend/data/             用户贡献数据库（有就带）
#   hf/models--BAAI--bge-small-zh-v1.5   检索用的 embedding 模型（国内下载 HuggingFace 常失败，直接带过去）
# 不带 backend/evidence/private/（文献原件和全文，400MB+），它是单独的私有仓库，在另一台电脑上克隆即可。

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$out = Join-Path $repo 'fitproof-local-files.tgz'
$stage = Join-Path ([System.IO.Path]::GetTempPath()) ("fitproof-pack-" + [guid]::NewGuid().ToString('N'))

function Copy-IfExists([string]$relative, [string]$destRoot) {
    $src = Join-Path $repo $relative
    if (-not (Test-Path $src)) { Write-Host "  - 跳过（不存在）: $relative"; return }
    $dest = Join-Path $destRoot $relative
    New-Item -ItemType Directory -Force (Split-Path -Parent $dest) | Out-Null
    Copy-Item -Recurse -Force $src $dest
    Write-Host "  + $relative"
}

try {
    New-Item -ItemType Directory -Force (Join-Path $stage 'repo') | Out-Null
    Write-Host '收集文件：'
    if (-not (Test-Path (Join-Path $repo 'backend\.env'))) { throw '找不到 backend\.env，没有它后端跑不起来。' }
    foreach ($item in 'backend\.env', 'frontend\.env.local', 'backend\evidence\cache', 'backend\data') {
        Copy-IfExists $item (Join-Path $stage 'repo')
    }

    $model = Join-Path $env:USERPROFILE '.cache\huggingface\hub\models--BAAI--bge-small-zh-v1.5'
    if (Test-Path $model) {
        New-Item -ItemType Directory -Force (Join-Path $stage 'hf') | Out-Null
        Copy-Item -Recurse -Force $model (Join-Path $stage 'hf')
        Write-Host '  + embedding 模型 bge-small-zh-v1.5'
    } else {
        Write-Host '  - 本机没有 embedding 模型缓存，Mac 上首次启动会自动下载'
    }

    if (Test-Path $out) { Remove-Item -Force $out }
    # 用 Windows 自带的 tar（bsdtar），Mac 上双击或 tar -xzf 都能解开
    & "$env:SystemRoot\System32\tar.exe" -czf $out -C $stage repo $(if (Test-Path (Join-Path $stage 'hf')) { 'hf' })
    if ($LASTEXITCODE -ne 0) { throw "打包失败（tar 退出码 $LASTEXITCODE）" }

    $sizeMb = [math]::Round((Get-Item $out).Length / 1MB, 1)
    Write-Host ''
    Write-Host "完成：$out（$sizeMb MB）"
    Write-Host '把这个文件传到 Mac 的「下载」或「桌面」文件夹，再在 Mac 上运行 setup-mac.sh。'
    Write-Host '注意：包里含 API 密钥，不要发到群聊或公开网盘，传完删掉中转的副本。'
} finally {
    if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
}

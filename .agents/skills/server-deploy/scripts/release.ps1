#requires -Version 7.4
using namespace System.IO
using namespace System.Security.Cryptography
using namespace System.Security.Cryptography.X509Certificates
param(
    [Parameter(Mandatory)][ValidateSet('Prepare','Deploy','ExportRecovery','Verify','Recover')][string]$Phase,
    [string]$Server, [string]$KeyPath, [string]$Revision, [string]$Previous, [string]$Container,
    [string]$PreviousImage, [string]$Config, [string]$Version, [string]$Tag,
    [string]$ReleaseImage='python:3.12-bookworm',
    [string]$Archive, [string]$RecoveryPfx, [string]$CurrentKeysVolume
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/archive.ps1"

. "$PSScriptRoot/channel.ps1"

function Get-UchoImage([string]$Name) {
    $id = docker image inspect --format '{{.Id}}' $Name 2>$null
    if ($LASTEXITCODE -or $id -cnotmatch '^sha256:[a-f0-9]{64}$') { throw 'Сборка не найдена' }
    return $id
}

function Invoke-UchoRelease {
    if (!$IsWindows -or $env:DOCKER_HOST -or (docker context show) -ne 'desktop-linux' -or
        (docker context inspect desktop-linux --format '{{.Endpoints.docker.Host}}') -notlike 'npipe:*') {
        throw 'Требуется локальный Docker Desktop'
    }
    $Root = [Path]::GetFullPath((Join-Path $env:USERPROFILE 'Backups/Ucho'))
    $identityDir = Join-Path $env:LOCALAPPDATA 'Ucho/Release'
    foreach ($path in $Root,$identityDir) {
        Assert-UchoPath $path
        $null = [Directory]::CreateDirectory([Path]::GetDirectoryName($path))
        Initialize-UchoFolder $path
    }
    if ($Phase -in 'Deploy','Prepare' -and $RecoveryPfx) { throw 'Аварийный ключ только для восстановления' }
    $cert = Get-UchoCertificate $identityDir -Create:($Phase -in 'Prepare','ExportRecovery') -Recovery:$(if ($Phase -in 'Recover','Verify') { $RecoveryPfx })
    try {
        if ($Phase -eq 'ExportRecovery') {
            if (!$RecoveryPfx -or ![Path]::IsPathFullyQualified($RecoveryPfx) -or
                [Path]::GetFullPath($RecoveryPfx).StartsWith($Root,[StringComparison]::OrdinalIgnoreCase)) {
                throw 'Укажите новый файл на отдельном носителе'
            }
            Assert-UchoPath ([Path]::GetDirectoryName($RecoveryPfx))
            Export-UchoCertificate $cert $RecoveryPfx
            Write-Output 'RECOVERY EXPORTED'
            return
        }
        $rsa = [RSACertificateExtensions]::GetRSAPrivateKey($cert)
        if (!$rsa -or $rsa.KeySize -ne 3072) { throw 'Не удалось открыть ключ' }
        $public = [Convert]::ToHexString($rsa.ExportSubjectPublicKeyInfo()).ToLowerInvariant()
        if ($public -cnotmatch '^[a-f0-9]{844}$') { throw 'Некорректный ключ' }
        if ($Revision -cnotmatch '^[a-f0-9]{40}$') { throw 'Проверьте ревизию' }
        $tree = git rev-parse --verify --end-of-options "$Revision^{tree}" 2>$null
        if ($LASTEXITCODE -or $tree -cnotmatch '^[a-f0-9]{40}$') { throw 'Дерево не найдено' }
        if ($Phase -in 'Verify','Recover') {
            if (!$Archive -or !(Test-UchoArchive $rsa $Archive)) { throw 'Копия не подтверждена' }
            $image = Get-UchoImage "ucho-check:$tree"
            $volume = ''
            if ($Phase -eq 'Recover') { $volume = 'ucho-restore-'+[guid]::NewGuid().ToString('N') }
            $proof = Invoke-UchoVerify $rsa $image $Archive 270000 $volume $CurrentKeysVolume
            if (!$proof.StartsWith('VERIFIED ')) { throw 'Архив не восстановлен' }
            Write-Output "VERIFIED $Archive $volume"
            return
        }
        if ($Container -cnotmatch '^[a-f0-9]{64}$' -or $Previous -cnotmatch '^[a-f0-9]{40}$' -or
            $PreviousImage -cnotmatch '^[a-f0-9]{64}$' -or $Config -cnotmatch '^[a-f0-9]{64}$') { throw 'Нет READY' }
        git diff --quiet $Revision -- .agents/skills/server-deploy deploy
        if ($LASTEXITCODE) { throw 'Пакет отличается от ревизии выпуска' }
        $ready = Join-Path $identityDir "$Revision.ready"
        if ($Phase -eq 'Prepare') {
            if (!(Confirm-UchoSize $Root)) { Write-Output 'CURRENT'; return }
            & ./deploy/check_candidate.ps1 -Revision $Revision -ReleaseImage $ReleaseImage
            if ($LASTEXITCODE) { throw 'Кандидат не прошёл проверку' }
            $image = Get-UchoImage "ucho-check:$tree"
            & ./deploy/build_recovery.ps1 -Revision $Revision
            if ($LASTEXITCODE) { throw 'Резерв не прошёл проверку' }
            $reserve = Get-UchoImage "ucho-reserve:$tree"
            & ./deploy/rehearse_cutover.ps1 -Revision $Revision
            if ($LASTEXITCODE) { throw 'Не прошла репетиция' }
            if ($image -ne (Get-UchoImage "ucho-check:$tree") -or $reserve -ne (Get-UchoImage "ucho-reserve:$tree")) {
                throw 'Сборка изменилась'
            }
            Copy-UchoReserve $reserve
            $null = Invoke-UchoControl pin @($tree,$reserve.Substring(7))
            $receipt = "$tree $image $reserve $public"
            [File]::WriteAllText($ready,$receipt)
            Write-Output "PREPARED $Revision $reserve"
            return
        }
        if ($Tag -cnotmatch '^[0-9a-f]{40}$' -or $Version -cnotmatch '^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$') {
            throw 'Версия и тег не подтверждены'
        }
        $image = ''
        if (Confirm-UchoSize $Root) {
            $image = Get-UchoImage "ucho-check:$tree"
            $reserve = Get-UchoImage "ucho-reserve:$tree"
            if ([File]::ReadAllText($ready) -cne "$tree $image $reserve $public") { throw 'Повторите Prepare' }
            $null = Invoke-UchoControl pin @($tree,$reserve.Substring(7))
        }
        $proc = Start-UchoProtocol remote @('deploy',$Revision,$Previous,$Container,$PreviousImage,$Config,$public,$Version,$Tag)
        try {
            Receive-UchoRelease $proc.StandardOutput $rsa $image $Root
            if (!$proc.WaitForExit(30000) -or $proc.ExitCode) { throw 'Нет подтверждения SSH' }
        } finally { Stop-UchoProcess $proc }
    } finally {
        if ($rsa) { $rsa.Dispose() }
        $cert.Dispose()
    }
}

Push-Location (Join-Path $PSScriptRoot '../../../..')
try {
    Invoke-UchoRelease
} catch {
    Write-Output "STOP $Phase, строка $($_.InvocationInfo.ScriptLineNumber). Проверить состояние перед повтором."
    exit 1
} finally { Pop-Location }

#requires -Version 7.4
using namespace System.Security.Cryptography.X509Certificates
using namespace System.IO
param([string]$Image,[string]$Trial,[string]$Snapshot,[string]$Digest,
      [long]$Count,[long]$Bytes,[string]$Keys,[string]$Copies)
$ErrorActionPreference = 'Stop'
foreach ($script in 'archive','channel','release') {
    $parseErrors = $null
    $null = [Management.Automation.Language.Parser]::ParseFile(
        "$PSScriptRoot/../scripts/$script.ps1",[ref]$null,[ref]$parseErrors)
    if ($parseErrors) { throw $parseErrors[0] }
}
. "$PSScriptRoot/../scripts/archive.ps1"
. "$PSScriptRoot/../scripts/channel.ps1"

function Assert-Trial($Ok) { if (!$Ok) { throw 'Нарушен протокол проверки' } }
function Confirm-UchoSize($Folder) { return $true }
function Invoke-UchoControl($Action,$Fields) {
    if ($Action -eq 'stored') { $script:confirmed = $Fields -join ' ' }
}
$root = [Directory]::CreateTempSubdirectory('ucho-test-').FullName
if ($IsWindows) {
    $identity = Join-Path $root 'proof'
    Initialize-UchoFolder $identity
    $cert = Get-UchoCertificate $identity -Create
    $mark = $cert.Thumbprint
    $cert.Dispose()
    $cert = Get-UchoCertificate $identity
    Assert-Trial ($cert.Thumbprint -eq $mark -and $cert.HasPrivateKey)
} else {
    $cert = New-UchoCertificate
}
$rsa = [RSACertificateExtensions]::GetRSAPrivateKey($cert)
$public = [Convert]::ToHexString($rsa.ExportSubjectPublicKeyInfo()).ToLowerInvariant()
$Revision = 'a'*40
$Container = 'b'*64
$Version = '0.4.0'
$binding = 'c'*64
$tree = 'd'*64
try {
    Assert-Trial ($public.Length -eq 844)
    # Только одноразовое удостоверение стенда, без обращения к профилю выпуска.
    $synthetic = [guid]::NewGuid().ToString('N')
    function Read-Host { ConvertTo-SecureString $synthetic -AsPlainText -Force }
    $pfx = Join-Path $root 'test.pfx'
    Export-UchoCertificate $cert $pfx
    $emergency = Get-UchoCertificate '' -Recovery $pfx
    Assert-Trial ($emergency.HasPrivateKey -and $emergency.Thumbprint -eq $cert.Thumbprint)
    $emergency.Dispose()
    $stopped = $false
    try { Assert-UchoSpace 1MB 25MB } catch { $stopped = $true }
    Assert-Trial $stopped
    if ($Image) {
        $arm = "$Trial $Revision $Container $binding"
        $snap = "$arm $Snapshot $Digest $Count $Bytes"
        $context = ("$snap $Version").Split(' ')
        $wire = docker run --rm --pull never --network none --read-only --mount "$Keys,readonly" --mount "$Copies,readonly" $Image python -m deploy.transfer seal $binding $public @context
        if ($LASTEXITCODE) { throw 'Ошибка передачи тестового комплекта' }
        $sealed = $wire[-1].Substring(7)
        $messages = @("ARM $arm","SNAPSHOT $snap") + $wire + @("VERIFIED_SNAPSHOT $Trial $Snapshot","LIVE $Revision sha256:$Container")
        $result = Receive-UchoRelease ([StringReader]::new(($messages -join [Environment]::NewLine))) $rsa $Image $root
        Assert-Trial ($script:confirmed -ceq "$Trial $binding $Snapshot $Digest $sealed")
        Assert-Trial ($result[-1] -cmatch '^LIVE ')
        Write-Output 'ARCHIVES VERIFIED'
        return
    }
    # Для изолированного теста приёмника используем фиктивный ответ контейнера.
    function Invoke-UchoVerify($Rsa,$Image,$Directory,$Timeout) { return "VERIFIED $expected" }
    $data = [Text.Encoding]::ASCII.GetBytes('a')
    $hash = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($data)).ToLowerInvariant()
    $snapshot = "backup-20261227T130000000000Z $hash"
    $foreign = New-Item -ItemType Directory -Path (Join-Path $root 'foreign')
    for ($index=0; $index -lt 6; $index++) {
        $tryId = [guid]::NewGuid().ToString('N')
        $arm = "$tryId $Revision $Container $binding"
        $expected = "$arm $snapshot $tree $hash $hash"
        $messages = @("ARM $arm","SNAPSHOT $arm $snapshot 1 1","PACK data YQ==","PACK keys YQ==",
                      "SEALED $tree $hash $hash","VERIFIED_SNAPSHOT $tryId $($snapshot.Split(' ')[0])","LIVE $Revision sha256:$Container")
        $result = Receive-UchoRelease ([StringReader]::new(($messages -join [Environment]::NewLine))) $rsa 'test' $root
        Assert-Trial ($script:confirmed -ceq "$tryId $binding $snapshot $tree $hash $hash")
        Assert-Trial ($result[-1] -cmatch '^LIVE ')
    }
    Assert-Trial (@(Get-ChildItem -Directory -LiteralPath $root).Count -eq 5 -and $foreign.Exists)
    $script:confirmed = ''
    $rejected = $false
    try {
        $null = Receive-UchoRelease ([StringReader]::new(($messages -join [Environment]::NewLine))) $rsa 'test' $root
    } catch { $rejected = $true }
    Assert-Trial ($rejected -and !$script:confirmed)
    Write-Output 'RETENTION VERIFIED'
} finally {
    $rsa.Dispose()
    $cert.Dispose()
    $item = Get-Item -LiteralPath $root
    if ($item.Parent.FullName -eq ([DirectoryInfo]::new([Path]::GetTempPath()).FullName.TrimEnd([Path]::DirectorySeparatorChar)) -and
        $item.Name.StartsWith('ucho-test-') -and !$item.LinkTarget) {
        Remove-Item -LiteralPath $item.FullName -Force -Recurse
    }
}

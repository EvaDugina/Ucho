#requires -Version 7.4
using namespace System.Security.Cryptography
using namespace System.Security.Cryptography.X509Certificates
using namespace System.Security.AccessControl
using namespace System.Security.Principal
using namespace System.IO

# Только пользователь Windows. Никакой очистки чужих каталогов или перехода по junction.
function Assert-UchoPath([string]$Path) {
    $dir = [DirectoryInfo]::new([Path]::GetFullPath($Path))
    while ($dir) {
        if ($dir.LinkTarget -or ($dir.Exists -and $dir.Attributes.HasFlag([FileAttributes]::ReparsePoint))) {
            throw 'Перенаправление в пути копии'
        }
        foreach ($name in '.git','.obsidian') {
            if (Test-Path -LiteralPath (Join-Path $dir.FullName $name)) { throw 'Каталог проекта или Obsidian' }
        }
        $dir = $dir.Parent
    }
}

function Initialize-UchoFolder([string]$Path) {
    Assert-UchoPath $Path
    $sid = [WindowsIdentity]::GetCurrent().User
    if (![Directory]::Exists($Path)) {
        $acl = [DirectorySecurity]::new()
        $acl.SetOwner($sid)
        $acl.SetAccessRuleProtection($true, $false)
        $acl.AddAccessRule([FileSystemAccessRule]::new($sid, 'FullControl','ContainerInherit,ObjectInherit','None','Allow'))
        [FileSystemAclExtensions]::Create([DirectoryInfo]::new($Path), $acl)
    }
    Assert-UchoPath $Path
    $acl = Get-Acl -LiteralPath $Path
    $rules = $acl.GetAccessRules($true,$true,[SecurityIdentifier])
    if (!$acl.AreAccessRulesProtected -or $acl.GetOwner([SecurityIdentifier]) -ne $sid -or
        $rules.Count -ne 1 -or $rules[0].IdentityReference -ne $sid -or
        $rules[0].AccessControlType -ne 'Allow' -or $rules[0].InheritanceFlags -ne 'ContainerInherit,ObjectInherit') {
        throw 'Проверьте права каталога резервирования'
    }
}

function New-UchoCertificate {
    $rsa = [RSA]::Create(3072)
    try {
        $req = [CertificateRequest]::new('CN=Ucho local backups',$rsa,[HashAlgorithmName]::SHA256,[RSASignaturePadding]::Pkcs1)
        $now = [DateTimeOffset]::UtcNow
        return $req.CreateSelfSigned($now.AddDays(-1),$now.AddYears(20))
    } finally { $rsa.Dispose() }
}

function Write-UchoFile([string]$Path,[byte[]]$Content) {
    $file = [File]::Open($Path,'CreateNew','Write','None')
    try {
        $file.Write($Content,0,$Content.Length)
        $file.Flush($true)
    } finally { $file.Dispose() }
}

function Get-UchoCertificate([string]$Folder,[switch]$Create,[string]$Recovery) {
    $flags = [X509KeyStorageFlags]'EphemeralKeySet,Exportable'
    if ($Recovery) {
        $password = Read-Host -AsSecureString 'Пароль аварийного PFX'
        try { return [X509Certificate2]::new([File]::ReadAllBytes($Recovery),$password,$flags) }
        finally { $password.Dispose() }
    }
    $path = Join-Path $Folder 'identity.dpapi'
    if (!(Test-Path -LiteralPath $path) -and $Create) {
        $cert = New-UchoCertificate
        try {
            $pfx = $cert.Export([X509ContentType]::Pfx)
            Write-UchoFile $path ([ProtectedData]::Protect($pfx,$null,'CurrentUser'))
        } finally {
            if ($pfx) { [Array]::Clear($pfx) }
            $cert.Dispose()
        }
    }
    if ((Get-Item -LiteralPath $path -Force).Attributes.HasFlag([FileAttributes]::ReparsePoint)) { throw 'Ссылка на ключ' }
    $pfx = [ProtectedData]::Unprotect([File]::ReadAllBytes($path),$null,'CurrentUser')
    try { return [X509Certificate2]::new($pfx,[string]::Empty,$flags) }
    finally { [Array]::Clear($pfx) }
}

function Export-UchoCertificate($Cert,[string]$Destination) {
    $pass = Read-Host -AsSecureString 'Задайте длинный уникальный пароль для аварийной копии'
    $again = Read-Host -AsSecureString 'Повторите пароль для проверки файла'
    try {
        if ($pass.Length -lt 16) { throw 'Нужно не менее 16 символов' }
        $pfx = $Cert.Export([X509ContentType]::Pfx,$pass)
        Write-UchoFile $Destination $pfx
        $check = [X509Certificate2]::new([File]::ReadAllBytes($Destination),$again,[X509KeyStorageFlags]::EphemeralKeySet)
        try {
            if (!$check.HasPrivateKey -or $check.Thumbprint -ne $Cert.Thumbprint) { throw 'Ошибка резервирования PFX' }
        } finally { $check.Dispose() }
    } finally { $pass.Dispose(); $again.Dispose() }
}

function Start-UchoProcess([string]$Exe,[string[]]$Arguments) {
    $psi = [Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $Exe
    $psi.CreateNoWindow = $true
    $psi.UseShellExecute = $false
    $psi.RedirectStandardInput = $psi.RedirectStandardOutput = $psi.RedirectStandardError = $true
    $psi.StandardInputEncoding = $psi.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    foreach ($item in $Arguments) { $psi.ArgumentList.Add($item) }
    $proc = [Diagnostics.Process]::Start($psi)
    $null = $proc.StandardError.BaseStream.CopyToAsync([Stream]::Null)
    return $proc
}

function Stop-UchoProcess($Proc) {
    if ($null -ne $Proc) {
        if (!$Proc.HasExited) { $Proc.Kill($true) }
        $Proc.Dispose()
    }
}

function Invoke-UchoVerify($Rsa,[string]$Image,[string]$Directory,[int]$Timeout=120000,
                           [string]$OutputVolume='', [string]$CurrentVolume='') {
    $params = @('run','--rm','--pull','never','--network','none','--read-only','-i',
                '--tmpfs','/tmp:rw,size=2g,mode=1777','--mount',"type=bind,src=$Directory,dst=/archive,readonly")
    $mode = 'verify'
    if ($OutputVolume) {
        if ($OutputVolume -cnotmatch '^ucho-restore-[a-f0-9]{32}$') { throw 'Новый том восстановления не подтверждён' }
        $params += @('--mount',"type=volume,src=$OutputVolume,dst=/output",'--user','0:0')
        $mode = 'recover'
        if ($CurrentVolume) {
            if ($CurrentVolume -cnotmatch '^[a-zA-Z0-9][a-zA-Z0-9_.-]+$') { throw 'Неизвестный том ключей' }
            $null = docker volume inspect --format '{{.Name}}' $CurrentVolume 2>$null
            if ($LASTEXITCODE) { throw 'Отсутствует том актуальных ключей' }
            $params += @('--mount',"type=volume,src=$CurrentVolume,dst=/current,readonly,volume-nocopy")
            $mode = 'recover-current'
        }
    }
    $proc = Start-UchoProcess docker ($params + @($Image,'python','-m','deploy.transfer',$mode))
    try {
        $line = $proc.StandardOutput.ReadToEndAsync()
        $der = $Rsa.ExportPkcs8PrivateKey()
        try { $proc.StandardInput.BaseStream.Write($der,0,$der.Length) }
        finally { [Array]::Clear($der); $proc.StandardInput.Close() }
        if (!$proc.WaitForExit($Timeout) -or $proc.ExitCode -ne 0) { throw 'Сбой проверки восстановления' }
        return $line.Result.Trim()
    } finally { Stop-UchoProcess $proc }
}

function Get-UchoDigest([string]$Path) {
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Assert-UchoSpace([long]$Available,[long]$Size) {
    # Временная файловая система проверки вмещает снимок, распаковку и пробное восстановление.
    if ($Size -lt 0 -or $Size -gt 600MB -or $Available -lt (3*$Size+256MB)) {
        throw 'Недостаточно места для безопасного восстановления'
    }
}

function Complete-UchoArchive($Rsa,$Root,$Directory,$Meta) {
    $hash = Get-UchoDigest (Join-Path $Directory 'manifest.json')
    $mark = [Convert]::ToBase64String($Rsa.SignData([Text.Encoding]::ASCII.GetBytes($hash),
        [HashAlgorithmName]::SHA256,[RSASignaturePadding]::Pss))
    $verified = @{manifest=$hash; signature=$mark; verified=[DateTime]::UtcNow.ToString('o')
        checks=@('manifest','data','keys','sqlite','jsonl','restore','groups')}
    Write-UchoFile (Join-Path $Directory 'verification.json') ([Text.Encoding]::UTF8.GetBytes(($verified | ConvertTo-Json)))
    $fields = $Meta.context.Split(' ')
    $stamp = $fields[4].Substring(7,8)
    $final = Join-Path $Root ($stamp.Substring(0,4)+'-'+$stamp.Substring(4,2)+'-'+$stamp.Substring(6,2)+'_'+$fields[8]+'_'+$fields[0])
    [Directory]::Move($Directory,$final)
    return $final
}

function Test-UchoArchive($Rsa,$Directory) {
    try {
        Assert-UchoPath $Directory
        $files = @(Get-ChildItem -LiteralPath $Directory -Force)
        if ($files.Count -ne 4) { return $false }
        foreach ($item in $files) {
            if ($item.PSIsContainer -or $item.Attributes.HasFlag([FileAttributes]::ReparsePoint)) { return $false }
        }
        $mark = Get-Content -LiteralPath (Join-Path $Directory 'verification.json') -Raw | ConvertFrom-Json
        $path = Join-Path $Directory 'manifest.json'
        $hash = Get-UchoDigest $path
        if ($mark.manifest -cne $hash -or !$Rsa.VerifyData([Text.Encoding]::ASCII.GetBytes($hash),
            [Convert]::FromBase64String($mark.signature),[HashAlgorithmName]::SHA256,[RSASignaturePadding]::Pss)) { return $false }
        $meta = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
        return ((Get-UchoDigest (Join-Path $Directory 'data.enc')) -ceq $meta.data -and
                (Get-UchoDigest (Join-Path $Directory 'keys.enc')) -ceq $meta.keys)
    } catch { return $false }
}

function Limit-UchoArchives($Rsa,$Root,$Latest) {
    Assert-UchoPath $Root
    if (!(Test-UchoArchive $Rsa $Latest)) { throw 'Новая копия не подтверждена' }
    $valid = @(Get-ChildItem -LiteralPath $Root -Directory | Where-Object {
        $_.Name -cmatch '^\d{4}-\d\d-\d\d_\d+\.\d+\.\d+_[a-f0-9]{32}$' -and
        $_.FullName -ne $Latest -and (Test-UchoArchive $Rsa $_.FullName)
    } | Sort-Object CreationTimeUtc -Descending)
    foreach ($old in ($valid | Select-Object -Skip 3)) {
        if ($old.Parent.FullName -ne $Root -or !(Test-UchoArchive $Rsa $old.FullName)) { throw 'Состав копий изменился' }
        foreach ($file in 'data.enc','keys.enc','manifest.json','verification.json') {
            Remove-Item -LiteralPath (Join-Path $old.FullName $file) -Force
        }
        [Directory]::Delete($old.FullName,$false)
    }
}

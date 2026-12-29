#requires -Version 7.4
using namespace System.IO
function Start-UchoSsh([string]$Command) {
    if ($Server -cnotmatch '^([a-zA-Z0-9_][a-zA-Z0-9_.-]*)@([a-zA-Z0-9][a-zA-Z0-9.-]*)$' -or !$KeyPath) {
        throw 'Не заданы параметры SSH'
    }
    $userName,$node = $Matches[1],$Matches[2]
    if ($KeyPath.EndsWith('.ppk',[StringComparison]::OrdinalIgnoreCase)) {
        return Start-UchoProcess 'plink' @('-batch','-ssh','-noagent','-T','-i',$KeyPath,'-l',$userName,$node,$Command)
    }
    return Start-UchoProcess 'ssh' @('-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes',
        '-o','PasswordAuthentication=no','-o','KbdInteractiveAuthentication=no','-o','PreferredAuthentications=publickey',
        '-o','IdentitiesOnly=yes','-o','IdentityAgent=none','-o','ConnectTimeout=10','-i',$KeyPath,$Server,$Command)
}

function Start-UchoProtocol([string]$ScriptName,[string[]]$Words) {
    foreach ($word in $Words) { if ($word -cnotmatch '^[a-zA-Z0-9.-]+$') { throw 'Ошибка параметров протокола' } }
    $payload = [File]::ReadAllText("$PSScriptRoot/$ScriptName.sh").Replace([string][char]13,'')
    $proc = Start-UchoSsh ("tr -d '\015' | bash -s -- " + ($Words -join ' '))
    try {
        $proc.StandardInput.Write($payload)
        $proc.StandardInput.Close()
        return $proc
    } catch { Stop-UchoProcess $proc; throw 'Ошибка передачи команд' }
}

function Invoke-UchoControl([string]$Action,[string[]]$Fields=@()) {
    $proc = Start-UchoProtocol guard (@($Action,$Revision,$Container) + $Fields)
    try {
        $reply = $proc.StandardOutput.ReadToEndAsync()
        if (!$proc.WaitForExit(30000) -or $proc.ExitCode -ne 0) { throw 'Канал подтверждения недоступен' }
        return $reply.Result.Trim()
    } finally { Stop-UchoProcess $proc }
}

function Copy-UchoReserve([string]$Id) {
    # Только образ с проверенным ID. Не передавать метку основного бота.
    $from = Start-UchoProcess docker @('image','save',$Id)
    try {
        $from.StandardInput.Close()
        $to = Start-UchoSsh 'docker image load --quiet'
        try {
            $null = $to.StandardOutput.BaseStream.CopyToAsync([Stream]::Null)
            $copy = $from.StandardOutput.BaseStream.CopyToAsync($to.StandardInput.BaseStream)
            if (!$copy.Wait(900000)) { throw 'Истекло время передачи резерва' }
            $to.StandardInput.Close()
            foreach ($p in $from,$to) {
                if (!$p.WaitForExit(180000) -or $p.ExitCode -ne 0) { throw 'Перенос резерва не подтверждён' }
            }
        } finally { Stop-UchoProcess $to }
    } finally { Stop-UchoProcess $from }
}

function Confirm-UchoSize([string]$Folder) {
    $result = Invoke-UchoControl size
    if ($result -ceq 'CURRENT') { return $false }
    if ($result -cnotmatch '^SIZE ([0-9]+)$') { throw 'Нет оценки размера' }
    Assert-UchoSpace ([DriveInfo]::new([Path]::GetPathRoot($Folder)).AvailableFreeSpace) ([long]$Matches[1])
    return $true
}

function Receive-UchoRelease($Reader,$Rsa,[string]$Image,[string]$Root) {
    $attempt = $snapshot = $dir = $final = $null
    $files = @{}
    $failed = $false
    $approved = $false
    $terminal = $false
    $identity = "$Revision $Container"
    try {
        while ($true) {
            $pending = $Reader.ReadLineAsync()
            if (!$pending.Wait(1800000)) { throw 'Ответ SSH не получен' }
            $line = $pending.Result
            if ($null -eq $line) { break }
            # Даже при ошибке вычитываем ответ о возврате прежней версии.
            if ($line -cmatch '^(STOP|ROLLBACK_FAILED|ROLLED_BACK|ROLLBACK_BLOCKED) [a-z0-9: _-]+$') {
                Write-Output $line
                $failed = $true
            }
            if ($failed) { continue }
            try {
                if ($line -cmatch '^ARM ([0-9a-f]{32}) ([0-9a-f]{40} [0-9a-f]{64}) (none|[0-9a-f]{64})$') {
                    if ($attempt -or $Matches[2] -cne $identity) { throw 'Чужая попытка' }
                    $attempt,$binding = $Matches[1],$Matches[3]
                    $arm = "$attempt $identity $binding"
                    if (!(Confirm-UchoSize $Root)) { throw 'Состояние изменилось' }
                    $dir = Join-Path $Root ".receiving-$attempt"
                    if (Test-Path -LiteralPath $dir) { throw 'Повтор попытки' }
                    $null = New-Item -ItemType Directory -Path $dir
                    foreach ($part in 'data','keys') {
                        $files[$part] = [File]::Open((Join-Path $dir "$part.enc"),'CreateNew','Write','None')
                    }
                    $null = Invoke-UchoControl arm @($attempt,$binding)
                    $timer = [Diagnostics.Stopwatch]::StartNew()
                } elseif ($line.StartsWith('SNAPSHOT ')) {
                    if (!$attempt -or $snapshot -or $line -cnotmatch "^SNAPSHOT $arm (backup-[0-9]{8}T[0-9]{12}Z [a-f0-9]{64}) [0-9]+ [0-9]+$") {
                        throw 'Чужой снимок'
                    }
                    $snapshot = $Matches[1]
                    $context = $line.Substring(9) + ' ' + $Version
                } elseif ($line.StartsWith('PACK ')) {
                    $parts = $line.Split(' ',3)
                    if (!$snapshot -or $final -or $line.Length -gt 65550 -or $parts[1] -cnotin 'data','keys') { throw 'Ошибка блока' }
                    $buffer = [Convert]::FromBase64String($parts[2])
                    $files[$parts[1]].Write($buffer,0,$buffer.Length)
                } elseif ($line -cmatch '^SEALED ([0-9a-f]{64}) ([0-9a-f]{64}) ([0-9a-f]{64})$') {
                    if (!$snapshot -or $final) { throw 'Неверный порядок' }
                    $meta = @{context=$context; keyset=$Matches[1]; data=$Matches[2]; keys=$Matches[3]}
                    $expected = "$arm $snapshot " + $line.Substring(7)
                    foreach ($stream in $files.Values) { $stream.Flush($true); $stream.Dispose() }
                    Write-UchoFile (Join-Path $dir 'manifest.json') ([Text.Encoding]::UTF8.GetBytes(($meta | ConvertTo-Json)))
                    $remaining = 270000 - $timer.ElapsedMilliseconds
                    if ($remaining -le 0) { throw 'Окно закрыто' }
                    $proof = Invoke-UchoVerify $Rsa $Image $dir $remaining
                    if ($proof -cne "VERIFIED $expected") { throw 'Не совпали результаты проверки' }
                    $final = Complete-UchoArchive $Rsa $Root $dir $meta
                    if (!(Test-UchoArchive $Rsa $final) -or $timer.ElapsedMilliseconds -ge 285000) { throw 'Копия не подтверждена' }
                    $null = Invoke-UchoControl stored (@($attempt,$binding) + $snapshot.Split(' ') + $line.Substring(7).Split(' '))
                    Write-Output "LOCAL_VERIFIED $final"
                } elseif ($line.StartsWith('VERIFIED_SNAPSHOT ')) {
                    if (!$final -or $line -cne "VERIFIED_SNAPSHOT $attempt $($snapshot.Split(' ')[0])") { throw 'Чужое подтверждение' }
                    $approved = $true
                    Write-Output $line
                } elseif ($line -cmatch "^(LIVE|CURRENT) $Revision sha256:[a-f0-9]{64}$") {
                    if ($terminal -or ($Matches[1] -eq 'LIVE' -and !$approved) -or ($Matches[1] -eq 'CURRENT' -and $attempt)) { throw 'Нет подтверждения' }
                    $terminal = $true
                    Write-Output $line
                } elseif ($line -cmatch '^(HEAD [a-f0-9]{40}|TESTED sha256:[a-f0-9]{64}|BACKUP ucho-bot:rollback-[a-f0-9]{64}|NOTES (SENT|UNCONFIRMED)|WARN (release-marker|image-retention))$') {
                    Write-Output $line
                } else { throw 'Неверный ответ' }
            } catch {
                $failed = $true
                Write-Output 'LOCAL STOP. Подтверждение не повторяется. Ожидание результата сервера.'
            }
        }
        if ($failed -or !$terminal) { throw 'Выпуск не подтверждён' }
    } finally {
        foreach ($stream in $files.Values) { $stream.Dispose() }
        if ($final) {
            try { Limit-UchoArchives $Rsa $Root $final }
            catch { Write-Output 'WARN retention' }
        }
    }
}

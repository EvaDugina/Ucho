#requires -Version 7.4
# В каждом прогоне новый контейнер-владелец анонимных томов, без bind mounts и сети.
param([string]$Revision = 'HEAD', [ValidateSet('normal','thought','letter')][string[]]$Cases = @('normal','thought','letter'))
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if ($env:DOCKER_HOST -or (docker context show) -ne 'desktop-linux' -or
    (docker context inspect desktop-linux --format '{{.Endpoints.docker.Host}}') -notlike 'npipe:*') {
    throw 'Нужен локальный Docker Desktop'
}
$tree = git rev-parse --verify --end-of-options "$Revision^{tree}"
$legacy = 'bd463ce7d9f1ee2029c2091511052f61f1b5e793'
$old = docker image inspect --format '{{.Id}}' "ucho-base:$legacy"
$new = docker image inspect --format '{{.Id}}' "ucho-check:$tree"
$reserve = docker image inspect --format '{{.Id}}' "ucho-reserve:$tree"
if ((@($old,$new,$reserve) | Sort-Object -Unique).Count -ne 3) { throw 'Требуются три разные сборки' }
foreach ($item in @(@($old,$legacy,'2'),@($new,$tree,'3'),@($reserve,"reserve-$tree",'3'))) {
    $ref,$version,$contract = $item
    $declared = docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' $ref
    $format = docker image inspect --format '{{index .Config.Labels "org.ucho.recovery"}}' $ref
    if ($ref -notmatch '^sha256:[0-9a-f]{64}$' -or "UCHO_VERSION=$version" -notin $declared -or $format -ne $contract) {
        throw 'Несовпадение проверяемой сборки'
    }
}
if ((docker image inspect --format '{{json .Config.Cmd}}' $reserve) -ne '["python","-m","bot.main","--reserve"]' -or
    (docker image inspect --format '{{index .Config.Labels "org.ucho.reserve"}}' $reserve) -ne 'ae89d93ab4335a9084511da14146b69d217af233') {
    throw 'Не подтверждён аварийный вход'
}
Write-Output "IMAGES old=$old candidate=$new reserve=$reserve"
$account = '1000:1000'
$runner = 'cp /app/tests/conftest.py /tmp/; cat >/tmp/test_trial.py; export PYTHONPATH=/app:/app/tests; pytest -s -q -c /app/pytest.ini --tb=short -p no:cacheprovider /tmp/test_trial.py'
$program = git show "${tree}:deploy/rehearsal.py"
function Invoke-TrialStep([string]$Image, [string]$Step) {
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $PSNativeCommandUseErrorActionPreference = $false
    $result = $program | docker @run -i --volumes-from $holder -e "TRIAL_STEP=$Step" -e "TRIAL_CASE=$scenario" $Image sh -ec $runner
    $code = $LASTEXITCODE
    if ($Step -eq 'write') {
        if ($code -ne 78 -or 'CRASH_AFTER_WRITE' -notin $result) { throw "Ожидался обрыв после записи. $result" }
    } elseif ($code -ne 0) { throw "Ошибка этапа $Step. $result" }
    Write-Output "STEP $scenario $Step exit=$code elapsed_ms=$($timer.ElapsedMilliseconds)"
}
function Test-TrialSnapshot([switch]$Held) {
    $attempt = [guid]::NewGuid().ToString('N')
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $PSNativeCommandUseErrorActionPreference = $false
    $answer = docker @run --mount "$source,readonly" --mount $copies $new python -m deploy.cutover $attempt 2>&1
    $code = $LASTEXITCODE
    if ($Held) {
        if ($code -eq 0 -or "$answer" -notmatch 'unresolved owner queue') { throw "Проверка очереди. $answer" }
        Write-Output 'HELD BLOCKED'
        return
    }
    if ($code -ne 0 -or "$answer" -notmatch '^(backup-[0-9]{8}T[0-9]{12}Z) ([0-9a-f]{64}) ([0-9a-f]{64}) (\d+) (\d+)$') {
        throw "Ошибка снимка. $answer"
    }
    $proof = docker @run --mount "$source,readonly" --mount "$copies,readonly" $new python -m deploy.cutover `
        $attempt --confirm $Matches[1] $Matches[2] $Matches[3]
    if ($LASTEXITCODE -ne 0 -or $proof -ne 'OK') { throw 'Снимок не подтверждён' }
    Write-Output "SNAPSHOT VERIFIED elapsed_ms=$($timer.ElapsedMilliseconds)"
}
foreach ($scenario in $Cases) {
    $trial = [guid]::NewGuid().ToString('N')
    $run = @('run','--rm','--pull','never','--network','none','--read-only','--tmpfs','/tmp:rw,size=128m,mode=1777',
             '--label',"ucho.rehearsal=$trial",'--user',$account)
    $holder = docker create --pull never --network none --read-only --user 0:0 --label "ucho.rehearsal=$trial" `
        --volume /vault --volume /backups --volume /group-keys --volume /app/.logs $new `
        sh -ec 'chown 1000:1000 /vault /backups /group-keys /app/.logs'
    if ($holder -notmatch '^[a-f0-9]{64}$') { throw 'Не подтверждён тестовый контейнер' }
    try {
        $mounts = docker inspect --format '{{json .Mounts}}' $holder | ConvertFrom-Json
        if ($mounts.Count -ne 4 -or @($mounts | Where-Object { $_.Type -ne 'volume' -or $_.Name -notmatch '^[a-f0-9]{64}$' }).Count) {
            throw 'Не подтверждены временные тома'
        }
        $source = "type=volume,src=$(($mounts | Where-Object Destination -eq '/vault').Name),dst=/vault"
        $copies = "type=volume,src=$(($mounts | Where-Object Destination -eq '/backups').Name),dst=/cutover"
        docker start -a $holder
        Invoke-TrialStep $old seed
        docker @run --volumes-from $holder $new python -m deploy.check_storage $account
        Test-TrialSnapshot
        Invoke-TrialStep $new write
        $timer = [Diagnostics.Stopwatch]::StartNew()
        $choice = docker @run --mount "$source,readonly" $new python -m deploy.check_rollback --select 2
        Write-Output "SELECT $scenario $choice elapsed_ms=$($timer.ElapsedMilliseconds)"
        if ($scenario -eq 'normal') {
            if ($choice -ne 'previous') { throw 'Ожидался возврат к 0.3.0' }
            Invoke-TrialStep $old read
        } else {
            if ($choice -ne 'reserve') { throw 'Ожидался совместимый резерв' }
            $confirmed = docker @run --mount "$source,readonly" $reserve python -m deploy.check_rollback --select 3
            if ($confirmed -ne 'previous') { throw 'Резерв не подтвердил чтение остановленного журнала' }
            Invoke-TrialStep $reserve hold
            if ($scenario -eq 'letter') {
                Test-TrialSnapshot -Held
                Invoke-TrialStep $reserve release
                Invoke-TrialStep $reserve restart
                Test-TrialSnapshot
                Invoke-TrialStep $new verify
            }
        }
        docker @run --volumes-from $holder $new python -m deploy.check_storage $account
        Write-Output "RECOVERY VERIFIED $scenario"
    } finally {
        if ((docker inspect --format '{{index .Config.Labels "ucho.rehearsal"}}' $holder) -eq $trial) {
            $null = docker container rm -v $holder
        }
    }
}

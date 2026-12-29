#requires -Version 7.4
# Репетиция только на временных анонимных томах локального Docker Desktop.
param([string]$Revision = 'HEAD', [switch]$SnapshotOnly)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if ($env:DOCKER_HOST -or (docker context show) -ne 'desktop-linux' -or
    (docker context inspect desktop-linux --format '{{.Endpoints.docker.Host}}') -notlike 'npipe:*') {
    throw 'Для этой репетиции требуется локальный Docker Desktop'
}
$tree = git rev-parse --verify --end-of-options "$Revision^{tree}"
$image = docker image inspect --format '{{.Id}}' "ucho-check:$tree"
$declared = docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' $image
if ("UCHO_VERSION=$tree" -notin $declared) { throw 'Проверьте сборку для выбранной ревизии' }

$trial = [guid]::NewGuid().ToString('N')
$seed = @'
import json, os, signal, sqlite3
from pathlib import Path
from cryptography.fernet import Fernet
root = Path("/vault")
def stop(*_):
    (root / "last").write_text("last-before-stop")
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
assert os.getuid() == 10001
db = sqlite3.connect(root / "requests.sqlite3")
db.execute("CREATE TABLE IF NOT EXISTS ids (message INTEGER)")
db.execute("INSERT INTO ids VALUES (765)")
db.commit()
db.close()
ring = Path("/group-keys/42/-100")
ring.mkdir(parents=True)
room = root / "groups/42/-100"
room.mkdir(parents=True)
key = Fernet.generate_key()
(ring / "room.key").write_bytes(key)
grant = Fernet.generate_key()
(ring / "period.key").write_bytes(grant)
(room / "state.bin").write_bytes(Fernet(key).encrypt(b'{"chat":-100,"grants":{"1":"period"}}'))
(room / "contact-period.bin").write_bytes(Fernet(grant).encrypt(b'{"name":"test"}'))
for i in range(20):
    folder = root / "users" / str(i+1) / "00_raw/sessions"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "events.jsonl").write_text("".join(json.dumps({"id": n, "text": "hello"*40})+"\n" for n in range(200)))
(root / "ready").touch()
while True:
    signal.pause()
'@
$id = docker create --network none --read-only --label "ucho.rehearsal=$trial" --volume /vault --volume /backups --volume /group-keys $image python -c $seed
if ($id -notmatch '^[a-f0-9]{64}$') { throw 'Не удалось создать стенд' }
try {
    $vault = docker container inspect --format '{{range .Mounts}}{{if eq .Destination "/vault"}}{{.Name}}{{end}}{{end}}' $id
    $backups = docker container inspect --format '{{range .Mounts}}{{if eq .Destination "/backups"}}{{.Name}}{{end}}{{end}}' $id
    if ($vault -notmatch '^[a-f0-9]{64}$' -or $backups -notmatch '^[a-f0-9]{64}$' -or $vault -eq $backups) {
        throw 'Не подтверждены изолированные тома стенда'
    }
    $keys = docker container inspect --format '{{range .Mounts}}{{if eq .Destination "/group-keys"}}{{.Name}}{{end}}{{end}}' $id
    if ($keys -notmatch '^[a-f0-9]{64}$' -or $keys -in $vault,$backups) { throw 'Не подтверждён временный том ключей' }
    $source = "type=volume,src=$vault,dst=/vault"
    $copies = "type=volume,src=$backups,dst=/cutover"
    $helper = @('run','--rm','--pull','never','--network','none','--read-only','--mount',"$source,readonly",'--mount')
    $null = docker start $id
    docker exec $id sh -ec 'for i in $(seq 1 100); do test ! -e /vault/ready || exit 0; sleep 0.1; done; exit 1'
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $null = docker stop --time 8 $id
    if ((docker inspect --format '{{.State.Status}} {{.State.ExitCode}}' $id) -ne 'exited 0') {
        throw 'Нет подтверждения штатной остановки'
    }
    $answer = docker @helper $copies $image timeout -k 5 120 python -m deploy.cutover $trial
    if ($answer -notmatch '^(backup-\d{8}T\d{12}Z) ([a-f0-9]{64}) ([a-f0-9]{64}) (\d+) (\d+)$') {
        throw 'Неверная строка снимка'
    }
    $name, $stamp, $manifest, $count, $bytes = $Matches[1..5]
    $proof = docker @helper "$copies,readonly" $image timeout -k 5 120 python -m deploy.cutover $trial --confirm $name $stamp $manifest
    if ($proof -ne 'OK' -or (docker inspect --format '{{.State.Status}}' $id) -ne 'exited') {
        throw 'Не удалось подтвердить непрерывность остановки'
    }
    & "$PSScriptRoot/../.agents/skills/server-deploy/tests/archive.ps1" -Image $image -Trial $trial `
        -Snapshot $name -Digest $manifest -Count $count -Bytes $bytes -Keys "type=volume,src=$keys,dst=/group-keys" `
        -Copies "type=volume,src=$backups,dst=/source,volume-subpath=$trial"
    if ($clock.Elapsed.TotalSeconds -ge 300) { throw 'Время остановки исчерпано' }
    $probe = @'
import sys, sqlite3
from pathlib import Path
root = Path("/vault")
saved = Path(sys.argv[1])
assert (saved / "last").read_text() == "last-before-stop"
assert not (saved / "after").exists()
assert sqlite3.connect("file:/vault/requests.sqlite3?mode=ro", uri=True).execute("SELECT * FROM ids").fetchall() == [(765,)]
assert len(list(saved.glob("users/*/00_raw/sessions/*.jsonl"))) == 20
(root / "after").write_text("first-after-switch")
'@
    docker run --rm --pull never --network none --read-only --mount $source --mount "$copies,readonly" $image python -c $probe "/cutover/$trial/$name/data"
    $clock.Stop()
    Write-Output "REHEARSAL $tree chats=20 entries=4000 files=$count bytes=$bytes elapsed_ms=$($clock.ElapsedMilliseconds)"
    $stale = @'
import sys
from pathlib import Path
from deploy.cutover import prove
try:
    prove(Path("/vault"), Path(sys.argv[1]), sys.argv[2])
except ValueError:
    print("T0 STALE AFTER WRITE")
else:
    raise AssertionError("stale snapshot accepted")
'@
    docker @helper "$copies,readonly" $image python -c $stale "/cutover/$trial/$name" $stamp
} finally {
    if ((docker inspect --format '{{index .Config.Labels "ucho.rehearsal"}}' $id) -eq $trial) {
        $null = docker container rm -fv $id
    }
}
if (-not $SnapshotOnly) {
    & "$PSScriptRoot/rehearse_recovery.ps1" -Revision $tree
}

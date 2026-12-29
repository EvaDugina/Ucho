#!/usr/bin/env bash
# Пакет Git и Docker CLI для stdin SSH. На сервере не устанавливается.
set -euo pipefail
export GIT_TERMINAL_PROMPT=0 GIT_OPTIONAL_LOCKS=0
export GIT_SSH_COMMAND='ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10'
# В SSH идут только сообщения протокола. Ошибка клиента может содержать секреты.
exec 3>&1 >/dev/null 2>&1
stage=arguments
switching=0
stopping=0
blocked=''
# Разрешён только проверенный переход между известными версиями файла в Git.
legacy=b7a178bf1e2964fc95d00c59364c00741265585f
with_keys=518830d3be40821bce49ed220026ba8186baeefb
versioned=5c3853ee71f32d1fa6eb9a272279ee21b20008f9
keys_volume=ucho_group-keys
legacy_release=bd463ce7d9f1ee2029c2091511052f61f1b5e793
reserve_base=ae89d93ab4335a9084511da14146b69d217af233

# Аргумент сборки не меняет подключения работающего контейнера.
layout_for() {
    case "$1" in
        "$legacy") echo "$legacy" ;;
        "$with_keys"|"$versioned") echo "$with_keys" ;;
        *) return 1 ;;
    esac
}

report() { printf '%s\n' "$*" >&3; }
inspect_bot() { docker container inspect --format "$1" ucho-bot; }
image_id() { docker image inspect --format '{{.Id}}' "$1"; }
compose_bot() { docker compose -p ucho -f docker-compose.yml -f ../compose.server.yml "$@"; }
config_id() { inspect_bot '{{index .Config.Labels "com.docker.compose.config-hash"}}'; }
owner() { inspect_bot '{{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{.Config.Image}}'; }

check_refs() {
    local refs expected tag
    local patterns=(refs/heads/master refs/heads/stable)
    expected="$target"$'\trefs/heads/master\n'"$1"$'\trefs/heads/stable'
    if [[ -n $version ]]; then
        # До публикации проверяем только ветки. Затем сверяем и сам объект
        # аннотированного тега, и коммит, на который он указывает.
        tag="refs/tags/$version"
        patterns+=("$tag" "$tag^{}")
        expected+=$'\n'"$tag_id"$'\t'"$tag"$'\n'"$target"$'\t'"$tag^{}"
    fi
    refs=$(timeout -k 5 30 git ls-remote --sort=refname origin "${patterns[@]}")
    [[ $refs == "$expected" ]]
}

check_tree() {
    local status marker
    [[ $(git branch --show-current) == stable ]]
    [[ $(git rev-parse HEAD) == "$1" ]]
    for marker in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD rebase-apply rebase-merge sequencer; do
        [[ ! -e .git/$marker ]]
    done
    status=$(git status --porcelain=v1 --untracked-files=all)
    [[ -z $status ]]
}

compose_blob() {
    local blob
    blob=$(git rev-parse --verify "$1:docker-compose.yml") || return 1
    layout_for "$blob" >/dev/null || return 1
    [[ $(git ls-tree "$1" -- docker-compose.yml) == "100644 blob $blob"$'\tdocker-compose.yml' ]] || return 1
    printf '%s\n' "$blob"
}

# Для тома важны имя и владелец, путь Docker на хосте непереносим.
# Запрещены и подмены через driver_opts местного драйвера.
keys_identity() {
    local found meta
    found=$(docker volume ls --filter "name=^$keys_volume$" --format '{{.Name}}') || return 1
    [[ -n $found ]] || return 0
    [[ $found == "$keys_volume" ]] || return 1
    meta=$(docker volume inspect --format '{{.Driver}} {{.Scope}} {{if .Options}}custom{{else}}plain{{end}} {{index .Labels "com.docker.compose.project"}} {{index .Labels "com.docker.compose.volume"}} {{.CreatedAt}}' "$keys_volume") || return 1
    [[ $meta == 'local local plain ucho group-keys '?* ]] || return 1
    printf '%s\n' "$meta"
}

live_layout() {
    local mounts binds
    mounts=$(inspect_bot '{{range .Mounts}}{{if eq .Type "volume"}}{{println .Type .Name .Destination .RW}}{{else}}{{println .Type .Source .Destination .RW}}{{end}}{{end}}' | sed '/^$/d' | sort) || return 1
    binds=$(printf 'bind %s %s true\n' "$app/.logs" /app/.logs "$BACKUP_HOST_PATH" /backups "$VAULT_HOST_PATH" /vault | sort) || return 1
    if [[ $mounts == "$binds" ]]; then
        printf '%s\n' "$legacy"
    elif [[ $mounts == "$binds"$'\n'"volume $keys_volume /group-keys true" ]]; then
        printf '%s\n' "$with_keys"
    else
        return 1
    fi
}

# Сравниваем только метаданные закрытых файлов. Fast-forward вправе
# обновить один docker-compose.yml, но не override и не .env.
settings_stamp() { stat -c '%d:%i:%y:%z' ../compose.server.yml .env; }

# Берём только поле user сервиса, без раскрытия env_file. Для исходного
# Compose без переопределения действует пользователь образа.
installation_user() {
    local value
    value=$(compose_bot config --no-env-resolution | awk '
        /^    user: / {print $2}
    ' | tr -d "'\"") || return 1
    case "$value" in
        "") echo 10001:10001 ;;
        1000:1000|10001:10001) echo "$value" ;;
        *) return 1 ;;
    esac
}

process_user() {
    local actual
    actual=$(docker exec "$1" awk '/^Uid:/{u=$3} /^Gid:/{g=$3} END{print u ":" g}' /proc/1/status) || return 1
    [[ $actual == "$account" ]]
}

check_files() {
    local volumes expected=''
    [[ -f docker-compose.yml && ! -L docker-compose.yml ]] || return 1
    [[ $(git hash-object --no-filters docker-compose.yml) == "$disk" ]] || return 1
    [[ $(settings_stamp) == "$settings" ]] || return 1
    [[ $(installation_user) == "$account" ]] || return 1
    [[ $(compose_bot config --services) == bot && $(compose_bot config --images) == ucho-bot ]] || return 1
    if [[ $(layout_for "$disk") == "$with_keys" ]]; then expected=group-keys; fi
    volumes=$(compose_bot config --volumes) || return 1
    [[ $volumes == "$expected" ]]
}

check_volume() {
    local identity
    identity=$(keys_identity) || return 1
    if [[ $1 == "$with_keys" ]]; then
        [[ -n $identity ]] || return 1
        # Запоминаем созданный Compose том и сверяем его вплоть до конца
        # проверки Telegram, в том числе при откате.
        if [[ -z $keys_before ]]; then keys_before=$identity; fi
    fi
    [[ $identity == "$keys_before" ]]
}

# RW у подключения не гарантирует доступ UID бота к каталогу нового тома.
# Проверяем от штатного пользователя, без чтения ключей и пробных файлов.
check_keys_access() {
    docker exec "$1" sh -ec 'test -d /group-keys && test -r /group-keys && test -w /group-keys && test -x /group-keys'
}

check_layout() {
    check_files || return 1
    [[ $(inspect_bot '{{.Config.User}}') == "$account" ]] || return 1
    if [[ ${2:-} != all ]]; then process_user "$(inspect_bot '{{.Id}}')" || return 1; fi
    [[ $(owner) == 'ucho bot ucho-bot' ]] || return 1
    [[ $(inspect_bot '{{index .Config.Labels "com.docker.compose.project.config_files"}}') == "$app/docker-compose.yml,$base/compose.server.yml" ]] || return 1
    [[ $(inspect_bot '{{.HostConfig.NetworkMode}} {{len .HostConfig.PortBindings}}') == 'ucho_default 0' ]] || return 1
    local listed
    if [[ ${2:-} == all ]]; then
        listed=$(compose_bot ps -aq bot) || return 1
    else
        listed=$(compose_bot ps -q bot) || return 1
    fi
    [[ $listed == "$(inspect_bot '{{.Id}}')" ]] || return 1
    [[ $(live_layout) == "$1" ]] || return 1
    check_volume "$1"
}

check_original() {
    [[ $(inspect_bot '{{.Id}} {{.Image}} {{.State.Status}}') == "$original $previous running" ]]
    [[ $(config_id) == "$config" ]]
    [[ $(image_id ucho-bot) == "$previous" ]]
    check_layout "$initial"
}

# Меню может остаться от старого запуска. Отдельно ждём polling именно этого процесса.
healthy() {
    local id started deadline actual
    id=$(inspect_bot '{{.Id}}') || return 1
    [[ $id =~ ^[a-f0-9]{64}$ ]] || return 1
    [[ $(inspect_bot '{{.Image}} {{.State.Status}}') == "$1 running" ]] || return 1
    check_layout "$2" || return 1
    actual=$(config_id) || return 1
    [[ $actual =~ ^[a-f0-9]{64}$ ]] || return 1
    # config --hash и метка контейнера в Compose 2.40 могут расходиться.
    # Новую метку принимаем только при первом подключении проверенного тома.
    if [[ $2 == "$initial" ]]; then
        [[ $actual == "$config" ]] || return 1
    else
        [[ $initial == "$legacy" && $2 == "$with_keys" && $actual != "$config" ]] || return 1
    fi
    started=$(inspect_bot '{{.State.StartedAt}}') || return 1
    timeout 100 docker exec "$id" python -m deploy.verify_menu || return 1
    # До polling бот может восстанавливать ответ, прерванный перезапуском.
    deadline=$((SECONDS + 240))
    while (( SECONDS < deadline )); do
        [[ $(inspect_bot '{{.Id}} {{.State.Status}} {{.State.StartedAt}}') == "$id running $started" ]] || return 1
        if docker logs --since "$started" "$id" 2>&1 | grep -F 'aiogram.dispatcher' | grep -F 'Run polling for bot' >/dev/null; then
            sleep 3
            [[ $(inspect_bot '{{.Id}} {{.State.Status}} {{.State.StartedAt}}') == "$id running $started" ]] || return 1
            docker logs --since "$started" "$id" 2>&1 | awk '
                /Run polling for bot|Connection established/ {failed=0}
                /Failed to fetch updates|TelegramConflictError|Polling stopped/ {failed=1}
                END {exit failed}' || return 1
            [[ $(config_id) == "$actual" ]] || return 1
            check_layout "$2" || return 1
            live_id=$id
            return 0
        fi
        sleep 2
    done
    return 1
}

start_bot() {
    compose_bot up -d --no-deps --no-build --pull never --force-recreate bot
}

start_reserve() {
    local id
    # Не оставлять Docker в цикле перезапуска при отказе аварийного входа.
    compose_bot create --no-build --pull never --force-recreate bot || return 1
    id=$(inspect_bot '{{.Id}}') || return 1
    [[ $id =~ ^[a-f0-9]{64}$ && $(inspect_bot '{{.Image}} {{.State.Status}}') == "$reserve created" ]] || return 1
    [[ $(inspect_bot '{{json .Config.Cmd}}') == '["python","-m","bot.main","--reserve"]' ]] || return 1
    [[ $(inspect_bot '{{.Config.Hostname}}') == "${id:0:12}" ]] || return 1
    check_layout "$disk_layout" all || return 1
    docker update --restart=no "$id" || return 1
    docker start "$id"
}

notify_owner() {
    local range=(-1 "$target")
    if [[ -n $1 ]]; then range=("$1..$target"); fi
    # После отката HEAD может уже указывать на неудачный выпуск. Запоминаем
    # именно работающую ревизию, даже если Telegram не подтвердит доставку.
    git update-ref --no-deref refs/ucho/live "$target" || report "WARN release-marker"
    git log --no-merges --no-show-signature --no-notes --no-color --encoding=UTF-8 \
        --format='%s%x00%(trailers:key=Patch-note,valueonly,unfold,separator=%x00)' "${range[@]}" |
        timeout 30 docker exec -i "$live_id" python -m deploy.patch_notes "$target"
}

# У выпуска обычно два тега. Считаем версии по ID, а не по числу тегов.
# Резерв, кандидат и образы с посторонними тегами не участвуют в ротации.
rollback_inventory() {
    local ids id meta created stamp tag pinned found
    local -a tags
    ids=$(docker image ls -q --no-trunc --filter 'reference=ucho-bot:rollback-*' | sort -u) || return 1
    for id in $ids; do
        [[ $id =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
        [[ $id != "$candidate" ]] || continue
        meta=$(docker image inspect --format '{{.Created}} {{range .RepoTags}}{{.}} {{end}}' "$id") || return 1
        created=${meta%% *}
        read -r -a tags <<<"${meta#* }"
        found=0
        for tag in "${tags[@]}"; do
            if [[ $tag == "ucho-bot:rollback-${id#sha256:}" || $tag =~ ^ucho-bot:rollback-[a-f0-9]{7}$ ]]; then
                found=1
            elif [[ ! $tag =~ ^ucho-bot:stable-[a-f0-9]{40}$ ]]; then
                continue 2
            fi
        done
        (( found )) || continue
        stamp=$(date -d "$created" +%s%N) || return 1
        # Предыдущая версия могла вернуться в работу после отката более новой.
        pinned=0
        if [[ $id == "$previous" ]]; then pinned=1; fi
        printf '%s %s %s %s\n' "$pinned" "$stamp" "$id" "${tags[*]}"
    done
}

rotate_rollback_images() {
    local rows id tag refs users kept=0
    local -a tags
    rows=$(rollback_inventory | LC_ALL=C sort -k1,1nr -k2,2nr) || return 1
    while read -r _ _ id refs; do
        [[ -n $id ]] || continue
        if (( kept < 3 )); then
            kept=$((kept + 1))
            continue
        fi
        # Блокировка выпуска ещё удерживается. Не трогаем даже остановленные
        # контейнеры и не удаляем по ID, чтобы не снять чужие теги.
        [[ $(inspect_bot '{{.Id}} {{.Image}} {{.State.Status}}') == "$live_id $candidate running" ]] || return 1
        users=$(docker container ls -aq --filter "ancestor=$id") || return 1
        [[ -z $users ]] || continue
        read -r -a tags <<<"$refs"
        for tag in "${tags[@]}"; do
            [[ $(image_id "$tag") == "$id" ]] || return 1
        done
        docker image rm --no-prune "${tags[@]}" || return 1
    done <<<"$rows"
}

# Канал оператора отделён от SSH stdin и от каталогов контейнеров.
# Читаем только строго заданные строки, никаких сценариев с сервера.
control_ok() {
    [[ -d $control && ! -L $control && $(stat -c '%u:%a' "$control") == "$EUID:700" ]]
}

receipt() {
    local expected=$2 file="$control/$attempt.$1" line
    control_ok || return 1
    [[ -f $file && ! -L $file && $(stat -c '%u:%a:%h:%s' "$file") == "$EUID:600:1:$((${#expected} + 1))" ]] || return 1
    IFS= read -r line <"$file" || return 1
    [[ $line == "$expected" ]]
}

wait_receipt() {
    local file="$control/$attempt.$1"
    while (( SECONDS < deadline )); do
        if [[ -e $file || -L $file ]]; then
            receipt "$@" || return 1
            return 0
        fi
        sleep 1 || return 1
    done
    return 1
}

# Записи с хоста исключает оператор до ARM. Дополнительно проверяем контейнеры,
# включая пересечение с родительскими bind mounts.
exclusive() {
    local ids mounts id src
    ids=$(docker container ls -q --no-trunc) || return 1
    for id in $ids; do
        [[ $id == "$original" ]] && continue
        [[ $id =~ ^[a-f0-9]{64}$ ]] || return 1
        mounts=$(docker container inspect --format '{{range .Mounts}}{{if .RW}}{{println .Source}}{{if eq .Type "volume"}}{{println .Name}}{{end}}{{end}}{{end}}' "$id") || return 1
        while IFS= read -r src; do
            [[ -z $src ]] && continue
            [[ $src != "$keys_volume" && $src != / && "$src/" != "$VAULT_HOST_PATH/"* &&
               "$VAULT_HOST_PATH/" != "$src/"* ]] || return 1
        done <<<"$mounts"
    done
}

source_id() {
    stat -c '%d:%i' "$VAULT_HOST_PATH" "$BACKUP_HOST_PATH" "$copies" "$control"
}

original_identity() {
    local helper
    [[ $(inspect_bot '{{.Id}}') == "$original" && $(inspect_bot '{{.Image}}') == "$previous" ]] || return 1
    [[ $(config_id) == "$config" && $(image_id "$backup") == "$previous" ]] || return 1
    [[ -d $copies && ! -L $copies && ! -L $VAULT_HOST_PATH && ! -L $BACKUP_HOST_PATH ]] || return 1
    [[ $(source_id) == "$paths" ]] || return 1
    check_layout "$initial" all || return 1
    exclusive || return 1
    helper=$(docker container ls -aq --no-trunc --filter "name=^/ucho-cutover-$attempt$") || return 1
    [[ -z $helper ]]
}

frozen() {
    original_identity || return 1
    [[ $(inspect_bot '{{.Id}} {{.State.Status}} {{.State.StartedAt}}') == "$original exited $started_before" ]] || return 1
    [[ $(inspect_bot '{{.State.ExitCode}} {{.State.OOMKilled}}') == '0 false' ]] || return 1
    [[ $(image_id ucho-bot) == "$previous" && $(image_id ucho-bot:candidate) == "$candidate" ]] || return 1
    receipt arm "$arm"
}

# Возврат того же экземпляра без пересоздания на обновлённом Compose.
resume_original() {
    local status tag
    blocked=identity
    original_identity || return 1
    status=$(inspect_bot '{{.State.Status}}') || return 1
    [[ $status == running || $status == exited ]] || return 1
    [[ $(inspect_bot '{{.State.StartedAt}}') == "$started_before" ]] || return 1
    tag=$(image_id ucho-bot) || return 1
    if [[ $tag != "$previous" ]]; then
        [[ $tag == "$candidate" && $switching == 1 ]] || return 1
        docker image tag "$backup" ucho-bot || return 1
    fi
    [[ $(image_id ucho-bot) == "$previous" ]] || return 1
    blocked=''
    if [[ $status == exited ]]; then docker start "$original" || return 1; fi
    healthy "$previous" "$initial" || return 1
    [[ $live_id == "$original" ]]
}

# Тайм-аут и внутри контейнера. При потере CLI проверяем исчезновение помощника.
snapshot_run() {
    local remaining=$((deadline - SECONDS)) access=''
    (( remaining > 0 )) || return 1
    if (( $# )); then access=',readonly'; fi
    timeout -k 5 "$((remaining + 8))" docker run --rm --pull never --network none \
        --name "ucho-cutover-$attempt" --read-only --user "$account" \
        --mount "type=bind,src=$VAULT_HOST_PATH,dst=/vault,readonly" \
        --mount "type=bind,src=$copies,dst=/cutover$access" \
        "$candidate" timeout -k 5 "$remaining" python -m deploy.cutover "$attempt" "$@"
}

contract() {
    docker image inspect --format '{{index .Config.Labels "org.ucho.recovery"}}' "$1"
}

# Оператор закрепляет проверенный ID именно для этого выпуска до ARM.
reserve_ok() {
    local attempt=$target overlay
    [[ $reserve =~ ^sha256:[a-f0-9]{64}$ && $reserve != "$candidate" ]] || return 1
    receipt reserve "$target $reserve" || return 1
    [[ $(image_id "ucho-bot:reserve-$target") == "$reserve" ]] || return 1
    [[ $(contract "$reserve") == 3 ]] || return 1
    overlay=$(docker image inspect --format '{{index .Config.Labels "org.ucho.overlay"}}' "$reserve") || return 1
    [[ $overlay =~ ^[a-f0-9]{40}$ && $overlay == "$(git rev-parse --verify "$target^{tree}")" ]] || return 1
    [[ $(docker image inspect --format '{{json .Config.Cmd}}' "$reserve") == '["python","-m","bot.main","--reserve"]' ]] || return 1
    [[ $(docker image inspect --format '{{index .Config.Labels "org.ucho.reserve"}}' "$reserve") == "$reserve_base" ]]
}

select_reader() {
    docker run --rm --pull never --network none --read-only --user "$account" \
        --mount "type=bind,src=$VAULT_HOST_PATH,dst=/vault,readonly" \
        "$1" python -m deploy.check_rollback --select "$2"
}

# Только этот контейнер видит ключи. Оба источника подключены для чтения.
transfer_run() {
    local remaining=$((deadline - SECONDS)) keys=()
    (( remaining > 0 )) || return 1
    if [[ $binding != none ]]; then
        keys=(--mount "type=volume,src=$keys_volume,dst=/group-keys,readonly,volume-nocopy")
    fi
    timeout -k 5 "$((remaining + 8))" docker run --rm --pull never --network none \
        --name "ucho-cutover-$attempt" --read-only --user "$account" \
        --mount "type=bind,src=$copies/$attempt,dst=/source,readonly" "${keys[@]}" \
        "$candidate" timeout -k 5 "$remaining" python -m deploy.transfer "$1" "$binding" "${@:2}"
}

# В канал протокола допускаются только блоки шифротекста. Итоговые
# хеши получаем от помощника, а не из подтверждения на диске.
send_archives() {
    transfer_run seal "$public" "$attempt" "$target" "$original" "$binding" \
        "$snapshot" "$digest" "$files" "$bytes" "$version" |
        awk '
            !done && /^PACK (data|keys) [A-Za-z0-9+\/]+=*$/ && length <= 65550 {
                print | "cat >&3"; next
            }
            !done && /^SEALED / {done=1; print; next}
            {exit 1}
            END {if (close("cat >&3") || !done) exit 1}
        '
}

final_snapshot() {
    local sealed binding=none result snapshot stamp digest files bytes stored
    stage=backup-ready
    [[ $(contract "$candidate") == 3 ]]
    control="$base/cutover-control"
    copies="$BACKUP_HOST_PATH/cutover"
    control_ok
    reserve=$(image_id "ucho-bot:reserve-$target")
    reserve_ok
    [[ -d $copies && ! -L $copies && $base != *,* ]]
    paths=$(source_id)
    attempt=$(tr -d '-' </proc/sys/kernel/random/uuid)
    [[ $attempt =~ ^[a-f0-9]{32}$ ]]
    if [[ -n $keys_before ]]; then
        binding=$(printf '%s' "$keys_before" | sha256sum)
        binding=${binding%% *}
    fi
    arm="$attempt $target $original $binding"
    started_before=$(inspect_bot '{{.State.StartedAt}}')
    [[ -n $started_before ]]
    docker run --rm --pull never --network none --read-only --user "$account" \
        --mount "type=bind,src=$copies,dst=/cutover" "$candidate" \
        sh -ec 'test -w /cutover && test -x /cutover && command -v timeout'
    deadline=$((SECONDS + 120))
    report "ARM $arm"
    wait_receipt arm "$arm"
    stage=before-stop
    check_tree "$target"
    check_refs "$target"
    check_original
    original_identity
    receipt arm "$arm"
    [[ $(inspect_bot '{{.State.StartedAt}}') == "$started_before" ]]
    [[ $(image_id ucho-bot:candidate) == "$candidate" ]]
    # Обрыв связи во время простоя не должен оборвать возврат.
    trap '' HUP PIPE
    trap 'exit 130' INT TERM
    stage=stop-original
    stopping=1
    deadline=$((SECONDS + 300))
    docker stop --time 30 "$original"
    frozen
    stage=snapshot
    result=$(snapshot_run)
    [[ $result =~ ^(backup-[0-9]{8}T[0-9]{12}Z)\ ([0-9a-f]{64})\ ([0-9a-f]{64})\ ([0-9]+)\ ([0-9]+)$ ]]
    read -r snapshot stamp digest files bytes <<<"$result"
    frozen
    stage=archive
    stored="$arm $snapshot $digest"
    report "SNAPSHOT $stored $files $bytes"
    sealed=$(send_archives)
    [[ $sealed =~ ^SEALED\ [a-f0-9]{64}\ [a-f0-9]{64}\ [a-f0-9]{64}$ ]]
    stored+=" ${sealed#SEALED }"
    report "$sealed"
    wait_receipt stored "$stored"
    stage=final-check
    check_tree "$target"
    check_refs "$target"
    frozen
    result=$(snapshot_run --confirm "$snapshot" "$stamp" "$digest")
    [[ $result == OK ]]
    frozen
    [[ $(transfer_run digest) == "${sealed:7:64}" ]]
    frozen
    receipt stored "$stored"
    reserve_ok
    (( SECONDS < deadline ))
    report "VERIFIED_SNAPSHOT $attempt $snapshot"
}

rollback() {
    if (( ! switching )); then
        resume_original
        return $?
    fi
    local active layout previous_version choice reader disk_layout role
    blocked=identity
    # Нельзя перезаписать чужую параллельную сборку или переключить другой проект.
    [[ $(image_id "$backup") == "$previous" ]] || return 1
    active=$(docker container ls -aq --no-trunc --filter 'name=^/ucho-bot$') || return 1
    if [[ $active != "$original" ]]; then
        [[ $(image_id ucho-bot) == "$candidate" ]] || return 1
        [[ $active =~ ^[a-f0-9]{64}$ ]] || return 1
        [[ $(inspect_bot '{{.Image}}') == "$candidate" ]] || return 1
        [[ $(owner) == 'ucho bot ucho-bot' ]] || return 1
        [[ $(inspect_bot '{{.Id}}') == "$active" ]] || return 1
        blocked=stop
        docker stop "$active" || return 1
        [[ $(inspect_bot '{{.Id}} {{.Image}} {{.State.Status}}') == "$active $candidate exited" ]] || return 1
        blocked=mounts
        layout=$(layout_for "$disk") || return 1
        check_files || return 1
        [[ $(live_layout) == "$layout" ]] || return 1
        check_volume "$layout" || return 1
        blocked=version
        previous_version=$(contract "$previous") || return 1
        [[ $(contract "$candidate") == 3 ]] || return 1
        case "$previous_version" in
            2) [[ $(image_id "ucho-bot:stable-$legacy_release") == "$previous" ]] || return 1 ;;
            3) ;;
            *) return 1 ;;
        esac
        blocked=identity
        exclusive || return 1
        [[ $(source_id) == "$paths" && $(inspect_bot '{{.Config.User}}') == "$account" ]] || return 1
        blocked=state
        choice=$(select_reader "$candidate" "$previous_version") || return 1
        case "$choice" in
            previous) reader=$previous ;;
            reserve)
                blocked=reserve
                reserve_ok || return 1
                reader=$reserve
                ;;
            *) return 1 ;;
        esac
        # Современный читатель должен сам принять журнал до старта с записью.
        if [[ $previous_version == 3 || $choice == reserve ]]; then
            blocked=state
            [[ $(select_reader "$reader" 3) == previous ]] || return 1
            role=$(docker image inspect --format '{{index .Config.Labels "org.ucho.reserve"}}' "$reader") || return 1
            if [[ -n $role ]]; then
                [[ $role == "$reserve_base" ]] || return 1
                choice=reserve
            fi
        fi
        blocked=identity
        [[ $(inspect_bot '{{.Id}} {{.Image}} {{.State.Status}}') == "$active $candidate exited" ]] || return 1
        check_volume "$layout" || return 1
        exclusive || return 1
    else
        # Compose мог создать том и остановиться до фактической замены.
        if [[ -z $keys_before && $(layout_for "$disk") == "$with_keys" ]]; then
            keys_before=$(keys_identity) || return 1
        fi
        resume_original
        return $?
    fi
    [[ $(image_id ucho-bot) == "$candidate" && $(image_id "$backup") == "$previous" ]] || return 1
    blocked=''
    docker image tag "$reader" ucho-bot || return 1
    [[ $(image_id ucho-bot) == "$reader" ]] || return 1
    # Возвращаем образ на текущем Compose. Ключи остаются в том же томе.
    check_files || return 1
    check_volume "$initial" || return 1
    disk_layout=$(layout_for "$disk") || return 1
    if [[ $choice == reserve ]]; then
        reserve=$reader
        start_reserve || return 1
    else
        start_bot || return 1
    fi
    healthy "$reader" "$disk_layout" || return 1
    if [[ $choice == reserve ]]; then
        local since
        since=$(inspect_bot '{{.State.StartedAt}}') || return 1
        docker logs --since "$since" "$live_id" 2>&1 | grep -F 'reserve ready maintenance=True' >/dev/null || return 1
        docker update --restart=unless-stopped "$live_id" || return 1
    fi
    recovered=$reader
}

finish() {
    local code=$?
    trap - EXIT
    if (( code != 0 )); then
        if (( stopping )); then
            trap '' HUP PIPE INT TERM
            if rollback; then
                report "ROLLED_BACK $stage ${recovered:-$previous}"
            elif [[ -n $blocked ]]; then
                report "ROLLBACK_BLOCKED $stage $blocked $backup manual-review"
            else
                report "ROLLBACK_FAILED $stage $backup"
            fi
        else
            report "STOP $stage"
        fi
    fi
    exit "$code"
}
trap finish EXIT

release() {
    # EXIT выполняется после выхода из функции. Состояние отката нужно оставить
    # доступным до завершения процесса, в том числе при срабатывании errexit.
    local mode=$1 head path created next_disk since live_id public='' version='' tag_id=''
    target=$2
    [[ $target =~ ^[a-f0-9]{40}$ ]]
    case "$mode" in
        check) [[ $# == 3 && $3 =~ ^[a-f0-9]{40}$ ]] ;;
        deploy)
            [[ $# == 9 && $3 =~ ^[a-f0-9]{40}$ && $4 =~ ^[a-f0-9]{64}$ && $5 =~ ^[a-f0-9]{64}$ && $6 =~ ^[a-f0-9]{64}$ ]]
            public=$7
            [[ $public =~ ^[a-f0-9]{844}$ ]]
            version=$8
            tag_id=$9
            [[ $version =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ && $tag_id =~ ^[a-f0-9]{40}$ ]]
            ;;
        *) return 1 ;;
    esac

    stage=installation
    app=$(inspect_bot '{{index .Config.Labels "com.docker.compose.project.working_dir"}}')
    [[ $app == /*/app && $(cd "$app" && pwd -P) == "$app" ]]
    cd "$app"
    base=$(dirname "$app")
    [[ -d .git && -f .env && -f docker-compose.yml && -f ../compose.server.yml ]]
    [[ $(git rev-parse --show-toplevel) == "$app" ]]
    [[ $(git remote get-url --all origin) =~ ^(git@github\.com:|https://([^/@[:space:]]+@)?github\.com/|ssh://git@github\.com/)EvaDugina/Ucho(\.git)?$ ]]
    stage=lock
    exec 9<.git
    flock -n 9
    stage=checkout
    head=$(git rev-parse HEAD)
    check_tree "$head"
    stage=compose
    # Так же, как в серверном compose.sh. Не исполняем произвольный файл с сервера.
    export VAULT_HOST_PATH="$base/vault" BACKUP_HOST_PATH="$base/backups"
    for path in "$VAULT_HOST_PATH" "$BACKUP_HOST_PATH" "$app/.logs"; do
        [[ -d $path && ! -L $path ]]
    done
    [[ ! -e ../vault/books && ! -L ../vault/books ]]
    original=$(inspect_bot '{{.Id}}')
    previous=$(inspect_bot '{{.Image}}')
    config=$(config_id)
    [[ $head =~ ^[a-f0-9]{40}$ && $original =~ ^[a-f0-9]{64}$ && $previous =~ ^sha256:[a-f0-9]{64}$ && $config =~ ^[a-f0-9]{64}$ ]]
    disk=$(compose_blob "$head")
    initial=$(live_layout)
    keys_before=$(keys_identity)
    settings=$(settings_stamp)
    account=$(installation_user)
    created=$(inspect_bot '{{.Created}}')
    [[ -n $created && -n $settings ]]
    created=$(date -d "$created" +%s)
    for path in ../compose.server.yml .env; do
        [[ -f $path && ! -L $path && $(stat -c %Z "$path") -lt $created ]]
    done
    if [[ $(layout_for "$disk") != "$initial" || $(stat -c %Z docker-compose.yml) -ge $created ]]; then
        # Незавершённая сборка после fast-forward: до переключения мог
        # остаться исходный контейнер без тома. Требуем закреплённый образ.
        [[ $(layout_for "$disk") == "$with_keys" && ( $initial == "$legacy" || $disk == "$versioned" ) ]]
        [[ $(image_id "ucho-bot:rollback-${previous#sha256:}") == "$previous" ]]
    fi
    check_original
    [[ $(image_id "$previous") == "$previous" ]]
    if [[ $initial == "$with_keys" ]]; then
        stage=keys-access
        check_keys_access "$original"
    fi
    stage=refs
    if [[ $mode == check ]]; then
        check_refs "$3"
        report "READY $head $original ${previous#sha256:} $config"
        return
    fi
    stage=state-changed
    [[ $head == "$3" && $original == "$4" && $previous == "sha256:$5" && $config == "$6" ]]
    stage=refs
    check_refs "$target"

    stage=fetch
    git fetch --quiet --no-tags origin refs/heads/stable:refs/remotes/origin/stable
    [[ $(git rev-parse --verify FETCH_HEAD) == "$target" ]]
    git merge-base --is-ancestor "$head" "$target"
    git diff --quiet "$head" "$target" -- .dockerignore
    next_disk=$(compose_blob "$target")
    [[ $next_disk == "$disk" || $disk == "$legacy" || ( $disk == "$with_keys" && $next_disk == "$versioned" ) ]]
    check_tree "$head"
    if [[ $initial == "$(layout_for "$disk")" && $head == "$target" && $(image_id "ucho-bot:stable-$target") == "$previous" ]]; then
        stage=current
        healthy "$previous" "$(layout_for "$disk")"
        report "CURRENT $target $previous"
        return
    fi

    stage=backup
    backup="ucho-bot:rollback-${previous#sha256:}"
    docker image tag "$previous" "$backup"
    [[ $(image_id "$backup") == "$previous" ]]
    report "BACKUP $backup"
    # Метка остаётся локальной на сервере. При первом переходе фиксируем
    # исходную версию до fast-forward на случай неудачной сборки или отката.
    if ! since=$(git rev-parse --verify -q refs/ucho/live) && [[ $head != "$target" ]]; then
        since=$head
        git update-ref --no-deref refs/ucho/live "$head" || report "WARN release-marker"
    fi
    stage=fast-forward
    git merge --ff-only --quiet "$target"
    disk=$next_disk
    check_tree "$target"
    check_refs "$target"
    check_original
    report "HEAD $target"
    stage=build
    export UCHO_VERSION="${version:-$target}"
    # До успешной проверки обычный compose up должен находить прежнюю сборку.
    printf 'services:\n  bot:\n    image: ucho-bot:candidate\n' | compose_bot -f - build bot
    candidate=$(image_id ucho-bot:candidate)
    [[ $candidate =~ ^sha256:[a-f0-9]{64}$ ]]
    stage=smoke
    docker run --rm --pull never --network none -e VAULT_PATH=/tmp/ucho-test \
        -e BACKUP_PATH=/tmp/ucho-test-backups "$candidate" pytest -p no:cacheprovider tests/smoke
    if [[ $disk == "$versioned" ]]; then
        stage=storage-access
        # Скрипт из кандидата работает под его UID. Читает только метаданные.
        docker run --rm --pull never --network none --user "$account" --volumes-from "$original" \
            "$candidate" python -m deploy.check_storage "$account"
    fi
    report "TESTED $candidate"

    stage=before-switch
    check_tree "$target"
    check_refs "$target"
    check_original
    [[ $(image_id "$backup") == "$previous" && $(image_id ucho-bot:candidate) == "$candidate" ]]
    final_snapshot
    stage=switch
    switching=1
    docker image tag "$candidate" ucho-bot
    start_bot
    if [[ $(layout_for "$disk") == "$with_keys" ]]; then
        stage=keys-access
        check_keys_access "$(inspect_bot '{{.Id}}')"
    fi
    stage=health
    healthy "$candidate" "$(layout_for "$disk")"
    stopping=0
    switching=0
    stage=mark
    docker image tag "$candidate" "ucho-bot:stable-$target"
    if notify_owner "$since"; then
        report "NOTES SENT"
    else
        report "NOTES UNCONFIRMED"
    fi
    report "LIVE $target $candidate"
    # Сбой уборки не должен запускать откат уже подтверждённого выпуска.
    rotate_rollback_images || report "WARN image-retention"
}

# Не передавать оставшийся текст пакета в stdin Git или Compose.
release "$@" </dev/null

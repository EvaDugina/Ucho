#!/usr/bin/env bash
# Пакет Git и Docker CLI для stdin SSH. На сервере не устанавливается.
set -euo pipefail
export GIT_TERMINAL_PROMPT=0 GIT_OPTIONAL_LOCKS=0
export GIT_SSH_COMMAND='ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10'
# В SSH идут только сообщения протокола. Ошибка клиента может содержать секреты.
exec 3>&1 >/dev/null 2>&1
stage=arguments
switching=0
blocked=''
# Разрешён только проверенный переход между известными версиями файла в Git.
legacy=b7a178bf1e2964fc95d00c59364c00741265585f
with_keys=518830d3be40821bce49ed220026ba8186baeefb
versioned=5c3853ee71f32d1fa6eb9a272279ee21b20008f9
keys_volume=ucho_group-keys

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
    refs=$(git ls-remote --sort=refname origin "${patterns[@]}")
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

check_files() {
    local volumes expected=''
    [[ -f docker-compose.yml && ! -L docker-compose.yml ]] || return 1
    [[ $(git hash-object --no-filters docker-compose.yml) == "$disk" ]] || return 1
    [[ $(settings_stamp) == "$settings" ]] || return 1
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
    [[ $(owner) == 'ucho bot ucho-bot' ]] || return 1
    [[ $(inspect_bot '{{index .Config.Labels "com.docker.compose.project.config_files"}}') == "$app/docker-compose.yml,$base/compose.server.yml" ]] || return 1
    [[ $(inspect_bot '{{.HostConfig.NetworkMode}} {{len .HostConfig.PortBindings}}') == 'ucho_default 0' ]] || return 1
    [[ $(compose_bot ps -q bot) == "$(inspect_bot '{{.Id}}')" ]] || return 1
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

rollback() {
    local active layout previous_version candidate_version
    blocked=identity
    # Нельзя перезаписать чужую параллельную сборку или переключить другой проект.
    [[ $(image_id "$backup") == "$previous" ]] || return 1
    [[ $(image_id ucho-bot) == "$candidate" ]] || return 1
    active=$(docker container ls -aq --no-trunc --filter 'name=^/ucho-bot$') || return 1
    if [[ $active != "$original" ]]; then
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
        previous_version=$(docker image inspect --format '{{index .Config.Labels "org.ucho.recovery"}}' "$previous") || return 1
        candidate_version=$(docker image inspect --format '{{index .Config.Labels "org.ucho.recovery"}}' "$candidate") || return 1
        # Одинаковых меток недостаточно, если пакет не знает этот формат.
        [[ $previous_version == 2 && $candidate_version == "$previous_version" ]] || return 1
        blocked=state
        docker run --rm --pull never --network none --volumes-from "$active:ro" "$candidate" python -m deploy.check_rollback "$previous_version" || return 1
        [[ $(inspect_bot '{{.Id}} {{.Image}} {{.State.Status}}') == "$active $candidate exited" ]] || return 1
        check_volume "$layout" || return 1
    else
        [[ $(inspect_bot '{{.Id}} {{.Image}} {{.State.Status}}') == "$original $previous running" ]] || return 1
    fi
    [[ $(image_id ucho-bot) == "$candidate" && $(image_id "$backup") == "$previous" ]] || return 1
    blocked=''
    docker image tag "$backup" ucho-bot || return 1
    # Compose мог успеть создать том, но ещё не заменить контейнер.
    if [[ -z $keys_before && $(layout_for "$disk") == "$with_keys" ]]; then
        keys_before=$(keys_identity) || return 1
    fi
    if [[ $active == "$original" && $(inspect_bot '{{.State.Status}}') == running ]]; then
        healthy "$previous" "$initial" || return 1
        return 0
    fi
    # Возвращаем образ на текущем Compose. Ключи остаются в том же томе.
    check_files || return 1
    check_volume "$initial" || return 1
    start_bot || return 1
    healthy "$previous" "$(layout_for "$disk")"
}

finish() {
    local code=$?
    trap - EXIT
    if (( code != 0 )); then
        if (( switching )); then
            if rollback; then
                report "ROLLED_BACK $stage $previous"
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
    local mode=$1 target=$2 head path created next_disk since live_id version='' tag_id=''
    [[ $target =~ ^[a-f0-9]{40}$ ]]
    case "$mode" in
        check) [[ $# == 3 && $3 =~ ^[a-f0-9]{40}$ ]] ;;
        deploy)
            [[ $# == 8 && $3 =~ ^[a-f0-9]{40}$ && $4 =~ ^[a-f0-9]{64}$ && $5 =~ ^[a-f0-9]{64}$ && $6 =~ ^[a-f0-9]{64}$ ]]
            version=$7
            tag_id=$8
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
        docker run --rm --pull never --network none --volumes-from "$original" \
            "$candidate" python -m deploy.check_storage
    fi
    report "TESTED $candidate"

    stage=before-switch
    check_tree "$target"
    check_refs "$target"
    check_original
    [[ $(image_id "$backup") == "$previous" && $(image_id ucho-bot:candidate) == "$candidate" ]]
    # Весь пакет прочитан до начала работы. Потеря SSH не должна прервать откат.
    trap '' HUP
    stage=switch
    docker image tag "$candidate" ucho-bot
    switching=1
    start_bot
    if [[ $(layout_for "$disk") == "$with_keys" ]]; then
        stage=keys-access
        check_keys_access "$(inspect_bot '{{.Id}}')"
    fi
    stage=health
    healthy "$candidate" "$(layout_for "$disk")"
    switching=0
    stage=mark
    docker image tag "$candidate" "ucho-bot:stable-$target"
    if notify_owner "$since"; then
        report "NOTES SENT"
    else
        report "NOTES UNCONFIRMED"
    fi
    report "LIVE $target $candidate"
}

# Не передавать оставшийся текст пакета в stdin Git или Compose.
release "$@" </dev/null

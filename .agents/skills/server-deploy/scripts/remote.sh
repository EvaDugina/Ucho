#!/usr/bin/env bash
# Пакет Git и Docker CLI для stdin SSH. На сервере не устанавливается.
set -euo pipefail
export GIT_TERMINAL_PROMPT=0 GIT_OPTIONAL_LOCKS=0
export GIT_SSH_COMMAND='ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10'
# В SSH идут только сообщения протокола. Ошибка клиента может содержать секреты.
exec 3>&1 >/dev/null 2>&1
stage=arguments
switching=0

report() { printf '%s\n' "$*" >&3; }
inspect_bot() { docker container inspect --format "$1" ucho-bot; }
image_id() { docker image inspect --format '{{.Id}}' "$1"; }
compose_bot() { docker compose -p ucho -f docker-compose.yml -f ../compose.server.yml "$@"; }
config_id() { inspect_bot '{{index .Config.Labels "com.docker.compose.config-hash"}}'; }
owner() { inspect_bot '{{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{.Config.Image}}'; }

check_refs() {
    local refs
    refs=$(git ls-remote --sort=refname --refs origin refs/heads/master refs/heads/stable)
    [[ $refs == "$target"$'\trefs/heads/master\n'"$1"$'\trefs/heads/stable' ]]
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

check_layout() {
    local mounts created file
    [[ $(owner) == 'ucho bot ucho-bot' ]]
    [[ $(inspect_bot '{{index .Config.Labels "com.docker.compose.project.config_files"}}') == "$app/docker-compose.yml,$base/compose.server.yml" ]]
    [[ $(inspect_bot '{{.HostConfig.NetworkMode}} {{len .HostConfig.PortBindings}}') == 'ucho_default 0' ]]
    mounts=$(inspect_bot '{{range .Mounts}}{{println .Type .Source .Destination .RW}}{{end}}' | sed '/^$/d' | sort)
    [[ $mounts == "$(printf 'bind %s %s true\n' "$app/.logs" /app/.logs "$BACKUP_HOST_PATH" /backups "$VAULT_HOST_PATH" /vault | sort)" ]]
    [[ $(compose_bot config --services) == bot && $(compose_bot config --images) == ucho-bot ]]
    [[ $(compose_bot ps -q bot) == "$(inspect_bot '{{.Id}}')" ]]
    # config --hash и метка контейнера в Compose 2.40 могут расходиться даже
    # при одинаковых настройках. Изменения файлов после запуска требуют проверки.
    created=$(inspect_bot '{{.Created}}')
    [[ -n $created ]]
    created=$(date -d "$created" +%s)
    for file in docker-compose.yml ../compose.server.yml .env; do
        [[ -f $file && ! -L $file && $(stat -c %Z "$file") -lt $created ]]
    done
}

check_original() {
    [[ $(inspect_bot '{{.Id}} {{.Image}} {{.State.Status}}') == "$original $previous running" ]]
    [[ $(config_id) == "$config" ]]
    [[ $(image_id ucho-bot) == "$previous" ]]
    check_layout
}

# Меню может остаться от старого запуска. Отдельно ждём polling именно этого процесса.
healthy() {
    local id started deadline
    id=$(inspect_bot '{{.Id}}') || return 1
    [[ $id =~ ^[a-f0-9]{64}$ ]] || return 1
    [[ $(inspect_bot '{{.Image}} {{.State.Status}}') == "$1 running" ]] || return 1
    [[ $(config_id) == "$config" ]] || return 1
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
            return 0
        fi
        sleep 2
    done
    return 1
}

start_bot() {
    compose_bot up -d --no-deps --no-build --pull never --force-recreate bot
}

rollback() {
    local active
    # Нельзя перезаписать чужую параллельную сборку или переключить другой проект.
    [[ $(image_id "$backup") == "$previous" ]] || return 1
    [[ $(image_id ucho-bot) == "$candidate" ]] || return 1
    active=$(docker container ls -aq --no-trunc --filter 'name=^/ucho-bot$') || return 1
    if [[ -n $active && $active != "$original" ]]; then
        [[ $(inspect_bot '{{.Image}}') == "$candidate" ]] || return 1
        [[ $(owner) == 'ucho bot ucho-bot' ]] || return 1
    fi
    docker image tag "$backup" ucho-bot || return 1
    if [[ $active != "$original" || $(inspect_bot '{{.State.Status}}') != running ]]; then
        start_bot || return 1
    fi
    healthy "$previous"
}

finish() {
    local code=$?
    trap - EXIT
    if (( code != 0 )); then
        if (( switching )); then
            if rollback; then
                report "ROLLED_BACK $stage $previous"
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
    local mode=$1 target=$2 head path
    [[ $target =~ ^[a-f0-9]{40}$ ]]
    case "$mode" in
        check) [[ $# == 3 && $3 =~ ^[a-f0-9]{40}$ ]] ;;
        deploy) [[ $# == 6 && $3 =~ ^[a-f0-9]{40}$ && $4 =~ ^[a-f0-9]{64}$ && $5 =~ ^[a-f0-9]{64}$ && $6 =~ ^[a-f0-9]{64}$ ]] ;;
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
    check_original
    [[ $(image_id "$previous") == "$previous" ]]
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
    git diff --quiet "$head" "$target" -- docker-compose.yml .dockerignore
    check_tree "$head"
    if [[ $head == "$target" && $(image_id "ucho-bot:stable-$target") == "$previous" ]]; then
        stage=current
        healthy "$previous"
        report "CURRENT $target $previous"
        return
    fi

    stage=backup
    backup="ucho-bot:rollback-${previous#sha256:}"
    docker image tag "$previous" "$backup"
    [[ $(image_id "$backup") == "$previous" ]]
    report "BACKUP $backup"
    stage=fast-forward
    git merge --ff-only --quiet "$target"
    check_tree "$target"
    check_refs "$target"
    check_original
    report "HEAD $target"
    stage=build
    # До успешной проверки обычный compose up должен находить прежнюю сборку.
    printf 'services:\n  bot:\n    image: ucho-bot:candidate\n' | compose_bot -f - build bot
    candidate=$(image_id ucho-bot:candidate)
    [[ $candidate =~ ^sha256:[a-f0-9]{64}$ ]]
    stage=smoke
    docker run --rm --pull never --network none -e VAULT_PATH=/tmp/ucho-test \
        -e BACKUP_PATH=/tmp/ucho-test-backups "$candidate" pytest -p no:cacheprovider tests/smoke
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
    stage=health
    check_layout
    healthy "$candidate"
    switching=0
    stage=mark
    docker image tag "$candidate" "ucho-bot:stable-$target"
    report "LIVE $target $candidate"
}

# Не передавать оставшийся текст пакета в stdin Git или Compose.
release "$@" </dev/null

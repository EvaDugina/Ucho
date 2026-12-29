#!/usr/bin/env bash
# Второй канал. Пути привязаны к живой установке, все команды фиксированы.
set -euo pipefail
exec 3>&1 >/dev/null 2>&1
umask 077
action=$1
revision=$2
container=$3
shift 3
[[ $revision =~ ^[0-9a-f]{40}$ && $container =~ ^[0-9a-f]{64}$ ]]
bot() { docker container inspect --format "$1" ucho-bot; }
app=$(bot '{{index .Config.Labels "com.docker.compose.project.working_dir"}}')
[[ $app == /*/app && $(cd "$app" && pwd -P) == "$app" ]]
cd "$app"
[[ $(bot '{{.Id}}') == "$container" && $(bot '{{index .Config.Labels "com.docker.compose.project"}}') == ucho ]]
control=../cutover-control
[[ -d $control && ! -L $control && $(stat -c '%u:%a' "$control") == "$EUID:700" ]]
status=$(bot '{{.State.Status}}')
record() {
    local path="$control/$1" temp
    if [[ -f $path && ! -L $path && $1 == *.reserve ]]; then
        [[ $(stat -c '%u:%a:%h' "$path") == "$EUID:600:1" ]]
        printf '%s\n' "$2" | cmp -s - "$path"
        return
    fi
    temp=$(mktemp "$control/.ack.XXXXXXXX")
    printf '%s\n' "$2" >"$temp"
    mv -nT "$temp" "$path"
    [[ ! -e $temp && ! -L $path && $(stat -c '%u:%a:%h' "$path") == "$EUID:600:1" ]]
    printf '%s\n' "$2" | cmp -s - "$path"
}
case $action in
    size)
        [[ $# == 0 && $status == running ]]
        [[ -d ../backups/cutover && ! -L ../backups/cutover && -w ../backups/cutover ]]
        [[ $(stat -c '%u:%a' ../backups/cutover) == "$EUID:700" ]]
        if [[ $(git rev-parse HEAD) == "$revision" &&
            $(docker image inspect --format '{{.Id}}' "ucho-bot:stable-$revision" || :) == "$(bot '{{.Image}}')" ]]; then
            printf 'CURRENT\n' >&3
            exit
        fi
        size=$(du -sb ../vault | cut -f1)
        free=$(df -B1 --output=avail ../backups/cutover | tail -1 | tr -d ' ')
        [[ $size =~ ^[0-9]+$ && $free =~ ^[0-9]+$ ]]
        (( free > 3 * size + 268435456 ))
        printf 'SIZE %s\n' "$size" >&3
        ;;
    pin)
        [[ $# == 2 && $status == running && $1 =~ ^[0-9a-f]{40}$ && $2 =~ ^[0-9a-f]{64}$ ]]
        exec 9<.git
        flock -n 9
        image="sha256:$2"
        tag="ucho-bot:reserve-$revision"
        info() { docker image inspect --format "$1" "$image"; }
        [[ $(info '{{.Id}}') == "$image" && $(info '{{index .Config.Labels "org.ucho.recovery"}}') == 3 ]]
        [[ $(info '{{index .Config.Labels "org.ucho.overlay"}}') == "$1" ]]
        [[ $(info '{{index .Config.Labels "org.ucho.reserve"}}') == ae89d93ab4335a9084511da14146b69d217af233 ]]
        [[ $(info '{{json .Config.Cmd}}') == '["python","-m","bot.main","--reserve"]' ]]
        if docker image inspect "$tag" --format '{{.Id}}' >/dev/null; then
            [[ $(docker image inspect --format '{{.Id}}' "$tag") == "$image" ]]
        else
            docker image tag "$image" "$tag"
        fi
        [[ $(docker image inspect --format '{{.Id}}' "$tag") == "$image" ]]
        record "$revision.reserve" "$revision $image"
        ;;
    arm|stored)
        [[ $1 =~ ^[a-f0-9]{32}$ && $2 =~ ^(none|[a-f0-9]{64})$ ]]
        [[ $(git rev-parse HEAD) == "$revision" ]]
        attempt=$1
        line="$attempt $revision $container $2"
        shift 2
        if [[ $action == arm ]]; then
            [[ $status == running && $# == 0 ]]
        else
            [[ $status == exited && $# == 5 && $1 =~ ^backup-[0-9]{8}T[0-9]{12}Z$ ]]
            [[ $2$3$4$5 =~ ^[0-9a-f]{256}$ ]]
            printf '%s\n' "$line" | cmp -s - "$control/$attempt.arm"
            line+=" $*"
        fi
        record "$attempt.$action" "$line"
        ;;
    *) exit 1 ;;
esac

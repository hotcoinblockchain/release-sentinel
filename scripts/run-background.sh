#!/usr/bin/env bash
set -Eeuo pipefail
IFS=$'\n\t'
umask 077

readonly runtime=.release-sentinel
started_web=''
started_worker=''
temporary_pid=''
starting_pid=''
starting_since=''

log() {
    local level=$1
    shift
    printf '%s [%s] %s\n' "$(date '+%F %T %z')" "$level" "$*" >&2
}

die() {
    log ERROR "$*"
    exit 1
}

process_start() {
    local info
    info=$(TZ=UTC LC_ALL=C ps -p "$1" -o stat= -o lstart=) || return 1
    [[ $info =~ ^[[:space:]]*([^[:space:]]+)[[:space:]]+(.+)$ && ${BASH_REMATCH[1]} != Z* ]] || return 1
    printf '%s\n' "${BASH_REMATCH[2]}"
}

service_pid() {
    local file="$runtime/$1.pid" pid created
    [[ -f $file ]] || return 1
    { IFS= read -r pid && IFS= read -r created; } < "$file" || return 1
    [[ $pid =~ ^[1-9][0-9]*$ && -n $created && $(process_start "$pid") == "$created" ]] || return 1
    printf '%s\n' "$pid"
}

cleanup() {
    local result=$? service expected
    if ((result != 0)); then
        if [[ -n $starting_since && $(process_start "$starting_pid") == "$starting_since" ]]; then
            kill -TERM "$starting_pid" 2>/dev/null || true
        fi
        for service in worker web; do
            if [[ $service == worker ]]; then expected=$started_worker; else expected=$started_web; fi
            if [[ -n $expected && $(service_pid "$service") == "$expected" ]]; then
                kill -TERM "$expected" 2>/dev/null || true
            fi
        done
    fi
    if [[ -n $temporary_pid ]]; then rm -f -- "$temporary_pid"; fi
}

launch() {
    local service=$1
    shift
    temporary_pid=$(mktemp "$runtime/$service.pid.XXXXXX")
    PYTHONUNBUFFERED=1 nohup "$cli" "$@" </dev/null >>"$runtime/$service.log" 2>&1 9>&- &
    starting_pid=$!
    starting_since=$(process_start "$starting_pid") || die "$service 启动失败。查看 $runtime/$service.log"
    printf '%s\n%s\n' "$starting_pid" "$starting_since" > "$temporary_pid"
    mv -f -- "$temporary_pid" "$runtime/$service.pid"
    temporary_pid=''
    if [[ $service == worker ]]; then started_worker=$starting_pid; else started_web=$starting_pid; fi
    starting_since=''
}

web_status() {
    curl --noproxy '*' --max-time 1 --silent --output /dev/null --write-out '%{http_code}' \
        --header "Host: $health_host" "$health_url"
}

start_services() {
    local bind=${SENTINEL_WEB_BIND:-127.0.0.1:8000} host port attempt log_offset
    host=${bind%:*}
    port=${bind##*:}
    [[ $bind == *:* && $host =~ ^[a-zA-Z0-9.-]+$ && $port =~ ^[1-9][0-9]{0,4}$ ]] && ((port <= 65535)) \
        || die 'SENTINEL_WEB_BIND 应为 IPv4 地址或主机名加端口，例如 127.0.0.1:8000。'
    if [[ $host == 0.0.0.0 ]]; then host=127.0.0.1; fi
    health_url="http://$host:$port/admin/login/"
    health_host=$host
    local candidate
    local -a allowed_hosts
    IFS=, read -ra allowed_hosts <<< "${SENTINEL_ALLOWED_HOSTS:-$host}"
    for candidate in "${allowed_hosts[@]}"; do
        candidate=${candidate//[[:blank:]]/}
        [[ -n $candidate ]] || continue
        if [[ $candidate != '*' ]]; then health_host=${candidate#.}; fi
        break
    done

    local database=${SENTINEL_DB_PATH:-db.sqlite3}
    if [[ $database == '~/'* ]]; then database="$HOME/${database:2}"; fi
    [[ -f $database ]] || die '找不到已初始化的 SQLite 文件。请在原运行目录启动并检查 SENTINEL_DB_PATH。'
    command -v curl >/dev/null || die '请安装 curl。'
    "$cli" check
    "$cli" migrate --check || die '数据库迁移检查未通过。请核对已初始化实例的数据库和版本。'

    if ! service_pid web >/dev/null; then
        if web_status >/dev/null; then die "$bind 已有 HTTP 服务在运行。"; fi
        launch web runserver "$bind" --noreload --insecure
    fi
    for ((attempt=0; attempt<60; attempt++)); do
        service_pid web >/dev/null || die "Web 启动失败。查看 $runtime/web.log"
        if [[ $(web_status) == 200 ]]; then break; fi
        sleep 0.25
    done
    ((attempt < 60)) || die "Web 未通过健康检查。查看 $runtime/web.log"

    if ! service_pid worker >/dev/null; then
        touch "$runtime/worker.log"
        log_offset=$(wc -c < "$runtime/worker.log")
        launch worker monitor_worker
        for ((attempt=0; attempt<60; attempt++)); do
            service_pid worker >/dev/null || die "Worker 启动失败。查看 $runtime/worker.log"
            if tail -c "+$((log_offset + 1))" "$runtime/worker.log" | grep -F 'Release Sentinel worker started.' >/dev/null; then
                break
            fi
            sleep 0.25
        done
        ((attempt < 60)) || die "Worker 未确认启动。查看 $runtime/worker.log"
    fi
    log INFO "Web ${health_url}，Worker PID $(service_pid worker)。日志位于 $runtime/。"
}

stop_service() {
    local service=$1 pid attempt
    if pid=$(service_pid "$service"); then
        kill -TERM "$pid"
        for ((attempt=0; attempt<120; attempt++)); do
            service_pid "$service" >/dev/null || break
            sleep 0.25
        done
        ((attempt < 120)) || die "$service 仍在退出，请稍后检查状态。"
        log INFO "$service 已停止。"
    fi
    rm -f -- "$runtime/$service.pid"
}

show_status() {
    local service pid result=0
    for service in web worker; do
        if pid=$(service_pid "$service"); then
            log INFO "$service 正在运行（PID ${pid}）。"
        else
            log INFO "$service 已停止。"
            result=1
        fi
    done
    return "$result"
}

main() {
    local action=${1:-start}
    if (($# > 1)) || [[ $action != start && $action != stop && $action != status ]]; then
        printf '用法：bash %s [start|stop|status]\n' "$0" >&2
        exit 2
    fi
    command -v flock >/dev/null || die '请安装 flock（Linux 的 util-linux）。'
    mkdir -p -- "$runtime"
    exec 9>"$runtime/control.lock"
    flock -n 9 || die '已有启动脚本正在操作 Web 或 Worker。'
    case $action in
        start)
            set +x
            if [[ -f .env ]]; then
                set -a
                # shellcheck disable=SC1091
                source ./.env
                set +a
            fi
            if [[ -x .venv/bin/release-sentinel ]]; then
                cli=$PWD/.venv/bin/release-sentinel
            else
                cli=$(type -P release-sentinel) || die '找不到 release-sentinel，请先激活安装它的虚拟环境。'
            fi
            start_services
            ;;
        stop) stop_service worker; stop_service web ;;
        status) show_status ;;
    esac
}

trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
main "$@"

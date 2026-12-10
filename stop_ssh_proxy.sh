#!/usr/bin/env bash
# Stop your background SSH SOCKS proxy. Usage: ./stop_ssh_proxy.sh [port]
set -euo pipefail

port="${1:-1080}"
if (( $# > 1 )) || [[ ! "$port" =~ ^[0-9]{1,5}$ ]] || (( 10#$port < 1 || 10#$port > 65535 )); then
    echo "Usage: $0 [port: 1-65535]" >&2
    exit 2
fi
port=$((10#$port))

if ! command -v lsof >/dev/null 2>&1; then
    echo "lsof is required. Install it and run this script again." >&2
    exit 1
fi

stopped=0
while IFS= read -r pid; do
    [[ -n "$pid" ]] || continue
    process="$(ps -p "$pid" -o comm= 2>/dev/null || true)"
    if [[ "$process" == "ssh" ]]; then
        kill -TERM "$pid"
        echo "Sent stop signal to SSH proxy PID $pid on port $port."
        stopped=1
    else
        echo "Leaving PID $pid ($process) on port $port: not an SSH client."
    fi
done < <(lsof -nP -a -u "$(id -u)" -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null | sort -u || true)

if (( stopped == 0 )); then
    echo "No SSH proxy owned by you found on port $port."
fi

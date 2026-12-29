#!/bin/sh
# Drop forwarded traffic to Docker-published ports from outside the LAN.
# Docker published ports bypass the INPUT chain; DOCKER-USER is the supported
# hook. Off-LAN access is via NetBird -> Caddy (loopback) or netbird-forward@
# (LAN IP), which do not traverse this chain as non-LAN.
# Ports come from /opt/stacks/host/ports.txt (<port> or <port>/udp).
set -eu

CHAIN="DOCKER-USER"
LAN="192.168.1.0/24"
PORTS_FILE=/opt/stacks/host/ports.txt
FALLBACK_PORTS="3000 3100 3333 4533 5055 5275 6767 7878 8080 8081 8082 8090 8096 8989 9120 9696"
if [ -r "$PORTS_FILE" ]; then
    PORTS="$(awk '!/^[[:space:]]*#/ && $2=="docker" {print $1}' "$PORTS_FILE" | tr '\n' ' ')"
else
    echo "warning: $PORTS_FILE unreadable, using fallback list" >&2
    PORTS="$FALLBACK_PORTS"
fi
[ -n "$PORTS" ] || PORTS="$FALLBACK_PORTS"
IPT="/usr/sbin/iptables"

parse_spec() {
    case "$1" in
        */*) SPEC_PORT="${1%/*}"; SPEC_PROTO="${1#*/}" ;;
        *)   SPEC_PORT="$1";      SPEC_PROTO="tcp" ;;
    esac
}

add_rule() {
    for spec in $PORTS; do
        parse_spec "$spec"
        "$IPT" -C "$CHAIN" -p "$SPEC_PROTO" --dport "$SPEC_PORT" ! -s "$LAN" -j DROP 2>/dev/null || \
            "$IPT" -I "$CHAIN" 1 -p "$SPEC_PROTO" --dport "$SPEC_PORT" ! -s "$LAN" -j DROP
    done
}

# Remove DROP rules for ports no longer in PORTS, so retiring a service
# actually closes its hole instead of leaving a stale rule behind.
prune_rule() {
    "$IPT" -S "$CHAIN" 2>/dev/null | while read -r rule; do
        case "$rule" in
            *"-A $CHAIN"*"--dport "*"-j DROP"*) ;;
            *) continue ;;
        esac
        case "$rule" in
            *"! -s $LAN"*"-p tcp"*"-j DROP") rproto="tcp" ;;
            *"! -s $LAN"*"-p udp"*"-j DROP") rproto="udp" ;;
            *) continue ;;
        esac
        rport=$(printf '%s' "$rule" | sed -n 's/.*--dport \([0-9][0-9]*\).*/\1/p')
        [ -n "$rport" ] || continue
        keep=0
        for spec in $PORTS; do
            parse_spec "$spec"
            if [ "$SPEC_PORT" = "$rport" ] && [ "$SPEC_PROTO" = "$rproto" ]; then
                keep=1; break
            fi
        done
        [ "$keep" = 1 ] && continue
        "$IPT" -D "$CHAIN" $(printf '%s' "$rule" | sed "s/^-A $CHAIN //") && \
            echo "pruned stale rule for port $rport/$rproto"
    done
}

del_rule() {
    for spec in $PORTS; do
        parse_spec "$spec"
        "$IPT" -D "$CHAIN" -p "$SPEC_PROTO" --dport "$SPEC_PORT" ! -s "$LAN" -j DROP 2>/dev/null || true
    done
}

case "${1:-}" in
    start) prune_rule; add_rule ;;
    stop)  del_rule ;;
    *) echo "usage: $0 {start|stop}" >&2; exit 2 ;;
esac

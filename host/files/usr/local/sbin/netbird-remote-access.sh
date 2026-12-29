#!/bin/sh
# Sync netbird-forward@<port> (TCP) and netbird-forward-udp@<port> (UDP) instances.
# Only ports listed in BOTH /opt/stacks/host/ports.txt and /opt/stacks/host/netbird-direct.txt
# are forwarded on the NetBird IP; everything else is reached over NetBird only via
# https://<service>.homelees.party (Caddy + Authelia), so SSO can't be bypassed.
# Bare port numbers default to TCP; suffix /udp for UDP (e.g. 24454/udp).
set -eu
PORTS_FILE=/opt/stacks/host/ports.txt
DIRECT_FILE=/opt/stacks/host/netbird-direct.txt

norm() {
    awk '!/^[[:space:]]*#/ && NF { s=$1; if (s !~ /\//) s=s"/tcp"; print s }' "$1" | sort -u
}

all=$(norm "$PORTS_FILE")
allowed=$( [ -r "$DIRECT_FILE" ] && norm "$DIRECT_FILE" || true)
want=$(for s in $all; do echo "$allowed" | grep -qx "$s" && echo "$s"; done; true)

want_tcp=$(echo "$want" | awk -F/ '$2=="tcp" {print $1}' | sort -n)
want_udp=$(echo "$want" | awk -F/ '$2=="udp" {print $1}' | sort -n)

have_tcp=$(systemctl list-units --all --plain --no-legend 'netbird-forward@*.service' | sed -n 's/^netbird-forward@\([0-9]*\)\.service.*/\1/p' | sort -n)
have_udp=$(systemctl list-units --all --plain --no-legend 'netbird-forward-udp@*.service' | sed -n 's/^netbird-forward-udp@\([0-9]*\)\.service.*/\1/p' | sort -n)

for p in $want_tcp; do systemctl enable --now "netbird-forward@$p.service" >/dev/null 2>&1; done
for p in $have_tcp; do echo "$want_tcp" | grep -qx "$p" || { systemctl disable --now "netbird-forward@$p.service" >/dev/null 2>&1; systemctl reset-failed "netbird-forward@$p.service" 2>/dev/null || true; echo "removed $p/tcp"; }; done

for p in $want_udp; do systemctl enable --now "netbird-forward-udp@$p.service" >/dev/null 2>&1; done
for p in $have_udp; do echo "$want_udp" | grep -qx "$p" || { systemctl disable --now "netbird-forward-udp@$p.service" >/dev/null 2>&1; systemctl reset-failed "netbird-forward-udp@$p.service" 2>/dev/null || true; echo "removed $p/udp"; }; done

systemctl enable netbird-forward.target >/dev/null 2>&1
NB=$(ip -4 -o addr show wt0 2>/dev/null | awk '{print $4}' | cut -d/ -f1)
want_fmt=$(echo "$want" | tr '\n' ' ' | sed 's/ $//')
echo "NetBird IP: ${NB:-<none>}  direct ports: ${want_fmt:-none} (use https://*.homelees.party)"

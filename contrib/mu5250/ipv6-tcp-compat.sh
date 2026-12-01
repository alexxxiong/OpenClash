#!/bin/sh
# Keep IPv6 TCP policy in the existing TUN core without firmware conntrack/IPA.
set -eu
base=${MU_OC_BASE:-/data/openclash}
raw=MU_OC6_RAW
mangle=MU_OC6_TCP
nat=MU_OC6_NAT
forward=MU_OC6_FWD
mkdir -p "$base/run"
exec 9>"$base/run/ipv6-tcp.lock"
flock -x 9
ipt() { ip6tables -w 5 "$@"; }

stop_compat() {
    [ -f "$base/run/ipv6-tcp.owned" ] || return 0
    installed_iface=$(cat "$base/run/ipv6-tcp.interface") || return 1
    failed=0
    for spec in "raw PREROUTING $raw $installed_iface" "raw PREROUTING $raw mu-oc-tun" \
                "mangle PREROUTING $mangle $installed_iface" "nat PREROUTING $nat $installed_iface"; do
        set -- $spec
        while ipt -t "$1" -C "$2" -i "$4" -j "$3" >/dev/null 2>&1; do
            ipt -t "$1" -D "$2" -i "$4" -j "$3" || { failed=1; break; }
        done
    done
    while ipt -t filter -C FORWARD -j "$forward" >/dev/null 2>&1; do
        ipt -t filter -D FORWARD -j "$forward" || { failed=1; break; }
    done
    [ "$failed" = 0 ] || return 1
    for spec in "raw $raw" "mangle $mangle" "nat $nat" "filter $forward"; do
        set -- $spec
        if ipt -t "$1" -L "$2" -n >/dev/null 2>&1; then
            ipt -t "$1" -F "$2" && ipt -t "$1" -X "$2" || failed=1
        fi
    done
    [ "$failed" = 0 ] || return 1
    rm -f "$base/run/ipv6-tcp.owned" "$base/run/ipv6-tcp.interface"
}

case "${1:-}" in
    stop) stop_compat; exit 0 ;;
    status) if [ -f "$base/run/ipv6-tcp.owned" ]; then echo on; else echo off; fi; exit 0 ;;
    start) ;;
    *) exit 64 ;;
esac

if [ "$(cat "$base/run/rules.scope" 2>/dev/null || true)" != all ] ||
   [ "$(cat "$base/run/rules.engine" 2>/dev/null || true)" != tun ]; then
    stop_compat
    exit 0
fi
[ -f "$base/run/rules.owned" ] || exit 73
iface=$(cat "$base/run/rules.interface")
test -d "/sys/class/net/$iface"
test -d /sys/class/net/mu-oc-tun
addresses=$(ip -o -6 addr show) || exit 73
routes=$(ip -6 route show table 7250) || exit 73
printf '%s\n' "$routes" | awk '$1=="default" && $2=="dev" && $3=="mu-oc-tun" {ok=1} END {exit ok ? 0 : 1}' || exit 73
policies=$(ip -6 rule show) || exit 73
printf '%s\n' "$policies" | awk '$1=="17250:" && $2=="from" && $3=="all" && $4=="fwmark" && ($5=="0x7250" || $5=="0x7250/0xffffffff") && $6=="lookup" && $7=="7250" && NF==7 {ok=1} END {exit ok ? 0 : 1}' || exit 73
if [ ! -f "$base/run/ipv6-tcp.owned" ]; then
    for spec in "raw $raw" "mangle $mangle" "nat $nat" "filter $forward"; do
        set -- $spec
        if ipt -t "$1" -L "$2" -n >/dev/null 2>&1; then
            echo 'Reserved IPv6 compatibility chain is already occupied' >&2
            exit 73
        fi
    done
fi
stop_compat
printf '%s\n' "$iface" > "$base/run/ipv6-tcp.interface"
: > "$base/run/ipv6-tcp.owned"
trap 'stop_compat' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
ipt -t raw -N "$raw"
ipt -t mangle -N "$mangle"
ipt -t nat -N "$nat"
ipt -t filter -N "$forward"
for spec in "raw $raw" "mangle $mangle"; do
    set -- $spec
    # Keep DNS, all router management, ULA/home routes, ND and multicast intact.
    ipt -t "$1" -A "$2" -p tcp --dport 53 -j RETURN
    for cidr in ::/128 ::1/128 fc00::/7 fe80::/10 ff00::/8; do
        ipt -t "$1" -A "$2" -d "$cidr" -j RETURN
    done
    for address in $(printf '%s\n' "$addresses" | awk '{print $4}'); do
        ipt -t "$1" -A "$2" -d "${address%/*}/128" -j RETURN
    done
done
ipt -t raw -A "$raw" -p tcp -j CT --notrack
ipt -t mangle -A "$mangle" -p tcp -j MARK --set-xmark 0x7250/0xffffffff
ipt -t mangle -A "$mangle" -p tcp -j ACCEPT
ipt -t nat -A "$nat" -p tcp -m mark --mark 0x7250/0xffffffff -j ACCEPT
ipt -t filter -A "$forward" -i "$iface" -o mu-oc-tun -p tcp -m mark --mark 0x7250/0xffffffff -m conntrack --ctstate UNTRACKED -j ACCEPT
ipt -t filter -A "$forward" -i mu-oc-tun -o "$iface" -p tcp -m conntrack --ctstate UNTRACKED -j ACCEPT
# Finish building all chains before attaching. Only app-owned interfaces are used.
ipt -t filter -I FORWARD 1 -j "$forward"
ipt -t nat -I PREROUTING 1 -i "$iface" -j "$nat"
ipt -t mangle -I PREROUTING 1 -i "$iface" -j "$mangle"
ipt -t raw -I PREROUTING 1 -i mu-oc-tun -j "$raw"
ipt -t raw -I PREROUTING 1 -i "$iface" -j "$raw"
trap - EXIT HUP INT TERM
echo 'IPv6 TCP TUN compatibility enabled; core policy unchanged'

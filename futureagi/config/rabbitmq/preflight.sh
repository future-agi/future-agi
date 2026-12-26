#!/bin/sh
# Read-only admission, BEFORE the image entrypoint can chown or start Erlang.
# This is a single-node format/identity gate, not a backup or integrity check.
set -eu
refuse() {
    printf '%s\n' "RabbitMQ preflight refused: $1" \
        'Do not delete/rename data or forge feature flags. Follow config/rabbitmq/UPGRADE.txt: 3.13 -> 4.2 (all stable flags + Khepri) -> 4.3, or blue-green migration.' >&2
    exit 78
}
data=${1:-/var/lib/rabbitmq}
node=${2-}
case "$node" in rabbit@*) host=${node#rabbit@} ;; *) refuse 'invalid node identity' ;; esac
case "$host" in ''|*[!a-zA-Z0-9_-]*) refuse 'expected a stable short hostname' ;; esac
[ -d "$data" ] && [ ! -L "$data" ] || refuse 'data root is missing or a symlink'
# Unknown root content must not be mistaken for a fresh install.
for path in "$data"/* "$data"/.[!.]* "$data"/..?*; do
    [ -e "$path" ] || [ -L "$path" ] || continue
    [ ! -L "$path" ] || refuse 'symlink in data root'
    case "${path##*/}" in
        .erlang.cookie|.wget-hsts) [ -f "$path" ] || refuse 'invalid cookie/image metadata file' ;;
        mnesia) [ -d "$path" ] || refuse 'invalid database directory' ;;
        *) refuse 'unrecognized data root content' ;;
    esac
done
mnesia=$data/mnesia
[ -d "$mnesia" ] || exit 0
populated=false
for path in "$mnesia"/* "$mnesia"/.[!.]* "$mnesia"/..?*; do
    [ -e "$path" ] || [ -L "$path" ] || continue
    populated=true
    [ ! -L "$path" ] || refuse 'symlink in database directory'
    case "${path##*/}" in
        "$node"|"$node-plugins-expand") [ -d "$path" ] || refuse 'invalid node directory' ;;
        "$node-feature_flags"|"$node.pid") [ -f "$path" ] || refuse 'invalid node metadata' ;;
        *) refuse 'stored node differs from RABBITMQ_HOSTNAME, or unknown database content' ;;
    esac
done
[ "$populated" = true ] || exit 0
flags=$mnesia/$node-feature_flags
[ -f "$flags" ] && [ -r "$flags" ] || refuse 'missing readable on-disk feature flags (not a fresh volume)'
[ "$(wc -c < "$flags")" -le 16384 ] || refuse 'oversized feature flags'
# Parse only the flat Erlang atom list RabbitMQ writes; never evaluate data.
# Version atoms + Khepri distinguish a completed 4.2 transition from 3.x,
# including 3.13 experimental Khepri (which cannot be upgraded in place).
awk '
    { text = text $0 }
    END {
        gsub(/[ \t\r\n]/, "", text)
        if (text !~ /^\[.*\]\.$/) exit 1
        sub(/^\[/, "", text); sub(/\]\.$/, "", text)
        n = split(text, atoms, ",")
        for (i = 1; i <= n; i++) {
            atom = atoms[i]
            if (atom !~ /^[a-z][a-z0-9_]*$/ && atom !~ /^\047[a-z][a-z0-9_.]*\047$/) exit 1
            gsub(/\047/, "", atom)
            if (seen[atom]++) exit 1
            if (atom ~ /^rabbitmq_[0-9]/ && atom !~ /^rabbitmq_4\.[0123]\.0$/) exit 1
        }
        if (!seen["khepri_db"] || !seen["rabbitmq_4.0.0"] || !seen["rabbitmq_4.1.0"] || !seen["rabbitmq_4.2.0"]) exit 1
    }
' "$flags" || refuse 'unmigrated/unknown database: requires 4.2 feature flags and Khepri'
[ -d "$mnesia/$node/coordination/$node" ] || refuse 'missing Khepri coordination database'
[ ! -e "$mnesia/$node/schema.DAT" ] || refuse 'legacy Mnesia schema still present'
exit 0

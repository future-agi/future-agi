#!/usr/bin/env bash
source /srv/fleet/work/w1/proof/ome18-0108/adversarial/common.sh
set -euo pipefail
work=$(mktemp -d /tmp/o18-adv-isolation.XXXXXX)
trap 'rm -r "$work"' EXIT
db=o18_v_isolation
drop "$db"
clone "$db" o18_v_oldseed
status_fk "$db"
run mkfifo "$work/first.in"
exec 3<> "$work/first.in"
first=(docker exec -i -e PGAPPNAME=synthetic_0108_rc "$container" psql -U test_user -v ON_ERROR_STOP=1 -X -d "$db" -f -)
trace "${first[@]}"; printf '< %q > %q 2>&1 &\n' "$work/first.in" "$work/first.out"
"${first[@]}" < "$work/first.in" > "$work/first.out" 2>&1 &
pid1=$!
trace sed '/^COMMIT;$/d' "$remedy"; printf '> %q\n' "$work/first.in"
sed '/^COMMIT;$/d' "$remedy" >&3
qoid="SELECT oid first_replacement_oid FROM pg_constraint WHERE conrelid='public.$app'::regclass AND contype='f';"
printf '+ send %s to first session\n' "$qoid"
printf '%s\n' "$qoid" >&3
poll() {
    local appname=$1 granted=$2 result
    q="SELECT count(*) FROM pg_stat_activity a JOIN pg_locks l USING(pid) WHERE a.datname=current_database() AND a.application_name='$appname' AND l.relation='public.$app'::regclass AND l.mode='AccessExclusiveLock' AND l.granted=$granted"
    trace "${pg_cmd[@]}" -d "$db" -Atc "$q"
    for ((i=0; i<60; i++)); do
        result=$("${pg_cmd[@]}" -d "$db" -Atc "$q")
        if [[ $result == 1 ]]; then printf '%s\n' "$result"; return 0; fi
        sleep 0.05
    done
    printf 'Expected lock not observed; last count=%s\n' "$result"
    return 1
}
poll synthetic_0108_rc true
option='PGOPTIONS=-c default_transaction_isolation=repeatable\ read'
second=(docker exec -i -e PGAPPNAME=synthetic_0108_rr -e "$option" "$container" psql -U test_user -v ON_ERROR_STOP=1 -X -d "$db")
run "${second[@]}" -c 'SHOW default_transaction_isolation'
trace "${second[@]}" -f -; printf '< %q > %q 2>&1 &\n' "$remedy" "$work/second.out"
"${second[@]}" -f - < "$remedy" > "$work/second.out" 2>&1 &
pid2=$!
poll synthetic_0108_rr false
printf '+ send COMMIT and psql quit to first session\n'
printf 'COMMIT;\n\\quit\n' >&3
run_rc 0 wait "$pid1"
rc=0
wait "$pid2" || rc=$?
printf 'repeatable-read waiter exit=%d\n' "$rc"
run cat "$work/first.out" "$work/second.out"
status_fk "$db"

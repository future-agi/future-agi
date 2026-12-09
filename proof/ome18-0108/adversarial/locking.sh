#!/usr/bin/env bash
source /srv/fleet/work/w1/proof/ome18-0108/adversarial/common.sh
set -euo pipefail
work=$(mktemp -d /tmp/o18-adv-locks.XXXXXX)
trap 'rm -r "$work"' EXIT
db=o18_v_lock
shell_pid=
pg_named() {
    local name=$1; shift
    docker exec -i -e "PGAPPNAME=$name" "$container" psql -U test_user -v ON_ERROR_STOP=1 -X -d "$db" "$@"
}
trace_named() {
    local name=$1; shift
    trace docker exec -i -e "PGAPPNAME=$name" "$container" psql -U test_user -v ON_ERROR_STOP=1 -X -d "$db" "$@"
}
start_session() {
    local name=$1 fifo=$2 output=$3
    trace_named "$name" -f -
    printf '< %q > %q 2>&1 &\n' "$fifo" "$output"
    pg_named "$name" -f - < "$fifo" > "$output" 2>&1 &
    shell_pid=$!
}
wait_query() {
    local q=$1 regex=$2 out
    printf 'Polling until %q\n' "$regex"
    trace "${pg_cmd[@]}" -d "$db" -Atc "$q"
    for ((i=0; i<70; i++)); do
        out=$("${pg_cmd[@]}" -d "$db" -Atc "$q")
        if grep -Eq "$regex" <<< "$out"; then
            printf '%s\n' "$out"
            return 0
        fi
        sleep 0.05
    done
    printf 'Observation did not become true. Last result: %s\n' "$out"
    return 1
}
lock_state="SELECT application_name, state, wait_event_type, wait_event, cardinality(pg_blocking_pids(pid)) blockers FROM pg_stat_activity WHERE datname=current_database() AND application_name LIKE 'synthetic_0108_%' ORDER BY 1"
child_lock="SELECT a.application_name, l.mode, l.granted FROM pg_stat_activity a JOIN pg_locks l USING(pid) WHERE a.datname=current_database() AND a.application_name LIKE 'synthetic_0108_%' AND l.relation='public.$app'::regclass ORDER BY 1"

printf '\n=== Simultaneous remedy runs against validated first-body FK ===\n'
clone "$db" o18_v_oldseed
status_fk "$db"
run mkfifo "$work/first.in"
exec 3<> "$work/first.in"
start_session synthetic_0108_1 "$work/first.in" "$work/first.out"
pid1=$shell_pid
trace sed '/^COMMIT;$/d' "$remedy"
printf '> %q [FIFO; pause before COMMIT]\n' "$work/first.in"
sed '/^COMMIT;$/d' "$remedy" >&3
wait_query "$child_lock" 'synthetic_0108_1\|AccessExclusiveLock\|t'
trace_named synthetic_0108_2 -f -
printf '< %q > %q 2>&1 &\n' "$remedy" "$work/second.out"
pg_named synthetic_0108_2 -f - < "$remedy" > "$work/second.out" 2>&1 &
pid2=$!
wait_query "$child_lock" 'synthetic_0108_2\|AccessExclusiveLock\|f'
pg "$db" -c "$lock_state"
printf '+ send COMMIT and psql quit to first session\n'
printf 'COMMIT;\n\\quit\n' >&3
run_rc 0 wait "$pid1"
run_rc 0 wait "$pid2"
run cat "$work/first.out" "$work/second.out"
status_fk "$db"
exec 3>&-

printf '\n=== 5 s lock_timeout: reader holds child table lock ===\n'
drop "$db"
clone "$db" o18_v_oldseed
status_fk "$db"
run mkfifo "$work/holder.in"
exec 4<> "$work/holder.in"
start_session synthetic_0108_holder "$work/holder.in" "$work/holder.out"
holder=$shell_pid
printf '+ send BEGIN; LOCK TABLE public.%s IN ACCESS SHARE MODE;\n' "$app"
printf 'BEGIN;\nLOCK TABLE public.%s IN ACCESS SHARE MODE;\n' "$app" >&4
wait_query "$child_lock" 'synthetic_0108_holder\|AccessShareLock\|t'
run date --utc '+%T.%N'
run_rc 3 apply_remedy "$db"
run date --utc '+%T.%N'
status_fk "$db"
printf '+ send ROLLBACK and psql quit to holding session\n'
printf 'ROLLBACK;\n\\quit\n' >&4
run_rc 0 wait "$holder"
run cat "$work/holder.out"
exec 4>&-
apply_remedy "$db"
status_fk "$db"

printf '\n=== 5 s lock_timeout: referenced organization lock ===\n'
drop "$db"
clone "$db" o18_v_oldseed
status_fk "$db"
run mkfifo "$work/parent.in"
exec 5<> "$work/parent.in"
start_session synthetic_0108_parent "$work/parent.in" "$work/parent.out"
parent=$shell_pid
printf '+ send BEGIN; LOCK TABLE public.accounts_organization IN ACCESS EXCLUSIVE MODE;\n'
printf 'BEGIN;\nLOCK TABLE public.accounts_organization IN ACCESS EXCLUSIVE MODE;\n' >&5
wait_query "${child_lock/public.$app/public.accounts_organization}" 'synthetic_0108_parent\|AccessExclusiveLock\|t'
run date --utc '+%T.%N'
run_rc 3 apply_remedy "$db"
run date --utc '+%T.%N'
status_fk "$db"
printf '+ send ROLLBACK and psql quit to holding session\n'
printf 'ROLLBACK;\n\\quit\n' >&5
run_rc 0 wait "$parent"
run cat "$work/parent.out"
exec 5>&-
apply_remedy "$db"
status_fk "$db"

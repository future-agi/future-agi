#!/bin/bash

set -e

# Set default values
SERVICE_TYPE=${SERVICE_TYPE:-backend}
ENV_TYPE=${ENV_TYPE:-development}
DJANGO_SETTINGS_MODULE=${DJANGO_SETTINGS_MODULE:-tfc.settings.settings}
ENV_PROJECT_ROOT=${ENV_PROJECT_ROOT:-/app/backend}
# Fast startup mode - skip non-essential checks for faster local dev
FAST_STARTUP=${FAST_STARTUP:-false}

# Hosted application startup is mutation-free by default. Production schema or
# data bootstrap must run as a dedicated one-shot operator job using both
# SERVICE_TYPE=bootstrap and STARTUP_DB_MUTATION_MODE=operator. Development and
# self-hosted compose retain the existing default startup behavior.
# Temporal schedules are not database state: SERVICE_TYPE=temporal-schedules is
# the one-shot job a deploy runs to create or update this release's schedules,
# with database mutations still disabled.
CLOUD_STARTUP=false
case "$ENV_TYPE" in
    "prod"|"production"|"staging"|"PROD"|"PRODUCTION"|"STAGING") CLOUD_STARTUP=true ;;
esac
case "$CLOUD_DEPLOYMENT" in
    "US"|"EU"|"DEV"|"us"|"eu"|"dev") CLOUD_STARTUP=true ;;
esac

STARTUP_DB_MUTATION_MODE=${STARTUP_DB_MUTATION_MODE:-disabled}
case "$STARTUP_DB_MUTATION_MODE" in
    "disabled"|"operator") ;;
    *)
        echo "ERROR: STARTUP_DB_MUTATION_MODE must be exactly 'disabled' or 'operator'"
        exit 64
        ;;
esac

OPERATOR_BOOTSTRAP=false
if [ "$CLOUD_STARTUP" = "true" ] && [ "$SERVICE_TYPE" = "bootstrap" ] && [ "$STARTUP_DB_MUTATION_MODE" = "operator" ]; then
    OPERATOR_BOOTSTRAP=true
fi

if [ "${NO_STARTUP_DB_MUTATIONS+x}" != "x" ]; then
    if [ "$OPERATOR_BOOTSTRAP" = "true" ]; then
        NO_STARTUP_DB_MUTATIONS=false
    elif [ "$CLOUD_STARTUP" = "true" ]; then
        NO_STARTUP_DB_MUTATIONS=true
    else
        NO_STARTUP_DB_MUTATIONS=false
    fi
fi
case "$NO_STARTUP_DB_MUTATIONS" in
    "true"|"false") ;;
    *)
        echo "ERROR: NO_STARTUP_DB_MUTATIONS must be exactly 'true' or 'false'"
        exit 64
        ;;
esac

if [ "$OPERATOR_BOOTSTRAP" = "true" ] && [ "$NO_STARTUP_DB_MUTATIONS" != "false" ]; then
    echo "ERROR: operator bootstrap requires NO_STARTUP_DB_MUTATIONS=false"
    exit 64
fi

if [ "$CLOUD_STARTUP" = "true" ] && [ "$NO_STARTUP_DB_MUTATIONS" = "false" ]; then
    if [ "$OPERATOR_BOOTSTRAP" != "true" ]; then
        echo "ERROR: hosted database mutations require SERVICE_TYPE=bootstrap and STARTUP_DB_MUTATION_MODE=operator"
        exit 64
    fi
fi

if [ "$CLOUD_STARTUP" = "true" ] && [ "$SERVICE_TYPE" = "bootstrap" ] && [ "$OPERATOR_BOOTSTRAP" != "true" ]; then
    echo "ERROR: hosted bootstrap requires STARTUP_DB_MUTATION_MODE=operator"
    exit 64
fi

# Operator bootstrap must execute the complete one-shot path even if an
# inherited workload environment set FAST_STARTUP=true. Ordinary services keep
# their configured FAST_STARTUP value; mutation permission is enforced below as
# a separate boundary.
if [ "$OPERATOR_BOOTSTRAP" = "true" ]; then
    FAST_STARTUP=false
fi
export NO_STARTUP_DB_MUTATIONS
export STARTUP_DB_MUTATION_MODE

# Disable bytecode compilation to speed up imports (optional)
# export PYTHONDONTWRITEBYTECODE=1

# Configurable settings
# Granian settings
# Default to 1 worker for development, scale up via GRANIAN_WORKERS for production
GRANIAN_WORKERS=${GRANIAN_WORKERS:-1}
# Enable/disable gRPC server (useful to disable for local development to save memory)
ENABLE_GRPC=${ENABLE_GRPC:-true}
# Enable/disable HTTP server (useful for running gRPC-only microservice)
ENABLE_HTTP=${ENABLE_HTTP:-true}
GRANIAN_THREADS=${GRANIAN_THREADS:-2}
# Allow disabling file-watch --reload in non-prod environments (e.g., E2E) while
# preserving live reload by default in local development.
GRANIAN_RELOAD=${GRANIAN_RELOAD:-true}
# Default off so crashed/OOM-killed worker processes exit PID 1 cleanly and let
# Docker restart the container; opt in with TEMPORAL_WORKER_RELOAD=true for dev.
TEMPORAL_WORKER_RELOAD=${TEMPORAL_WORKER_RELOAD:-false}
DB_WAIT_TIMEOUT=${DB_WAIT_TIMEOUT:-60}
CELERY_QUEUE=${CELERY_QUEUE:-celery}

# Function to get concurrency settings for a queue
get_queue_concurrency() {
    local queue=$1
    local var_name=""
    local default_value=""

    case "$queue" in
        "tasks_xl")
            var_name="CELERY_TASKS_XL_CONCURRENCY"
            default_value="8"
            ;;
        "tasks_l")
            var_name="CELERY_TASKS_L_CONCURRENCY"
            default_value="8"
            ;;
        "tasks_s")
            var_name="CELERY_TASKS_S_CONCURRENCY"
            default_value="16"
            ;;
        "trace_ingestion")
            var_name="CELERY_TRACE_INGESTION_CONCURRENCY"
            default_value="16"
            ;;
        "agent_compass")
            var_name="CELERY_AGENT_COMPASS_CONCURRENCY"
            default_value="8"
            ;;
        *) # Default (includes 'celery' queue)
            var_name="CELERY_DEFAULT_CONCURRENCY"
            default_value="16"
            ;;
    esac

    # Use environment variable if set, otherwise use default
    echo "${!var_name:-$default_value}"
}

# Function to get max tasks for a queue
get_queue_max_tasks() {
    local queue=$1
    local var_name=""
    local default_value=""

    case "$queue" in
        "tasks_xl")
            var_name="CELERY_TASKS_XL_MAX_TASKS"
            default_value="100"
            ;;
        "tasks_l")
            var_name="CELERY_TASKS_L_MAX_TASKS"
            default_value="100"
            ;;
        "tasks_s")
            var_name="CELERY_TASKS_S_MAX_TASKS"
            default_value="1000"
            ;;
        "trace_ingestion")
            var_name="CELERY_TRACE_INGESTION_MAX_TASKS"
            default_value="1000"
            ;;
        "agent_compass")
            var_name="CELERY_AGENT_COMPASS_MAX_TASKS"
            default_value="100"
            ;;
        *) # Default (includes 'celery' queue)
            var_name="CELERY_DEFAULT_MAX_TASKS"
            default_value="1000"
            ;;
    esac

    # Use environment variable if set, otherwise use default
    echo "${!var_name:-$default_value}"
}

# Legacy single queue support - set defaults for backwards compatibility
C_CONCURRENCY=$(get_queue_concurrency "$CELERY_QUEUE")
C_MAX_TASKS=$(get_queue_max_tasks "$CELERY_QUEUE")
WORKER_CONCURRENCY=${WORKER_CONCURRENCY:-$C_CONCURRENCY}
MAX_TASKS_PER_CHILD=${MAX_TASKS_PER_CHILD:-$C_MAX_TASKS}

# Array to store background process PIDs
declare -a WORKER_PIDS=()

# Export environment variables
export DJANGO_SETTINGS_MODULE
export ENV_PROJECT_ROOT

# Change to the backend directory
cd /app/backend

# Dispatch before ordinary startup: this job must never check the database or
# register schedules, even when REGISTER_TEMPORAL_SCHEDULES is inherited.
if [ "$SERVICE_TYPE" = "temporal-search-attributes" ]; then
    if [ "$#" -ne 0 ]; then
        echo "ERROR: temporal-search-attributes does not accept arguments" >&2
        exit 64
    fi
    python - "${TEMPORAL_HOST:-localhost:7233}" <<'PY'
import sys

from tfc.management.commands.bootstrap_install import endpoint, wait_tcp

wait_tcp("Temporal", *endpoint(sys.argv[1], 7233), timeout=60, log=print)
PY
    exec python manage.py register_eval_task_search_attributes
fi

# Create logs directory if it doesn't exist
mkdir -p logs media static

# Signal handling for graceful shutdown
trap 'echo "Received shutdown signal, exiting gracefully..."; exit 0' TERM INT

# Reduce failed database check output to one short line with credentials
# removed: whole connection URIs, every password value (password=, passwd=,
# pwd=, PGPASSWORD=, DSN pairs, 'password': '...') and user:secret@host.
# Quoted values may contain escaped quotes; an unquoted or unterminated value
# is redacted to the end of the line.
db_error_summary() {
    local output=$1
    local line
    # Prefer the final exception or FATAL line; libpq often ends with a hint.
    line=$(printf '%s\n' "$output" \
        | LC_ALL=C sed -n -E '/^[A-Za-z_][A-Za-z0-9_.]*(Error|Exception|ImproperlyConfigured)|FATAL/p' \
        | LC_ALL=C tail -n 1)
    if [ -z "$line" ]; then
        line=$(printf '%s\n' "$output" | LC_ALL=C sed -E '/^[[:space:]]*$/d' | LC_ALL=C tail -n 1)
    fi
    # Order matters: the user:secret@ rule runs last so it cannot consume a
    # password key before the password rule sees it.
    line=$(printf '%s\n' "$line" | LC_ALL=C sed -E \
        -e 's#[A-Za-z][A-Za-z0-9+.-]*://[^[:space:]]*#***#g' \
        -e "s#(([Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd]|[Pp][Aa][Ss][Ss][Ww][Dd]|[Pp][Ww][Dd])['\"]?[[:space:]]*[=:][[:space:]]*)('([^'\\\\]|\\\\.)*('|\\\\?\$)|\"([^\"\\\\]|\\\\.)*(\"|\\\\?\$)|[^'\"[:space:]].*)#\1***#g" \
        -e 's#[^[:space:]"/@]+:[^[:space:]"@]*@#***@#g')
    if [ -z "$line" ]; then
        line="no output"
    fi
    printf '%s\n' "${line:0:300}"
}

# Function to wait for database with retry logic
wait_for_db() {
    echo "Waiting for database connection..."
    local timeout=$DB_WAIT_TIMEOUT
    local count=0
    local db_output
    local db_error="no output"

    while [ $count -lt $timeout ]; do
        if db_output=$(python manage.py check --database default 2>&1); then
            echo "Database is ready!"
            return 0
        fi
        db_error=$(db_error_summary "$db_output")
        printf 'Database not ready, waiting... (%ss/%ss): %s\n' "$count" "$timeout" "$db_error"
        sleep 2
        count=$((count + 2))
    done

    echo "ERROR: Database connection timeout after ${timeout}s"
    printf 'Last database error: %s\n' "$db_error"
    exit 1
}

# Function to run migrations with error handling
run_migrations() {
    echo "Running database migrations..."
    local migrate_db_args=()
    if [ -n "${PG_DIRECT_HOST:-}" ]; then
        migrate_db_args=(--database=default_direct)
    fi
    if ! python manage.py migrate --noinput "${migrate_db_args[@]}"; then
        echo "ERROR: Database migrations failed"
        exit 1
    fi
    echo "Migrations completed successfully"
    # Releases the launch waitlist when this deploy turned its env switch off.
    if ! python manage.py waitlist_reconcile; then
        if [ "$SERVICE_TYPE" = "bootstrap" ]; then
            echo "ERROR: Waitlist reconcile failed; bootstrap is incomplete"
            exit 1
        fi
        echo "WARNING: Waitlist reconcile failed (non-fatal), continuing startup..."
    fi
}

# Function to create cache table if it doesn't exist
create_cache_table() {
    echo "Creating cache table if it doesn't exist..."
    if ! python manage.py createcachetable --database default; then
        echo "WARNING: Cache table creation failed, but continuing..."
    else
        echo "Cache table created/verified successfully"
    fi
}

# Function to collect static files with error handling
collect_static() {
    local marker="${STATIC_COLLECTED_MARKER:-/etc/futureagi/static-collected}"
    local static_dir="${STATIC_ROOT_DIR:-${ENV_PROJECT_ROOT:-/app/backend}/static}"
    if [ -f "$marker" ] && [ -d "$static_dir" ] && [ -n "$(ls -A "$static_dir" 2>/dev/null)" ]; then
        echo "Static files already collected ($marker); skipping collectstatic"
        return 0
    fi
    echo "Collecting static files..."
    if ! python manage.py collectstatic --noinput --clear; then
        echo "WARNING: Static file collection failed, continuing..."
    else
        echo "Static files collected successfully"
    fi
}

# Function to validate Django settings
validate_django() {
    echo "Validating Django configuration..."
    if ! python manage.py check --deploy 2>/dev/null; then
        echo "WARNING: Django deployment checks failed, but continuing..."
        python manage.py check
    fi
    echo "Django configuration validated"
}

# Function to print service info
print_service_info() {
    echo "============================================"
    echo "FutureAGI Backend Service Starting"
    echo "Service Type: $SERVICE_TYPE"
    echo "Environment: $ENV_TYPE"
    echo "Django Settings: $DJANGO_SETTINGS_MODULE"
    echo "Project Root: $ENV_PROJECT_ROOT"
    if [ "$SERVICE_TYPE" = "worker" ]; then
        echo "Celery Queue(s): $CELERY_QUEUE"
        # Count number of queues
        IFS=',' read -ra QUEUE_COUNT <<< "$CELERY_QUEUE"
        echo "Number of Workers: ${#QUEUE_COUNT[@]}"
        if [ "${#QUEUE_COUNT[@]}" -eq 1 ]; then
            echo "Worker Concurrency: $WORKER_CONCURRENCY"
            echo "Max Tasks Per Child: $MAX_TASKS_PER_CHILD"
        fi
    elif [ "$SERVICE_TYPE" = "backend" ]; then
        if [ "$ENABLE_HTTP" = "true" ]; then
            echo "HTTP Server: Enabled (Granian ASGI, Port 80)"
            echo "Granian Workers: $GRANIAN_WORKERS"
            echo "Granian Threads: $GRANIAN_THREADS"
        else
            echo "HTTP Server: Disabled (set ENABLE_HTTP=true to enable)"
        fi
        if [ "$ENABLE_GRPC" = "true" ]; then
            echo "gRPC Server: Enabled (Port 50051)"
        else
            echo "gRPC Server: Disabled (set ENABLE_GRPC=true to enable)"
        fi
    fi
    echo "============================================"
}

# Initialize
print_service_info

# Run startup checks for services that need them (skip in FAST_STARTUP mode).
# FAST_STARTUP controls validation latency only. Database mutation permission
# is independently controlled by NO_STARTUP_DB_MUTATIONS.
bootstrap_registered_schedules=false
if [ "$FAST_STARTUP" != "true" ]; then
    case "$SERVICE_TYPE" in
        "backend"|"worker"|"beat"|"grpc")
            wait_for_db
            ;;
    esac

    if [ "$NO_STARTUP_DB_MUTATIONS" = "true" ]; then
        if [ "$SERVICE_TYPE" = "bootstrap" ]; then
            wait_for_db
        fi
        echo "NO_STARTUP_DB_MUTATIONS=true: skipping cache-table, migration, and seed writes"
        if [ "$SERVICE_TYPE" = "backend" ]; then
            collect_static
            case "$ENV_TYPE" in
                "prod"|"production"|"staging"|"PROD"|"PRODUCTION"|"STAGING")
                    validate_django
                    ;;
            esac
        fi
    else
        if [ "$SERVICE_TYPE" = "bootstrap" ]; then
            # Run Postgres wait, cache table, migrations, seeds, optional
            # deployment checks, and optional Temporal schedule registration
            # in one Django process. The one-shot bootstrap container never
            # serves HTTP, so it skips ephemeral collectstatic.
            bootstrap_args=(--wait-timeout "$DB_WAIT_TIMEOUT")
            case "$(printf '%s' "${REGISTER_TEMPORAL_SCHEDULES:-}" | tr '[:upper:]' '[:lower:]')" in
                true|1|yes|y|on|t)
                    bootstrap_args+=(--with-temporal-schedules)
                    bootstrap_registered_schedules=true
                    ;;
            esac
            case "$ENV_TYPE" in
                "prod"|"production"|"staging"|"PROD"|"PRODUCTION"|"STAGING")
                    bootstrap_args+=(--validate-deploy)
                    ;;
            esac
            python manage.py bootstrap_postgres "${bootstrap_args[@]}"
        else
            case "$SERVICE_TYPE" in
                "backend"|"worker")
                    create_cache_table
                    ;;
            esac

            if [ "$SERVICE_TYPE" = "backend" ]; then
                run_migrations
                collect_static
                case "$ENV_TYPE" in
                    "prod"|"production"|"staging"|"PROD"|"PRODUCTION"|"STAGING")
                        validate_django
                        ;;
                esac
            fi
        fi
    fi
else
    echo "FAST_STARTUP mode: skipping DB checks, migrations, and static collection"
fi

# Static collection writes only image/container files. Keep hosted backend/admin
# assets available when mutation-free startup explicitly uses FAST_STARTUP.
if [ "$FAST_STARTUP" = "true" ] && [ "$NO_STARTUP_DB_MUTATIONS" = "true" ] && [ "$SERVICE_TYPE" = "backend" ]; then
    collect_static
fi

should_register_temporal_schedules() {
    # The registrar exists only to register, so no switch may turn it into a
    # job that succeeds without schedules.
    if [ "$SERVICE_TYPE" = "temporal-schedules" ]; then
        return 0
    fi

    if [ "$NO_STARTUP_DB_MUTATIONS" = "true" ]; then
        echo "NO_STARTUP_DB_MUTATIONS=true: skipping Temporal schedule registration"
        return 1
    fi

    if [ "${REGISTER_TEMPORAL_SCHEDULES+x}" = "x" ]; then
        register_temporal_schedules_value=$(printf '%s' "$REGISTER_TEMPORAL_SCHEDULES" | tr '[:upper:]' '[:lower:]')
        case "$register_temporal_schedules_value" in
            true|1|yes|y|on|t)
                return 0
                ;;
            false|0|no|n|off|f)
                return 1
                ;;
            *)
                echo "WARNING: Unrecognized REGISTER_TEMPORAL_SCHEDULES value; registration disabled"
                return 1
                ;;
        esac
    fi

    [ "$SERVICE_TYPE" = "backend" ]
}

if [ "${bootstrap_registered_schedules:-false}" = "true" ]; then
    :
elif should_register_temporal_schedules; then
    if ! python manage.py register_temporal_schedules; then
        if [ "$SERVICE_TYPE" = "bootstrap" ] || [ "$SERVICE_TYPE" = "temporal-schedules" ]; then
            echo "ERROR: Temporal schedule registration failed; $SERVICE_TYPE is incomplete"
            exit 1
        fi
        echo "WARNING: Temporal schedule registration failed (non-fatal), continuing startup..."
    fi
else
    echo "Temporal schedule registration disabled for service type: $SERVICE_TYPE"
fi

# Start the appropriate service based on SERVICE_TYPE
case "$SERVICE_TYPE" in
    "bootstrap")
        echo "One-shot database bootstrap completed successfully"
        exit 0
        ;;

    "temporal-schedules")
        echo "One-shot Temporal schedule registration completed successfully"
        exit 0
        ;;

    "backend")
        echo "Starting backend server..."

        # The runtime signals only this script (PID 1), and bash defers a trap
        # while a foreground child runs, so Granian runs in the background.
        # On TERM Granian finishes in-flight requests but closes idle
        # keep-alive connections and leaves new ones unanswered, so the pod
        # needs a preStop delay to leave the load balancer first. The gRPC
        # server has no TERM handler and exits at once. An HTTP server still
        # draining BACKEND_DRAIN_TIMEOUT_SECONDS (default 40) after TERM, for
        # example a long WebSocket or stream, is stopped with KILL, so the
        # drain ends before the pod's grace period and its SIGKILL. The bound
        # is one deadline for the whole server, whatever the worker count.
        cleanup() {
            echo "Shutting down services..."
            if [ ! -z "$HTTP_PID" ]; then
                echo "Stopping HTTP server (PID: $HTTP_PID)..."
                kill -TERM $HTTP_PID 2>/dev/null || true
            fi
            if [ ! -z "$GRPC_PID" ]; then
                echo "Stopping gRPC server (PID: $GRPC_PID)..."
                kill -TERM $GRPC_PID 2>/dev/null || true
            fi
            if [ ! -z "$HTTP_PID" ]; then
                drain_deadline=$((SECONDS + ${BACKEND_DRAIN_TIMEOUT_SECONDS:-40}))
                while kill -0 $HTTP_PID 2>/dev/null \
                    && [ "$SECONDS" -lt "$drain_deadline" ]; do
                    sleep 0.2
                done
                if kill -0 $HTTP_PID 2>/dev/null; then
                    echo "HTTP server still draining at the deadline, stopping it"
                    kill -KILL $HTTP_PID 2>/dev/null || true
                fi
            fi
            wait $HTTP_PID $GRPC_PID 2>/dev/null || true
            exit 0
        }
        trap cleanup TERM INT

        # Start gRPC server in background if enabled
        if [ "$ENABLE_GRPC" = "true" ]; then
            echo "Starting gRPC server in background..."
            case "$ENV_TYPE" in
                "prod"|"production"|"staging"|"PROD"|"PRODUCTION"|"STAGING")
                    python manage.py grpcrunaioserver &
                    ;;
                *)
                    python manage.py grpcrunaioserver --dev &
                    ;;
            esac

            # Store gRPC PID for cleanup
            GRPC_PID=$!
            echo "gRPC server started with PID: $GRPC_PID"
        else
            echo "gRPC server disabled (ENABLE_GRPC=false)"
        fi

        # Start HTTP server with Granian
        if [ "$ENABLE_HTTP" = "true" ]; then
            use_prod_granian=false
            case "$ENV_TYPE" in
                "prod"|"production"|"staging"|"PROD"|"PRODUCTION"|"STAGING")
                    use_prod_granian=true
                    ;;
            esac
            if [ "$use_prod_granian" = "true" ] || [ "$GRANIAN_RELOAD" = "false" ]; then
                echo "Starting backend with Granian (workers=$GRANIAN_WORKERS, threads=$GRANIAN_THREADS, reload=false)..."
                granian --interface asgi tfc.asgi:application \
                    --workers $GRANIAN_WORKERS \
                    --runtime-threads $GRANIAN_THREADS \
                    --runtime-mode mt \
                    --loop uvloop \
                    --host 0.0.0.0 \
                    --port 80 \
                    --log-level warning \
                    --access-log \
                    --respawn-failed-workers &
            else
                echo "Starting development backend server with Granian..."
                # Use Granian's native --reload with ignore patterns for logs/media/static
                # Note: --reload-ignore-patterns takes regex, not glob
                granian --interface asgi tfc.asgi:application \
                    --workers $GRANIAN_WORKERS \
                    --host 0.0.0.0 \
                    --port 80 \
                    --log-level info \
                    --reload \
                    --respawn-failed-workers \
                    --reload-ignore-dirs "logs" \
                    --reload-ignore-dirs "media" \
                    --reload-ignore-dirs "static" \
                    --reload-ignore-dirs "__pycache__" \
                    --reload-ignore-dirs "minio_data" \
                    --reload-ignore-patterns '^\..*' \
                    --reload-ignore-patterns '.*\.log$' \
                    --reload-ignore-patterns '.*\.pyc$' \
                    --reload-ignore-patterns '.*\.core$' &
            fi
            HTTP_PID=$!
            wait $HTTP_PID
        else
            echo "HTTP server disabled (ENABLE_HTTP=false)"
            # If gRPC is running, wait for it; otherwise nothing to do
            if [ "$ENABLE_GRPC" = "true" ] && [ ! -z "$GRPC_PID" ]; then
                echo "Running in gRPC-only mode, waiting for gRPC server..."
                wait $GRPC_PID
            else
                echo "ERROR: Both ENABLE_HTTP and ENABLE_GRPC are disabled. Nothing to run."
                exit 1
            fi
        fi
        ;;

    "worker")
        echo "Starting Celery worker for queue(s): $CELERY_QUEUE..."

        # Parse comma-separated queue list
        IFS=',' read -ra QUEUE_ARRAY <<< "$CELERY_QUEUE"

        # Signal handler to cleanup all worker processes
        cleanup_workers() {
            echo "Shutting down all Celery workers..."
            for pid in "${WORKER_PIDS[@]}"; do
                if [ ! -z "$pid" ] && kill -0 "$pid" 2>/dev/null; then
                    echo "Stopping worker with PID: $pid"
                    kill -TERM "$pid" 2>/dev/null || true
                fi
            done
            # Wait for all workers to finish
            for pid in "${WORKER_PIDS[@]}"; do
                wait "$pid" 2>/dev/null || true
            done
            exit 0
        }
        trap cleanup_workers TERM INT

        # Start a worker for each queue
        for queue in "${QUEUE_ARRAY[@]}"; do
            # Trim whitespace
            queue=$(echo "$queue" | xargs)

            # Get queue-specific settings
            queue_concurrency=$(get_queue_concurrency "$queue")
            queue_max_tasks=$(get_queue_max_tasks "$queue")

            # Override with environment variables if set
            final_concurrency=${WORKER_CONCURRENCY:-$queue_concurrency}
            final_max_tasks=${MAX_TASKS_PER_CHILD:-$queue_max_tasks}

            echo "Starting worker for queue: $queue (concurrency=$final_concurrency, max_tasks=$final_max_tasks)"

            case "$ENV_TYPE" in
                "prod"|"production"|"staging"|"PROD"|"PRODUCTION"|"STAGING")
                    celery -A tfc worker \
                        -Ofair \
                        -n worker-${queue}@%h \
                        --without-gossip \
                        --without-mingle \
                        --without-heartbeat \
                        --loglevel=info \
                        --concurrency=$final_concurrency \
                        --max-memory-per-child=512000 \
                        -Q "$queue" \
                        --max-tasks-per-child=$final_max_tasks \
                        -P prefork \
                        --without-heartbeat \
                        --without-mingle \
                        --without-gossip \
                        -Ofair \
                        --logfile=logs/celery-worker-${queue}.log &
                    ;;
                *)
                    # Development: use watchfiles (Rust-based, works better in Docker)
                    watchfiles --filter python \
                        "celery -A tfc worker -Ofair -n worker-${queue}@%h --without-gossip --without-mingle --without-heartbeat --loglevel=INFO --concurrency=$final_concurrency -P prefork --max-memory-per-child=2048000 -Q $queue --max-tasks-per-child=$final_max_tasks" \
                        ./tfc ./accounts ./analytics ./model_hub ./sockets ./tracer ./usage ./utils ./simulate ./agent_playground &
                    ;;
            esac

            WORKER_PIDS+=($!)
            echo "Worker started for queue $queue with PID: ${WORKER_PIDS[-1]}"
        done

        echo "All ${#WORKER_PIDS[@]} worker(s) started. PIDs: ${WORKER_PIDS[*]}"

        # Wait for all background workers
        for pid in "${WORKER_PIDS[@]}"; do
            wait "$pid"
        done
        ;;

    "beat")
        echo "Starting Celery beat scheduler..."
        case "$ENV_TYPE" in
            "prod"|"production"|"staging"|"PROD"|"PRODUCTION"|"STAGING")
                echo "Starting production Celery beat scheduler..."
                celery -A tfc beat \
                    --loglevel=info \
                    --pidfile=logs/celerybeat.pid \
                    --schedule=logs/celerybeat-schedule
                ;;
            *)
                echo "Starting development Celery beat scheduler..."
                # Development: use watchfiles (Rust-based, works better in Docker)
                watchfiles --filter python \
                    "celery -A tfc beat --loglevel=INFO --schedule=logs/celerybeat-schedule" \
                    ./tfc ./accounts ./analytics ./model_hub ./sockets ./tracer ./usage ./utils ./simulate ./agent_playground
                ;;
        esac
        ;;

    "flower")
        echo "Starting Flower monitoring interface..."
        case "$ENV_TYPE" in
            "prod"|"production"|"staging"|"PROD"|"PRODUCTION"|"STAGING")
                echo "Starting production Flower monitoring interface..."
                celery -A tfc flower \
                    --port=5555 \
                    --address=0.0.0.0 \
                    --loglevel=info \
                    --persistent=true \
                    --db=logs/flower.db \
                    --max_tasks=10000
                ;;
            *)
                echo "Starting development Flower monitoring interface..."
                # Development: use watchfiles (Rust-based, works better in Docker)
                watchfiles --filter python \
                    "celery -A tfc flower --loglevel=INFO" \
                    ./tfc ./accounts ./analytics ./model_hub ./sockets ./tracer ./usage ./utils ./simulate ./agent_playground
                ;;
        esac
        ;;

    "grpc")
        echo "Starting standalone gRPC server..."
        echo "NOTE: gRPC is now integrated into the 'backend' service by default."
        echo "Use this standalone mode only if you need gRPC without the HTTP server."
        case "$ENV_TYPE" in
            "prod"|"production"|"staging"|"PROD"|"PRODUCTION"|"STAGING")
                python manage.py grpcrunaioserver
                ;;
            *)
                python manage.py grpcrunaioserver --dev
                ;;
        esac
        ;;

    "temporal-worker")
        echo "Starting Temporal worker..."
        TEMPORAL_TASK_QUEUE=${TEMPORAL_TASK_QUEUE:-default}
        TEMPORAL_ALL_QUEUES=${TEMPORAL_ALL_QUEUES:-false}

        # Check for --all-queues mode (for local development)
        ALL_QUEUES_ARG=""
        if [ "$TEMPORAL_ALL_QUEUES" = "true" ] || [ "$TEMPORAL_ALL_QUEUES" = "1" ]; then
            echo "Mode: ALL-QUEUES (single worker polling all queues)"
            ALL_QUEUES_ARG="--all-queues"
        else
            echo "Task Queue: $TEMPORAL_TASK_QUEUE"
        fi

        echo "Temporal Host: ${TEMPORAL_HOST:-localhost:7233}"
        echo "Temporal Namespace: ${TEMPORAL_NAMESPACE:-default}"
        echo "Max Concurrent Activities: ${TEMPORAL_MAX_CONCURRENT_ACTIVITIES:-100}"
        echo "Max Concurrent Workflow Tasks: ${TEMPORAL_MAX_CONCURRENT_WORKFLOW_TASKS:-100}"

        # Resource-based tuning is opt-in (set TEMPORAL_TARGET_MEMORY_USAGE to enable)
        RESOURCE_TUNING_ARGS=""
        if [ -n "$TEMPORAL_TARGET_MEMORY_USAGE" ]; then
            TEMPORAL_TARGET_CPU_USAGE=${TEMPORAL_TARGET_CPU_USAGE:-1.0}
            echo "Resource-based tuning: ENABLED"
            echo "  Target Memory Usage: ${TEMPORAL_TARGET_MEMORY_USAGE}"
            echo "  Target CPU Usage: ${TEMPORAL_TARGET_CPU_USAGE}"
            RESOURCE_TUNING_ARGS="--target-memory-usage $TEMPORAL_TARGET_MEMORY_USAGE --target-cpu-usage $TEMPORAL_TARGET_CPU_USAGE"
        else
            echo "Resource-based tuning: DISABLED (using fixed concurrency)"
        fi

        use_worker_reload=false
        case "$TEMPORAL_WORKER_RELOAD" in
            "true"|"TRUE"|"1") use_worker_reload=true ;;
        esac
        case "$ENV_TYPE" in
            "prod"|"production"|"staging"|"PROD"|"PRODUCTION"|"STAGING")
                use_worker_reload=false
                ;;
        esac
        if [ "$use_worker_reload" != "true" ]; then
            # Default, production, and reload-disabled runs: run the worker
            # wrapper directly as PID 1 so graceful shutdown works and a crash
            # or OOM kill exits non-zero for supervisor restart.
            exec ./bin/temporal-worker --task-queue "$TEMPORAL_TASK_QUEUE" $ALL_QUEUES_ARG $RESOURCE_TUNING_ARGS
        else
            # Build list of watch paths, skipping any that don't exist.
            # ``watchfiles`` exits immediately with a non-zero code if any
            # watch target is missing (e.g. ``./utils`` is absent in some
            # checkouts), which makes the container crash-loop under
            # ``restart: unless-stopped`` and the Temporal worker never
            # stays alive long enough to poll activities.
            WATCH_PATHS=()
            for d in tfc accounts analytics model_hub sockets tracer usage utils simulate agent_playground; do
                [ -d "./$d" ] && WATCH_PATHS+=("./$d")
            done
            exec watchfiles --filter python \
                "python manage.py start_temporal_worker --task-queue $TEMPORAL_TASK_QUEUE $ALL_QUEUES_ARG $RESOURCE_TUNING_ARGS" \
                "${WATCH_PATHS[@]}"
        fi
        ;;

    *)
        echo "ERROR: Unknown SERVICE_TYPE: $SERVICE_TYPE"
        echo "Available options: bootstrap, temporal-schedules, temporal-search-attributes, backend, worker, beat, flower, grpc, temporal-worker"
        echo "Current environment:"
        echo "  SERVICE_TYPE=$SERVICE_TYPE"
        echo "  ENV_TYPE=$ENV_TYPE"
        exit 1
        ;;
esac

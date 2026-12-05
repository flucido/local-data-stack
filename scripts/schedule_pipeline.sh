#!/bin/bash
#
# schedule_pipeline.sh - Automated pipeline execution wrapper
#
# This script provides safe execution of the local-data-stack pipeline
# with logging, error handling, and monitoring integration points.
#
# Usage:
#   ./scripts/schedule_pipeline.sh                # Run all stages
#   ./scripts/schedule_pipeline.sh --stage 1      # Run specific stage
#   ./scripts/schedule_pipeline.sh --dry-run      # Test without execution
#

set -euo pipefail

# Configuration
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="${PROJECT_ROOT}/oss_framework/logs"
LOG_FILE="${LOG_DIR}/pipeline_scheduled_$(date +%Y%m%d_%H%M%S).log"
LOCK_FILE="${PROJECT_ROOT}/.pipeline.lock"
MAX_RUNTIME_MINUTES=120  # 2 hours timeout

# Create log directory if it doesn't exist
mkdir -p "$LOG_DIR"

# Function: Log message
log() {
    local level="$1"
    shift
    local message="$*"
    local timestamp
    timestamp=$(date '+%Y-%m-%d %H:%M:%S')
    echo "[${timestamp}] [${level}] ${message}" | tee -a "$LOG_FILE"
}

LOCK_OWNED=0

# Function: Cleanup on exit
cleanup() {
    local exit_code=$?
    log "INFO" "Pipeline execution finished with exit code: ${exit_code}"

    # Only remove the lock if THIS process acquired it (PIPE-5)
    if [[ "$LOCK_OWNED" -eq 1 && -L "$LOCK_FILE" ]]; then
        rm -f "$LOCK_FILE"
        log "INFO" "Released pipeline lock"
    fi

    # Send notification (placeholder for future integration)
    if [[ $exit_code -eq 0 ]]; then
        log "INFO" "✅ Pipeline completed successfully"
        # TODO: Send success notification (email, Slack, PagerDuty, etc.)
    else
        log "ERROR" "❌ Pipeline failed with exit code ${exit_code}"
        # TODO: Send failure notification
    fi

    exit $exit_code
}

# Function: Atomic lock acquisition (ln -s embeds PID atomically on POSIX filesystems)
check_lock() {
    # Legacy directory-style lock cleanup if left over from older versions
    if [[ -d "$LOCK_FILE" && ! -L "$LOCK_FILE" ]]; then
        local legacy_pid=""
        if [[ -f "${LOCK_FILE}/pid" ]]; then
            legacy_pid=$(cat "${LOCK_FILE}/pid")
        fi
        if [[ -n "$legacy_pid" ]] && ps -p "$legacy_pid" > /dev/null 2>&1; then
            log "ERROR" "Pipeline already running (PID: ${legacy_pid})"
            exit 1
        fi
        rm -rf "$LOCK_FILE"
    fi

    if ! ln -s "$$" "$LOCK_FILE" 2>/dev/null; then
        local pid=""
        if [[ -L "$LOCK_FILE" ]]; then
            pid=$(readlink "$LOCK_FILE" 2>/dev/null || true)
        fi

        if [[ "$pid" =~ ^[0-9]+$ ]] && ps -p "$pid" > /dev/null 2>&1; then
            log "ERROR" "Pipeline already running (PID: ${pid})"
            log "ERROR" "If this is incorrect, remove ${LOCK_FILE}"
            exit 1
        else
            log "WARN" "Stale lock found (PID ${pid:-unknown} not running), removing"
            rm -f "$LOCK_FILE"
            if ! ln -s "$$" "$LOCK_FILE" 2>/dev/null; then
                log "ERROR" "Lost lock acquisition race to another pipeline instance"
                exit 1
            fi
        fi
    fi

    LOCK_OWNED=1
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    log "INFO" "Acquired pipeline lock (PID: $$)"
}

# Function: Check environment
check_environment() {
    log "INFO" "Checking environment..."

    # Load .env if present so unattended cron jobs receive PII_SALT / PII_ENCRYPTION_KEY
    if [[ -f "${PROJECT_ROOT}/.env" ]]; then
        set -a
        # shellcheck disable=SC1091
        source "${PROJECT_ROOT}/.env"
        set +a
        log "INFO" "Loaded environment variables from ${PROJECT_ROOT}/.env"
    else
        log "WARN" "No .env file found - pipeline will run in TEST MODE"
        log "WARN" "For production: cp .env.example .env and add credentials"
    fi

    # Check Python environment
    if [[ ! -d "${PROJECT_ROOT}/.venv" ]]; then
        log "ERROR" "Virtual environment not found at ${PROJECT_ROOT}/.venv"
        log "ERROR" "Run: python3 -m venv .venv && source .venv/bin/activate && pip install -e ."
        exit 1
    fi

    # Check DuckDB database
    if [[ ! -f "${PROJECT_ROOT}/oss_framework/data/analytics.duckdb" ]]; then
        log "WARN" "DuckDB database not found - will be created on first run"
    fi

    # Check Rill installation
    if ! command -v rill &> /dev/null; then
        log "WARN" "Rill not installed - dashboards will not be accessible"
        log "WARN" "Install: curl https://rill.sh | sh"
    fi

    log "INFO" "✅ Environment checks passed"
}

# Portable timeout helper supporting Linux timeout, macOS gtimeout, and Python fallback
run_with_timeout() {
    local seconds="$1"
    shift
    if command -v timeout >/dev/null 2>&1; then
        timeout "${seconds}s" "$@"
    elif command -v gtimeout >/dev/null 2>&1; then
        gtimeout "${seconds}s" "$@"
    else
        python3 -c '
import os, signal, subprocess, sys
os.setsid()
try:
    res = subprocess.run(sys.argv[2:], timeout=int(sys.argv[1]), check=False)
    sys.exit(res.returncode)
except subprocess.TimeoutExpired:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        os.killpg(os.getpgrp(), signal.SIGTERM)
    except OSError:
        pass
    sys.exit(124)
' "$seconds" "$@"
    fi
}

# Function: Run pipeline with timeout
run_pipeline() {
    local stage="${1:-all}"
    local timeout_seconds=$((MAX_RUNTIME_MINUTES * 60))

    log "INFO" "========================================="
    log "INFO" "Starting pipeline execution: Stage ${stage}"
    log "INFO" "========================================="
    log "INFO" "Project root: ${PROJECT_ROOT}"
    log "INFO" "Log file: ${LOG_FILE}"
    log "INFO" "Max runtime: ${MAX_RUNTIME_MINUTES} minutes"

    # Activate virtual environment
    # shellcheck disable=SC1091
    source "${PROJECT_ROOT}/.venv/bin/activate"

    # Run pipeline with portable timeout
    if run_with_timeout "$timeout_seconds" python3 "${PROJECT_ROOT}/scripts/run_pipeline.py" --stage "$stage" 2>&1 | tee -a "$LOG_FILE"; then
        log "INFO" "Pipeline completed successfully"
        return 0
    else
        local exit_code=$?
        if [[ $exit_code -eq 124 ]]; then
            log "ERROR" "Pipeline timeout after ${MAX_RUNTIME_MINUTES} minutes"
        else
            log "ERROR" "Pipeline failed with exit code: ${exit_code}"
        fi
        return $exit_code
    fi
}

# Function: Post-execution tasks
post_execution() {
    log "INFO" "Running post-execution tasks..."

    # Archive old logs (keep last 30 days)
    log "INFO" "Archiving old logs..."
    find "$LOG_DIR" -name "pipeline_scheduled_*.log" -mtime +30 -delete 2>/dev/null || true

    # Compress large log files (>10MB)
    find "$LOG_DIR" -name "*.log" -size +10M ! -name "*.gz" -exec gzip {} \; 2>/dev/null || true

    # Check database size
    if [[ -f "${PROJECT_ROOT}/oss_framework/data/analytics.duckdb" ]]; then
        local db_size
        db_size=$(du -h "${PROJECT_ROOT}/oss_framework/data/analytics.duckdb" | cut -f1)
        log "INFO" "Database size: ${db_size}"
    fi

    # Check Parquet export size
    if [[ -d "${PROJECT_ROOT}/rill_project/data" ]]; then
        local export_size
        export_size=$(du -sh "${PROJECT_ROOT}/rill_project/data" | cut -f1)
        local file_count
        file_count=$(find "${PROJECT_ROOT}/rill_project/data" -name "*.parquet" | wc -l)
        log "INFO" "Parquet exports: ${file_count} files, ${export_size}"
    fi

    log "INFO" "✅ Post-execution tasks complete"
}

# Main execution
main() {
    local stage="all"
    local dry_run=false

    # Parse arguments
    while [[ $# -gt 0 ]]; do
        case $1 in
            --stage)
                stage="$2"
                shift 2
                ;;
            --dry-run)
                dry_run=true
                shift
                ;;
            --help)
                cat << EOF
Usage: $0 [OPTIONS]

Options:
    --stage <stage>    Run specific stage (1, 2, 3, 4, or all) [default: all]
    --dry-run          Test without executing pipeline
    --help             Show this help message

Examples:
    $0                        # Run all stages
    $0 --stage 1              # Run Stage 1 only
    $0 --dry-run              # Test environment without running

Environment:
    This script requires:
    - Python virtual environment at ${PROJECT_ROOT}/.venv
    - DuckDB database (will be created if missing)
    - Optional: .env file for production credentials

Logs:
    Execution logs: ${LOG_DIR}/pipeline_scheduled_*.log
    Main application log: ${LOG_DIR}/oea.log

EOF
                exit 0
                ;;
            *)
                log "ERROR" "Unknown option: $1"
                log "ERROR" "Run '$0 --help' for usage information"
                exit 1
                ;;
        esac
    done

    if [[ "$dry_run" == true ]]; then
        log "INFO" "DRY RUN MODE - No pipeline execution"
        check_environment
        log "INFO" "Would run: python3 scripts/run_pipeline.py --stage ${stage}"
        exit 0
    fi

    # Execute pipeline
    check_lock
    check_environment
    run_pipeline "$stage"
    post_execution
}

# Run main function
main "$@"

# Shared tail for the real-LLM smoke runners (smoke_local_llm.sh,
# smoke_cloud_llm.sh, smoke_llamacpp.sh): boot the overlaid stack, run the
# smoke suite, tear down. Callers keep only their backend-specific preflight.
#
# Usage (after `set -euo pipefail` and cd to the repo root):
#   source scripts/smoke_common.sh
#   run_smoke_stack "${KEEP}" "${COMPOSE[@]}"
# DAK_SMOKE_RUNS=N (default 1) runs the smoke N times and writes
# tests/integration/eval-report-<i>.xml (JUnit, one per run; not committed).

# Each smoke runner uses its own Compose project so `down -v` cannot delete the
# application's volumes. A separate project does NOT separate host ports, so the
# normal stack must be stopped first - detect that instead of failing with a bare
# "port is already allocated" after the ERR trap has torn everything down again.
check_ports_free() {
    local running
    running=$(docker compose -f docker-compose.yml ps -q 2>/dev/null | head -1)
    if [ -n "${running}" ]; then
        cat >&2 <<EOF
The normal DAK stack is running and binds the same host ports (8000/8001/8002/5432).
The smoke stack runs in its own Compose project, which isolates volumes but not ports.
Stop the application stack first:
  docker compose down
EOF
        return 1
    fi
    return 0
}

# Run the real-LLM smoke DAK_SMOKE_RUNS times (not in parallel), one JUnit XML per
# run. A failed run does not stop the rest; the exit status is non-zero if any failed.
run_smoke_suite() {
    local runs="${DAK_SMOKE_RUNS:-1}"
    if ! [[ "${runs}" =~ ^[1-9][0-9]*$ ]]; then
        echo "DAK_SMOKE_RUNS must be an integer >= 1 (got '${runs}')" >&2
        return 1
    fi
    # Reports left by an earlier run (with a larger N) would mix into this run's record
    rm -f tests/integration/eval-report-*.xml
    local i rc=0
    for ((i = 1; i <= runs; i++)); do
        echo "==> Smoke run ${i}/${runs}..."
        (cd tests/integration && DAK_SMOKE_REAL_LLM=1 uv run pytest test_smoke_real_llm.py -v -rP -p no:cacheprovider --junitxml="eval-report-${i}.xml") || rc=1
    done
    return "${rc}"
}

run_smoke_stack() {
    local keep="$1"
    shift
    local -a compose=("$@")

    [ -f .env ] || touch .env
    # docker-compose.yml requires POSTGRES_PASSWORD. Keep the user's value;
    # generate one only when neither the environment nor .env has it (printenv:
    # an unexported shell variable never reaches compose).
    if [ -z "$(printenv POSTGRES_PASSWORD)" ] && ! grep -Eq '^POSTGRES_PASSWORD=.+' .env; then
        # .env may end without a newline; don't glue the line onto the last one
        [ -z "$(tail -c1 .env)" ] || echo >> .env
        echo "POSTGRES_PASSWORD=$(openssl rand -hex 32)" >> .env
    fi

    check_ports_free || return 1

    # `up --wait` leaves containers behind when it fails; without this trap a
    # failed boot would strand the overlaid stack on the integration-test
    # ports (8000/8002/...) and break the next plain test run.
    trap '"${compose[@]}" down -v' ERR

    echo "==> Starting the stack..."
    "${compose[@]}" up -d --build --wait

    trap - ERR

    echo "==> Running real-LLM smoke tests..."
    set +e
    (cd tests/integration && uv sync -q --group smoke)
    local result=$?
    if [ "${result}" -eq 0 ]; then
        run_smoke_suite
        result=$?
    fi
    set -e

    if [ "${keep}" != "--keep" ]; then
        echo "==> Tearing down..."
        "${compose[@]}" down -v
    else
        echo "==> Stack left running (BFF: http://localhost:8002)."
        # The stack lives in the runner's own Compose project, so a plain
        # `docker compose down` would not find it.
        echo "==> Stop it with: ${compose[*]} down -v"
    fi

    return "${result}"
}

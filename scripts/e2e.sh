#!/usr/bin/env bash
# End-to-end check of a running stack with curl: health, submit, poll, result,
# trace, compare, metrics and MCP. Works with fake providers (no keys) or real ones.
#
#   docker compose up -d --build && ./scripts/e2e.sh
#   BASE_URL=http://localhost:8000 API_KEY=... ./scripts/e2e.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
TIMEOUT="${TIMEOUT:-600}"          # seconds to wait for a run or a comparison
AUTH=()
[[ -n "${API_KEY:-}" ]] && AUTH=(-H "X-API-Key: ${API_KEY}")

pass() { printf '  \033[32mok\033[0m  %s\n' "$1"; }
fail() { printf '  \033[31mFAIL\033[0m %s\n' "$1"; exit 1; }
json() { python -c "import sys, json; d = json.load(sys.stdin); print($1)"; }
# --retry: a 429 from the gateway's rate limit is retried after its Retry-After.
get()  { curl -fsS --retry 6 "${AUTH[@]}" "$BASE_URL$1"; }
post() { curl -fsS --retry 6 "${AUTH[@]}" -X POST -H 'Content-Type: application/json' -d "$2" "$BASE_URL$1"; }

wait_for() {  # wait_for <path> <python expression on d that is true when finished>
  local deadline=$((SECONDS + TIMEOUT)) body
  while (( SECONDS < deadline )); do
    body=$(get "$1") && [[ $(echo "$body" | json "$2") == "True" ]] && { echo "$body"; return 0; }
    sleep 3
  done
  fail "timed out waiting for $1"
}

echo "E2E against $BASE_URL"

get /health | json 'd["status"]' | grep -q ok && pass "GET /health"
get /ready | json 'd["checks"]["database"]' | grep -q ok && pass "GET /ready (database)"
[[ $(get /research/architectures | json 'len(d)') == 3 ]] && pass "GET /research/architectures lists 3"

# Guardrails and validation answer with problem+json.
code=$(curl -s -o /dev/null -w '%{http_code}' "${AUTH[@]}" -X POST -H 'Content-Type: application/json' \
  -d '{"query":"   "}' "$BASE_URL/research/query")
[[ $code == 422 ]] && pass "blank query rejected (422)" || fail "blank query returned $code"

run_id=$(post /research/query '{"query":"How do heat pumps perform in cold climates?","architecture":"react"}' \
  | json 'd["run_id"]')
pass "POST /research/query -> $run_id"
status=$(wait_for "/research/$run_id/status" 'd["status"] in ("done", "failed", "cancelled")' | json 'd["status"]')
[[ $status == done ]] && pass "run finished: $status" || fail "run ended as $status"

result=$(get "/research/$run_id/result")
[[ $(echo "$result" | json 'len(d["report"]["sections"]) >= 2') == True ]] && pass "result has a report"
[[ $(echo "$result" | json 'd["citation_stats"]["invalid"]') == 0 ]] && pass "no invented citations"
trace=$(get "/research/$run_id/trace")
[[ $(echo "$trace" | json 'len(d["steps"]) > 0') == True ]] && pass "trace has steps"
echo "        jaeger: $(echo "$trace" | json 'd["jaeger_url"]')"

comparison_id=$(post /research/compare '{"query":"Is nuclear power cheaper than solar over 30 years?"}' \
  | json 'd["comparison_id"]')
pass "POST /research/compare -> $comparison_id"
comparison=$(wait_for "/research/compare/$comparison_id" 'd["status"] in ("done", "failed")')
[[ $(echo "$comparison" | json 'len(d["evaluations"])') == 3 ]] && pass "comparison stored 3 evaluations"
echo "        $(echo "$comparison" | json 'd["summary"]')"

get /metrics | grep -q '^research_queue_depth' && pass "GET /metrics (API)"

mcp=$(curl -fsS "${AUTH[@]}" -X POST -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' "$BASE_URL/mcp")
[[ $(echo "$mcp" | json 'len(d["result"]["tools"])') == 7 ]] && pass "MCP /mcp lists 7 tools"

echo "All end-to-end checks passed."

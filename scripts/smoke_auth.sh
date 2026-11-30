#!/usr/bin/env bash
# End-to-end check of the access model against a running instance.
#
#   ./scripts/smoke_auth.sh [base_url]
#
# Reads ADMIN_TOKEN from .env. Creates two throwaway accounts and deletes them
# on the way out, so it is safe to run against a live instance — but it does
# spend one /ask call, which costs LLM credit.
set -uo pipefail

BASE="${1:-http://localhost:8000}"
cd "$(dirname "$0")/.." || exit 1
set -a; . ./.env; set +a

PASS=0; FAIL=0
JAR_A=$(mktemp); JAR_B=$(mktemp)
STAMP=$(date +%s)
EMAIL_A="smoke-a-${STAMP}@example.invalid"
EMAIL_B="smoke-b-${STAMP}@example.invalid"
PASSWORD="smoke-test-password-123"

cleanup() {
    curl -s -X DELETE "$BASE/auth/me" -b "$JAR_A" -H "Origin: $BASE" >/dev/null 2>&1
    curl -s -X DELETE "$BASE/auth/me" -b "$JAR_B" -H "Origin: $BASE" >/dev/null 2>&1
    rm -f "$JAR_A" "$JAR_B"
}
trap cleanup EXIT

check() { # check <description> <expected> <actual>
    if [ "$2" = "$3" ]; then
        printf '  \033[0;32mok\033[0m   %s\n' "$1"; PASS=$((PASS+1))
    else
        printf '  \033[0;31mFAIL\033[0m %s (expected %s, got %s)\n' "$1" "$2" "$3"; FAIL=$((FAIL+1))
    fi
}

code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

echo "== unauthenticated =="
check "GET /health is public"            200 "$(code "$BASE/health")"
check "GET /login.html is public"        200 "$(code "$BASE/login.html")"
check "GET /privacy.html is public"      200 "$(code "$BASE/privacy.html")"
check "GET /chat.html redirects"         302 "$(code -H 'Accept: text/html' "$BASE/chat.html")"
check "POST /ask blocked"                401 "$(code -X POST "$BASE/ask" -H 'Content-Type: application/json' -d '{"question":"x"}')"
check "POST /tts blocked"                401 "$(code -X POST "$BASE/tts" -H 'Content-Type: application/json' -d '{"text":"x"}')"
check "POST /feedback blocked"           401 "$(code -X POST "$BASE/feedback" -H 'Content-Type: application/json' -d '{}')"
check "GET /admin/analytics blocked"     401 "$(code "$BASE/admin/analytics")"
check "GET /admin/episodes blocked"      401 "$(code "$BASE/admin/episodes")"
check "GET /metrics blocked"             401 "$(code "$BASE/metrics")"
check "GET /kg/entities/search blocked"  401 "$(code "$BASE/kg/entities/search?q=x")"
check "GET /conversations blocked"       401 "$(code "$BASE/conversations")"
check "admin token still works"          200 "$(code "$BASE/admin/episodes" -H "X-Admin-Token: $ADMIN_TOKEN")"

echo "== registration and approval =="
REG=$(curl -s -X POST "$BASE/auth/register" -c "$JAR_A" -H 'Content-Type: application/json' -H "Origin: $BASE" \
      -d "{\"email\":\"$EMAIL_A\",\"password\":\"$PASSWORD\",\"consent\":true}")
echo "$REG" | grep -q 'čeka odobrenje' && { printf '  \033[0;32mok\033[0m   new account is pending\n'; PASS=$((PASS+1)); } \
    || { printf '  \033[0;31mFAIL\033[0m new account is pending (%s)\n' "$REG"; FAIL=$((FAIL+1)); }

curl -s -X POST "$BASE/auth/login" -c "$JAR_A" -H 'Content-Type: application/json' -H "Origin: $BASE" \
     -d "{\"email\":\"$EMAIL_A\",\"password\":\"$PASSWORD\"}" >/dev/null
check "pending user cannot ask"          403 "$(code -X POST "$BASE/ask" -b "$JAR_A" -H 'Content-Type: application/json' -H "Origin: $BASE" -d '{"question":"x"}')"
check "wrong password rejected"          401 "$(code -X POST "$BASE/auth/login" -H 'Content-Type: application/json' -H "Origin: $BASE" -d "{\"email\":\"$EMAIL_A\",\"password\":\"wrong-password\"}")"

USER_ID=$(curl -s "$BASE/admin/users?status_filter=pending" -H "X-Admin-Token: $ADMIN_TOKEN" \
          | python3 -c "import json,sys; us=[u for u in json.load(sys.stdin)['users'] if u['email']=='$EMAIL_A']; print(us[0]['id'] if us else '')")
check "pending user is listed for admin" "1" "$([ -n "$USER_ID" ] && echo 1 || echo 0)"

curl -s -X PATCH "$BASE/admin/users/$USER_ID" -H "X-Admin-Token: $ADMIN_TOKEN" \
     -H 'Content-Type: application/json' -H "Origin: $BASE" -d '{"status":"approved"}' >/dev/null
check "approval revokes the old session" 401 "$(code "$BASE/conversations" -b "$JAR_A")"

curl -s -X POST "$BASE/auth/login" -c "$JAR_A" -H 'Content-Type: application/json' -H "Origin: $BASE" \
     -d "{\"email\":\"$EMAIL_A\",\"password\":\"$PASSWORD\"}" >/dev/null
check "approved user can list conversations" 200 "$(code "$BASE/conversations" -b "$JAR_A")"

echo "== isolation =="
CONV_A=$(curl -s -X POST "$BASE/conversations" -b "$JAR_A" -H 'Content-Type: application/json' -H "Origin: $BASE" -d '{}' \
         | python3 -c "import json,sys; print(json.load(sys.stdin)['id'])")
curl -s -X POST "$BASE/auth/register" -c "$JAR_B" -H 'Content-Type: application/json' -H "Origin: $BASE" \
     -d "{\"email\":\"$EMAIL_B\",\"password\":\"$PASSWORD\",\"consent\":true}" >/dev/null
USER_B=$(curl -s "$BASE/admin/users?status_filter=pending" -H "X-Admin-Token: $ADMIN_TOKEN" \
         | python3 -c "import json,sys; us=[u for u in json.load(sys.stdin)['users'] if u['email']=='$EMAIL_B']; print(us[0]['id'] if us else '')")
curl -s -X PATCH "$BASE/admin/users/$USER_B" -H "X-Admin-Token: $ADMIN_TOKEN" \
     -H 'Content-Type: application/json' -H "Origin: $BASE" -d '{"status":"approved"}' >/dev/null
curl -s -X POST "$BASE/auth/login" -c "$JAR_B" -H 'Content-Type: application/json' -H "Origin: $BASE" \
     -d "{\"email\":\"$EMAIL_B\",\"password\":\"$PASSWORD\"}" >/dev/null

check "other user's conversation is 404" 404 "$(code "$BASE/conversations/$CONV_A/messages" -b "$JAR_B")"
check "other user cannot delete it"      404 "$(code -X DELETE "$BASE/conversations/$CONV_A" -b "$JAR_B" -H "Origin: $BASE")"

echo "== input limits and CSRF =="
LONG=$(python3 -c "print('a'*2001)")
check "over-long question rejected"      422 "$(code -X POST "$BASE/ask" -b "$JAR_A" -H 'Content-Type: application/json' -H "Origin: $BASE" -d "{\"question\":\"$LONG\"}")"
check "cross-origin POST rejected"       403 "$(code -X POST "$BASE/ask" -b "$JAR_A" -H 'Content-Type: application/json' -H 'Origin: https://evil.example' -d '{"question":"x"}')"
check "non-admin blocked from analytics" 403 "$(code "$BASE/admin/analytics" -b "$JAR_A")"

echo
if [ "$FAIL" -eq 0 ]; then
    printf '\033[0;32m%s checks passed\033[0m\n' "$PASS"
else
    printf '\033[0;31m%s passed, %s FAILED\033[0m\n' "$PASS" "$FAIL"
fi
exit $((FAIL > 0))

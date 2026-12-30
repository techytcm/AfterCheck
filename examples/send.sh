#!/bin/sh
set -eu
case "$AFTERCHECK_URL" in
    https://*) proto=https ;;
    http://127.0.0.1:*|http://localhost:*) proto=http ;;
    *) exit 2 ;;
esac
case "$AFTERCHECK_URL" in *@*|*'?'*|*'#'*) exit 2 ;; esac
track() {
    printf 'Authorization: Bearer %s\n' "$1" | curl -q --proto "=$proto" --fail --silent --show-error --max-time 5 \
        -H @- -H 'Content-Type: application/json' --data "$2" "$AFTERCHECK_URL/v1/events"
    printf '\n'
}
track "$AFTERCHECK_API_KEY" '{"event":"payment.success","reference":"order-1042-line-1","event_id":"payment-1042-line-1-paid","metadata":{"course_id":"python-101"}}'
track "$AFTERCHECK_API_KEY" '{"event":"course.enrolled","reference":"order-1042-line-1","event_id":"enrollment-8831-created"}'
track "$AFTERCHECK_INLINE_KEY" '{"event":"order.paid","reference":"order-2873","event_id":"order-2873-paid","expect":"shipment.created","timeout_seconds":300}'

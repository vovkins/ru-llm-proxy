#!/bin/sh
# Only fixed tokens are substituted; no environment value enters nginx syntax.
set -eu
format=proxy_events
case "${LOG_FORMAT:-json}" in text|TEXT) format=proxy_text ;; esac
case "${LOG_LEVEL:-INFO}" in
    CRITICAL|critical) skip='INFO|WARNING|ERROR' ;;
    ERROR|error) skip='INFO|WARNING' ;;
    WARNING|warning) skip='INFO' ;;
    *) skip='NONE' ;;
esac
sed -E -e "s/^        ($skip) 1;/        \1 0;/" \
       -e "s@access_log /dev/stdout proxy_events @access_log /dev/stdout $format @" \
       /etc/nginx/nginx.conf > /tmp/ru-nginx.conf
if ! nginx -t -q -c /tmp/ru-nginx.conf >/dev/null 2>&1; then
    stamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    if [ "$format" = proxy_events ]; then
        printf '{"@timestamp":"%s","schema_version":"1.0","service":{"name":"nginx"},"log":{"level":"CRITICAL"},"event":{"action":"application_start_failed"},"error":{"type":"configuration_error"},"message":"Nginx configuration failed"}\n' "$stamp"
    else
        printf '%s CRITICAL nginx application_start_failed\n' "$stamp"
    fi
    exit 1
fi
exec nginx -c /tmp/ru-nginx.conf -g 'daemon off;' 2>/dev/null

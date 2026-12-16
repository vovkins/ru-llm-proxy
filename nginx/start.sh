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
exec nginx -c /tmp/ru-nginx.conf -g 'daemon off;'

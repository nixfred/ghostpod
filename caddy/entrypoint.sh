#!/bin/sh
set -e

if [ -n "$TS_AUTHKEY" ]; then
    # Catch obviously malformed keys before Caddy enters a silent crash loop.
    # Accepts both standard auth keys (tskey-auth-*) and OAuth client secrets (tskey-client-*).
    case "$TS_AUTHKEY" in
        tskey-auth-*|tskey-client-*)
            ;;
        *)
            echo "[caddy] ERROR: TS_AUTHKEY does not look like a valid Tailscale auth key." >&2
            echo "[caddy]        Expected prefix: tskey-auth- or tskey-client-" >&2
            echo "[caddy]        Generate one at: https://login.tailscale.com/admin/settings/keys" >&2
            exit 1
            ;;
    esac

    TS_HOSTNAME="${TS_HOSTNAME:-ghostpod}"
    export TS_HOSTNAME
    echo "[caddy] Tailscale mode — joining tailnet as '${TS_HOSTNAME}'"
    cp /etc/caddy/Caddyfile.tailscale /etc/caddy/Caddyfile

    # Only enable the plain-HTTP shortname -> FQDN redirect when TS_TAILNET is set;
    # otherwise {$TS_HOSTNAME}.{$TS_TAILNET} would redirect to a broken trailing-dot URL.
    TS_TAILNET="${TS_TAILNET#.}"
    export TS_TAILNET
    if [ -n "$TS_TAILNET" ]; then
        echo "[caddy] Redirecting http://${TS_HOSTNAME} -> https://${TS_HOSTNAME}.${TS_TAILNET}"
        cat >> /etc/caddy/Caddyfile <<'EOF'

:80 {
    bind tailscale/{$TS_HOSTNAME}
    redir https://{$TS_HOSTNAME}.{$TS_TAILNET}{uri} permanent
}
EOF
    else
        echo "[caddy] TS_TAILNET not set — skipping :80 shortname redirect (set TS_TAILNET to enable)"
    fi
else
    echo "[caddy] LAN mode — using self-signed TLS (tls internal)"
    cp /etc/caddy/Caddyfile.lan /etc/caddy/Caddyfile
fi

exec caddy run --config /etc/caddy/Caddyfile --adapter caddyfile

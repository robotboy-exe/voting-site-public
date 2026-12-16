#!/usr/bin/env bash
# scripts/lib_caddy_host.sh (T267)
# Sourced by scripts/deploy.sh (and by tests). Defines functions only; runs nothing.
#
# The public hostname is a deploy-time setting: VOTING_URL in ${VOTING_DIR}/voting.env is the single
# source. These functions parse the host out of it strictly, render deploy/Caddyfile.template,
# check DNS and apply the result to Caddy with a saved copy and rollback.
#
# Messages never print an env value other than the validated host: a rejected VOTING_URL is
# described by its problem, never echoed (it could hold userinfo).

_ch_err() { echo "ERROR: $*" >&2; }

# read_voting_url: print the raw VOTING_URL value from ${VOTING_DIR}/voting.env (last assignment
# wins, one pair of surrounding quotes removed). The file is parsed, never sourced.
read_voting_url() {
    local file="${VOTING_DIR:-/etc/voting}/voting.env" line value
    if [[ ! -f "${file}" ]]; then
        _ch_err "${file} not found; VOTING_URL cannot be read."
        return 1
    fi
    line="$(grep -E '^VOTING_URL=' "${file}" | tail -n 1 || true)"
    if [[ -z "${line}" ]]; then
        _ch_err "VOTING_URL is not set in ${file}."
        return 1
    fi
    value="${line#VOTING_URL=}"
    if [[ "${value}" =~ ^\"(.*)\"$ || "${value}" =~ ^\'(.*)\'$ ]]; then
        value="${BASH_REMATCH[1]}"
    fi
    printf '%s' "${value}"
}

# parse_voting_host VALUE: print the lowercase host, or print the reason to stderr and return 1.
# Accepts only https://<host> with nothing after the host.
parse_voting_host() {
    local value="${1-}" lower rest host last_label
    local LC_ALL=C
    if [[ -z "${value}" ]]; then
        _ch_err "VOTING_URL is empty."
        return 1
    fi
    if ! [[ "${value}" =~ ^[!-~]+$ ]]; then
        _ch_err "VOTING_URL contains spaces, control or non-ASCII characters."
        return 1
    fi
    lower="${value,,}"
    if [[ "${lower}" != https://* ]]; then
        _ch_err "VOTING_URL must start with https:// (http and other schemes are refused)."
        return 1
    fi
    rest="${lower#https://}"
    if [[ -z "${rest}" ]]; then
        _ch_err "VOTING_URL has no host."
        return 1
    fi
    case "${rest}" in
        *@*) _ch_err "VOTING_URL must not contain userinfo (user@ or user:password@)."; return 1 ;;
        *\[*|*\]*) _ch_err "VOTING_URL must not be an IP literal."; return 1 ;;
        */*) _ch_err "VOTING_URL must be the host only, with no path (not even a trailing /)."; return 1 ;;
        *\?*) _ch_err "VOTING_URL must not contain a query."; return 1 ;;
        *\#*) _ch_err "VOTING_URL must not contain a fragment."; return 1 ;;
        *:*) _ch_err "VOTING_URL must not contain a port."; return 1 ;;
    esac
    host="${rest}"
    if [[ "${host}" == *. ]]; then
        _ch_err "VOTING_URL host must not end with a dot."
        return 1
    fi
    if [[ "${host}" =~ ^[0-9.]+$ ]]; then
        _ch_err "VOTING_URL must be a DNS name, not an IP address."
        return 1
    fi
    if (( ${#host} > 253 )) || ! [[ "${host}" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$ ]]; then
        _ch_err "VOTING_URL host is not a valid DNS name (letters, digits and hyphens in dot-separated labels, at least two labels)."
        return 1
    fi
    last_label="${host##*.}"
    if [[ "${last_label}" =~ ^[0-9]+$ ]]; then
        _ch_err "VOTING_URL host must not end in an all-digit label (looks like an IP address)."
        return 1
    fi
    case "${last_label}" in
        localhost|local|internal|invalid)
            _ch_err "VOTING_URL host must be a public DNS name."
            return 1 ;;
    esac
    printf '%s' "${host}"
}

# render_caddyfile HOST TEMPLATE: print the Caddyfile for an already validated HOST.
render_caddyfile() {
    local host="$1" template="$2" text
    if [[ ! -f "${template}" ]]; then
        _ch_err "Caddyfile template ${template} is missing."
        return 1
    fi
    text="$(cat "${template}")"
    if [[ "${text}" != *__VOTING_HOST__* ]]; then
        _ch_err "Caddyfile template has no __VOTING_HOST__ placeholder."
        return 1
    fi
    printf '%s\n' "${text//__VOTING_HOST__/${host}}"
}

# check_no_log_directive TEXT: refuse (return 1) when the rendered Caddyfile TEXT contains a `log`
# directive of any form (`log`, `log off`, `log {`). Caddy 2.11.7 adapts `log off` to an enabled
# logger named "off", so access logs exist only if a log directive is present; none may be.
# Comment lines are ignored. Prints only the line number, never the text.
check_no_log_directive() {
    local text="$1" line n=0
    while IFS= read -r line || [[ -n "${line}" ]]; do
        n=$((n + 1))
        if [[ "${line}" =~ ^[[:space:]]*log([[:space:]]|\{|$) ]]; then
            _ch_err "the rendered Caddyfile has a log directive on line ${n}; access logs must stay off (Caddy's default is no logger)."
            return 1
        fi
    done <<< "${text}"
}

# check_host_resolves HOST: print the resolved addresses, or refuse (return 1) when there are none.
check_host_resolves() {
    local host="$1" addrs
    if ! command -v getent >/dev/null 2>&1; then
        _ch_err "getent is not available, so DNS for ${host} cannot be checked; refusing."
        return 1
    fi
    addrs="$(getent ahosts "${host}" 2>/dev/null | awk '{print $1}' | sort -u | paste -sd' ' - || true)"
    if [[ -z "${addrs}" ]]; then
        _ch_err "${host} does not resolve in DNS; refusing to deploy. Create the DNS A record for it, wait for it to propagate, then run the deploy again."
        return 1
    fi
    echo "  DNS: ${host} resolves to ${addrs}"
    echo "  Compare this with the server's public address before relying on the certificate."
}

# apply_caddyfile HOST RENDERED_TEXT DEST: save the previous file, install, validate, reload, then
# check https://HOST/ answers; on any failure restore the saved file and reload. Returns non-zero
# on failure. Test hooks: CADDY_CHECK_TIMEOUT (default 120 s), CADDY_CHECK_INTERVAL (default 5 s).
apply_caddyfile() {
    local host="$1" rendered="$2" dest="$3"
    local timeout="${CADDY_CHECK_TIMEOUT:-120}" interval="${CADDY_CHECK_INTERVAL:-5}"
    local saved="" code="000" start

    if ! command -v caddy >/dev/null 2>&1; then
        _ch_err "caddy is not installed; the Caddyfile was not changed."
        return 1
    fi
    if [[ -f "${dest}" ]]; then
        saved="${dest}.prev-$(date +%Y%m%d-%H%M%S)-$$"
        cp -p "${dest}" "${saved}"
        echo "  Saved the previous Caddyfile as ${saved}"
    fi

    _ch_restore() {
        if [[ -n "${saved}" ]]; then
            cp -p "${saved}" "${dest}"
            echo "  Restored the previous Caddyfile from ${saved}" >&2
        else
            rm -f "${dest}"
            echo "  There was no previous Caddyfile; the new one was removed." >&2
        fi
    }

    printf '%s\n' "${rendered}" > "${dest}"
    chmod 0644 "${dest}"

    if ! caddy validate --config "${dest}" >/dev/null 2>&1; then
        _ch_err "caddy validate rejected the new Caddyfile for ${host}. It was never loaded."
        _ch_restore
        return 1
    fi
    if ! { systemctl reload caddy || systemctl restart caddy; }; then
        _ch_err "Caddy could not be reloaded with the new Caddyfile for ${host}."
        _ch_restore
        { systemctl reload caddy || systemctl restart caddy; } || true
        return 1
    fi

    echo "  Waiting for https://${host}/ to answer (up to ${timeout} s; the first certificate takes time)..."
    start="${SECONDS}"
    while :; do
        code="$(curl -s -o /dev/null --max-time 10 -w '%{http_code}' "https://${host}/" 2>/dev/null)" || code="000"
        if [[ "${code}" =~ ^[234][0-9][0-9]$ ]]; then
            echo "  [CADDY OK] https://${host}/ answered HTTP ${code}"
            return 0
        fi
        (( SECONDS - start >= timeout )) && break
        sleep "${interval}"
    done

    _ch_err "https://${host}/ did not answer within ${timeout} s (last result: ${code}). Rolling Caddy back to the previous Caddyfile."
    _ch_restore
    { systemctl reload caddy || systemctl restart caddy; } || _ch_err "Caddy could not be reloaded after the rollback; check it by hand."
    return 1
}

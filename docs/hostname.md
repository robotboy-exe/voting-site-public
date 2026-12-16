# Public hostname (T267)

The public hostname is a deploy-time setting. Nothing in the repository hard-codes it.

## Where it is set

`VOTING_URL` in `/etc/voting/voting.env`, for example `VOTING_URL=https://vote.example.edu`.
It is the single source of the hostname: `scripts/deploy.sh` reads the host from it. The app only loads it into its config (`app/config.py:53`; nothing under `app/` reads it),
and only the dormant `scripts/send_codes.py` uses it for links (`send_codes.py:87-89`); `scripts/check_env.sh` does not check it (`docs/held-findings.md:114-118`).

The value must be `https://` plus a DNS name and nothing else. These are refused: `http://`, a
path (even a trailing `/`), a port, `user@` or `user:password@`, a query, a fragment, an IP address
(IPv4 or `[IPv6]`), a trailing dot, an empty value, a single-label name, and spaces or non-ASCII
characters. Capital letters are accepted and lowercased for Caddy.

## DNS prerequisite

Before the deploy, create the DNS A record for the host pointing at the server's public IP address
and let it propagate. Caddy asks Let's Encrypt for the certificate as soon as it loads the new
Caddyfile, and Let's Encrypt must be able to reach the server by that name. The deploy refuses if
the name does not resolve.

## What the deploy does

1. Reads `VOTING_URL`, validates it, renders `deploy/Caddyfile.template`, and looks the host up
   in DNS. This happens before anything is migrated, installed or reloaded. An invalid value or an
   unresolvable host stops the deploy there. The deploy prints the host and the address(es) it
   resolves to; compare them with the server's public address. No other env value is printed.
2. Later, in the Caddy step: saves the current `/etc/caddy/Caddyfile` as
   `/etc/caddy/Caddyfile.prev-<date>-<time>-<pid>`, installs the rendered file, runs
   `caddy validate`, reloads Caddy, then requests `https://<host>/` for up to 120 seconds (the first
   certificate takes time). Any HTTP answer from 200 to 499 counts (`scripts/lib_caddy_host.sh:183-186`), from whichever host the name points at (`docs/new-vm-bringup.md`, hazards).

## No access log (T271)

The Caddyfile has no `log` directive, so Caddy has no access logger (its default). `log off` is not
used: Caddy 2.11.7 adapts it to an enabled logger named "off", and request entries appeared in the
Oracle VM journal. Step 1 above also refuses to continue if the rendered Caddyfile contains a `log`
directive of any form (`check_no_log_directive` in `scripts/lib_caddy_host.sh`), before anything is
migrated, installed or reloaded. After a deploy, confirm on the VM that
`journalctl -u caddy --since "<deploy time>"` shows no request lines (not checked from this repository).

## Rollback

If `caddy validate` rejects the file, the reload fails, or `https://<host>/` does not answer within
120 seconds, the saved Caddyfile is copied back, Caddy is reloaded, and the deploy exits non-zero
with a message naming the host. The application service and migrations of that run are not rolled
back; only the Caddyfile is. Saved copies are never deleted automatically.

With `VOTING_URL` still on the `vm.example.org` name the rendered Caddyfile is the same as before.

## Preview without installing

```bash
cd /opt/voting && ./scripts/deploy.sh --render-only
```

Prints the rendered Caddyfile to stdout. It installs nothing, reloads nothing and does no DNS
lookup. A bad `VOTING_URL` prints the reason to stderr and exits 1.

## The deploy command

```bash
cd /opt/voting && sudo ./scripts/deploy.sh
```

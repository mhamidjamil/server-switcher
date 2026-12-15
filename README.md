# Innovorix Server Switcher

Move traffic for `https://innovorix.com/` between Contabo and Lahore. A live move pauses writes on the source, saves a PostgreSQL backup, restores it to a new database on the destination, starts the destination, and updates Cloudflare. The switcher checks the public health endpoint and reports progress for each step.

## Run it

Python 3.10+, OpenSSH, PostgreSQL client tools, PM2, and Docker are required on the applicable hosts. The controller can run from either host. Use one controller for production changes.

```sh
cp .env.example .env
chmod 600 .env
./switcher.py
```

The menu offers **Contabo**, **Lahore**, and **Health status**. If the site already points to the selected tunnel, the switcher reports that and returns to the menu. It asks you to type `SWITCH` before changing the running application or DNS.

## Cloudflare and host setup

1. In [Cloudflare API Tokens](https://dash.cloudflare.com/profile/api-tokens), create a token with **Zone Read** and **DNS Edit** on `innovorix.com` and **Cloudflare Tunnel Read** on the account that owns the tunnels. Save it as `CF_API_TOKEN` in `.env`. An authorized `cloudflared tunnel login` certificate for that account can be referenced with `CF_CERT_PATH`. The switcher verifies access to the zone before offering a migration. Use `./switcher.py --authorize` to replace an expired token.
2. In [Cloudflare Tunnels](https://one.dash.cloudflare.com/), copy each tunnel ID to `.env`. Both remotely managed tunnels need a route for the apex and a distinct preview hostname, with both routes pointing to the same service on that origin. Point the preview DNS record to its own tunnel. Lahore uses `https://2.innovorix.com` for this check. Set the Contabo preview after verifying its Cloudflare route. Set `SWITCH_WWW=true` only if both tunnels also publish `www.innovorix.com`.
3. On each origin, copy `origin.env.example` to a private `.env` outside the app's tracked files. Set `APP_DIR`, the exact PM2 web and worker names, and a private `ORIGIN_STATE_DIR` outside the app checkout. Set `PG_DOCKER` if PostgreSQL runs in Docker. For host PostgreSQL, the SSH user needs noninteractive local access to the `postgres` role for database creation. The application database role owns each restored database. Set `REDIS_IMAGE` if using a different approved Redis image.
4. Set `*_SSH` to a working SSH alias, or `local` on the controller host. Set `*_ORIGIN_CONFIG` to the absolute path of that origin's private `.env`. Use the same release version and Git commit on both hosts. The application reads its normal `.env` on PM2 restart. Keep the database and Redis settings in that file so PM2 cannot override them. Pull the configured Redis image on each origin before a move. Keep the app's existing PM2 boot service enabled.

The preview aliases stay attached to their own tunnels. This is how the switcher checks the destination before moving the apex. `backups/old_<UTC date and time>_<microseconds>Z/` holds the dump and the previous DNS record. The old source database stays in place. The destination's previous `.env` and database are retained too.

## Live move and offline source

- A live copy pauses both source processes and checks the source BullMQ queues. Active, waiting, or one-off delayed jobs block the move so they can be drained first. The destination gets a separate, persistent Redis on loopback and the worker recreates its normal schedules there. The source stays paused after success to prevent writes into two databases. Application files and third-party services such as the WhatsApp gateway are outside PostgreSQL. Any separate writers to the application database must be quiesced by the operator.
- A live move has a maintenance window while the source is stopped and the destination comes up. Both origins must be able to run the same built application. A destination paused by a previous move is validated through its saved build before restore and through its preview URL after startup.
- If the source is offline, verify and restore the chosen backup to a **new database** on the destination, apply the release's additive schema changes and required SQL, then start the web and worker. Verify the institute and user counts and the destination health. Use `./switcher.py --prepared` only after accepting the backup date and confirming that the preview is serving those data. This mode moves DNS to the already restored server. It cannot fetch newer rows from an unreachable source or pause another writable instance.
- Cloudflare may keep sending traffic to the former tunnel for more than a minute after a write. The public check allows about three minutes for transient edge errors. If public checks still fail, the switcher attempts to restore the DNS records, the previous destination configuration, and the source processes. It stops and prints recovery paths if rollback cannot be verified. Check for requests or writes received during the failed cutover before retrying. The script retains both database copies.

## Troubleshooting

- **Permission error:** Confirm that the token is for the account that owns this zone and both tunnels. A tunnel connector token runs a connector and cannot edit DNS. The Cloudflare dashboard shows DNS and published routes separately.
- **Multiple address records:** Inspect the existing A, AAAA and CNAME records. The switcher requires one web record per managed name and preserves mail and verification records. An already proxied valid CNAME is the normal setup.
- **Unknown source:** Record the current DNS target in Cloudflare. If it is an abandoned origin and the restored target has been approved, use prepared mode. Do not infer the active database from a marketing page or DNS alone.
- **Health fails:** Read the per-check names in `/api/health` on the destination preview and the current PM2 logs. Check that both named processes are using the destination `.env`, the database accepts the application role, and the worker connected to the expected Redis. Use saved rollback files only after matching them to the current switch.

The `.env` files, backup data, credential files, and rollback state contain private information. They should stay on the operator hosts. Run `python3 -m unittest discover -s tests -v` to check DNS decisions and rollback with simulated Cloudflare responses.

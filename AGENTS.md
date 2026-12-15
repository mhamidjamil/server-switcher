# Server Switcher maintenance

Keep DNS configuration, public health, and database identity checks in the production path. Require explicit confirmation before mutating a live DNS record. Exercise rollback behavior with fake Cloudflare responses before touching the live zone. Use a disposable destination when checking PostgreSQL restore commands.

Keep secrets, account-specific IDs, dumps, and `.env` files outside Git. Never print connection strings, API tokens or certificate content. Keep each origin's state outside the application checkout. Preserve prior data, queues and DNS snapshots for investigation and recovery. A missing SSH connection or a failed authorization is an operational blocker. Surface it in plain language.

If a live cutover does not pass its checks, inspect the current Cloudflare record and running PM2 configuration before retrying. A successful request after a DNS write must match the intended release and the actual selected tunnel. Confirm the source of the database separately.

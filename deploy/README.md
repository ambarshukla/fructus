# deploy/

How fructus runs in production (decisions D-021, D-022).

```
 laptop                                              host
 ──────                                              ────
 raw archive (GB), Ollama                            reverse proxy (Caddy, TLS) ──▶ fructus-web :8000
 python -m fructus.pipeline ...                                                          │ fructus_web
        │ fructus_pipeline                                                               ▼
        └──── SSH tunnel (127.0.0.1:15432) ────────────────────────────────▶ Postgres 16, database `fructus`
```

- **One production database**, on the host. The pipeline runs on the laptop (it needs the raw
  archive and the local LLM) and writes to that database through an SSH tunnel. Nothing is ever
  dumped over it: after the initial load, the only way data changes is by being added.
- **Four roles.** `fructus_owner` owns the schema and runs migrations. `fructus_pipeline` and
  `fructus_web` can read, insert and update, and **cannot DELETE or TRUNCATE anything**. The web role
  can only write the tables a review decision touches. `fructus_reader` is for people browsing the
  data: SELECT only, read-only sessions.
- **The web container is small** (about 140 MB with two workers; limit 300 MB) and stateless.
  Where the raw archive is not present it shows the stored context around each quote, and links
  each document to sec.gov.

| File | What it is |
|---|---|
| `../Dockerfile` | The web app image |
| `docker-compose.yml` | The `web` service, on the proxy's Docker network |
| `setup-database.sh` | One-time, on the host: roles, database, initial load, grants |
| `pipeline-production.sh` | On the laptop: run pipeline steps against production through the tunnel |
| `host-deploy.sh` | Reference copy of the host script the CI deploy key is pinned to |

## First install

1. **DNS**: an `A` record for the hostname pointing at the host (DNS only, no proxying: the host's
   Caddy gets the certificate).

2. **On the laptop**, make the initial dump from a freshly built local database and copy it over:
   ```bash
   docker exec fructus-postgres pg_dump -U fructus -Fc --no-owner --no-privileges fructus > fructus.dump
   scp fructus.dump HOST:/tmp/fructus.dump
   ```

3. **On the host**:
   ```bash
   sudo mkdir -p /opt/fructus && sudo chown "$USER" /opt/fructus
   git clone https://github.com/ambarshukla/fructus.git /opt/fructus/src
   PG_CONTAINER=<postgres container> PG_SUPERUSER=<its superuser> \
     /opt/fructus/src/deploy/setup-database.sh /tmp/fructus.dump    # prints two lines for the laptop
   echo "PROXY_NETWORK=<the proxy's Docker network>" >> /opt/fructus/src/deploy/.env
   echo 'SEC_USER_AGENT="fructus <your contact address>"' >> /opt/fructus/src/deploy/.env
   # optional: lets you commit review decisions on the site (without it the queue is read-only, D-036)
   echo "REVIEW_KEY=$(openssl rand -hex 16)" >> /opt/fructus/src/deploy/.env
   cd /opt/fructus/src/deploy && CODE_VERSION=$(git rev-parse --short HEAD) docker compose up -d --build
   rm /tmp/fructus.dump
   ```

4. **Proxy**: append a block to the proxy's Caddyfile (append with `>>`: a bind-mounted single file
   must keep its inode), then validate and reload:
   ```
   fructus.example.com {
   	encode gzip
   	reverse_proxy fructus-web:8000
   }
   ```

5. **On the laptop**, put the two printed lines plus `PRODUCTION_SSH=user@host` in
   `fructus/.env.production` (gitignored).

## Updating the data

```bash
deploy/pipeline-production.sh refresh      # reference, ingest, xbrl, match, checks, predict
deploy/pipeline-production.sh llm compare match checks   # LLM second opinions (Ollama running)
```

After a change to `rules.py` (a new rule version, D-023):

```bash
deploy/pipeline-production.sh reextract match compare checks predict
```

## Looking at the data from the laptop

```bash
ssh -i KEY -N -L 15433:127.0.0.1:5432 user@host        # leave running
# then any Postgres client: 127.0.0.1:15433, database fructus, user fructus_reader,
# password READER_PASSWORD from deploy/.env on the host
```

## Updating the code

Today this is manual. On the host: `cd /opt/fructus/src && git pull && cd deploy && CODE_VERSION=$(git rev-parse --short HEAD) docker compose up -d --build`.

To deploy automatically on merge to `main` instead (prepared, not switched on): install `host-deploy.sh` as `/opt/fructus/bin/deploy.sh`
(root-owned, not writable by the deploy user), add the public half of a new key to
`~/.ssh/authorized_keys` as
`command="/opt/fructus/bin/deploy.sh",restrict ssh-ed25519 AAAA... fructus-deploy`, set the
repository secrets `FRUCTUS_DEPLOY_KEY` (private half) and `FRUCTUS_DEPLOY_TARGET` (`user@host`),
and the repository variable `DEPLOY_ENABLED=true`. The CI `deploy` job then runs after the tests
pass and checks `/health` through the proxy.

Schema changes are new migration files (`src/fructus/migrations/00N_*.sql`). They are applied by
`pipeline-production.sh` (as the owner) before any step runs; an applied migration is never edited.

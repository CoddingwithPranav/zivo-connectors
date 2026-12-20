# Deploying Zivo connectors

This targets one Linux host (built for arm64, works on amd64) with Docker Compose v2 and nginx with certbot.

## 1. DNS

Point `browser.<domain>` and `files.<domain>` at the host with A records. Do not proxy them: the live view needs a direct WebSocket.

## 2. Secrets

```sh
cd deploy
cp .env.example .env && chmod 600 .env
python3 -c "import secrets; print(secrets.token_urlsafe(32))"      # run once each for ZIVO_OWNER_PASSWORD, ZIVO_ACCESS_TOKEN and ZIVO_INTERNAL_TOKEN
python3 -c "import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())"   # ZIVO_VAULT_KEY
```

## 3. Build and start

```sh
mkdir -p data/browser data/files data/worker && sudo chown -R 1000:1000 data
docker compose build          # the worker image fetches its models once at build time (~1.5 GB)
docker compose up -d
docker compose ps             # all three should become healthy
```

## 4. TLS and nginx

```sh
sudo cp nginx/zivo-proxy.conf /etc/nginx/snippets/
# Issue certificates first (port 80 must serve /.well-known/acme-challenge/ from /var/www/acme):
sudo certbot certonly --webroot -w /var/www/acme -d browser.<domain>
sudo certbot certonly --webroot -w /var/www/acme -d files.<domain>
sudo cp nginx/browser.<domain>.conf nginx/files.<domain>.conf /etc/nginx/sites-available/
sudo ln -s /etc/nginx/sites-available/{browser,files}.<domain>.conf /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

The sites expect rate-limit zones named `login`, `auth` and `page`, a `perip` connection zone, and the `$connection_upgrade` map in the http context.

## 5. Add to Claude

In Claude, go to Settings, then Connectors, then Add custom connector, and add `https://browser.<domain>/mcp` and `https://files.<domain>/mcp`. Each one asks for the owner password once.

For Claude Code:

```sh
claude mcp add --transport http zivo-browser https://browser.<domain>/mcp --header "Authorization: Bearer $ZIVO_ACCESS_TOKEN"
```

## Updating

```sh
git pull && cd deploy && docker compose up -d --build
```

## Backups

`deploy/data/` is the only state: files and their database, browser profiles with sign-ins, site recipes, the vault, and the job history. Back up the directory together with `.env`. Without `ZIVO_VAULT_KEY` the vault cannot be read.

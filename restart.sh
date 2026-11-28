#!/usr/bin/bash
# Production deployment script with database migrations.
# Rollback procedure: see docs/RUNBOOK.md
#
# Downtime profile: the usual service gap is the web container being swapped
# at step 6 — typically 5–15s of 502s while the new uvicorn binds :8000.
# nginx and postgres stay up UNLESS a newer image was pulled for them (or the
# nginx config changed), in which case each gets one short restart: postgres
# at step 4.6 (a few seconds of DB errors), nginx at step 7.4 (~1s).

# This script needs bash. `sh restart.sh` runs it under dash on Ubuntu, which
# fails on bash-only syntax, so re-launch under bash in that case.
if [ -z "${BASH_VERSION:-}" ]; then
    exec bash "$0" "$@"
fi

set -euo pipefail

COMPOSE="docker compose -f docker-compose.prod.yml"
HEALTH_URL="${HEALTH_URL:-http://localhost/health}"

NGINX_CONTAINER="${NGINX_CONTAINER:-sabc-nginx}"
MIN_FREE_MB="${MIN_FREE_MB:-1024}"

# Host hygiene, as an EXIT trap so it runs even when the deploy aborts. It used
# to be the last step, which meant a deploy that failed the health check left
# every intermediate build layer on disk — several aborted deploys in a row are
# how this droplet reached 94% full.
#
# Images: remove EVERY image except the ones we can still need:
#   - images used by any container, running or stopped (web, postgres, nginx,
#     and the exited certbot container used for renewals)
#   - images docker-compose.prod.yml currently names — covers a freshly pulled
#     or built image whose container hasn't been recreated yet because the
#     deploy aborted part-way
#   - sabc-web:prev, the rollback image (docs/RUNBOOK.md)
# `docker image prune` can't express this: without -a it skips old *tagged*
# images (a superseded nginx:<old-version> would stay forever), and with -a it
# deletes sabc-web:prev. Images are removed by tag rather than `rmi -f`, so
# Docker still refuses to delete anything a container is using.
#
# Build cache: drop everything not referenced by a remaining image. The cache
# behind sabc-web:latest (the slow pip-install layer) is kept, so normal
# rebuilds stay fast.
docker_image_id() {
    docker image inspect -f '{{.Id}}' "$1" 2>/dev/null || true
}

prune_docker_images() {
    local keep ref id tags removed=0
    keep=$(
        {
            docker ps -aq | xargs -r docker inspect -f '{{.Image}}'
            for ref in $($COMPOSE config --images 2>/dev/null) sabc-web:prev; do
                docker_image_id "$ref"
            done
        } | sort -u
    )
    if [ -z "$keep" ]; then
        echo "   ⚠️  Could not determine which images are in use — skipping image prune."
        return 0
    fi
    for id in $(docker images -q --no-trunc | sort -u); do
        printf '%s\n' "$keep" | grep -qxF "$id" && continue
        # Delete each tag, or the bare ID for untagged (<none>) images.
        tags=$(docker image inspect -f '{{range .RepoTags}}{{.}} {{end}}' "$id" 2>/dev/null || true)
        for ref in ${tags:-$id}; do
            if docker rmi "$ref" >/dev/null 2>&1; then
                removed=$((removed + 1))
                echo "   removed image $ref"
            fi
        done
    done
    echo "   ${removed} image reference(s) removed"
}

cleanup_host() {
    local before after
    before=$(df -Pm / | awk 'NR==2 {print $4}')
    echo "🧹 Cleaning up..."
    prune_docker_images || true
    # Belt-and-braces for untagged leftovers on the classic (overlay2) image
    # store; a no-op on the containerd store, which doesn't keep them.
    docker image prune -f >/dev/null 2>&1 || true
    docker builder prune -f >/dev/null 2>&1 || true
    sudo journalctl --vacuum-time=7d >/dev/null 2>&1 || true
    sudo apt clean >/dev/null 2>&1 || true
    after=$(df -Pm / | awk 'NR==2 {print $4}')
    echo "   Reclaimed $((after - before))MB — free space now: $(df -h / | awk 'NR==2 {print $4}')"
}
trap cleanup_host EXIT

echo "🚀 Starting deployment..."

# 0. Refuse to start a deploy that will fill the disk. A build needs room for
#    a full new image layer set; running out mid-build leaves a wedged docker
#    state that is far more annoying than an early abort.
FREE_MB=$(df -Pm / | awk 'NR==2 {print $4}')
echo "💽 Free disk: ${FREE_MB}MB"
if [ "$FREE_MB" -lt "$MIN_FREE_MB" ]; then
    echo "⚠️  Below ${MIN_FREE_MB}MB free — reclaiming space before building..."
    cleanup_host
    FREE_MB=$(df -Pm / | awk 'NR==2 {print $4}')
    if [ "$FREE_MB" -lt "$MIN_FREE_MB" ]; then
        echo "❌ Still only ${FREE_MB}MB free after cleanup. Aborting before the build." >&2
        echo "   Investigate with: docker system df && du -xh --max-depth=1 / 2>/dev/null | sort -h | tail" >&2
        exit 1
    fi
fi

# 1. Pull the latest code FIRST. This is read-only and atomic — if it fails
#    (rebase conflict, network blip, GitHub outage), we abort before touching
#    the running site.
echo "📥 Pulling latest code..."
git pull

# 2. Back up the running database before any state-mutating step.
BACKUP_DIR="$HOME/backups"
BACKUP_FILE="$BACKUP_DIR/sabc_$(date +%Y%m%d_%H%M%S).sql.gz"
mkdir -p "$BACKUP_DIR"

echo "💾 Backing up database..."
if $COMPOSE exec -T postgres pg_dump -U sabc_user sabc | gzip > "$BACKUP_FILE"; then
    BACKUP_SIZE=$(du -h "$BACKUP_FILE" | cut -f1)
    echo "✅ Backup saved: $BACKUP_FILE ($BACKUP_SIZE)"
else
    echo "❌ Backup failed! Aborting deployment."
    exit 1
fi

# Keep only last 10 backups
ls -t "$BACKUP_DIR"/sabc_*.sql.gz 2>/dev/null | tail -n +11 | xargs -r rm
echo "🗂️  Retained $(ls "$BACKUP_DIR"/sabc_*.sql.gz 2>/dev/null | wc -l) backups"

# 3. Tag the currently running image as :prev so a failed deploy can be rolled
#    back with `docker tag sabc-web:prev sabc-web:latest && $COMPOSE up -d --no-deps web`.
#    Safe on first deploy: the tag command no-ops if :latest doesn't exist.
echo "🏷️  Tagging current image for rollback..."
docker tag sabc-web:latest sabc-web:prev 2>/dev/null || echo "   (no current image to tag — first deploy)"

# 4. Build the new image while the old container keeps serving. Docker build
#    doesn't touch running containers, so the site stays up during this step.
#    No --no-cache: keeping the layer cache means rebuilds skip the python
#    install layer (60–120s saved) and only re-do COPY-and-after layers. If
#    a future change needs a clean build, override with: RESTART_NO_CACHE=1.
#    --pull re-fetches the python base image so OS-level security fixes
#    (openssl, glibc, ...) land on every deploy instead of being frozen at
#    whatever was cached the first time this droplet built the image.
echo "🔨 Building new image..."
if [ "${RESTART_NO_CACHE:-0}" = "1" ]; then
    $COMPOSE build --pull --no-cache web
else
    $COMPOSE build --pull web
fi

# 4.5 Fetch current images for the third-party services. `docker compose up`
#     never re-pulls an image that already exists locally, so without this
#     nginx/postgres/certbot stay on their first-ever download forever (that
#     is how production ended up on an nginx with known HTTP/2 RCEs). Pulling
#     only downloads; nothing running is touched until the `up` calls below.
echo "📥 Pulling service images..."
$COMPOSE pull nginx postgres certbot

# 4.6 Recreate postgres ONLY if its image changed (compose compares the image
#     ID and is a no-op otherwise). Tag is major-pinned (17-alpine), so this
#     is a patch-level upgrade on the same data directory. The backup from
#     step 2 already exists. The old web sees a few seconds of DB errors
#     while postgres restarts; --wait blocks until its healthcheck passes so
#     migrations below never race a starting database.
echo "🐘 Ensuring postgres is on the current image..."
$COMPOSE up -d --no-deps --wait postgres

# 5. Run migrations BEFORE swapping the web container, via a one-shot
#    container spun from the freshly built image. The OLD web container is
#    still serving traffic during this step — briefly against the NEW schema.
#    This requires migrations to be additive (expand-contract): column adds
#    and new tables are safe; destructive changes (column drops, renames,
#    NOT NULL adds without backfill) must be split across two deploys —
#    deploy #1 stops using the column, deploy #2 drops it.
#
#    If migration fails, the old web keeps serving and we abort BEFORE any
#    swap, so a broken migration never produces user-visible downtime.
#    --no-deps: postgres is already up (we just backed it up); don't restart it.
echo "📦 Running database migrations..."
$COMPOSE run --rm --no-deps -T web alembic upgrade head

echo "📊 Current migration version:"
$COMPOSE run --rm --no-deps -T web alembic current

# 6. Atomic swap of the WEB container only. --no-deps means nginx, postgres,
#    and certbot are untouched: TLS sessions survive, postgres connections
#    from the host survive, certbot's renewal schedule isn't perturbed.
#    Compose sends SIGTERM to the old web and waits up to stop_grace_period
#    (default 10s) for uvicorn to finish in-flight requests before SIGKILL.
echo "♻️  Recreating web container (nginx + postgres stay up)..."
$COMPOSE up -d --no-deps web

# 7. Wait for the new web to be healthy via direct container exec. Replaces
#    the previous blind `sleep 10` — exits as soon as the app is actually
#    ready, capped at HEALTH_TRIES seconds.
echo "⏳ Waiting for new web to pass internal health check..."
HEALTH_TRIES=30
for i in $(seq 1 "$HEALTH_TRIES"); do
    if $COMPOSE exec -T web curl -fsS http://localhost:8000/health >/dev/null 2>&1; then
        echo "✅ Web container healthy on attempt $i"
        break
    fi
    if [ "$i" -eq "$HEALTH_TRIES" ]; then
        echo "❌ Web container failed health check after $HEALTH_TRIES attempts. See docs/RUNBOOK.md for rollback."
        exit 1
    fi
    sleep 1
done

# 7.4 Bring nginx onto the current image and config.
#     - Validate the config first in a throwaway container (same mounts, no
#       published ports), so a broken nginx-https.conf aborts here while the
#       running nginx keeps serving.
#     - `up -d` recreates nginx only if its image tag changed (e.g. a version
#       bump in docker-compose.prod.yml), otherwise it is a no-op.
#     - Config changes need a RESTART, not `nginx -s reload`: the config is a
#       single-file bind mount, and `git pull` replaces the file (new inode),
#       so the running container keeps seeing the old file until restarted.
#       We compare contents and restart only when they differ (~1s blip).
echo "🧪 Validating nginx config..."
$COMPOSE run --rm --no-deps -T nginx nginx -t

echo "🌐 Ensuring nginx is on the current image..."
$COMPOSE up -d --no-deps nginx

nginx_config_stale() {
    local pair host_file container_file
    for pair in "nginx-https.conf:/etc/nginx/nginx.conf" \
                "security_headers.conf:/etc/nginx/security_headers.conf"; do
        host_file="${pair%%:*}"
        container_file="${pair#*:}"
        if ! docker exec "$NGINX_CONTAINER" cat "$container_file" 2>/dev/null \
                | cmp -s - "$host_file"; then
            return 0
        fi
    done
    return 1
}
if nginx_config_stale; then
    echo "   nginx config changed — restarting nginx to load it..."
    $COMPOSE restart nginx
fi
echo "   $(docker exec "$NGINX_CONTAINER" nginx -v 2>&1)"

# 7.5 Make sure nginx is actually running. This deploy only recreates `web`
#     (--no-deps), so a stopped nginx is invisible to every check above: the
#     app is perfectly healthy and the site is still completely unreachable.
#     re-cert.sh stopping nginx and failing before restarting it is exactly
#     how that happens. nginx being down is never intentional, so fix it.
echo "🔎 Verifying nginx is up..."
NGINX_STATE=$(docker inspect -f '{{.State.Status}}' "$NGINX_CONTAINER" 2>/dev/null || echo "missing")
if [ "$NGINX_STATE" != "running" ]; then
    echo "⚠️  nginx is '${NGINX_STATE}' — the site is unreachable regardless of app health."
    echo "   Starting it..."
    $COMPOSE up -d --no-deps nginx
    sleep 2
    NGINX_STATE=$(docker inspect -f '{{.State.Status}}' "$NGINX_CONTAINER" 2>/dev/null || echo "missing")
    if [ "$NGINX_STATE" != "running" ]; then
        echo "❌ nginx still '${NGINX_STATE}'. Its logs:" >&2
        docker logs --tail=30 "$NGINX_CONTAINER" 2>&1 | sed 's/^/   /' >&2
        exit 1
    fi
    echo "✅ nginx recovered."
else
    echo "✅ nginx running."
fi

# 8. Verify the public path through nginx still works end-to-end.
echo "🩺 External health check..."
EXT_HEALTH_TRIES=10
for i in $(seq 1 "$EXT_HEALTH_TRIES"); do
    if curl -fsS "$HEALTH_URL" >/dev/null; then
        echo "✅ External health check passed on attempt $i"
        break
    fi
    if [ "$i" -eq "$EXT_HEALTH_TRIES" ]; then
        echo "❌ External health check failed after $EXT_HEALTH_TRIES attempts." >&2
        echo "" >&2
        echo "   The app itself passed its internal check, so this is the edge, not the app." >&2
        echo "   Container states:" >&2
        $COMPOSE ps -a 2>&1 | sed 's/^/   /' >&2
        echo "   Last 20 lines of nginx:" >&2
        docker logs --tail=20 "$NGINX_CONTAINER" 2>&1 | sed 's/^/   /' >&2
        echo "" >&2
        echo "   'Connection refused' => nothing listening on :80 (nginx down)." >&2
        echo "   'Connection reset'   => port published but container behind it is dead." >&2
        echo "   '502 Bad Gateway'    => nginx up, cannot reach web:8000." >&2
        echo "   See docs/RUNBOOK.md for rollback." >&2
        exit 1
    fi
    sleep 2
done

# 9. Host hygiene runs from the EXIT trap defined at the top, so it happens
#    on failed deploys too — that is where the disk actually leaks.

echo ""
echo "✅ Deployment complete!"
echo "🌐 Application: https://saustinbc.com"
echo "📊 Check logs: $COMPOSE logs -f web"
echo "↩️  Rollback steps: docs/RUNBOOK.md"

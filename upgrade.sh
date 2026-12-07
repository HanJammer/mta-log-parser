#!/usr/bin/env bash
# Upgrade this fork in place: pull the code from git and rebuild the image.
# It never pulls the Docker Hub image drlight17/mta-log-parser - that is the upstream project, a different
# application with its own data model.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

if docker compose version >/dev/null 2>&1; then DC=(docker compose); else DC=(docker-compose); fi

# Older instructions copied build/Dockerfile and build/docker-compose.yaml over the root files; such unchanged
# copies are restored so that "git pull" can update them.
for f in Dockerfile docker-compose.yaml; do
    if [ -f "build/$f" ] && ! git diff --quiet -- "$f" && cmp -s "$f" "build/$f"; then
        git checkout -- "$f"
    fi
done
if grep -Eq '^[[:space:]]*image:[[:space:]]*["'"'"']?drlight17/' docker-compose.yaml; then
    echo "docker-compose.yaml uses the upstream image drlight17/mta-log-parser - restore this repository's file first" >&2
    echo "(git checkout -- docker-compose.yaml), keeping your own changes elsewhere." >&2
    exit 1
fi

git pull --ff-only
"${DC[@]}" build --pull
"${DC[@]}" up -d
echo "Running version: $(docker exec mta-log-parser python -c 'from mlp.main import VERSION; print(VERSION)' 2>/dev/null || echo '?')"

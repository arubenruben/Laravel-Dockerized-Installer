#!/bin/sh
# Generates a v2 project with a running API and checks that it can be deployed:
# its production image builds, and Compose accepts the stacks.
#
#   sh tests/smoke.sh http://localhost:8000 'starter_kit=vue&db=sqlite&queue=sync'
set -eu

api="$1"
query="$2"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

echo "==> Generating a project: $query"
curl -sS --fail-with-body --max-time 1200 -o "$work/project.zip" "$api/v2/new-inertia?app_name=smoke&$query" || {
    cat "$work/project.zip"
    exit 1
}
unzip -q "$work/project.zip" -d "$work"
cd "$work/smoke"

for env in stage prod; do
    echo "==> Checking docker-compose.$env.yml"
    # The example file lists the required variables, with empty values.
    sed -E 's/^([A-Z_]+)=$/\1=dummy/' ".env.$env.example" > "$work/$env.env"
    docker compose --env-file "$work/$env.env" -f "docker-compose.$env.yml" config --quiet
done

echo "==> Building the production image"
docker build -t installer-smoke .

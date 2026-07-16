#!/usr/bin/env bash

set -e

cd "$(dirname "$0")"
echo "start akkoma..."
docker compose up -d
sleep 3
docker compose ps

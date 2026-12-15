#!/bin/sh
# Run from an empty working directory. This script never builds or boots a simulator.
set -eu
example=$(CDPATH='' cd "$(dirname "$0")" && pwd)
if [ -e apps/tick ] || [ -L apps/tick ]; then
    echo 'apps/tick already exists. Choose a fresh working directory.' >&2
    exit 1
fi
export KIT_APPLE_REMOTE=0
apple init tick --platforms ios
cp -R "$example/App" apps/tick/App
sed 's/^dir = "Core"$/dir = "App"/' apps/tick/apple.toml > apps/tick/apple.toml.new
grep -q '^dir = "App"$' apps/tick/apple.toml.new
mv apps/tick/apple.toml.new apps/tick/apple.toml
apple swift check apps/tick/Core

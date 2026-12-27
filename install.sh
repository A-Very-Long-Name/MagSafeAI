#!/bin/sh
set -eu
cd "$(dirname "$0")"
./build.sh
exec ./magsafe-ai install "$@"

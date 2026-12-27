#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 022
mkdir -p bin
owner=$(/usr/bin/id -u)
test "$owner" -ge 500 || { echo "Build as the login user" >&2; exit 1; }
compile() {
    /usr/bin/clang -std=gnu11 -Wall -Wextra -Werror -O2 -fstack-protector-strong -D_FORTIFY_SOURCE=2 -DOWNER_UID="$owner" "$@"
}
compile -o bin/probe native/probe.c native/device.c native/power.c -framework CoreFoundation -framework IOKit
compile -o bin/guard native/guard.c native/device.c native/power.c -framework CoreFoundation -framework IOKit
if test -f native/events.m; then
    compile -fobjc-arc -o bin/events native/events.m native/power.c -framework Cocoa -framework CoreServices -framework IOKit -framework ApplicationServices
fi
/usr/bin/codesign --verify --strict bin/guard

./native/build-cards.sh

#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 022
app="bin/MagSafeAI Cards.app"
mkdir -p "$app/Contents/MacOS"
cp native/CardsInfo.plist "$app/Contents/Info.plist"
/usr/bin/clang -std=gnu11 -fobjc-arc -fstack-protector-strong -D_FORTIFY_SOURCE=2 -O2 -Wall -Wextra -Werror native/cards.m -o "$app/Contents/MacOS/MagSafeAI Cards" -framework Cocoa -framework ApplicationServices
/usr/bin/codesign --force --sign - --identifier local.magsafeai.cards --timestamp=none "$app"
/usr/bin/codesign --verify --strict "$app"

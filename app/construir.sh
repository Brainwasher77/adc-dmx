#!/bin/bash
# Compila dist/Luces ADC.app y los archivos de la versión. Solo en Mac.
set -euo pipefail
cd "$(dirname "$0")/.."
V=$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' luces.py)
A="dist/Luces ADC.app"
rm -rf dist && mkdir -p "$A/Contents/MacOS" "$A/Contents/Resources" dist/t.iconset
for ARQ in arm64 x86_64; do
  swiftc -O -target $ARQ-apple-macos11.0 app/main.swift -o dist/$ARQ
done
lipo -create dist/arm64 dist/x86_64 -output "$A/Contents/MacOS/LucesADC"
sed "s/__VERSION__/$V/g" app/Info.plist > "$A/Contents/Info.plist"
cp luces.py "$A/Contents/Resources/"
for T in 16 32 128 256 512; do
  sips -z $T $T app/icono.png --out dist/t.iconset/icon_${T}x${T}.png >/dev/null
  sips -z $((T*2)) $((T*2)) app/icono.png --out dist/t.iconset/icon_${T}x${T}@2x.png >/dev/null
done
iconutil -c icns dist/t.iconset -o "$A/Contents/Resources/icono.icns"
codesign --force --deep -s - "$A"
codesign --verify --strict "$A"
ditto -c -k --keepParent "$A" dist/Luces-ADC.zip
cp luces.py dist/luces.py
printf '{"version":"%s","sha256":"%s"}\n' "$V" "$(shasum -a 256 luces.py | cut -d' ' -f1)" > dist/version.json
rm -rf dist/arm64 dist/x86_64 dist/t.iconset
echo "Lista la versión $V"

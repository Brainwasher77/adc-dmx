#!/bin/bash
# Instala Luces ADC:
#   curl -fsSL https://raw.githubusercontent.com/Brainwasher77/luces-adc/main/instalar.sh | bash
set -euo pipefail
URL="${LUCES_ZIP:-https://github.com/Brainwasher77/luces-adc/releases/latest/download/Luces-ADC.zip}"
[ "$(uname)" = Darwin ] || { echo "Luces ADC es solo para Mac."; exit 1; }
D=/Applications; [ -w "$D" ] || { D="$HOME/Applications"; mkdir -p "$D"; }
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
echo "Bajando Luces ADC…"
curl -fL# "$URL" -o "$T/app.zip"
ditto -xk "$T/app.zip" "$T"
codesign --verify --strict "$T/Luces ADC.app"
osascript -e 'if application id "com.brainwasher77.lucesadc" is running then tell application id "com.brainwasher77.lucesadc" to quit' >/dev/null 2>&1 || true
sleep 1
rm -rf "$D/Luces ADC.app"
mv "$T/Luces ADC.app" "$D/"
echo "Listo: $D/Luces ADC.app"
open "$D/Luces ADC.app"

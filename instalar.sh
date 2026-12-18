#!/bin/bash
# Instala ADC-DMX:
#   curl -fsSL https://raw.githubusercontent.com/Brainwasher77/adc-dmx/main/instalar.sh | bash
set -euo pipefail
URL="${LUCES_ZIP:-https://github.com/Brainwasher77/adc-dmx/releases/latest/download/ADC-DMX.zip}"
[ "$(uname)" = Darwin ] || { echo "ADC-DMX es solo para Mac."; exit 1; }
D=/Applications; [ -w "$D" ] || { D="$HOME/Applications"; mkdir -p "$D"; }
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
echo "Bajando ADC-DMX…"
curl -fL# "$URL" -o "$T/app.zip"
ditto -xk "$T/app.zip" "$T"
codesign --verify --strict "$T/ADC-DMX.app"
osascript -e 'if application id "com.brainwasher77.adcdmx" is running then tell application id "com.brainwasher77.adcdmx" to quit' >/dev/null 2>&1 || true
sleep 1
rm -rf "$D/ADC-DMX.app"
mv "$T/ADC-DMX.app" "$D/"
echo "Listo: $D/ADC-DMX.app"
open "$D/ADC-DMX.app"

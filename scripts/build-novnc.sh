#!/usr/bin/env bash
# Rebuild the bundled noVNC client the live view embeds (packages/zivo-browser/src/zivo_browser/vendor/novnc.js).
# Pinned version; the output is committed so the Python package needs no Node at install time.
set -euo pipefail
VERSION="${NOVNC_VERSION:-1.7.0}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
cd "$WORK"
npm init -y >/dev/null
npm install --silent --no-audit --no-fund "@novnc/novnc@${VERSION}" esbuild@0.25 >/dev/null
printf 'import RFB from "@novnc/novnc";\nwindow.RFB = RFB;\nwindow.dispatchEvent(new Event("novnc-ready"));\n' > entry.mjs
npx esbuild entry.mjs --bundle --minify --format=esm --target=es2022 --legal-comments=none --outfile=novnc.js
OUT="$ROOT/packages/zivo-browser/src/zivo_browser/vendor"
{ printf '/* noVNC %s (MPL-2.0), https://github.com/novnc/noVNC - bundled by scripts/build-novnc.sh */\n' "$VERSION"; cat novnc.js; } > "$OUT/novnc.js"
cp node_modules/@novnc/novnc/LICENSE.txt "$OUT/NOVNC-LICENSE.txt"
echo "wrote $OUT/novnc.js ($(wc -c < "$OUT/novnc.js") bytes)"

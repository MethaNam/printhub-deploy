#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# สำเนา PrintHub Deploy ไป GitHub repo อื่น + เปิด GitHub Pages
# ใช้:  scripts/publish-to-repo.sh OWNER/REPO [--canonical]
#   --canonical  = ตั้ง repo นี้เป็น upstream หลัก (แก้ WEB_UPSTREAM ใน agent + README)
# ต้องมีสิทธิ์ push ที่ repo ปลายทางก่อน (admin ของ repo หรือ collaborator)
# ---------------------------------------------------------------------------
set -euo pipefail
REPO="${1:?usage: publish-to-repo.sh OWNER/REPO [--canonical]}"
CANONICAL="${2:-}"
OWNER="${REPO%%/*}"
OWNER_LC="$(echo "$OWNER" | tr '[:upper:]' '[:lower:]')"
NAME="${REPO##*/}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

echo "▸ target repo : $REPO"
git remote remove target >/dev/null 2>&1 || true
git remote add target "https://github.com/$REPO.git"

echo "▸ pushing main…"
git push target main

echo "▸ enabling GitHub Pages (branch main, path /)…"
gh api -X POST "repos/$REPO/pages" -f "source[branch]=main" -f "source[path]=/" >/dev/null 2>&1 || \
  gh api -X PUT "repos/$REPO/pages" -f "source[branch]=main" -f "source[path]=/" >/dev/null

PAGES_URL="https://$OWNER_LC.github.io/$NAME/"
echo "▸ pages URL   : $PAGES_URL"

if [ "$CANONICAL" = "--canonical" ]; then
  echo "▸ ตั้ง $PAGES_URL เป็น upstream หลัก…"
  python3 - "$PAGES_URL" <<'PY'
import re, sys, pathlib
url = sys.argv[1]
root = pathlib.Path(".")
p = root / "agent" / "printhub_agent.py"
t = p.read_text(encoding="utf-8")
t = t.replace('os.environ.get("PRINTHUB_WEB_UPSTREAM") or "https://methanam.github.io/printhub-deploy/"',
              f'os.environ.get("PRINTHUB_WEB_UPSTREAM") or "{url}"')
p.write_text(t, encoding="utf-8")
p = root / "agent" / "PrintHubAgent.ps1"
t = p.read_text(encoding="utf-8")
t = t.replace('$WebUpstream = "https://methanam.github.io/printhub-deploy/"',
              f'$WebUpstream = "{url}"')
p.write_text(t, encoding="utf-8")
p = root / "README.md"
t = p.read_text(encoding="utf-8").replace("https://methanam.github.io/printhub-deploy/", url)
p.write_text(t, encoding="utf-8")
PY
  git -c user.name="$(git config user.name)" -c user.email="$(git config user.email)" \
      commit -qam "Point default upstream at $PAGES_URL" || true
  git push target main
  git push origin main || true
fi

echo "✓ done — รอ Pages build ~1 นาที แล้วเช็ค: $PAGES_URL"

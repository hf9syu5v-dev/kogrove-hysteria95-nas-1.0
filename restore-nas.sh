#!/usr/bin/env bash
set -euo pipefail
export PATH="/usr/local/bin:/usr/local/sbin:/var/packages/ContainerManager/target/usr/bin:/var/packages/Docker/target/usr/bin:/opt/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH"
trap 'echo "[Hysteria95-NAS RESTORE ERROR] Line $LINENO (rc=$?): $BASH_COMMAND" >&2' ERR

REPO="hf9syu5v-dev/kogrove-hysteria95-nas-1.0"
REF="v1.0.0"
PROXY_URL="${PROXY_URL:-http://192.168.123.2:7890}"
CONTAINER="${CONTAINER:-hysteria95-nas}"
DATA_DIR="${DATA_DIR:-/volume1/docker/hysteria95}"
UI_PORT="${UI_PORT:-9595}"
GITHUB_TOKEN="${GITHUB_TOKEN:-}"

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run with sudo: sudo bash restore-nas.sh" >&2
  exit 1
fi

WORK_DIR=$(mktemp -d /tmp/h95_gh_restore_XXXXXX)
cleanup() { rm -rf "$WORK_DIR"; }
trap cleanup EXIT

echo "=== Hysteria95 NAS 1.0 Direct GitHub Recovery ($REPO @ $REF) ==="
TAR_FILE="$WORK_DIR/repo.tar.gz"
DL_OK=0
for URL in \
  "https://github.com/$REPO/archive/refs/tags/$REF.tar.gz" \
  "https://github.com/$REPO/archive/refs/heads/$REF.tar.gz" \
  "https://github.com/$REPO/archive/refs/heads/main.tar.gz"; do
  CURL_ARGS=(-fsSL -m 45 -o "$TAR_FILE")
  if [ -n "$GITHUB_TOKEN" ]; then CURL_ARGS+=(-H "Authorization: Bearer $GITHUB_TOKEN"); fi
  if [ -n "$PROXY_URL" ] && curl "${CURL_ARGS[@]}" -x "$PROXY_URL" "$URL" 2>/dev/null; then
    DL_OK=1; break
  fi
  if curl "${CURL_ARGS[@]}" "$URL" 2>/dev/null; then
    DL_OK=1; break
  fi
done
if [ "$DL_OK" -ne 1 ]; then
  echo "Failed to download $REPO from GitHub. Export GITHUB_TOKEN or PROXY_URL and retry." >&2
  exit 1
fi

mkdir -p "$WORK_DIR/src"
tar -xzf "$TAR_FILE" -C "$WORK_DIR/src" --strip-components=1

if [ -f "$WORK_DIR/src/MANIFEST.sha256" ] && command -v sha256sum >/dev/null 2>&1; then
  echo "[1/5] Verifying SHA-256 checksums..."
  (cd "$WORK_DIR/src" && sha256sum -c MANIFEST.sha256)
fi

PY_BIN=$(command -v python3 || command -v python || true)
echo "[2/5] Ensuring golang:alpine builder image..."
if ! docker image inspect golang:alpine >/dev/null 2>&1; then
  if [ -n "$PY_BIN" ] && [ -f "$WORK_DIR/src/scripts/upgrade_singbox.py" ]; then
    PYTHONPATH="$WORK_DIR/src/scripts" "$PY_BIN" -c 'import sys, upgrade_singbox; upgrade_singbox.ensure_builder_image("golang:alpine", proxy_url=sys.argv[1])' "$PROXY_URL"
  else
    docker pull golang:alpine
  fi
fi

echo "[3/5] Building Hysteria95-NAS 1.0 image..."
BUILD_ARGS=(--network host)
if [ -n "$PROXY_URL" ]; then
  BUILD_ARGS+=(--build-arg "HTTP_PROXY=$PROXY_URL" --build-arg "HTTPS_PROXY=$PROXY_URL")
fi
docker build "${BUILD_ARGS[@]}" -t hysteria95-nas:latest "$WORK_DIR/src/nas_build"

echo "[4/5] Syncing persistent assets & upgrader to $DATA_DIR..."
mkdir -p "$DATA_DIR" "$DATA_DIR/bin" "$DATA_DIR/rules"
docker rm -f h95_probe >/dev/null 2>&1 || true
docker create --name h95_probe hysteria95-nas:latest >/dev/null
docker cp h95_probe:/app/sing-box "$DATA_DIR/bin/sing-box"
chmod 0755 "$DATA_DIR/bin/sing-box"
docker cp h95_probe:/app/rules/. "$DATA_DIR/rules/" 2>/dev/null || true
docker rm -f h95_probe >/dev/null 2>&1 || true
cp -f "$WORK_DIR/src/scripts/upgrade_singbox.py" "$DATA_DIR/upgrade_singbox.py"
chmod 0755 "$DATA_DIR/upgrade_singbox.py"

if [ -n "$PY_BIN" ] && [ ! -f "$DATA_DIR/config.json" ]; then
  "$PY_BIN" -c 'import json, sys; json.dump({"mode":"rule","tun":False,"tun_enable":False,"lan_only":True,"dns_port":53,"mixed_port":2080,"clash_port":9090,"upstream_proxy":sys.argv[2],"dns_strategy":"ipv4_only","auto_upgrade":True,"nodes":[]}, open(sys.argv[1],"w"), indent=2)' "$DATA_DIR/config.json" "$PROXY_URL"
fi

echo "[5/5] Stopping conflicting containers & launching $CONTAINER..."
docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
while IFS="|" read -r OLD_CID OLD_NAME OLD_IMAGE; do
  [ -z "$OLD_CID" ] && continue
  if echo "${OLD_NAME}|${OLD_IMAGE}" | grep -qiE "hysteria95|hysteria-95"; then
    docker rm -f "$OLD_CID" >/dev/null 2>&1 || true
  fi
done < <(docker ps -a --format "{{.ID}}|{{.Names}}|{{.Image}}" 2>/dev/null || true)

docker run -d \
  --name "$CONTAINER" \
  --net=host \
  --privileged \
  --restart=always \
  -v "$DATA_DIR:/etc/singbox-nas" \
  -v "$DATA_DIR/bin/sing-box:/app/sing-box" \
  -v /var/run/docker.sock:/var/run/docker.sock \
  hysteria95-nas:latest

sleep 2
curl -fsS -m 5 "http://127.0.0.1:$UI_PORT/" | grep -q "Hysteria95-NAS"
NAS_LAN=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}' || true)
if [ -z "$NAS_LAN" ]; then NAS_LAN=$(hostname -i 2>/dev/null | awk '{print $1}' || true); fi
if [ -z "$NAS_LAN" ]; then NAS_LAN="192.168.123.186"; fi
echo "Hysteria95 NAS 1.0 restored cleanly! Open http://${NAS_LAN}:${UI_PORT}/"

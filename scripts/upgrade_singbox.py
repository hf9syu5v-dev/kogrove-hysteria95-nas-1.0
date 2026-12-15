#!/usr/bin/env python3
"""Hysteria95-NAS sing-box slim kernel auto-upgrader (Pure ASCII)."""

import argparse
import datetime
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_PROXY = "http://192.168.123.2:7890"
DEFAULT_CONTAINER = "hysteria95-nas"
DEFAULT_DATA_DIR = "/volume1/docker/hysteria95"
DEFAULT_GO_IMAGE = "golang:alpine"
GO_MIRRORS = (
    "docker.1ms.run/library/golang:alpine",
    "docker.m.daocloud.io/library/golang:alpine",
    "docker.xuanyuan.me/library/golang:alpine",
    "hub.rat.dev/library/golang:alpine",
)
SYNOLOGY_PATH_PREFIX = (
    "/usr/local/bin:/usr/local/sbin:"
    "/var/packages/ContainerManager/target/usr/bin:"
    "/var/packages/Docker/target/usr/bin:/opt/bin"
)
GITHUB_LATEST_API = "https://api.github.com/repos/SagerNet/sing-box/releases/latest"
SLIM_TAGS = "with_gvisor,with_quic,with_clash_api"
QUOTE_TAIL = "\"'\u201d\u2019)]"

RULE_URLS = {
    "geosite-cn.srs": "https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-cn.srs",
    "geoip-cn.srs": "https://raw.githubusercontent.com/SagerNet/sing-geoip/rule-set/geoip-cn.srs",
    "geosite-ads.srs": "https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-category-ads-all.srs",
}

MSG_CHECKING_VER = "\u6b63\u5728\u68c0\u67e5\u5f53\u524d sing-box \u5185\u6838\u7248\u672c\u4e0e\u8fdc\u7a0b\u6700\u65b0\u53d1\u5e03..."
MSG_CUR_VER = "\u5f53\u524d\u5185\u6838\u7248\u672c\uff1a{ver}"
MSG_LATEST_VER = "\u8fdc\u7a0b\u6700\u65b0\u7248\u672c\uff1a{ver}"
MSG_UP_TO_DATE = "\u5f53\u524d\u5185\u6838\u5df2\u662f\u6700\u65b0\u7248\u672c\uff0c\u65e0\u9700\u5347\u7ea7\u3002"
MSG_START_BUILD = "\u5f00\u59cb\u901a\u8fc7\u4ee3\u7406 {proxy} \u5728\u5bb9\u5668\u5185\u7cbe\u7b80\u7f16\u8bd1 sing-box {tag}..."
MSG_BUILD_OK = "\u7cbe\u7b80\u5185\u6838\u7f16\u8bd1\u5e76\u6821\u9a8c\u901a\u8fc7\uff1a{ver}\uff08{size_mb:.2f} MB\uff09"
MSG_SWAP_OK = "\u5df2\u5b8c\u6210\u5185\u6838\u70ed\u66ff\u6362\u5e76\u91cd\u542f\u5bb9\u5668 {container}\u3002"
MSG_HEALTH_OK = "\u5bb9\u5668\u8fd0\u884c\u6b63\u5e38\uff0c\u63a7\u5236\u53f0\u4e0e\u65b0\u5185\u6838\u9a8c\u8bc1\u901a\u8fc7\u3002"
MSG_ROLLBACK = "\u68c0\u6d4b\u5230\u5bb9\u5668\u542f\u52a8\u5f02\u5e38\uff0c\u6b63\u5728\u56de\u6eda\u81f3\u5907\u4efd\u5185\u6838..."
MSG_RULES_OK = "\u79bb\u7ebf .srs \u89c4\u5219\u5df2\u66f4\u65b0\uff1a{name}"
MSG_CRON_OK = "\u5df2\u6ce8\u518c\u6bcf\u5468\u81ea\u52a8\u5347\u7ea7\u8ba1\u5212\u4efb\u52a1\uff1a{path}"
MSG_PROXY_WARN = "\u4ee3\u7406\u8bf7\u6c42\u5931\u8d25\uff0c\u8bf7\u786e\u8ba4 {proxy} \u53ef\u7528\uff1a{err}"


def setup_stdio():
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print("[{0}] {1}".format(ts, msg), flush=True)


def ensure_synology_path():
    cur_path = os.environ.get("PATH", "")
    if "/usr/local/bin" not in cur_path.split(":"):
        os.environ["PATH"] = SYNOLOGY_PATH_PREFIX + (":" + cur_path if cur_path else "")


def run_cmd(cmd, check=True, capture=True, env=None):
    ensure_synology_path()
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=merged_env,
    )
    if check and proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError("Command failed ({0}): {1}".format(proc.returncode, err_msg))
    return proc


def normalize_ver(raw):
    if not raw:
        return ""
    cleaned = raw.strip().strip(QUOTE_TAIL)
    match = re.search(r"(\d+\.\d+\.\d+(?:-[0-9A-Za-z.\-]+)?)", cleaned)
    if match:
        return match.group(1)
    return ""


def parse_semver(ver):
    norm = normalize_ver(ver)
    if not norm:
        return (0, 0, 0, "")
    base, _, pre = norm.partition("-")
    parts = [int(p) for p in base.split(".")[:3]]
    while len(parts) < 3:
        parts.append(0)
    # Stable release sorts higher than prerelease
    pre_key = (1, "") if not pre else (0, pre)
    return (parts[0], parts[1], parts[2], pre_key)


def build_opener(proxy_url):
    handlers = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    return urllib.request.build_opener(*handlers)


def fetch_latest_tag(proxy_url, timeout=20):
    opener = build_opener(proxy_url)
    req = urllib.request.Request(
        GITHUB_LATEST_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "Hysteria95-NAS-Upgrader/1.0",
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise RuntimeError(MSG_PROXY_WARN.format(proxy=proxy_url or "direct", err=str(exc)))
    tag = str(payload.get("tag_name", "")).strip()
    if not tag:
        raise RuntimeError("GitHub API returned empty tag_name")
    return tag if tag.startswith("v") else "v" + tag


def read_json_file(path):
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


def write_json_atomic(path, data):
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=True)
        fh.write("\n")
    os.replace(tmp_path, path)


def detect_current_version(bin_path, config_path):
    if os.path.exists(bin_path) and os.access(bin_path, os.X_OK):
        try:
            proc = run_cmd([bin_path, "version"], check=False)
            ver = normalize_ver(proc.stdout)
            if ver:
                return ver
        except Exception:
            pass
    cfg = read_json_file(config_path)
    ver = normalize_ver(str(cfg.get("last_core_ver", "")))
    return ver or "unknown"


def parse_host_port(raw_url):
    if not raw_url:
        return None, None
    val = raw_url.strip()
    if "://" not in val:
        val = "http://" + val
    parsed = urllib.parse.urlparse(val)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return host, port


def detect_dockerd_proxy(pull_output=""):
    m = re.search(r"proxyconnect tcp:\s*dial tcp\s+(\[[^\]]+\]|[^:\s]+):(\d+)", pull_output or "")
    if m:
        return m.group(1).strip("[]"), int(m.group(2))
    info = run_cmd(["docker", "info", "--format", "{{.HTTPProxy}}|{{.HTTPSProxy}}"], check=False)
    if info.returncode == 0 and info.stdout:
        for candidate in info.stdout.strip().split("|"):
            h, p = parse_host_port(candidate)
            if h and p:
                return h, p
    return None, None


class TransientProxyRelay(object):
    """Lightweight TCP forwarder to bridge a stale local dockerd proxy port to a working upstream proxy."""

    def __init__(self, listen_port, target_host, target_port):
        self.listen_port = int(listen_port)
        self.target_host = target_host
        self.target_port = int(target_port)
        self._stop_event = threading.Event()
        self._srv = None
        self._thread = None
        self.bound_port = None

    def _pipe(self, src, dst):
        try:
            while not self._stop_event.is_set():
                data = src.recv(32768)
                if not data:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except Exception:
                        pass
                    break
                dst.sendall(data)
        except Exception:
            for s in (src, dst):
                try:
                    s.close()
                except Exception:
                    pass

    def _handle_client(self, client_sock):
        try:
            upstream = socket.create_connection((self.target_host, self.target_port), timeout=15)
        except Exception:
            try:
                client_sock.close()
            except Exception:
                pass
            return
        try:
            t1 = threading.Thread(target=self._pipe, args=(client_sock, upstream), daemon=True)
            t2 = threading.Thread(target=self._pipe, args=(upstream, client_sock), daemon=True)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        finally:
            for s in (client_sock, upstream):
                try:
                    s.close()
                except Exception:
                    pass

    def _serve(self):
        while not self._stop_event.is_set():
            try:
                client_sock, _ = self._srv.accept()
            except socket.timeout:
                continue
            except Exception:
                break
            t = threading.Thread(target=self._handle_client, args=(client_sock,), daemon=True)
            t.start()

    def start(self, bind_host="0.0.0.0"):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((bind_host, self.listen_port))
        srv.listen(64)
        srv.settimeout(0.5)
        self._srv = srv
        self.bound_port = srv.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop_event.set()
        if self._srv is not None:
            try:
                self._srv.close()
            except Exception:
                pass
            self._srv = None
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()


def _pull_with_mirrors(go_image):
    pull = run_cmd(["docker", "pull", go_image], check=False, capture=True)
    if pull.returncode == 0:
        return True, ""
    err_text = (pull.stderr or "") + "\n" + (pull.stdout or "")
    if go_image == DEFAULT_GO_IMAGE and "proxyconnect tcp:" not in err_text:
        for mirror in GO_MIRRORS:
            m_pull = run_cmd(["docker", "pull", mirror], check=False, capture=False)
            if m_pull.returncode == 0:
                run_cmd(["docker", "tag", mirror, go_image], check=True)
                run_cmd(["docker", "rmi", mirror], check=False)
                return True, ""
    return False, err_text


def ensure_builder_image(go_image, proxy_url=DEFAULT_PROXY):
    insp = run_cmd(["docker", "image", "inspect", go_image], check=False)
    if insp.returncode == 0:
        return
    ok, err_text = _pull_with_mirrors(go_image)
    if ok:
        return

    stale_host, stale_port = detect_dockerd_proxy(err_text)
    target_host, target_port = parse_host_port(proxy_url)
    if (
        stale_port
        and target_host
        and target_port
        and not (target_host in ("127.0.0.1", "localhost") and stale_port == target_port)
        and (stale_host != target_host or stale_port != target_port)
    ):
        log("[INFO] Detected dead Docker daemon proxy {0}:{1}; temporarily bridging :{1} -> {2}:{3}...".format(
            stale_host or "0.0.0.0", stale_port, target_host, target_port
        ))
        try:
            with TransientProxyRelay(stale_port, target_host, target_port):
                p2 = run_cmd(["docker", "pull", go_image], check=False, capture=False)
                if p2.returncode == 0:
                    log("[NOTE] Docker daemon still points to {0}:{1}; update Container Manager -> Settings -> Proxy to {2} later.".format(
                        stale_host or "0.0.0.0", stale_port, proxy_url
                    ))
                    return
                if go_image == DEFAULT_GO_IMAGE:
                    for mirror in GO_MIRRORS:
                        mp = run_cmd(["docker", "pull", mirror], check=False, capture=False)
                        if mp.returncode == 0:
                            run_cmd(["docker", "tag", mirror, go_image], check=True)
                            run_cmd(["docker", "rmi", mirror], check=False)
                            log("[NOTE] Docker daemon still points to {0}:{1}; update Container Manager -> Settings -> Proxy to {2} later.".format(
                                stale_host or "0.0.0.0", stale_port, proxy_url
                            ))
                            return
        except OSError as exc:
            log("[WARN] Could not bind temporary relay on :{0}: {1}".format(stale_port, exc))

    raise RuntimeError("Unable to pull builder image: {0}".format(go_image))


def compile_slim_singbox(target_tag, proxy_url, out_dir, go_image=DEFAULT_GO_IMAGE):
    ver_num = normalize_ver(target_tag)
    if not ver_num:
        raise ValueError("Invalid target version tag: {0}".format(target_tag))
    tag = target_tag if target_tag.startswith("v") else "v" + ver_num
    ensure_builder_image(go_image, proxy_url=proxy_url)
    src_url = "https://github.com/SagerNet/sing-box/archive/refs/tags/{0}.tar.gz".format(tag)
    ldflags = "-s -w -X github.com/sagernet/sing-box/constant.Version={0}".format(ver_num)
    shell_script = (
        "set -euo pipefail; "
        "apk add --no-cache curl tar ca-certificates >/dev/null || "
        "(sed -i 's/dl-cdn.alpinelinux.org/mirrors.aliyun.com/g' /etc/apk/repositories && "
        "env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy apk add --no-cache curl tar ca-certificates >/dev/null); "
        "ARCH=$(uname -m); case \"$ARCH\" in x86_64|amd64) GOARCH_VAL=amd64;; aarch64|arm64) GOARCH_VAL=arm64;; *) GOARCH_VAL=amd64;; esac; "
        "mkdir -p /src; "
        "curl -fsSL '{src_url}' -o /tmp/sb.tar.gz; "
        "tar -xzf /tmp/sb.tar.gz -C /src --strip-components=1; "
        "cd /src; "
        "CGO_ENABLED=0 GOOS=linux GOARCH=$GOARCH_VAL GOTOOLCHAIN=auto "
        "go build -v -trimpath -tags '{tags}' -ldflags '{ldflags}' -o /out/sing-box.new ./cmd/sing-box; "
        "chmod +x /out/sing-box.new; "
        "/out/sing-box.new version"
    ).format(src_url=src_url, tags=SLIM_TAGS, ldflags=ldflags)

    cmd = [
        "docker",
        "run",
        "--rm",
        "--net=host",
        "-e",
        "HTTP_PROXY={0}".format(proxy_url),
        "-e",
        "HTTPS_PROXY={0}".format(proxy_url),
        "-e",
        "http_proxy={0}".format(proxy_url),
        "-e",
        "https_proxy={0}".format(proxy_url),
        "-e",
        "GOPROXY=https://proxy.golang.org,direct",
        "-v",
        "{0}:/out".format(out_dir),
        go_image,
        "sh",
        "-c",
        shell_script,
    ]
    run_cmd(cmd, check=True, capture=False)
    built_path = os.path.join(out_dir, "sing-box.new")
    if not os.path.exists(built_path):
        raise RuntimeError("Compiled binary missing at {0}".format(built_path))
    size_bytes = os.path.getsize(built_path)
    if size_bytes < 4 * 1024 * 1024:
        raise RuntimeError("Compiled binary suspiciously small: {0} bytes".format(size_bytes))
    ver_proc = run_cmd([built_path, "version"], check=True)
    verified_ver = normalize_ver(ver_proc.stdout) or ver_num
    return built_path, verified_ver, size_bytes


def refresh_srs_rules(rules_dir, proxy_url, container_name):
    os.makedirs(rules_dir, exist_ok=True)
    opener = build_opener(proxy_url)
    for filename, url in RULE_URLS.items():
        req = urllib.request.Request(url, headers={"User-Agent": "Hysteria95-NAS-Upgrader/1.0"})
        with opener.open(req, timeout=30) as resp:
            blob = resp.read()
        if len(blob) < 128:
            raise RuntimeError("Downloaded rule {0} too small".format(filename))
        dest = os.path.join(rules_dir, filename)
        tmp = dest + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(blob)
        os.replace(tmp, dest)
        log(MSG_RULES_OK.format(name=filename))
        # Also copy inside container if running without /app/rules mount
        run_cmd(["docker", "cp", dest, "{0}:/app/rules/{1}".format(container_name, filename)], check=False)


def container_has_bin_mount(container_name, bin_path):
    proc = run_cmd(
        ["docker", "inspect", "-f", "{{range .Mounts}}{{.Source}}->{{.Destination}};{{end}}", container_name],
        check=False,
    )
    if proc.returncode != 0:
        return False
    expected = "{0}->/app/sing-box".format(bin_path)
    return expected in proc.stdout


def wait_container_healthy(container_name, ui_port=9595, timeout_sec=15):
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        proc = run_cmd(["docker", "inspect", "-f", "{{.State.Running}}", container_name], check=False)
        if proc.returncode == 0 and proc.stdout.strip() == "true":
            try:
                req = urllib.request.Request("http://127.0.0.1:{0}/".format(ui_port))
                with urllib.request.urlopen(req, timeout=2) as resp:
                    if 200 <= resp.status < 500:
                        return True
            except Exception:
                pass
        time.sleep(1.5)
    proc = run_cmd(["docker", "inspect", "-f", "{{.State.Running}}", container_name], check=False)
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def hot_swap_binary(new_bin_path, verified_ver, data_dir, container_name, ui_port=9595):
    bin_dir = os.path.join(data_dir, "bin")
    os.makedirs(bin_dir, exist_ok=True)
    target_bin = os.path.join(bin_dir, "sing-box")
    backup_bin = os.path.join(bin_dir, "sing-box.bak")
    config_path = os.path.join(data_dir, "config.json")
    config_backup = os.path.join(data_dir, "config.json.bak")

    had_backup = False
    if os.path.exists(target_bin):
        shutil.copy2(target_bin, backup_bin)
        had_backup = True

    os.chmod(new_bin_path, 0o755)
    shutil.copy2(new_bin_path, target_bin)
    os.chmod(target_bin, 0o755)

    if not container_has_bin_mount(container_name, target_bin):
        run_cmd(["docker", "cp", target_bin, "{0}:/app/sing-box".format(container_name)], check=True)

    if os.path.exists(config_path):
        shutil.copy2(config_path, config_backup)
    cfg = read_json_file(config_path)
    cfg["last_core_ver"] = verified_ver
    write_json_atomic(config_path, cfg)

    run_cmd(["docker", "restart", container_name], check=True)
    log(MSG_SWAP_OK.format(container=container_name))

    if not wait_container_healthy(container_name, ui_port=ui_port):
        log(MSG_ROLLBACK)
        if had_backup and os.path.exists(backup_bin):
            shutil.copy2(backup_bin, target_bin)
            if not container_has_bin_mount(container_name, target_bin):
                run_cmd(["docker", "cp", target_bin, "{0}:/app/sing-box".format(container_name)], check=False)
            run_cmd(["docker", "restart", container_name], check=False)
        raise RuntimeError("Container failed health check after sing-box upgrade; rolled back")
    log(MSG_HEALTH_OK)


def install_cron_job(script_path, data_dir, proxy_url, container_name):
    cron_path = "/etc/cron.d/hysteria95-singbox-upgrade"
    log_path = os.path.join(data_dir, "upgrade.log")
    line = (
        "0 4 * * 0 root PATH={syn_path}:/usr/sbin:/usr/bin:/sbin:/bin /usr/bin/env python3 {script} "
        "--proxy {proxy} --container {container} --data-dir {data_dir} "
        ">> {log_path} 2>&1\n"
    ).format(
        syn_path=SYNOLOGY_PATH_PREFIX,
        script=script_path,
        proxy=proxy_url,
        container=container_name,
        data_dir=data_dir,
        log_path=log_path,
    )
    with open(cron_path, "w", encoding="utf-8") as fh:
        fh.write(line)
    os.chmod(cron_path, 0o644)
    log(MSG_CRON_OK.format(path=cron_path))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Hysteria95-NAS sing-box auto-upgrader")
    parser.add_argument("--proxy", default=DEFAULT_PROXY, help="HTTP proxy URL (default: 192.168.123.2:7890)")
    parser.add_argument("--container", default=DEFAULT_CONTAINER, help="Target Docker container name")
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR, help="Host persistent config directory")
    parser.add_argument("--go-image", default=DEFAULT_GO_IMAGE, help="Ephemeral Go builder Docker image")
    parser.add_argument("--target-version", default="", help="Pin specific sing-box tag (e.g. v1.14.0)")
    parser.add_argument("--ui-port", type=int, default=9595, help="Hysteria95-NAS Web UI port")
    parser.add_argument("--force", action="store_true", help="Force rebuild even if versions match")
    parser.add_argument("--refresh-rules", action="store_true", help="Also refresh offline .srs rule files")
    parser.add_argument("--install-cron", action="store_true", help="Install weekly cron auto-upgrade job")
    return parser.parse_args(argv)


def main(argv=None):
    setup_stdio()
    ensure_synology_path()
    args = parse_args(argv)

    if args.install_cron:
        install_cron_job(os.path.abspath(__file__), args.data_dir, args.proxy, args.container)

    log(MSG_CHECKING_VER)
    bin_path = os.path.join(args.data_dir, "bin", "sing-box")
    config_path = os.path.join(args.data_dir, "config.json")
    current_ver = detect_current_version(bin_path, config_path)
    log(MSG_CUR_VER.format(ver=current_ver))

    target_tag = args.target_version.strip() if args.target_version else fetch_latest_tag(args.proxy)
    target_ver = normalize_ver(target_tag)
    log(MSG_LATEST_VER.format(ver=target_ver))

    if not args.force and current_ver != "unknown" and parse_semver(current_ver) >= parse_semver(target_ver):
        log(MSG_UP_TO_DATE)
        if args.refresh_rules:
            refresh_srs_rules(os.path.join(args.data_dir, "rules"), args.proxy, args.container)
        return 0

    log(MSG_START_BUILD.format(proxy=args.proxy, tag=target_tag))
    with tempfile.TemporaryDirectory(prefix="h95_build_") as tmp_dir:
        os.chmod(tmp_dir, 0o777)
        built_path, verified_ver, size_bytes = compile_slim_singbox(
            target_tag=target_tag,
            proxy_url=args.proxy,
            out_dir=tmp_dir,
            go_image=args.go_image,
        )
        log(MSG_BUILD_OK.format(ver=verified_ver, size_mb=size_bytes / (1024.0 * 1024.0)))
        if args.refresh_rules:
            refresh_srs_rules(os.path.join(args.data_dir, "rules"), args.proxy, args.container)
        hot_swap_binary(
            new_bin_path=built_path,
            verified_ver=verified_ver,
            data_dir=args.data_dir,
            container_name=args.container,
            ui_port=args.ui_port,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())

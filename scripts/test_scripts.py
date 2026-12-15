#!/usr/bin/env python3
"""Sandbox test suite for Hysteria95-NAS Pure-ASCII Python scripts."""

import ast
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SCRIPT_DIR)
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import hysteria95_nas_tool as nas_tool
import upgrade_singbox as upgrader


class TestPureAsciiAndSyntax(unittest.TestCase):
    FILES = [
        os.path.join(SCRIPT_DIR, "upgrade_singbox.py"),
        os.path.join(SCRIPT_DIR, "hysteria95_nas_tool.py"),
        os.path.join(SCRIPT_DIR, "test_scripts.py"),
        os.path.join(ROOT_DIR, "nas_build", "build_nas.py"),
    ]

    def test_files_are_pure_ascii_and_valid_ast(self):
        for fpath in self.FILES:
            with open(fpath, "rb") as fh:
                raw = fh.read()
            non_ascii = [(idx, b) for idx, b in enumerate(raw) if b >= 128]
            self.assertEqual(
                non_ascii,
                [],
                "Non-ASCII byte found in {0}: {1}".format(fpath, non_ascii[:5]),
            )
            text = raw.decode("ascii")
            ast.parse(text, filename=os.path.basename(fpath))


class TestUpgradeSingbox(unittest.TestCase):
    def test_semver_and_quote_stripping(self):
        self.assertEqual(upgrader.normalize_ver("sing-box version 1.14.2\n"), "1.14.2")
        self.assertEqual(upgrader.normalize_ver("\"v1.14.0\u201d"), "1.14.0")
        self.assertLess(upgrader.parse_semver("1.13.9"), upgrader.parse_semver("1.14.0"))
        self.assertLess(upgrader.parse_semver("1.14.0-beta.1"), upgrader.parse_semver("1.14.0"))

    def test_detect_version_fallback_when_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_path = os.path.join(tmp, "sing-box")
            with open(bin_path, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\necho 'sing-box version unknown'\n")
            os.chmod(bin_path, 0o755)
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"last_core_ver": "1.14.1"}, fh)
            self.assertEqual(upgrader.detect_current_version(bin_path, cfg_path), "1.14.1")

    def test_detect_version_from_real_executable(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_path = os.path.join(tmp, "sing-box")
            with open(bin_path, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\necho 'sing-box version 1.14.5'\n")
            os.chmod(bin_path, 0o755)
            cfg_path = os.path.join(tmp, "config.json")
            self.assertEqual(upgrader.detect_current_version(bin_path, cfg_path), "1.14.5")

    def test_compile_slim_singbox_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            captured_cmds = []

            def fake_run(cmd, check=True, capture=True, env=None):
                captured_cmds.append(cmd)
                if cmd[0] == "docker" and cmd[1] == "run":
                    out_file = os.path.join(tmp, "sing-box.new")
                    with open(out_file, "wb") as fh:
                        fh.write(b"ELF" + b"\x00" * (5 * 1024 * 1024))
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if cmd[0].endswith("sing-box.new"):
                    return subprocess.CompletedProcess(cmd, 0, stdout="sing-box version 1.14.6\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(upgrader, "run_cmd", side_effect=fake_run):
                built_path, ver, size = upgrader.compile_slim_singbox(
                    "v1.14.6", "http://192.168.123.2:7890", tmp
                )
            self.assertTrue(os.path.exists(built_path))
            self.assertEqual(ver, "1.14.6")
            self.assertGreater(size, 4 * 1024 * 1024)
            run_cmds = [c for c in captured_cmds if len(c) >= 2 and c[:2] == ["docker", "run"]]
            self.assertEqual(len(run_cmds), 1)
            docker_cmd = " ".join(run_cmds[0])
            self.assertIn("--net=host", docker_cmd)
            self.assertIn("HTTP_PROXY=http://192.168.123.2:7890", docker_cmd)
            self.assertIn("with_gvisor,with_quic,with_clash_api", docker_cmd)
            self.assertIn("constant.Version=1.14.6", docker_cmd)

    def test_hot_swap_and_rollback_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "hysteria95")
            bin_dir = os.path.join(data_dir, "bin")
            os.makedirs(bin_dir)
            old_bin = os.path.join(bin_dir, "sing-box")
            with open(old_bin, "wb") as fh:
                fh.write(b"OLD_BINARY")
            cfg_path = os.path.join(data_dir, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"mode": "rule", "last_core_ver": "1.14.0"}, fh)

            new_bin = os.path.join(tmp, "sing-box.new")
            with open(new_bin, "wb") as fh:
                fh.write(b"NEW_BINARY")

            with mock.patch.object(upgrader, "container_has_bin_mount", return_value=True), \
                 mock.patch.object(upgrader, "run_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                 mock.patch.object(upgrader, "wait_container_healthy", return_value=False):
                with self.assertRaises(RuntimeError):
                    upgrader.hot_swap_binary(new_bin, "1.14.2", data_dir, "hysteria95-nas")

            with open(old_bin, "rb") as fh:
                self.assertEqual(fh.read(), b"OLD_BINARY")

    def test_hot_swap_success_updates_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "hysteria95")
            bin_dir = os.path.join(data_dir, "bin")
            os.makedirs(bin_dir)
            old_bin = os.path.join(bin_dir, "sing-box")
            with open(old_bin, "wb") as fh:
                fh.write(b"OLD_BINARY")
            cfg_path = os.path.join(data_dir, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"mode": "overseas", "last_core_ver": "1.14.0"}, fh)

            new_bin = os.path.join(tmp, "sing-box.new")
            with open(new_bin, "wb") as fh:
                fh.write(b"NEW_BINARY")

            with mock.patch.object(upgrader, "container_has_bin_mount", return_value=True), \
                 mock.patch.object(upgrader, "run_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                 mock.patch.object(upgrader, "wait_container_healthy", return_value=True):
                upgrader.hot_swap_binary(new_bin, "1.14.2", data_dir, "hysteria95-nas")

            with open(old_bin, "rb") as fh:
                self.assertEqual(fh.read(), b"NEW_BINARY")
            with open(cfg_path, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
            self.assertEqual(cfg["last_core_ver"], "1.14.2")
            self.assertEqual(cfg["mode"], "overseas")


    def test_ensure_builder_image_mirror_fallback(self):
        cmds = []

        def fake_run(cmd, check=True, capture=True, env=None):
            cmds.append(cmd)
            if cmd[:3] == ["docker", "image", "inspect"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="No such image")
            if cmd[:3] == ["docker", "pull", "golang:alpine"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="registry timeout")
            if cmd[:3] == ["docker", "pull", upgrader.GO_MIRRORS[0]]:
                return subprocess.CompletedProcess(cmd, 0, stdout="Pulled", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(upgrader, "run_cmd", side_effect=fake_run):
            upgrader.ensure_builder_image("golang:alpine")

        self.assertIn(["docker", "pull", upgrader.GO_MIRRORS[0]], cmds)
        self.assertIn(["docker", "tag", upgrader.GO_MIRRORS[0], "golang:alpine"], cmds)

    def test_transient_proxy_relay_forwards_real_tcp(self):
        received = []
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv_port = srv.getsockname()[1]

        def serve_one():
            conn, _ = srv.accept()
            chunks = []
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                chunks.append(data)
            payload = b"".join(chunks)
            received.append(payload)
            conn.sendall(b"RELAYED:" + payload)
            conn.close()

        t = threading.Thread(target=serve_one, daemon=True)
        t.start()
        try:
            with upgrader.TransientProxyRelay(0, "127.0.0.1", srv_port) as relay:
                with socket.create_connection(("127.0.0.1", relay.bound_port), timeout=5) as cli:
                    cli.sendall(b"CONNECT registry-1.docker.io:443 HTTP/1.1\r\n\r\n")
                    cli.shutdown(socket.SHUT_WR)
                    resp = b""
                    while True:
                        part = cli.recv(4096)
                        if not part:
                            break
                        resp += part
            self.assertEqual(received, [b"CONNECT registry-1.docker.io:443 HTTP/1.1\r\n\r\n"])
            self.assertEqual(resp, b"RELAYED:CONNECT registry-1.docker.io:443 HTTP/1.1\r\n\r\n")
        finally:
            srv.close()

    def test_ensure_builder_image_bridges_stale_dockerd_proxy(self):
        pull_attempts = []
        relay_calls = []

        class DummyRelay(object):
            def __init__(self, listen_port, target_host, target_port):
                relay_calls.append((listen_port, target_host, target_port))

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        def fake_run(cmd, check=True, capture=True, env=None):
            if cmd[:3] == ["docker", "image", "inspect"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="No such image")
            if cmd[:3] == ["docker", "pull", "golang:alpine"]:
                pull_attempts.append(list(cmd))
                if len(pull_attempts) == 1:
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout="",
                        stderr='Error response from daemon: Get "https://registry-1.docker.io/v2/": proxyconnect tcp: dial tcp 192.168.123.186:7890: connect: connection refused',
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="Pulled", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(upgrader, "run_cmd", side_effect=fake_run), \
             mock.patch.object(upgrader, "TransientProxyRelay", DummyRelay):
            upgrader.ensure_builder_image("golang:alpine", proxy_url="http://192.168.123.2:7890")

        self.assertEqual(len(pull_attempts), 2)
        self.assertEqual(relay_calls, [(7890, "192.168.123.2", 7890)])


class TestNasOrchestrator(unittest.TestCase):
    def test_default_ssh_user_and_proxy(self):
        self.assertEqual(nas_tool.DEFAULT_SSH_USER, "kogrove")
        self.assertEqual(nas_tool.DEFAULT_PROXY, "http://192.168.123.2:7890")
        self.assertEqual(upgrader.DEFAULT_PROXY, "http://192.168.123.2:7890")
        self.assertEqual(nas_tool.DEFAULT_NAS_TAR_PATH, "/volume1/docker/hysteria95/1/Hysteria95-NAS.tar.gz")

    def test_embedded_nas_files_align_and_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            nas_dir = nas_tool.align_local_nas_build(tmp)
            for fname in ("main.go", "index.html", "Dockerfile", "build_nas.py"):
                self.assertTrue(os.path.exists(os.path.join(nas_dir, fname)))
            # Second identical run should NOT spam duplicate backups
            nas_tool.align_local_nas_build(tmp)
            self.assertEqual([e for e in os.listdir(nas_dir) if ".bak." in e], [])
            # Modifying main.go triggers a single backup on re-align
            with open(os.path.join(nas_dir, "main.go"), "w", encoding="utf-8") as fh:
                fh.write("// old version\n")
            nas_tool.align_local_nas_build(tmp)
            baks = [e for e in os.listdir(nas_dir) if e.startswith("main.go.bak.")]
            self.assertEqual(len(baks), 1)

            with open(os.path.join(nas_dir, "main.go"), "r", encoding="utf-8") as fh:
                go_src = fh.read()
            self.assertIn("ipv4_only", go_src)
            self.assertIn("default_domain_resolver", go_src)
            self.assertIn("with_gvisor,with_quic,with_clash_api", go_src)
            self.assertIn("Cache-Control", go_src)
            self.assertNotIn("fdfe:dcba:9876", go_src)

            with open(os.path.join(nas_dir, "Dockerfile"), "r", encoding="utf-8") as fh:
                df_src = fh.read()
            self.assertIn("mirrors.aliyun.com", df_src)
            self.assertIn("releases/latest", df_src)

    def test_ssh_tar_stream_stage_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = os.path.join(tmp, "h95_stage")
            sub = os.path.join(stage, "nas_build")
            os.makedirs(sub)
            with open(os.path.join(sub, "Dockerfile"), "w", encoding="utf-8") as fh:
                fh.write("FROM scratch\n")
            with open(os.path.join(stage, "remote.sh"), "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\necho ok\n")
            bundle = os.path.join(tmp, "bundle.tar.gz")
            nas_tool.pack_stage_tar_gz(stage, bundle)

            out_dir = os.path.join(tmp, "unpacked")
            os.makedirs(out_dir)
            with open(bundle, "rb") as fh:
                subprocess.run(["tar", "-xzf", "-", "-C", out_dir], stdin=fh, check=True)
            self.assertTrue(os.path.exists(os.path.join(out_dir, "h95_stage", "nas_build", "Dockerfile")))
            self.assertTrue(os.path.exists(os.path.join(out_dir, "h95_stage", "remote.sh")))

    def test_parse_five_protocols_and_base64_sub(self):
        import base64
        vmess_payload = base64.b64encode(json.dumps({
            "add": "vm.example.com", "port": "443", "id": "11111111-1111-1111-1111-111111111111", "aid": 0, "ps": "VMNode"
        }).encode("utf-8")).decode("ascii")
        ss_cred = base64.b64encode(b"aes-256-gcm:secretpass").decode("ascii")
        raw_lines = "\n".join([
            "hy2://pw123@hy.example.com:8443?sni=hy.example.com#HY2Node",
            "vless://22222222-2222-2222-2222-222222222222@vl.example.com:443?security=reality#VLNode",
            "trojan://trpass@tr.example.com:443#TRNode",
            "vmess://" + vmess_payload,
            "ss://" + ss_cred + "@ss.example.com:8388#SSNode",
        ])
        nodes = nas_tool.parse_node_uris(raw_lines)
        self.assertEqual(len(nodes), 5)
        self.assertEqual([n["protocol"] for n in nodes], ["hy2", "vless", "trojan", "vmess", "ss"])
        self.assertEqual(nodes[0]["server"], "hy.example.com")
        self.assertEqual(nodes[0]["port"], 8443)
        self.assertEqual(nodes[4]["extra"]["method"], "aes-256-gcm")

        sub_b64 = base64.b64encode(raw_lines.encode("utf-8")).decode("ascii")
        self.assertEqual(len(nas_tool.parse_node_uris(sub_b64)), 5)

    def test_interactive_prompt_custom_proxy_and_manual_nodes(self):
        parser = nas_tool.build_parser()
        args = parser.parse_args(["port-deploy"])
        answers = iter([
            "192.168.123.2:7890",
            "hy2://secret@node1.example.com:443#Tokyo",
            "vless://uuid-1@node2.example.com:443#SG",
            "",
            "",
        ])
        with mock.patch("sys.stdin.isatty", return_value=True), \
             mock.patch("builtins.input", side_effect=lambda _prompt="": next(answers)):
            nodes, replace_nodes = nas_tool.prompt_user_node_info(args)
        self.assertEqual(args.proxy, "http://192.168.123.2:7890")
        self.assertTrue(replace_nodes)
        self.assertEqual(len(nodes), 2)
        self.assertEqual(nodes[0]["name"], "Tokyo")
        self.assertEqual(nodes[1]["server"], "node2.example.com")

    def test_interactive_prompt_skip_nodes_and_direct_proxy(self):
        parser = nas_tool.build_parser()
        args = parser.parse_args(["deploy"])
        answers = iter(["none", ""])
        with mock.patch("sys.stdin.isatty", return_value=True), \
             mock.patch("builtins.input", side_effect=lambda _prompt="": next(answers)):
            nodes, replace_nodes = nas_tool.prompt_user_node_info(args)
        self.assertEqual(args.proxy, "")
        self.assertEqual(nodes, [])
        self.assertTrue(replace_nodes)

    def test_config_patch_non_tun_tun_and_manual_node_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "upstream_proxy": "http://192.168.123.186:7890",
                    "nodes": [{"id": "old-1", "name": "OldNode"}],
                    "active_node_id": "old-1",
                    "tun": True,
                    "tun_ipv6": "fdfe:dcba:9876::1/126",
                    "enable_ipv6": True,
                }, fh)

            manual_nodes = nas_tool.parse_node_uris("hy2://pw@1.2.3.4:443#NewHK")
            patch_non_tun = nas_tool.build_non_tun_config_patch_py(
                enable_tun=False,
                proxy_url="http://192.168.123.2:7890",
                nodes=manual_nodes,
                replace_nodes=True,
            )
            subprocess.run([sys.executable, "-c", patch_non_tun, cfg_path], check=True)
            with open(cfg_path, "r", encoding="utf-8") as fh:
                d1 = json.load(fh)
            self.assertFalse(d1["tun"])
            self.assertFalse(d1["tun_enable"])
            self.assertEqual(d1["upstream_proxy"], "http://192.168.123.2:7890")
            self.assertEqual(d1["dns_strategy"], "ipv4_only")
            self.assertEqual(d1["tun_ipv6"], "")
            self.assertFalse(d1["enable_ipv6"])
            self.assertEqual(len(d1["nodes"]), 1)
            self.assertEqual(d1["nodes"][0]["name"], "NewHK")
            self.assertEqual(d1["active_node_id"], d1["nodes"][0]["id"])

            more_nodes = nas_tool.parse_node_uris("trojan://pw@5.6.7.8:443#ExtraJP")
            patch_append = nas_tool.build_non_tun_config_patch_py(
                enable_tun=True,
                proxy_url="http://192.168.123.2:7890",
                nodes=more_nodes,
                replace_nodes=False,
            )
            subprocess.run([sys.executable, "-c", patch_append, cfg_path], check=True)
            with open(cfg_path, "r", encoding="utf-8") as fh:
                d2 = json.load(fh)
            self.assertTrue(d2["tun"])
            self.assertTrue(d2["tun_enable"])
            self.assertEqual(len(d2["nodes"]), 2)
            self.assertEqual(d2["nodes"][1]["name"], "ExtraJP")

    def test_remote_scripts_bash_syntax_valid_and_synology_hardened(self):
        s1 = nas_tool.build_remote_deploy_script(
            tar_filename="Hysteria95-NAS.tar.gz",
            nas_tar_path="/volume1/docker/hysteria95/1/Hysteria95-NAS.tar.gz",
            container_name="hysteria95-nas",
            data_dir="/volume1/docker/hysteria95",
            ui_port=9595,
            proxy_url="http://192.168.123.2:7890",
            non_tun=True,
        )
        s2 = nas_tool.build_remote_port_deploy_script(
            container_name="hysteria95-nas",
            data_dir="/volume1/docker/hysteria95",
            ui_port=9595,
            proxy_url="http://192.168.123.2:7890",
            non_tun=True,
        )
        for script in (s1, s2):
            self.assertIn("/usr/local/bin", script)
            self.assertIn("trap 'echo \"[Hysteria95-NAS ERROR]", script)
            self.assertIn("NET_PORTS=$(netstat -tuln 2>/dev/null || ss -tuln 2>/dev/null || true)", script)
            self.assertIn("PY_BIN=$(command -v python3 || command -v python || true)", script)
            with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, encoding="utf-8") as fh:
                fh.write(script)
                tmp_sh = fh.name
            try:
                subprocess.run(["bash", "-n", tmp_sh], check=True)
            finally:
                os.remove(tmp_sh)
        self.assertIn("docker.1ms.run/library/golang:alpine", s2)
        self.assertIn("upgrade_singbox.ensure_builder_image", s2)
        self.assertIn("http://192.168.123.2:7890", s2)

    def test_remote_port_deploy_survives_restricted_sudo_path_and_pipefail(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            stage_dir = os.path.join(tmp, "stage")
            build_dir = os.path.join(stage_dir, "nas_build")
            os.makedirs(build_dir)
            with open(os.path.join(stage_dir, "upgrade_singbox.py"), "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env python3\n")
            fake_bin = os.path.join(tmp, "fake_syn_bin")
            os.makedirs(fake_bin)
            mock_docker = os.path.join(fake_bin, "docker")
            with open(mock_docker, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/usr/bin/env bash\n"
                    "if [ \"$1\" = \"create\" ]; then exit 0; fi\n"
                    "if [ \"$1\" = \"cp\" ]; then\n"
                    "  if [[ \"$2\" == *\"/app/sing-box\" ]]; then printf '#!/bin/sh\\necho sing-box version 1.14.6\\n' > \"$3\"; fi\n"
                    "  exit 0\n"
                    "fi\n"
                    "exit 0\n"
                )
            os.chmod(mock_docker, 0o755)
            # Mock netstat emitting lines + returning 0, plus curl absent/failing gracefully
            mock_netstat = os.path.join(fake_bin, "netstat")
            with open(mock_netstat, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env bash\nfor i in $(seq 1 500); do echo \"tcp 0 0 0.0.0.0:9595 0.0.0.0:* LISTEN\"; done\n")
            os.chmod(mock_netstat, 0o755)

            script = nas_tool.build_remote_port_deploy_script(
                container_name="hysteria95-nas",
                data_dir=data_dir,
                ui_port=9595,
                proxy_url="http://127.0.0.1:7890",
                non_tun=True,
                singbox_ver="v1.14.6",
            )
            # Adapt root check & stage dir for non-root sandbox test while preserving PATH export + all logic
            adapted = script.replace("if [ \"$(id -u)\" -ne 0 ]; then", "if false; then")
            adapted = adapted.replace("STAGE_DIR=/tmp/h95_stage", "STAGE_DIR=" + stage_dir)
            adapted = adapted.replace(
                "export PATH=\"",
                "export PATH=\"" + fake_bin + ":",
            )
            with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, encoding="utf-8") as fh:
                fh.write(adapted)
                tmp_sh = fh.name
            try:
                res = subprocess.run(
                    ["bash", tmp_sh],
                    env={"PATH": "/usr/bin:/bin"},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, msg=res.stdout + "\n" + res.stderr)
                self.assertTrue(os.path.exists(os.path.join(data_dir, "config.json")))
                self.assertTrue(os.path.exists(os.path.join(data_dir, "run_upgrade.sh")))
                with open(os.path.join(data_dir, "run_upgrade.sh"), "r", encoding="utf-8") as fh:
                    self.assertIn("/usr/local/bin", fh.read())
            finally:
                os.remove(tmp_sh)

    def test_remote_port_deploy_bridges_stale_dockerd_proxy_end_to_end(self):
        # Allocate two free unprivileged ports: stale_port (closed initially) and target_port (active)
        probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe_sock.bind(("127.0.0.1", 0))
        stale_port = probe_sock.getsockname()[1]
        probe_sock.close()

        target_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        target_srv.bind(("127.0.0.1", 0))
        target_srv.listen(4)
        target_port = target_srv.getsockname()[1]
        stop_target = threading.Event()

        def serve_proxy_ping():
            target_srv.settimeout(0.2)
            while not stop_target.is_set():
                try:
                    conn, _ = target_srv.accept()
                except socket.timeout:
                    continue
                except Exception:
                    break
                data = conn.recv(1024)
                conn.sendall(b"OK:" + data)
                conn.close()

        t = threading.Thread(target=serve_proxy_ping, daemon=True)
        t.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                data_dir = os.path.join(tmp, "data")
                stage_dir = os.path.join(tmp, "stage")
                build_dir = os.path.join(stage_dir, "nas_build")
                os.makedirs(build_dir)
                shutil.copy2(os.path.join(SCRIPT_DIR, "upgrade_singbox.py"), os.path.join(stage_dir, "upgrade_singbox.py"))

                fake_bin = os.path.join(tmp, "fake_syn_bin")
                os.makedirs(fake_bin)
                pulled_flag = os.path.join(tmp, "pulled.flag")
                mock_docker = os.path.join(fake_bin, "docker")
                with open(mock_docker, "w", encoding="utf-8") as fh:
                    fh.write(
                        "#!/usr/bin/env bash\n"
                        "if [ \"$1\" = \"image\" ] && [ \"$2\" = \"inspect\" ]; then\n"
                        "  [ -f \"{flag}\" ] && exit 0 || exit 1\n"
                        "fi\n"
                        "if [ \"$1\" = \"pull\" ] && [ \"$2\" = \"golang:alpine\" ]; then\n"
                        "  if python3 -c \"import socket; s=socket.create_connection(('127.0.0.1', {stale}), 2); s.sendall(b'PING'); d=s.recv(16); s.close(); assert d==b'OK:PING'\" 2>/dev/null; then\n"
                        "    touch \"{flag}\"\n"
                        "    exit 0\n"
                        "  fi\n"
                        "  echo 'Error response from daemon: Get \"https://registry-1.docker.io/v2/\": proxyconnect tcp: dial tcp 192.168.123.186:{stale}: connect: connection refused' >&2\n"
                        "  exit 1\n"
                        "fi\n"
                        "if [ \"$1\" = \"cp\" ]; then\n"
                        "  if [[ \"$2\" == *\"/app/sing-box\" ]]; then printf '#!/bin/sh\\necho sing-box version 1.14.6\\n' > \"$3\"; fi\n"
                        "  exit 0\n"
                        "fi\n"
                        "exit 0\n".format(flag=pulled_flag, stale=stale_port)
                    )
                os.chmod(mock_docker, 0o755)

                script = nas_tool.build_remote_port_deploy_script(
                    container_name="hysteria95-nas",
                    data_dir=data_dir,
                    ui_port=9595,
                    proxy_url="http://127.0.0.1:{0}".format(target_port),
                    non_tun=True,
                    singbox_ver="v1.14.6",
                )
                adapted = script.replace("if [ \"$(id -u)\" -ne 0 ]; then", "if false; then")
                adapted = adapted.replace("STAGE_DIR=/tmp/h95_stage", "STAGE_DIR=" + stage_dir)
                adapted = adapted.replace("export PATH=\"", "export PATH=\"" + fake_bin + ":")

                with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, encoding="utf-8") as fh:
                    fh.write(adapted)
                    tmp_sh = fh.name
                try:
                    res = subprocess.run(
                        ["bash", tmp_sh],
                        env={"PATH": "/usr/bin:/bin"},
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(res.returncode, 0, msg=res.stdout + "\n" + res.stderr)
                    self.assertTrue(os.path.exists(pulled_flag))
                    self.assertIn("Detected dead Docker daemon proxy", res.stdout)
                finally:
                    os.remove(tmp_sh)
        finally:
            stop_target.set()
            target_srv.close()

    def test_remote_port_deploy_removes_conflicting_old_container_and_verifies_ui(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            stage_dir = os.path.join(tmp, "stage")
            build_dir = os.path.join(stage_dir, "nas_build")
            os.makedirs(build_dir)
            with open(os.path.join(stage_dir, "upgrade_singbox.py"), "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env python3\n")
            fake_bin = os.path.join(tmp, "fake_syn_bin")
            os.makedirs(fake_bin)
            removed_log = os.path.join(tmp, "removed.txt")
            mock_docker = os.path.join(fake_bin, "docker")
            mock_docker_body = (
                "#!/usr/bin/env bash\n"
                "if [ \"$1\" = \"ps\" ] && [[ \"$*\" == *\"{{.ID}}|{{.Names}}|{{.Image}}\"* ]]; then\n"
                "  echo 'deadbeef1234|Hysteria95-legacy|hysteria95-old:latest'\n"
                "  echo 'keepproxy999|sing-box-upstream|singbox:latest'\n"
                "  exit 0\n"
                "fi\n"
                "if [ \"$1\" = \"rm\" ]; then\n"
                "  echo \"$*\" >> \"__REMOVED__\"\n"
                "  exit 0\n"
                "fi\n"
                "if [ \"$1\" = \"inspect\" ] && [[ \"$*\" == *\"{{.State.Running}}|{{.RestartCount}}\"* ]]; then\n"
                "  echo 'true|0'\n"
                "  exit 0\n"
                "fi\n"
                "if [ \"$1\" = \"cp\" ]; then\n"
                "  if [[ \"$2\" == *\"/app/sing-box\" ]]; then printf '#!/bin/sh\\necho sing-box version 1.14.9\\n' > \"$3\"; fi\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n"
            ).replace("__REMOVED__", removed_log)
            with open(mock_docker, "w", encoding="utf-8") as fh:
                fh.write(mock_docker_body)
            os.chmod(mock_docker, 0o755)

            mock_curl = os.path.join(fake_bin, "curl")
            with open(mock_curl, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/usr/bin/env bash\n"
                    "if [[ \"$*\" == *\"%{http_code}\"* ]]; then printf '200'; exit 0; fi\n"
                    "if [ \"${MOCK_OLD_UI:-0}\" = \"1\" ]; then echo '<title>Hysteria 95 NAS</title>'; exit 0; fi\n"
                    "echo '<title>Hysteria95-NAS</title>'\n"
                )
            os.chmod(mock_curl, 0o755)

            script = nas_tool.build_remote_port_deploy_script(
                container_name="hysteria95-nas",
                data_dir=data_dir,
                ui_port=9595,
                proxy_url="http://127.0.0.1:7890",
                non_tun=True,
                singbox_ver="v1.14.9",
            )
            adapted = script.replace("if [ \"$(id -u)\" -ne 0 ]; then", "if false; then")
            adapted = adapted.replace("STAGE_DIR=/tmp/h95_stage", "STAGE_DIR=" + stage_dir)
            adapted = adapted.replace("sleep 2", "sleep 0")
            adapted = adapted.replace("export PATH=\"", "export PATH=\"" + fake_bin + ":")

            with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, encoding="utf-8") as fh:
                fh.write(adapted)
                tmp_sh = fh.name
            try:
                res = subprocess.run(
                    ["bash", tmp_sh],
                    env={"PATH": "/usr/bin:/bin"},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, msg=res.stdout + "\n" + res.stderr)
                with open(removed_log, "r", encoding="utf-8") as fh:
                    rem = fh.read()
                self.assertIn("deadbeef1234", rem)
                self.assertNotIn("keepproxy999", rem)

                os.makedirs(build_dir, exist_ok=True)
                with open(os.path.join(stage_dir, "upgrade_singbox.py"), "w", encoding="utf-8") as fh:
                    fh.write("#!/usr/bin/env python3\n")
                res_stale = subprocess.run(
                    ["bash", tmp_sh],
                    env={"PATH": "/usr/bin:/bin", "MOCK_OLD_UI": "1"},
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(res_stale.returncode, 0)
                self.assertIn("still serving an old panel", res_stale.stderr)
            finally:
                os.remove(tmp_sh)

    def test_port_deploy_deploy_and_upgrade_cli_mock(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = os.path.join(tmp, "singbox-client")
            with mock.patch.object(nas_tool, "run_scp_stage") as m_scp, \
                 mock.patch.object(nas_tool, "run_ssh_command") as m_ssh:
                rc0 = nas_tool.main([
                    "--non-interactive",
                    "port-deploy",
                    "--project-dir", proj_dir,
                    "--node", "hy2://pass@1.2.3.4:443#UnitNode",
                ])
                self.assertEqual(rc0, 0)
                self.assertEqual(m_scp.call_count, 1)
                self.assertEqual(m_scp.call_args[0][0], "kogrove")
                self.assertEqual(m_ssh.call_count, 1)
                self.assertIn("sudo bash /tmp/h95_stage/remote_port_deploy.sh", m_ssh.call_args[0][3])

            fake_tar = os.path.join(tmp, "Hysteria95-NAS.tar.gz")
            with open(fake_tar, "wb") as fh:
                fh.write(b"fake-tar-gz")
            with mock.patch.object(nas_tool, "run_scp_stage") as m_scp, \
                 mock.patch.object(nas_tool, "run_ssh_command") as m_ssh:
                rc = nas_tool.main([
                    "--nas-ip", "192.168.123.186",
                    "deploy",
                    "--tar-path", fake_tar,
                ])
                self.assertEqual(rc, 0)
                self.assertEqual(m_scp.call_count, 1)
                self.assertEqual(m_ssh.call_count, 1)
                self.assertIn("sudo bash /tmp/h95_stage/remote_deploy.sh", m_ssh.call_args[0][3])

            with mock.patch.object(nas_tool, "run_ssh_command") as m_ssh_upg:
                rc2 = nas_tool.main([
                    "--nas-ip", "192.168.123.186",
                    "upgrade",
                    "--install-cron",
                    "--refresh-rules",
                ])
                self.assertEqual(rc2, 0)
                self.assertEqual(m_ssh_upg.call_args[0][0], "kogrove")
                upg_cmd_str = m_ssh_upg.call_args[0][3]
                self.assertIn("sudo bash -c", upg_cmd_str)
                self.assertIn("/usr/local/bin", upg_cmd_str)
                self.assertIn("upgrade_singbox.py", upg_cmd_str)

    def test_switch_tun_remote_cmd_shell_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                json.dump({"tun": False, "tun_enable": False}, fh)
            captured = []

            def fake_ssh(user, ip, port, remote_cmd, allocate_tty=False):
                captured.append(remote_cmd)
                return subprocess.CompletedProcess([], 0)

            with mock.patch.object(nas_tool, "run_ssh_command", side_effect=fake_ssh):
                nas_tool.main(["--data-dir", tmp, "switch-tun"])
            self.assertEqual(len(captured), 1)
            subprocess.run(["bash", "-n", "-c", captured[0]], check=True)
            wrapper = "sudo() { \"$@\"; }; docker() { return 0; }; export -f sudo docker; " + captured[0]
            subprocess.run(["bash", "-c", wrapper], check=True)
            with open(cfg, "r", encoding="utf-8") as fh:
                updated = json.load(fh)
            self.assertTrue(updated["tun"])
            self.assertTrue(updated["tun_enable"])


if __name__ == "__main__":
    unittest.main(verbosity=2)


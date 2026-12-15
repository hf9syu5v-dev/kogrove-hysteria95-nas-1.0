#!/usr/bin/env python3
"""Hysteria95-NAS local/Docker image builder (Pure ASCII)."""

import argparse
import os
import subprocess
import sys

DEFAULT_PROXY = "http://192.168.123.2:7890"
DEFAULT_IMAGE = "hysteria95-nas:latest"
DEFAULT_OUT = "Hysteria95-NAS.tar.gz"
SYNOLOGY_PATH_PREFIX = (
    "/usr/local/bin:/usr/local/sbin:"
    "/var/packages/ContainerManager/target/usr/bin:"
    "/var/packages/Docker/target/usr/bin:/opt/bin"
)


def build_env():
    env = os.environ.copy()
    cur_path = env.get("PATH", "")
    if "/usr/local/bin" not in cur_path.split(":"):
        env["PATH"] = SYNOLOGY_PATH_PREFIX + (":" + cur_path if cur_path else "")
    return env


def run_build(proxy_url, image_tag, out_tar_gz, singbox_ver):
    here = os.path.dirname(os.path.abspath(__file__))
    env = build_env()
    cmd = [
        "docker",
        "build",
        "--network",
        "host",
        "--build-arg",
        "HTTP_PROXY={0}".format(proxy_url),
        "--build-arg",
        "HTTPS_PROXY={0}".format(proxy_url),
    ]
    if singbox_ver:
        cmd.extend(["--build-arg", "SINGBOX_VERSION={0}".format(singbox_ver)])
    cmd.extend(["-t", image_tag, here])
    subprocess.run(cmd, check=True, env=env)
    if out_tar_gz:
        save_cmd = "docker save {0} | gzip -c > {1}".format(image_tag, out_tar_gz)
        subprocess.run(["sh", "-c", save_cmd], check=True, env=env)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build Hysteria95-NAS Docker image")
    parser.add_argument("--proxy", default=DEFAULT_PROXY)
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--singbox-version", default="")
    args = parser.parse_args(argv)
    run_build(args.proxy, args.image, args.out, args.singbox_version)
    return 0


if __name__ == "__main__":
    sys.exit(main())

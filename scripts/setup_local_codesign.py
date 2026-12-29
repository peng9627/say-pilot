"""创建 macOS 本机自用的固定代码签名证书。"""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from build_app import (
    LOCAL_SIGN_IDENTITY,
    LOCAL_SIGN_KEYCHAIN,
    LOCAL_SIGN_PASSWORD_FILE,
    LOCAL_SIGNING_DIR,
)


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(command, text=True, capture_output=True)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise RuntimeError(detail or f"命令执行失败（退出码 {completed.returncode}）")
    return completed


def _identity_present() -> bool:
    completed = _run(
        ["security", "find-identity", "-p", "codesigning", str(LOCAL_SIGN_KEYCHAIN)]
    )
    return f'"{LOCAL_SIGN_IDENTITY}"' in completed.stdout


def _write_keychain_password() -> str:
    LOCAL_SIGNING_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(LOCAL_SIGNING_DIR, 0o700)
    keychain_password = secrets.token_urlsafe(32)
    descriptor = os.open(
        LOCAL_SIGN_PASSWORD_FILE,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(keychain_password + "\n")
    return keychain_password


def _create_identity(keychain_password: str) -> None:
    if shutil.which("openssl") is None or shutil.which("security") is None:
        raise RuntimeError("找不到 macOS 所需的 openssl 或 security 命令")
    with tempfile.TemporaryDirectory(prefix="say-pilot-codesign-") as tmp:
        work = Path(tmp)
        private_key = work / "private-key.pem"
        certificate = work / "certificate.pem"
        identity_file = work / "identity.p12"
        _run(
            [
                "/usr/bin/openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:3072",
                "-nodes",
                "-keyout",
                str(private_key),
                "-out",
                str(certificate),
                "-days",
                "3650",
                "-sha256",
                "-subj",
                f"/CN={LOCAL_SIGN_IDENTITY}/O=say-pilot local",
                "-addext",
                "basicConstraints=critical,CA:FALSE",
                "-addext",
                "keyUsage=critical,digitalSignature",
                "-addext",
                "extendedKeyUsage=codeSigning",
            ]
        )
        export_password = secrets.token_urlsafe(24)
        _run(
            [
                "/usr/bin/openssl",
                "pkcs12",
                "-export",
                "-out",
                str(identity_file),
                "-inkey",
                str(private_key),
                "-in",
                str(certificate),
                "-passout",
                f"pass:{export_password}",
            ]
        )
        _run(["security", "create-keychain", "-p", keychain_password, str(LOCAL_SIGN_KEYCHAIN)])
        _run(["security", "unlock-keychain", "-p", keychain_password, str(LOCAL_SIGN_KEYCHAIN)])
        _run(
            [
                "security",
                "import",
                str(identity_file),
                "-k",
                str(LOCAL_SIGN_KEYCHAIN),
                "-P",
                export_password,
                "-T",
                "/usr/bin/codesign",
            ]
        )
        _run(
            [
                "security",
                "set-key-partition-list",
                "-S",
                "apple-tool:,apple:,codesign:",
                "-s",
                "-k",
                keychain_password,
                str(LOCAL_SIGN_KEYCHAIN),
            ]
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    if sys.platform != "darwin":
        print("本机自用证书设置仅支持 macOS", file=sys.stderr)
        return 1

    if LOCAL_SIGN_KEYCHAIN.exists():
        if not LOCAL_SIGN_PASSWORD_FILE.exists():
            print(
                f"已存在签名钥匙串但缺少口令文件：{LOCAL_SIGN_PASSWORD_FILE}",
                file=sys.stderr,
            )
            return 1
        try:
            existing_password = LOCAL_SIGN_PASSWORD_FILE.read_text("utf-8").strip()
            _run(
                [
                    "security",
                    "unlock-keychain",
                    "-p",
                    existing_password,
                    str(LOCAL_SIGN_KEYCHAIN),
                ]
            )
            if _identity_present():
                print(f"本机固定签名证书已存在：{LOCAL_SIGN_IDENTITY}")
                return 0
        except (OSError, RuntimeError) as exc:
            print(f"无法使用现有签名钥匙串：{exc}", file=sys.stderr)
            return 1
        print(
            f"签名钥匙串中找不到证书 {LOCAL_SIGN_IDENTITY}；不会覆盖现有钥匙串",
            file=sys.stderr,
        )
        return 1

    if LOCAL_SIGN_PASSWORD_FILE.exists():
        print(
            f"发现没有对应钥匙串的口令文件：{LOCAL_SIGN_PASSWORD_FILE}",
            file=sys.stderr,
        )
        return 1

    try:
        keychain_password = _write_keychain_password()
        _create_identity(keychain_password)
        if not _identity_present():
            raise RuntimeError("证书导入后未出现在签名钥匙串中")
    except (OSError, RuntimeError) as exc:
        LOCAL_SIGN_KEYCHAIN.unlink(missing_ok=True)
        LOCAL_SIGN_PASSWORD_FILE.unlink(missing_ok=True)
        print(f"创建本机签名证书失败：{exc}", file=sys.stderr)
        return 1

    print(f"已创建本机固定签名证书：{LOCAL_SIGN_IDENTITY}")
    print(f"签名钥匙串：{LOCAL_SIGN_KEYCHAIN}")
    print("以后运行 .venv/bin/python scripts/build_app.py 会自动使用该证书签名。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

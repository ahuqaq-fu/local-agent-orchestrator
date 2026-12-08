"""本地安全门禁（.dsh_security.json）与 BYOK 密钥保险库（Windows 凭据管理器 + 自动容错降级）。"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import logging
import os
import platform
import re
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import keyring
from fastapi import Header, HTTPException, Request
from keyring.errors import KeyringError, PasswordDeleteError

from app.config import KEYRING_SERVICE_NAME, resolve_data_dir

logger = logging.getLogger(__name__)

_META_TOKEN_RE = re.compile(
    r'<meta\s+name=["\']dsh-token["\']\s+content=["\'][^"\']*["\']\s*/?>',
    re.IGNORECASE,
)


def _dpapi_protect(plaintext: bytes) -> bytes | None:
    """Windows 原生 DPAPI（CryptProtectData）加密，绑定当前系统用户凭据，无法通过主机名/环境变量反推。"""
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        buf = ctypes.create_string_buffer(plaintext, len(plaintext))
        in_blob = DATA_BLOB(len(plaintext), buf)
        out_blob = DATA_BLOB()
        # CRYPTPROTECT_UI_FORBIDDEN = 0x01
        if not crypt32.CryptProtectData(
            ctypes.byref(in_blob), None, None, None, None, 0x01, ctypes.byref(out_blob)
        ):
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        return None


def _dpapi_unprotect(ciphertext: bytes) -> bytes | None:
    """Windows 原生 DPAPI（CryptUnprotectData）解密。"""
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
        in_blob = DATA_BLOB(len(ciphertext), buf)
        out_blob = DATA_BLOB()
        if not crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0x01, ctypes.byref(out_blob)
        ):
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        return None


def _restrict_file_permissions_owner_only(path: Path) -> None:
    """尽量将敏感凭证文件收紧为当前系统用户独享读写权限（静默无弹窗）。"""
    try:
        if sys.platform != "win32":
            os.chmod(path, 0o600)
            return
        user = os.environ.get("USERNAME") or ""
        if not user:
            return
        import subprocess

        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(R,W)"],
            capture_output=True,
            timeout=5,
            creationflags=0x08000000,
        )
    except Exception:
        pass


def _derive_machine_key(salt: bytes) -> bytes:
    """基于本机特征与随机盐派生混淆密钥（仅用于无桌面会话 keyring 降级时）。"""
    fingerprint = "|".join(
        [
            platform.node() or "local",
            platform.machine() or "x64",
            os.environ.get("USERNAME") or os.environ.get("USER") or "user",
            os.environ.get("COMPUTERNAME") or "win",
            KEYRING_SERVICE_NAME,
        ]
    ).encode("utf-8")
    return hashlib.pbkdf2_hmac("sha256", fingerprint, salt, 120_000, dklen=32)


def _xor_stream(data: bytes, key: bytes, nonce: bytes) -> bytes:
    """基于 SHA-256 CTR 密钥流的对称变换（零外部加密库依赖）。"""
    out = bytearray(len(data))
    counter = 0
    offset = 0
    while offset < len(data):
        block = hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
        chunk = data[offset : offset + len(block)]
        for i, b in enumerate(chunk):
            out[offset + i] = b ^ block[i]
        offset += len(chunk)
        counter += 1
    return bytes(out)


class SecurityManager:
    """管理本地访问令牌与 BYOK 密钥安全存储。"""

    def __init__(
        self,
        data_dir: Path | str | None = None,
        *,
        service_name: str = KEYRING_SERVICE_NAME,
        force_fallback_vault: bool = False,
    ) -> None:
        self.data_dir: Path = resolve_data_dir(data_dir)
        self.security_file: Path = self.data_dir / ".dsh_security.json"
        self.fallback_vault_file: Path = self.data_dir / ".vault_fallback.json"
        self.service_name: str = service_name
        self.force_fallback_vault: bool = force_fallback_vault
        self._token: str = self._ensure_local_token()

    @property
    def token(self) -> str:
        return self._token

    def _write_local_token_file(self, token: str, created_at: str | None = None) -> None:
        ts = created_at or datetime.now(timezone.utc).isoformat()
        dpapi_blob = _dpapi_protect(token.encode("utf-8"))
        if dpapi_blob is not None:
            payload: dict[str, Any] = {
                "scheme": "dpapi",
                "blob": base64.b64encode(dpapi_blob).decode("ascii"),
                "created_at": ts,
            }
        else:
            payload = {
                "scheme": "plain",
                "token": token,
                "created_at": ts,
            }
        self.security_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        _restrict_file_permissions_owner_only(self.security_file)

    def _ensure_local_token(self) -> str:
        """首次启动自动生成 32 字节安全随机令牌并以 Windows DPAPI 加密写入 .dsh_security.json（兼容旧明文平滑升级）。"""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.security_file.exists():
            try:
                raw = json.loads(self.security_file.read_text(encoding="utf-8"))
                if raw.get("scheme") == "dpapi" and raw.get("blob"):
                    plain = _dpapi_unprotect(base64.b64decode(raw["blob"]))
                    tok = plain.decode("utf-8").strip() if plain else ""
                    if len(tok) >= 24:
                        return tok
                tok = str(raw.get("token", "")).strip()
                if len(tok) >= 24:
                    # Windows 下自动将旧版明文令牌文件无损升级为 DPAPI 密文
                    if sys.platform == "win32":
                        try:
                            self._write_local_token_file(tok, created_at=str(raw.get("created_at") or ""))
                        except Exception:
                            pass
                    return tok
            except Exception as exc:
                logger.warning("读取本地安全令牌文件失败，将重新生成: %s", exc)

        token = secrets.token_urlsafe(32)
        self._write_local_token_file(token)
        return token

    def verify_token(self, candidate: str | None) -> bool:
        if not candidate:
            return False
        return secrets.compare_digest(candidate.strip(), self._token)

    def inject_token_into_html(self, html: str) -> str:
        """向 index.html 自动注入 <meta name="dsh-token" content="...">。"""
        meta_tag = f'<meta name="dsh-token" content="{self._token}" />'
        if _META_TOKEN_RE.search(html):
            return _META_TOKEN_RE.sub(meta_tag, html, count=1)
        head_idx = html.lower().find("</head>")
        if head_idx != -1:
            return html[:head_idx] + f"  {meta_tag}\n" + html[head_idx:]
        return meta_tag + "\n" + html

    # -------- Fallback encrypted vault helpers --------
    def _load_fallback_vault(self) -> dict[str, Any]:
        if not self.fallback_vault_file.exists():
            return {"version": 1, "entries": {}}
        try:
            data = json.loads(self.fallback_vault_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                return data
        except Exception as exc:
            logger.warning("读取降级密钥文件失败，已重置: %s", exc)
        return {"version": 1, "entries": {}}

    def _save_fallback_vault(self, data: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.fallback_vault_file.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        _restrict_file_permissions_owner_only(self.fallback_vault_file)

    def _set_fallback_secret(self, key_ref: str, secret_value: str) -> None:
        vault = self._load_fallback_vault()
        raw_bytes = secret_value.encode("utf-8")
        dpapi_blob = _dpapi_protect(raw_bytes)
        if dpapi_blob is not None:
            vault["entries"][key_ref] = {
                "scheme": "dpapi",
                "blob": base64.b64encode(dpapi_blob).decode("ascii"),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            self._save_fallback_vault(vault)
            return

        salt = secrets.token_bytes(16)
        nonce = secrets.token_bytes(16)
        key = _derive_machine_key(salt)
        ciphertext = _xor_stream(raw_bytes, key, nonce)
        mac = hmac.new(key, nonce + ciphertext, hashlib.sha256).digest()
        vault["entries"][key_ref] = {
            "scheme": "pbkdf2_ctr",
            "salt": base64.b64encode(salt).decode("ascii"),
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ct": base64.b64encode(ciphertext).decode("ascii"),
            "mac": base64.b64encode(mac).decode("ascii"),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self._save_fallback_vault(vault)

    def _get_fallback_secret(self, key_ref: str) -> str | None:
        vault = self._load_fallback_vault()
        item = vault.get("entries", {}).get(key_ref)
        if not isinstance(item, dict):
            return None
        try:
            if item.get("scheme") == "dpapi" and "blob" in item:
                plain = _dpapi_unprotect(base64.b64decode(item["blob"]))
                return plain.decode("utf-8") if plain is not None else None
            salt = base64.b64decode(item["salt"])
            nonce = base64.b64decode(item["nonce"])
            ciphertext = base64.b64decode(item["ct"])
            expected_mac = base64.b64decode(item["mac"])
            key = _derive_machine_key(salt)
            actual_mac = hmac.new(key, nonce + ciphertext, hashlib.sha256).digest()
            if not hmac.compare_digest(actual_mac, expected_mac):
                logger.warning("降级密钥库校验失败: %s", key_ref)
                return None
            return _xor_stream(ciphertext, key, nonce).decode("utf-8")
        except Exception as exc:
            logger.warning("解密降级密钥失败 (%s): %s", key_ref, exc)
            return None

    def _delete_fallback_secret(self, key_ref: str) -> None:
        vault = self._load_fallback_vault()
        if key_ref in vault.get("entries", {}):
            del vault["entries"][key_ref]
            self._save_fallback_vault(vault)

    # -------- Public BYOK Secret API --------
    def set_secret(self, key_ref: str, api_key: str) -> str:
        """优先存入 Windows 凭据管理器，不可用时自动降级到本地加密文件。"""
        clean_ref = key_ref.strip()
        clean_key = api_key.strip()
        if not clean_ref or not clean_key:
            raise ValueError("key_ref 和 api_key 不能为空")

        if not self.force_fallback_vault:
            try:
                keyring.set_password(self.service_name, clean_ref, clean_key)
                # 清理可能残留的同名降级条目，避免陈旧副本
                self._delete_fallback_secret(clean_ref)
                return "keyring"
            except (KeyringError, OSError, RuntimeError, Exception) as exc:
                logger.warning(
                    "系统凭据管理器不可用，已自动降级至本地加密文件 %s (%s)",
                    self.fallback_vault_file,
                    exc,
                )

        self._set_fallback_secret(clean_ref, clean_key)
        return "fallback"

    def get_secret(self, key_ref: str | None) -> str | None:
        """优先从 Windows 凭据管理器读取，失败或未命中时回查降级加密文件。"""
        if not key_ref:
            return None
        clean_ref = key_ref.strip()
        if not clean_ref:
            return None

        if not self.force_fallback_vault:
            try:
                val = keyring.get_password(self.service_name, clean_ref)
                if val is not None:
                    return val
            except (KeyringError, OSError, RuntimeError, Exception) as exc:
                logger.warning("读取系统凭据管理器失败，尝试回查本地加密文件: %s", exc)

        return self._get_fallback_secret(clean_ref)

    def delete_secret(self, key_ref: str | None) -> None:
        """删除凭据管理器及降级加密文件中的对应密钥。"""
        if not key_ref:
            return
        clean_ref = key_ref.strip()
        if not clean_ref:
            return

        if not self.force_fallback_vault:
            try:
                keyring.delete_password(self.service_name, clean_ref)
            except PasswordDeleteError:
                pass
            except (KeyringError, OSError, RuntimeError, Exception) as exc:
                logger.warning("清理系统凭据管理器密钥时出现警告 (%s): %s", clean_ref, exc)

        self._delete_fallback_secret(clean_ref)


def verify_local_token(
    request: Request,
    x_dsh_token: str | None = Header(default=None, alias="X-DSH-Token"),
) -> str:
    """FastAPI 路由安全依赖：严格校验 X-DSH-Token。"""
    security: SecurityManager = request.app.state.security
    if not security.verify_token(x_dsh_token):
        raise HTTPException(
            status_code=401,
            detail="本地安全令牌无效，请从主界面重新访问",
        )
    return x_dsh_token or ""

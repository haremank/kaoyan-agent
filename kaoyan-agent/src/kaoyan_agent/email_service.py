# -*- coding: utf-8 -*-
"""邮件发送服务（CEP-20261122-02）：阿里云 DirectMail SMTP。

设计边界：
- 配置只走环境变量（KAUYAN_SMTP_HOST/PORT/USER/PASS/FROM）；未配置 =
  功能未启用，端点返回 503 而非裸异常。
- send_code 只负责「把一个已生成的验证码发给一个地址」；验证码的生成/
  落库/校验在 auth.py（本模块不碰 DB、不生成码）。
- transport 参数供测试注入假发送器；生产路径 SSL 直连 465。
- 密码不落日志；失败只记 host/收件人/异常类型。
"""
from __future__ import annotations

import logging
import os
import smtplib
import socket
import ssl
from email.message import EmailMessage
from email.utils import formataddr
from urllib.parse import urlparse

log = logging.getLogger("kaoyan.email")

_PURPOSE_LABEL = {"bind": "邮箱绑定", "reset": "找回密码", "register": "账号注册"}


class EmailDisabledError(Exception):
    """KAUYAN_SMTP_* 未配置完整。"""


class EmailSendError(Exception):
    """SMTP 握手/发送失败（不携带内部细节）。"""


def smtp_config() -> dict | None:
    host = (os.environ.get("KAUYAN_SMTP_HOST") or "").strip()
    user = (os.environ.get("KAUYAN_SMTP_USER") or "").strip()
    password = os.environ.get("KAUYAN_SMTP_PASS") or ""
    sender = (os.environ.get("KAUYAN_SMTP_FROM") or "").strip() or user
    if not (host and user and password and sender):
        return None
    try:
        port = int(os.environ.get("KAUYAN_SMTP_PORT", "465"))
    except ValueError:
        port = 465
    return {"host": host, "port": port, "user": user,
            "password": password, "sender": sender}


def build_code_message(code: str, purpose: str, sender: str,
                       to: str) -> EmailMessage:
    label = _PURPOSE_LABEL.get(purpose, "验证")
    msg = EmailMessage()
    msg["From"] = formataddr(("考研问答助手", sender))
    msg["To"] = to
    msg["Subject"] = f"【考研问答助手】{label}验证码 {code}"
    msg.set_content(
        f"你好！\n\n你的{label}验证码是：{code}\n\n"
        f"验证码 10 分钟内有效，请勿透露给他人。\n"
        f"如果不是你本人操作，请忽略本邮件。\n")
    return msg


def _socks5_connect(proxy_url: str, dst_host: str, dst_port: int, timeout: float = 15.0) -> socket.socket:
    """纯标准库 SOCKS5 CONNECT（不引入 pysocks 依赖；供纯 IPv6 宿主经出口池连 IPv4 SMTP）。"""
    u = urlparse(proxy_url)
    px_host = u.hostname or "127.0.0.1"
    px_port = u.port or 1080
    s = socket.create_connection((px_host, px_port), timeout=timeout)
    s.settimeout(timeout)
    try:
        s.sendall(b"\x05\x01\x00")
        rep = s.recv(2)
        if rep != b"\x05\x00":
            raise OSError(f"SOCKS5 greeting failed: {rep!r}")
        hb = dst_host.encode("utf-8")
        if len(hb) > 255:
            raise ValueError("SMTP host too long for SOCKS5")
        s.sendall(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + int(dst_port).to_bytes(2, "big"))
        hdr = s.recv(4)
        if len(hdr) < 4 or hdr[1] != 0:
            raise OSError(f"SOCKS5 connect failed: {hdr!r}")
        atyp = hdr[3]
        if atyp == 1:
            s.recv(6)
        elif atyp == 3:
            s.recv(s.recv(1)[0] + 2)
        elif atyp == 4:
            s.recv(18)
        return s
    except Exception:
        s.close()
        raise


def _open_smtp_ssl(host: str, port: int, timeout: float = 15.0) -> smtplib.SMTP_SSL:
    """直连 SMTP_SSL；若配置 KAUYAN_SMTP_PROXY（如 socks5://127.0.0.1:10890），则经 SOCKS5 隧道建立 TLS。"""
    proxy_url = (os.environ.get("KAUYAN_SMTP_PROXY") or "").strip()
    if not proxy_url:
        return smtplib.SMTP_SSL(host, port, timeout=timeout)
    if not proxy_url.lower().startswith(("socks5://", "socks5h://")):
        raise ValueError(f"unsupported KAUYAN_SMTP_PROXY scheme: {proxy_url.split('://', 1)[0]}")
    raw_sock = _socks5_connect(proxy_url, host, port, timeout=timeout)
    ctx = ssl.create_default_context()
    try:
        tls_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
    except Exception:
        raw_sock.close()
        raise
    smtp = smtplib.SMTP_SSL(timeout=timeout, context=ctx)
    smtp._host = host
    smtp.sock = tls_sock
    smtp.file = tls_sock.makefile("rb")
    code, msg = smtp.getreply()
    if code != 220:
        smtp.close()
        raise smtplib.SMTPConnectError(code, msg)
    smtp.ehlo_or_helo_if_needed()
    return smtp


def send_code(code: str, purpose: str, to: str, *, transport=None) -> None:
    cfg = smtp_config()
    if cfg is None:
        raise EmailDisabledError("SMTP 未配置（KAUYAN_SMTP_* 缺失）")
    msg = build_code_message(code, purpose, cfg["sender"], to)
    try:
        if transport is not None:            # 测试注入：伪发送器
            transport(cfg, msg)
            return
        with _open_smtp_ssl(cfg["host"], cfg["port"], timeout=15) as s:
            s.login(cfg["user"], cfg["password"])
            s.send_message(msg)
    except (EmailDisabledError, EmailSendError):
        raise
    except Exception as e:
        # 不外抛内部细节；调用方统一按「发送失败」处理
        log.warning("SMTP 发送失败 host=%s to=%s err=%s: %s",
                    cfg["host"], to, type(e).__name__, e)
        raise EmailSendError(f"SMTP send failed: {type(e).__name__}") from e

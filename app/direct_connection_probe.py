"""手机公网直连验证。仅提供写入时间戳和查询回执两项操作。"""

import argparse
import hmac
import json
import secrets
import socket
import sqlite3
import ssl
import threading
import time
import uuid
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>mobirail 直连验证</title><h1>手机直连验证</h1>
<label>电脑显示的临时口令 <input type="password" id="key"></label>
<p><button id="send">记录验证时间</button> <button id="query">查询上次回执</button></p>
<output id="result" aria-live="polite"></output>
<script>
const field = document.getElementById('key');
const result = document.getElementById('result');
async function request(create) {
  const key = field.value.trim();
  if (!key) { result.textContent = '请输入电脑显示的临时口令'; return; }
  let id = localStorage.getItem('mobirail.probe.id');
  if (create) {
    id = crypto.randomUUID();
    localStorage.setItem('mobirail.probe.id', id);
  }
  if (!id) { result.textContent = '尚无验证记录'; return; }
  const buttons = document.querySelectorAll('button');
  buttons.forEach(b => b.disabled = true);
  result.textContent = '等待电脑确认';
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 10000);
  try {
    const response = await fetch('/probe/' + id, {
      method: create ? 'POST' : 'GET', cache: 'no-store',
      headers: {Authorization: 'Bearer ' + key}, signal: controller.signal
    });
    if (!response.ok) {
      result.textContent = response.status === 401 ? '临时口令无效' :
        response.status === 404 ? '电脑尚无该操作回执' : '查询失败，请稍后重查';
      return;
    }
    const data = await response.json();
    result.textContent = '电脑已记录 ' + new Date(data.at * 1000).toLocaleString() + ' · ' + data.id;
  } catch { result.textContent = '电脑未确认。恢复网络后点“查询上次回执”。'; }
  finally { clearTimeout(timer); buttons.forEach(b => b.disabled = false); }
}
document.getElementById('send').onclick = () => request(true);
document.getElementById('query').onclick = () => request(false);
</script></html>"""


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body=b"", content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            self.reply(200, PAGE.encode(), "text/html")
        else:
            self.receipt(False)

    def do_POST(self):
        self.receipt(True)

    def receipt(self, create):
        supplied = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(supplied, self.server.authorization):
            return self.reply(401)
        try:
            identifier = str(uuid.UUID(self.path.removeprefix("/probe/")))
        except ValueError:
            return self.reply(404)
        if self.path != "/probe/" + identifier:
            return self.reply(404)
        with closing(sqlite3.connect(self.server.database)) as db, db:
            if create:
                db.execute("INSERT OR IGNORE INTO receipts VALUES (?, ?)", (identifier, int(time.time())))
            row = db.execute("SELECT at FROM receipts WHERE id = ?", (identifier,)).fetchone()
        if row is None:
            return self.reply(404)
        self.reply(200, json.dumps({"id": identifier, "at": row[0]}).encode())


class ProbeServer(ThreadingHTTPServer):
    def __init__(self, bind, port, database, cert=None, key=None):
        self.context = None
        if cert or key:
            self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.context.minimum_version = ssl.TLSVersion.TLSv1_2
            self.context.load_cert_chain(cert, key, password=lambda: b"")
        elif bind != "127.0.0.1":
            raise ValueError("远程监听必须提供证书和私钥")
        self.database = database
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, at INTEGER NOT NULL)")
        self.token = secrets.token_urlsafe(18)
        self.authorization = ("Bearer " + self.token).encode()
        if ":" in bind:
            self.address_family = socket.AF_INET6
        super().__init__((bind, port), Handler)

    def finish_request(self, request, client_address):
        request.settimeout(8)
        if self.context:
            with self.context.wrap_socket(request, server_side=True) as secure:
                super().finish_request(secure, client_address)
        else:
            super().finish_request(request, client_address)


class DesktopProbe:
    def __init__(self, database):
        self.database = database
        self.server = None
        self.thread = None

    def start(self, bind, port, cert, key):
        if self.server:
            raise ValueError("直连验证已启动，请先停止后再修改配置")
        server = ProbeServer(bind, port, self.database, cert, key)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        try:
            worker.start()
        except RuntimeError:
            server.server_close()
            raise
        self.server, self.thread = server, worker

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()
            self.server = self.thread = None

    def status(self):
        if not self.server:
            return {"running": False}
        host, port = self.server.server_address[:2]
        return {"running": True, "bind": host, "port": port, "token": self.server.token}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", default=18443, type=int)
    parser.add_argument("--cert", help="与公网域名匹配的受信任证书链")
    parser.add_argument("--key", help="证书私钥文件")
    parser.add_argument("--database", type=Path, required=True)
    args = parser.parse_args()
    if bool(args.cert) != bool(args.key) or (args.bind != "127.0.0.1" and not args.cert):
        parser.error("远程监听必须同时指定 --cert 和 --key")
    with ProbeServer(args.bind, args.port, args.database, args.cert, args.key) as server:
        print(f"临时口令（重启后更新）：{server.token}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()

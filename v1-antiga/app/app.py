"""Servidor local do Cliper (127.0.0.1). Abre a tela no navegador."""
import json, os, re, sys, threading, webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
import motor, plataformas

APP, PORT = Path(__file__).parent, 8765
HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _ok_host(self):
        if self.headers.get("Host") not in HOSTS:
            self.send_error(403)
            return False
        return True

    def _arquivo(self, p, tipo):
        size = p.stat().st_size
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            try:
                if a:
                    start, end = int(a), int(b) if b else size - 1
                else:
                    start = max(0, size - int(b))
            except ValueError:
                pass
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", tipo)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(p, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if not self._ok_host():
            return
        u = urlparse(self.path)
        path = u.path
        try:
            if path == "/":
                self._arquivo(APP / "index.html", "text/html; charset=utf-8")
            elif path == "/api/status":
                self._json({"job": motor.JOB, "cortes": motor.cortes(),
                            "cookies": motor.COOKIES.exists(), "apis": plataformas.status()})
            elif path == "/api/buscar":
                q = parse_qs(u.query)
                self._json(plataformas.buscar_todas(q.get("q", [""])[0], q.get("lives", ["1"])[0] == "1",
                                                    q.get("p", ["todas"])[0]))
            elif path == "/api/previa":
                q = parse_qs(u.query)
                nome, cam = motor.previa(q.get("url", [""])[0].strip(), q.get("min", ["0"])[0])
                self._json({"img": "/previa/" + nome, "cam": cam})
            elif path.startswith("/previa/"):
                p = motor.TMP / unquote(path[8:])
                if not re.fullmatch(r"previa-\d+\.jpg", p.name) or not p.exists():
                    self.send_error(404)
                else:
                    self._arquivo(p, "image/jpeg")
            elif path == "/api/vods":
                q = parse_qs(u.query)
                self._json({"itens": plataformas.vods(q.get("p", [""])[0], q.get("id", [""])[0])})
            elif path.startswith("/cortes/"):
                p = (motor.OUT / unquote(path[8:])).resolve()
                if motor.OUT.resolve() not in p.parents or p.suffix != ".mp4" or not p.exists():
                    self.send_error(404)
                else:
                    self._arquivo(p, "video/mp4")
            else:
                self.send_error(404)
        except motor.Erro as e:
            self._json({"erro": str(e)}, 400)

    def do_POST(self):
        if not self._ok_host():
            return
        if self.headers.get("X-Cliper") != "1":
            self.send_error(403)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            d = json.loads(self.rfile.read(n) or b"{}")
            path = urlparse(self.path).path
            if path == "/api/cortar":
                motor.iniciar(d.get("url", "").strip(), d)
            elif path == "/api/cookies":
                motor.salvar_cookies(d.get("texto", ""))
            elif path == "/api/cookies/remover":
                motor.remover_cookies()
            elif path == "/api/apis":
                plataformas.salvar(d.get("plat"), d.get("id"), d.get("secret"))
            elif path == "/api/apis/remover":
                plataformas.remover(d.get("plat"))
            elif path == "/api/abrir":
                if os.name == "nt":
                    os.startfile(str(motor.OUT))
            elif path == "/api/fechar":
                if motor.JOB["ativo"]:
                    raise motor.Erro("Há um trabalho em andamento. Espere terminar.")
                self._json({"ok": True})
                threading.Timer(0.5, os._exit, [0]).start()
                return
            else:
                self.send_error(404)
                return
            self._json({"ok": True})
        except motor.Erro as e:
            self._json({"erro": str(e)}, 400)
        except Exception as e:
            self._json({"erro": f"Erro interno: {e}"}, 500)


def main():
    url = f"http://127.0.0.1:{PORT}/"
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    except OSError:  # já está aberto
        if "--silencioso" not in sys.argv:
            webbrowser.open(url)
        return
    if "--silencioso" not in sys.argv:
        threading.Timer(0.8, webbrowser.open, [url]).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()

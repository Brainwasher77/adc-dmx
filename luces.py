#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ADC-DMX: control de grandMA2 onPC desde el Mac, por Telnet (puerto 30000).

Normalmente lo abre la app «ADC-DMX». También funciona solo:
    python3 luces.py        ->  http://127.0.0.1:8765

Sin librerías externas. La configuración queda en ~/.adc-dmx.json
La contraseña NO se guarda en disco.
"""
import collections
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "3.0.1"
REPO = "Brainwasher77/adc-dmx"
PUERTO_WEB = int(os.environ.get("LUCES_PUERTO", "8765"))
PUERTO_MA = 30000
ARCHIVO = os.path.expanduser(os.environ.get("LUCES_CONFIG", "~/.adc-dmx.json"))
ANTERIOR = os.path.expanduser(os.environ.get("LUCES_CONFIG_ANTERIOR", "~/.luces-adc.json"))
TOKEN = secrets.token_urlsafe(24)
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
TIPOS_PRESET = {"2": "Posición", "3": "Gobo", "4": "Color", "5": "Beam"}


def config_vacia():
    return {"ip": "", "usuario": "", "pagina": 1, "grupos": [], "macros": [],
            "presets": [], "ejecutores": [], "favoritos": []}


def leer_config():
    conf = config_vacia()
    ruta = ARCHIVO
    if not os.path.exists(ruta) and os.path.exists(ANTERIOR):
        ruta = ANTERIOR   # configuración de cuando la app se llamaba Luces ADC
    try:
        with open(ruta, encoding="utf-8") as f:
            datos = json.load(f)
        conf.update({k: v for k, v in datos.items() if k in conf})
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        print("No pude leer la configuración:", e)
    return conf


def guardar_config(conf):
    tmp = ARCHIVO + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(conf, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ARCHIVO)


class MA:
    """Una conexión Telnet con grandMA2."""

    def __init__(self):
        self.lock = threading.RLock()
        self.sock = None
        self.datos = None            # (ip, puerto, usuario, clave) para reconectar
        self.estado = "desconectado"  # desconectado | conectando | conectado
        self.login = ""              # ok | sin_confirmar
        self.error = ""
        self.demo = False
        self.log = collections.deque(maxlen=600)
        self.n = 0
        self.gen = 0
        self.oprimidos = set()    # botones de mantener que están abajo
        self.por_apagar = set()   # Off que todavía no han salido
        self.ultimo_sondeo = time.time()

    def anotar(self, tipo, texto):
        with self.lock:
            self.n += 1
            self.log.append({"n": self.n, "t": tipo, "x": texto[:400]})

    def desde(self, n):
        with self.lock:
            return [l for l in self.log if l["n"] > n]

    def conectar(self, ip, puerto, usuario, clave, demo=False):
        self.desconectar()
        with self.lock:
            self.gen += 1
            gen = self.gen
            self.datos = (ip, puerto, usuario, clave)
            self.demo = demo
        return self._abrir(gen)

    def _abrir(self, gen):
        ip, puerto, usuario, clave = self.datos
        with self.lock:
            if gen != self.gen:
                return False
            self.estado, self.error, self.login = "conectando", "", ""
        try:
            s = socket.create_connection((ip, puerto), timeout=4)
        except OSError as e:
            with self.lock:
                if gen == self.gen:
                    self.estado = "desconectado"
                    self.error = explicar(e, ip)
            return False
        s.settimeout(None)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for nombre, valor in (("TCP_KEEPALIVE", 8), ("TCP_KEEPIDLE", 8),
                              ("TCP_KEEPINTVL", 3), ("TCP_KEEPCNT", 3)):
            if hasattr(socket, nombre):
                try:
                    s.setsockopt(socket.IPPROTO_TCP, getattr(socket, nombre), valor)
                except OSError:
                    pass
        with self.lock:
            if gen != self.gen:
                s.close()
                return False
            self.sock = s
        threading.Thread(target=self._leer, args=(s, gen), daemon=True).start()
        time.sleep(0.4)
        marca = self.n
        limpio = lambda t: t.replace('"', "").replace("\r", "").replace("\n", "")
        self._enviar_crudo('Login "%s" "%s"' % (limpio(usuario), limpio(clave)))
        self.anotar("yo", 'Login "%s" ****' % limpio(usuario))
        fin = time.time() + 2.5
        ok = False
        esperado = "logged in as user '%s'" % usuario.lower()
        while time.time() < fin and not ok:
            time.sleep(0.1)
            ok = any(l["t"] == "ma" and esperado in l["x"].lower().replace('"', "'")
                     for l in self.desde(marca))
        with self.lock:
            if gen != self.gen or self.sock is not s:
                return False
            self.login = "ok" if ok else "sin_confirmar"
            self.estado = "conectado"
        return True

    def _leer(self, s, gen):
        resto = b""
        while True:
            try:
                d = s.recv(8192)
            except OSError:
                d = b""
            if not d:
                break
            resto += re.sub(rb"\xff[\xfb-\xfe].", b"", d, flags=re.S)
            partes = re.split(rb"[\r\n]+", resto)
            resto = partes.pop()
            if len(resto) > 4000:
                partes.append(resto)
                resto = b""
            clave = self.datos[3] if self.datos else ""
            for p in partes:
                t = ANSI.sub("", p.decode("utf-8", "replace")).strip()
                # grandMA2 puede repetir el comando de login: nunca mostrar la clave
                if re.search(r"\blogin\b\s+\"", t, re.I):
                    t = re.sub(r'(login\s+"[^"]*").*', r"\1 ****", t, flags=re.I)
                elif clave and len(clave) > 3 and clave in t:
                    t = t.replace(clave, "****")
                if t:
                    self.anotar("ma", t)
        with self.lock:
            if self.sock is not s:
                return
            self.sock = None
            self.estado = "desconectado"
            self.error = "Se perdió la conexión con grandMA2. Reintentando…"
        while True:
            time.sleep(3)
            with self.lock:
                if gen != self.gen:
                    return
            if self._abrir(gen):
                return
            with self.lock:
                if self.sock is not None:
                    return

    def _enviar_crudo(self, cmd):
        with self.lock:
            if not self.sock:
                raise OSError("No hay conexión con grandMA2")
            self.sock.sendall(cmd.encode("utf-8") + b"\r\n")

    def enviar(self, cmd, callado=False):
        cmd = re.sub(r"[\r\n]+", " ", cmd).strip()
        if not cmd:
            return
        if self.estado != "conectado":
            raise OSError("No hay conexión con grandMA2")
        self._enviar_crudo(cmd)
        self.anotar("yo", (cmd[:60] + "…") if callado else cmd)

    # ---- botones de mantener: el Off siempre sale, aunque la página se cierre ----
    def oprimir(self, ej):
        with self.lock:
            self.por_apagar.discard(ej)
            self.ultimo_sondeo = time.time()
            self.enviar("Go Executor " + ej)
            self.oprimidos.add(ej)

    def soltar(self, ej):
        with self.lock:
            self.oprimidos.discard(ej)
            self.por_apagar.add(ej)
        self.apagar_pendientes()

    def apagar_pendientes(self):
        with self.lock:
            if self.estado != "conectado":
                return
            for ej in sorted(self.por_apagar):
                try:
                    self.enviar("Off Executor " + ej)
                except OSError:
                    return
                self.por_apagar.discard(ej)

    def vigilar(self):
        while True:
            time.sleep(0.3)
            with self.lock:
                if self.oprimidos and time.time() - self.ultimo_sondeo > 3:
                    self.por_apagar |= self.oprimidos
                    self.oprimidos.clear()
            if self.por_apagar:
                self.apagar_pendientes()

    def desconectar(self):
        with self.lock:
            self.por_apagar |= self.oprimidos
            self.apagar_pendientes()
            self.oprimidos.clear()
            self.por_apagar.clear()
            self.gen += 1
            s, self.sock = self.sock, None
            self.estado, self.error, self.login = "desconectado", "", ""
            self.demo = False
        if s:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()

    # ---- importar nombres ----
    def importar(self, pagina):
        res = {"grupos": [], "macros": [], "presets": [], "ejecutores": []}
        for n, nom in self._lua("G", "Group ", 1, 250):
            res["grupos"].append({"n": n, "nombre": nom or "Grupo %s" % n})
        for n, nom in self._lua("M", "Macro ", 1, 200):
            res["macros"].append({"n": n, "nombre": nom or "Macro %s" % n})
        for tipo in TIPOS_PRESET:
            for n, nom in self._lua("P" + tipo, "Preset %s." % tipo, 1, 100):
                res["presets"].append({"tipo": tipo, "n": n, "nombre": nom or "%s.%s" % (tipo, n)})
        for n, nom in self._lua("E", "Executor %d." % pagina, 1, 190):
            res["ejecutores"].append({"p": pagina, "n": n, "nombre": nom or "Exec %d.%s" % (pagina, n)})
        if not res["grupos"]:
            res["grupos"] = self._lista("Group")
        if not res["macros"]:
            res["macros"] = self._lista("Macro")
        return res

    def _lua(self, tag, prefijo, a, b):
        marca = self.n
        self.enviar(
            "Lua \"for i=%d,%d do local h=gma.show.getobj.handle('%s'..i) if h then "
            "gma.feedback('@@%s~'..i..'~'..(gma.show.getobj.label(h) or gma.show.getobj.name(h) or '')) "
            "end end gma.feedback('@@F'..'IN~%s')\"" % (a, b, prefijo, tag, tag), callado=True)
        patron = re.compile(r"@@%s~(\d+)~(.*)$" % tag)
        fin = time.time() + 4
        while time.time() < fin:
            time.sleep(0.05)
            lineas = [l["x"] for l in self.desde(marca) if l["t"] == "ma"]
            if any("@@FIN~" + tag in x for x in lineas):
                break
        vistos = {}
        for l in self.desde(marca):
            m = patron.search(l["x"]) if l["t"] == "ma" else None
            if m:
                vistos[int(m.group(1))] = m.group(2).strip()
        return sorted(vistos.items())

    def _lista(self, tipo):
        marca = self.n
        self.enviar("List " + tipo)
        time.sleep(2)
        sal = {}
        for l in self.desde(marca):
            if l["t"] != "ma":
                continue
            m = re.match(r"%s\s+(\d+)\s*[:=]?\s+(.+)$" % tipo, l["x"], re.I)
            if m:
                q = re.search(r'"([^"]+)"', m.group(2))
                nom = q.group(1) if q else re.split(r"\s{2,}|\t", m.group(2))[0]
                sal[int(m.group(1))] = nom.strip()
        return [{"n": n, "nombre": v} for n, v in sorted(sal.items())]


def explicar(e, ip):
    if isinstance(e, socket.gaierror):
        return "No encuentro el equipo «%s». Escribe la IP, por ejemplo 192.168.1.50." % ip
    if isinstance(e, ConnectionRefusedError):
        return ("El PC %s responde, pero el puerto 30000 está cerrado. En grandMA2 activa "
                "Setup → Console → Global Settings → Telnet: Login Enabled." % ip)
    if isinstance(e, (socket.timeout, TimeoutError)):
        return ("%s no contesta. Revisa la IP, que estés en la misma red y que el Firewall "
                "de Windows permita grandMA2 onPC." % ip)
    return ("No pude llegar a %s (%s). Revisa la red y, en el Mac, Ajustes → Privacidad y "
            "seguridad → Red local." % (ip, e))


# ------------------------------------------------------------------ demo
DEMO = {
    "Group ": ["TODO LUCES", "INFIERNO BEAM", "INFIERNO WASH", "INFIERNO ATOMIC", "PURGA BEAM",
               "PURGA ATOMIC", "PURGA STRIKE", "CIELO BEAM", "CIELO WASH", "CIELO ATOMIC",
               "CABINA DJ BARRAS", "ESCALERAS PAR", "HUMO"],
    "Macro ": ["Inicio de noche", "Cumpleaños", "Cierre"],
    "Preset 2.": ["Centro", "Pista", "Techo", "Abanico"],
    "Preset 3.": ["Abierto", "Puntos", "Espiral"],
    "Preset 4.": ["Blanco", "Rojo", "Ámbar", "Verde", "Cian", "Azul", "Magenta"],
    "Preset 5.": ["Strobe lento", "Strobe rápido", "Prisma"],
    "Executor 1.": ["Infierno", "Purga", "Cielo", "Wash", "Beams", "Strobe", "Movimiento", "Cabina"],
}


def servidor_demo():
    """grandMA2 de mentira: contesta lo mínimo para probar la interfaz."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)

    def atender(c):
        with c:
            c.sendall(b"\x1b[32mgrandMA2 (DEMO)\x1b[0m\r\n")
            try:
                for linea in c.makefile("r", encoding="utf-8", newline="\n"):
                    cmd = linea.strip()
                    sal = ["Executing : " + cmd]
                    m = re.match(r'Login "([^"]*)"', cmd)
                    if m:
                        sal.append("Logged in as User '%s'" % m.group(1))
                    m = re.match(r"Lua .*?handle\('([^']+)'.*?'@@(\w+)~'", cmd)
                    if m:
                        for i, nom in enumerate(DEMO.get(m.group(1), []), 1):
                            sal.append("@@%s~%d~%s" % (m.group(2), i, nom))
                        sal.append("@@FIN~" + m.group(2))
                    c.sendall(("\r\n".join(sal) + "\r\n").encode())
            except OSError:
                pass

    def aceptar():
        while True:
            c, _ = srv.accept()
            threading.Thread(target=atender, args=(c,), daemon=True).start()

    threading.Thread(target=aceptar, daemon=True).start()
    return srv.getsockname()[1]


# ------------------------------------------------------------------ actualizaciones
def numeros(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


class Actualizador:
    """Baja la última versión publicada en GitHub y la deja lista.

    Nunca cambia nada mientras se opera: se aplica al volver a abrir la app
    o cuando el usuario pulsa «Reiniciar».
    """

    def __init__(self):
        self.carpeta = os.environ.get("LUCES_APP_DIR", "")
        self.base = os.environ.get("LUCES_ACTUALIZAR_DE",
                                   "https://github.com/%s/releases/latest/download" % REPO)
        self.lista = ""
        self.mensaje = ""
        self.lock = threading.Lock()

    def _bajar(self, nombre):
        r = subprocess.run(["/usr/bin/curl", "-fsSL", "--proto", "=https,file", "--proto-redir", "=https",
                            "--max-time", "20", "--max-filesize", "5000000", self.base + "/" + nombre],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if r.returncode:
            raise OSError("No pude consultar GitHub. Revisa el internet.")
        return r.stdout

    def buscar(self):
        if not self.carpeta:
            self.mensaje = "Las actualizaciones funcionan solo dentro de la app."
            return
        with self.lock:
            try:
                info = json.loads(self._bajar("version.json").decode("utf-8"))
                v = str(info["version"])
                if numeros(v) <= numeros(VERSION):
                    self.mensaje = "Ya tienes la última versión."
                    return
                try:
                    with open(os.path.join(self.carpeta, "fallida.txt"), encoding="utf-8") as f:
                        if f.read().strip() == v:
                            self.mensaje = "La versión %s falló al abrir. Sigues en la anterior." % v
                            return
                except FileNotFoundError:
                    pass
                codigo = self._bajar("luces.py")
                if hashlib.sha256(codigo).hexdigest() != info["sha256"]:
                    raise ValueError("el archivo llegó incompleto")
                if ('VERSION = "%s"' % v).encode() not in codigo:
                    raise ValueError("la versión no coincide")
                compile(codigo, "luces.py", "exec")
                os.makedirs(self.carpeta, exist_ok=True)
                tmp = os.path.join(self.carpeta, "luces.py.tmp")
                with open(tmp, "wb") as f:
                    f.write(codigo)
                os.replace(tmp, self.archivo())
                self.lista = v
                self.mensaje = "Versión %s lista." % v
            except (OSError, ValueError, KeyError, TypeError, SyntaxError) as e:
                self.mensaje = "No se pudo actualizar: %s" % e

    def archivo(self):
        return os.path.join(self.carpeta, "luces.py")

    def siempre(self):
        while True:
            self.buscar()
            time.sleep(6 * 3600)

    def reiniciar(self):
        time.sleep(0.4)
        ma.desconectar()
        env = dict(os.environ, LUCES_PUERTO=str(PUERTO_WEB), LUCES_SIN_NAVEGADOR="1")
        os.execve(sys.executable, [sys.executable, self.archivo()], env)


# ------------------------------------------------------------------ web
ma = MA()
act = Actualizador()
conf = leer_config()
conf_demo = config_vacia()
puerto_demo = None
conf_lock = threading.Lock()


def conf_actual():
    return conf_demo if ma.demo else conf


class Web(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _host_ok(self):
        return self.headers.get("Host", "") in ("127.0.0.1:%d" % PUERTO_WEB, "localhost:%d" % PUERTO_WEB)

    def _resp(self, codigo, cuerpo, tipo="application/json; charset=utf-8"):
        if not isinstance(cuerpo, bytes):
            cuerpo = json.dumps(cuerpo, ensure_ascii=False).encode()
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_GET(self):
        if not self._host_ok():
            return self._resp(403, {"error": "Host no permitido"})
        if self.path == "/":
            return self._resp(200, HTML.replace("__TOKEN__", TOKEN).encode(), "text/html; charset=utf-8")
        if self.path.startswith("/api/estado"):
            if self.headers.get("X-Luces") != TOKEN:
                return self._resp(403, {"error": "Recarga la página"})
            m = re.search(r"desde=(\d+)", self.path)
            ma.ultimo_sondeo = time.time()
            return self._resp(200, {"estado": ma.estado, "login": ma.login, "error": ma.error,
                                    "demo": ma.demo, "version": VERSION,
                                    "lista": act.lista, "act": act.mensaje, "log": ma.desde(int(m.group(1)) if m else 0)})
        return self._resp(404, {"error": "No existe"})

    def do_POST(self):
        global puerto_demo
        largo = int(self.headers.get("Content-Length") or 0)
        if largo > 2000000:
            self.close_connection = True
            return self._resp(413, {"error": "Demasiado grande"})
        crudo = self.rfile.read(largo)
        if not self._host_ok() or self.headers.get("X-Luces") != TOKEN:
            return self._resp(403, {"error": "Recarga la página"})
        try:
            d = json.loads(crudo or b"{}")
            if self.path == "/api/conectar":
                if d.get("demo"):
                    puerto_demo = puerto_demo or servidor_demo()
                    ok = ma.conectar("127.0.0.1", puerto_demo, "demo", "", demo=True)
                else:
                    ip, usuario = str(d.get("ip", "")).strip(), str(d.get("usuario", "")).strip()
                    if not ip or not usuario:
                        return self._resp(400, {"error": "Faltan la IP o el usuario"})
                    with conf_lock:
                        conf["ip"], conf["usuario"] = ip, usuario
                        guardar_config(conf)
                    ok = ma.conectar(ip, PUERTO_MA, usuario, str(d.get("clave", "")))
                return self._resp(200, {"ok": ok, "error": ma.error, "config": conf_actual()})
            if self.path == "/api/desconectar":
                ma.desconectar()
                return self._resp(200, {"ok": True, "config": conf})
            if self.path == "/api/cmd":
                ma.enviar(str(d.get("cmd", "")))
                return self._resp(200, {"ok": True})
            if self.path == "/api/boton":
                ej = str(d.get("ejec", ""))
                if not re.fullmatch(r"\d{1,4}\.\d{1,4}", ej):
                    return self._resp(400, {"error": "Ejecutor no válido"})
                (ma.oprimir if d.get("abajo") else ma.soltar)(ej)
                return self._resp(200, {"ok": True})
            if self.path == "/api/buscar":
                act.buscar()
                return self._resp(200, {"mensaje": act.mensaje, "lista": act.lista})
            if self.path == "/api/reiniciar":
                if not act.lista:
                    return self._resp(400, {"error": "No hay una versión nueva lista"})
                self._resp(200, {"ok": True})
                threading.Thread(target=act.reiniciar, daemon=True).start()
                return None
            if self.path == "/api/config":
                c = conf_actual()
                with conf_lock:
                    for k in ("grupos", "macros", "presets", "ejecutores", "favoritos"):
                        if isinstance(d.get(k), list):
                            c[k] = d[k]
                    if not ma.demo:
                        guardar_config(c)
                return self._resp(200, {"ok": True, "config": c})
            if self.path == "/api/leer":
                return self._resp(200, {"config": conf_actual()})
            if self.path == "/api/importar":
                pagina = max(1, min(999, int(d.get("pagina") or 1)))
                r = ma.importar(pagina)
                c = conf_actual()
                with conf_lock:
                    c["pagina"] = pagina
                    c["ejecutores"] = [e for e in c["ejecutores"] if e.get("p") != pagina] + r["ejecutores"]
                    for k in ("grupos", "macros", "presets"):
                        if r[k]:
                            c[k] = r[k]
                    if not ma.demo:
                        guardar_config(c)
                return self._resp(200, {"ok": True, "config": c, "cuenta": {k: len(v) for k, v in r.items()}})
            return self._resp(404, {"error": "No existe"})
        except (ValueError, TypeError, AttributeError) as e:
            return self._resp(400, {"error": "Dato no válido: %s" % e})
        except OSError as e:
            return self._resp(503, {"error": str(e)})


HTML = r"""<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ADC-DMX</title>
<style>
:root{--f:#131110;--p:#1d1a18;--p2:#2a2522;--l:#3d3631;--t:#f3ece4;--s:#b3a79b;--a:#f2a33a;--r:#ee5a43;--v:#6cc38a}
*{box-sizing:border-box}
body{margin:0;background:var(--f);color:var(--t);font:15px/1.4 -apple-system,BlinkMacSystemFont,"Helvetica Neue",sans-serif;height:100vh;display:flex;flex-direction:column;overflow:hidden}
button,input,select{font:inherit;color:inherit}
button{background:var(--p2);border:1px solid var(--l);border-radius:8px;padding:9px 14px;cursor:pointer;min-height:40px}
button:hover:not(:disabled){border-color:var(--s)}
button:disabled{opacity:.4;cursor:not-allowed}
:focus-visible{outline:2px solid var(--a);outline-offset:2px}
button.pri{background:var(--a);border-color:var(--a);color:#1b1206;font-weight:600}
input,select{background:var(--f);border:1px solid var(--l);border-radius:8px;padding:9px 12px;min-height:40px;min-width:0}
header{display:flex;align-items:center;gap:16px;padding:10px 18px;background:var(--p);border-bottom:1px solid var(--l);flex-wrap:wrap}
header h1{font-size:17px;margin:0}
nav{display:flex;gap:4px}
nav button{background:none;border-color:transparent;color:var(--s)}
nav button[aria-current=true]{background:var(--p2);color:var(--t);border-color:var(--l)}
nav{margin-right:auto}
#est{display:flex;align-items:center;gap:8px;color:var(--s)}
#est i{width:10px;height:10px;border-radius:50%;background:var(--r)}
#est.ok i{background:var(--v)}#est.med i{background:var(--a)}
#aviso{padding:9px 18px;background:#4a1f17;display:none}
#aviso.ver{display:block}#aviso.info{background:#4b3512}
main{flex:1;overflow:auto;padding:18px}
section{display:none}section.ver{display:block}
h2{font-size:15px;margin:0 0 10px}
h3{font-size:14px;margin:18px 0 8px;color:var(--zc,var(--s));font-weight:600}
.nota{color:var(--s);max-width:66ch;margin:0 0 14px}
.rej{display:grid;grid-template-columns:repeat(auto-fill,minmax(148px,1fr));gap:8px}
.ficha{text-align:left;min-height:58px;overflow-wrap:anywhere;line-height:1.25}
.ficha small{display:block;color:var(--s);font-size:12px}
.ficha[aria-pressed=true]{background:var(--zc,var(--a));border-color:var(--zc,var(--a));color:#130f0c;font-weight:600}
.ficha[aria-pressed=true] small{color:#130f0c}
.execs{display:flex;gap:10px;overflow-x:auto;padding-bottom:12px}
.ex{width:104px;flex:none;background:var(--p);border:1px solid var(--l);border-radius:10px;padding:10px;display:flex;flex-direction:column;gap:8px}
.ex b{font-size:13px;height:36px;overflow:hidden;overflow-wrap:anywhere;line-height:18px}
.ex button{padding:6px;min-height:38px}
.fad{position:relative;background:var(--f);border:1px solid var(--l);border-radius:8px;overflow:hidden;touch-action:none;cursor:pointer;user-select:none;-webkit-user-select:none}
.fad.v{height:200px}.fad.h{height:52px;flex:1;min-width:160px}
.fad div{position:absolute;left:0;bottom:0;background:var(--a);opacity:.85}
.fad.v div{width:100%}.fad.h div{height:100%}
.fad span{position:absolute;inset:0;display:grid;place-items:center;font-weight:700;font-variant-numeric:tabular-nums;text-shadow:0 1px 4px #000,0 0 2px #000;pointer-events:none}
.des .fad{opacity:.4;pointer-events:none}
.fila{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
#pie{display:flex;gap:14px;align-items:center;padding:10px 18px;background:var(--p);border-top:1px solid var(--l)}
#pie label{font-weight:600;white-space:nowrap}
#negro{background:#4a1f17;border-color:var(--r);position:relative;overflow:hidden;min-width:170px;min-height:52px;touch-action:none;user-select:none;-webkit-user-select:none}
#negro i{position:absolute;inset:0;background:var(--r);transform:scaleX(0);transform-origin:left}
#negro.carga i{transform:scaleX(1);transition:transform .6s linear}
#negro span{position:relative}
#negro.act{background:var(--v);border-color:var(--v);color:#0c1a11;font-weight:700}
.zonas{display:grid;grid-template-columns:minmax(0,1fr) 370px;gap:22px;align-items:start}
.lado{position:sticky;top:0;background:var(--p);border:1px solid var(--l);border-radius:12px;padding:16px}
.lado .rej{grid-template-columns:repeat(auto-fill,minmax(98px,1fr));max-height:38vh;overflow:auto}
.lado .ficha{min-height:44px;font-size:14px}
#log{background:#0c0a09;border:1px solid var(--l);border-radius:10px;height:52vh;overflow:auto;padding:12px;font:13px/1.5 ui-monospace,Menlo,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
#log .yo{color:var(--a)}
form.caja{display:grid;gap:12px;max-width:420px}
form.caja label{display:grid;gap:4px;color:var(--s)}
.fav{display:grid;grid-template-columns:1fr auto 1fr auto auto;gap:8px;margin-bottom:8px;max-width:900px}
.ficha.hold{border-color:var(--a);touch-action:none;user-select:none;-webkit-user-select:none}.ficha.hold.on{background:var(--a);color:#1b1206;font-weight:600}.ficha.hold.on small{color:#1b1206}
.par{background:var(--p2);border:1px solid var(--l);border-radius:8px;padding:9px 12px;display:grid;gap:8px}.par .fila{flex-wrap:nowrap}.par button{flex:1;padding:6px;background:var(--p)}
.sw{display:block;height:10px;border-radius:3px;margin-bottom:6px;border:1px solid #0006}
#soltar2.hay{background:var(--a);border-color:var(--a);color:#1b1206;font-weight:600}
#favs{grid-template-columns:repeat(auto-fill,minmax(168px,1fr))}#favs .ficha{min-height:84px}
.bloque{padding-bottom:26px;margin-bottom:26px;border-bottom:1px solid var(--l)}
@media(max-width:900px){.zonas{grid-template-columns:1fr}.lado{position:static}}
</style></head><body class="des">
<header><h1>ADC-DMX</h1>
<nav><button data-s="operar">Operar</button><button data-s="zonas">Zonas</button><button data-s="consola">Comandos</button><button data-s="ajustes">Ajustes</button></nav>
<button id="nueva" class="pri" style="display:none"></button><div id="est" role="status"><i></i><span>Sin conexión</span></div></header>
<div id="aviso" role="alert"></div>
<main>
<section id="operar">
 <div class="bloque"><h2>Mis botones</h2><div id="favs" class="rej"></div></div>
 <div class="bloque"><h2>Ejecutores <span id="pagtxt"></span></h2>
 <p class="nota">La app no lee la posición real de los faders. Un «—» indica que aún no lo has movido desde aquí: al tocarlo, salta al punto donde hagas clic.</p>
 <div id="execs" class="execs"></div></div>
 <h2>Macros</h2><div id="macros" class="rej"></div>
</section>
<section id="zonas"><div class="zonas"><div><h2>Elige uno o varios grupos</h2><div id="grupos"></div></div>
 <div class="lado"><h2 id="seltxt">Nada seleccionado</h2>
 <div class="fila" style="margin-bottom:10px"><div id="dim" class="fad h"></div></div>
 <div class="fila" style="margin-bottom:14px"><button data-dim="0">0</button><button data-dim="50">50</button><button data-dim="100">Full</button><button id="quitar">Quitar selección</button></div>
 <div class="fila" id="tipos" style="margin-bottom:10px"></div><div id="presets" class="rej"></div><button id="vsn" style="margin-top:8px"></button>
 <p class="nota" style="margin:14px 0 10px">Lo que cambias aquí manda sobre los ejecutores hasta que lo sueltes.</p>
 <button id="soltar" class="pri" style="width:100%">Soltar todo (ClearAll)</button></div></div>
</section>
<section id="consola"><h2>Línea de comandos</h2>
 <form id="fcmd" class="fila" style="margin-bottom:12px"><input id="cmd" aria-label="Comando" placeholder="Group 1 At 50" style="flex:1" autocomplete="off" spellcheck="false"><button class="pri">Enviar</button></form>
 <div id="log" tabindex="0" aria-label="Respuestas de grandMA2"></div>
</section>
<section id="ajustes">
 <div class="bloque"><h2>Conexión</h2><form id="fcon" class="caja">
 <label>IP del PC con grandMA2<input id="ip" placeholder="192.168.1.50" autocomplete="off"></label>
 <label>Usuario de grandMA2<input id="usuario" autocomplete="off" spellcheck="false"></label>
 <label>Contraseña (no se guarda)<input id="clave" type="password" autocomplete="off"></label>
 <div class="fila"><button class="pri" id="bcon">Conectar</button><button type="button" id="bdemo">Probar en demo</button><button type="button" id="bdes">Desconectar</button></div></form></div>
 <div class="bloque"><h2>Traer nombres del show</h2><p class="nota">Lee grupos, presets, macros y los ejecutores de una página. No cambia el show. Repítelo con otra página para sumar sus ejecutores.</p>
 <div class="fila"><label>Página de ejecutores <input id="pag" type="number" min="1" max="999" value="1" style="width:84px"></label><button id="bimp" class="pri">Traer del show</button><span id="impres" role="status"></span></div></div>
 <h2>Mis botones</h2><p class="nota">Cualquier comando de grandMA2, por ejemplo <code>Go Macro 1</code>. Para un ejecutor, elige el tipo y escribe su número, como <code>1.120</code>.</p>
 <div id="edfav"></div><div class="fila bloque"><button id="masfav">Agregar botón</button><button id="gfav" class="pri">Guardar botones</button></div>
 <h2>ADC-DMX <span id="ver"></span></h2><p class="nota">Las versiones nuevas se bajan solas y se aplican la próxima vez que abras la app.</p>
 <div class="fila"><button id="buscar">Buscar actualización</button><span id="actmsg" role="status"></span></div>
</section></main>
<div id="pie"><label id="gml">Grand Master</label><div id="gm" class="fad h"></div><button id="soltar2" title="ClearAll: quita lo que pusiste en Zonas">Soltar todo</button><button id="negro"><i></i><span>Mantén para apagón</span></button></div>
<script>
const TOKEN="__TOKEN__",$=q=>document.querySelector(q),$$=q=>[...document.querySelectorAll(q)];
const ZONAS=[["Todo",/\btodo|\ball\b/i,"#f3ece4"],["Infierno",/infierno/i,"#f0684a"],["Purgatorio",/purga/i,"#b58cf0"],["Cielo",/cielo/i,"#62b3f2"],["Paraíso",/para[ií]so/i,"#eac54f"],["Inframundo",/inframundo/i,"#d98a6a"],["Tierra",/tierra/i,"#8fbf6a"],["Cabina DJ",/cabina|\bdj\b/i,"#f08cbc"],["Escaleras",/escalera/i,"#5cc8b4"],["Humo y láser",/humo|l[aá]ser|haze|smoke/i,"#a9b4bd"]];
const TIPOS={4:"Color",2:"Posición",3:"Gobo",5:"Beam"};
let C={grupos:[],macros:[],presets:[],ejecutores:[],favoritos:[]},E={estado:"desconectado"},sel=new Set(),tipo="4",ult=0,vex={};
function el(t,p={},...h){const e=document.createElement(t);for(const k in p){if(k.startsWith("on"))e[k]=p[k];else if(k==="style")e.style.cssText=p[k];else if(p[k]!=null)e.setAttribute(k,p[k])}e.append(...h);return e}
async function api(r,d){let x;try{x=await fetch("/api/"+r,{method:"POST",headers:{"X-Luces":TOKEN,"Content-Type":"application/json"},body:JSON.stringify(d||{})})}catch(e){throw Error("El programa no está corriendo. Ábrelo otra vez en la Terminal.")}const j=await x.json();if(!x.ok)throw Error(j.error||"Error");return j}
let avT;function aviso(t,info){const a=$("#aviso");a.textContent=t||"";a.className=t?"ver"+(info?" info":""):"";clearTimeout(avT);if(t)avT=setTimeout(()=>a.className="",9000)}
let cadena=Promise.resolve();
const manda=c=>cadena=cadena.then(()=>api("cmd",{cmd:c}).then(()=>true,e=>(aviso(e.message),false)));
// Botones de mantener: el programa se encarga de que el Off siempre salga
let hold=null;const boton=(ejec,abajo)=>cadena=cadena.then(()=>api("boton",{ejec,abajo}).catch(e=>aviso(e.message)));
function suelta(){if(!hold)return;const h=hold;hold=null;h.b.classList.remove("on");boton(h.id,false)}
["pointerup","pointercancel","keyup"].forEach(e=>addEventListener(e,suelta,true));addEventListener("blur",suelta);
document.addEventListener("visibilitychange",()=>document.hidden&&suelta());
function aprieta(b,id){if(hold||E.estado!=="conectado")return;hold={b,id};b.classList.add("on");boton(id,true)}
// Envía solo el último valor de cada fader, sin amontonar comandos
const cola={};function suave(k,c){const q=cola[k]||(cola[k]={});q.p=c;if(q.b)return;q.b=true;(async()=>{while(q.p){const c=q.p;q.p=null;await manda(c);await new Promise(r=>setTimeout(r,50))}q.b=false})()}
function fader(d,vert,nombre,cb){const b=el("div"),s=el("span");d.replaceChildren(b,s);let v=null;
 d.tabIndex=0;d.setAttribute("role","slider");d.setAttribute("aria-label",nombre);d.setAttribute("aria-valuemin",0);d.setAttribute("aria-valuemax",100);
 const pinta=x=>{v=x;s.textContent=x==null?"—":x;b.style[vert?"height":"width"]=(x||0)+"%";x==null?d.removeAttribute("aria-valuenow"):d.setAttribute("aria-valuenow",x)};
 const pon=x=>{x=Math.max(0,Math.min(100,Math.round(x)));if(x===v)return;pinta(x);cb(x)};
 const mov=e=>{const r=d.getBoundingClientRect();pon(vert?(r.bottom-e.clientY)/r.height*100:(e.clientX-r.left)/r.width*100)};
 d.onpointerdown=e=>{if(e.button)return;d.setPointerCapture(e.pointerId);mov(e)};
 d.onpointermove=e=>{if(d.hasPointerCapture(e.pointerId))mov(e)};
 d.onkeydown=e=>{if(E.estado!=="conectado"||v==null)return;const p={ArrowUp:1,ArrowRight:1,ArrowDown:-1,ArrowLeft:-1,PageUp:10,PageDown:-10}[e.key];if(p){e.preventDefault();pon(v+p)}};
 pinta(null);return{pinta,get v(){return v}}}
const GMC=x=>'SpecialMaster "grandmaster"."grand" At '+x;
let negro=false,antes=100;
const gm=fader($("#gm"),false,"Grand Master",x=>{if(negro)finNegro();suave("gm",GMC(x))});
function finNegro(){negro=false;$("#negro").classList.remove("act");$("#negro span").textContent="Mantén para apagón"}
function ponNegro(){antes=gm.v||100;negro=true;gm.pinta(0);suave("gm",GMC(0));$("#negro").classList.add("act");$("#negro span").textContent="Volver a "+antes+" %"}
let nt,recien=false;const ng=$("#negro");
function ini(){if(E.estado!=="conectado"||negro||nt)return;ng.classList.add("carga");nt=setTimeout(()=>{nt=null;ng.classList.remove("carga");recien=true;ponNegro()},600)}
function can(){clearTimeout(nt);nt=null;ng.classList.remove("carga")}
ng.onpointerdown=()=>{recien=false;ini()};ng.onpointerup=ng.onpointerleave=ng.onpointercancel=can;
ng.onkeydown=e=>{if(e.repeat)return e.preventDefault();if((e.key===" "||e.key==="Enter")&&!e.repeat){recien=false;ini()}};ng.onkeyup=can;
ng.onclick=()=>{if(recien){recien=false;return}if(negro){gm.pinta(antes);suave("gm",GMC(antes));finNegro()}};
const G=()=>"Group "+[...sel].sort((a,b)=>a-b).join(" + ");
const dim=fader($("#dim"),false,"Intensidad",x=>{if(!sel.size){dim.pinta(null);return aviso("Primero elige un grupo.",true)}retiene(),suave("dim",G()+" At "+x)});
$$("[data-dim]").forEach(b=>b.onclick=()=>{if(!sel.size)return aviso("Primero elige un grupo.",true);dim.pinta(+b.dataset.dim);retiene(),suave("dim",G()+" At "+b.dataset.dim)});
$("#quitar").onclick=()=>{sel.clear();dim.pinta(null);pGrupos()};
$("#soltar").onclick=$("#soltar2").onclick=async()=>{if(!await manda("ClearAll"))return;$("#soltar2").classList.remove("hay");sel.clear();dim.pinta(null);pGrupos()};
const PELIGRO=/^\s*(del|sto|shut|reb|rest|loads|news|saves|upd|ass|rem|cop|mov|cle\w*\s+sh|psr|imp|sel.*dr|edi|cut|pas|lab|setip|update)/i;
function corre(c){if(PELIGRO.test(c)&&!confirm("Este comando puede cambiar el show o el equipo:\n\n"+c+"\n\n¿Enviarlo?"))return false;manda(c);return true}
const vacio=t=>el("p",{class:"nota",style:"grid-column:1/-1"},t);
function ver(s){$$("section").forEach(x=>x.classList.toggle("ver",x.id===s));$$("nav button").forEach(b=>b.setAttribute("aria-current",b.dataset.s===s))}
$$("nav button").forEach(b=>b.onclick=()=>ver(b.dataset.s));
function pGrupos(){const c=$("#grupos");c.replaceChildren();if(!C.grupos.length)c.append(vacio("Aún no hay grupos. Conéctate y usa Ajustes → Traer del show."));
 const z=ZONAS.map(x=>[x[0],x[2],[]]);z.push(["Otros","#f2a33a",[]]);
 C.grupos.forEach(g=>{let i=ZONAS.findIndex(x=>x[1].test(g.nombre));z[i<0?z.length-1:i][2].push(g)});
 z.filter(x=>x[2].length).forEach(([n,col,gs])=>{const r=el("div",{class:"rej"});gs.forEach(g=>r.append(el("button",{class:"ficha","aria-pressed":sel.has(g.n),onclick:()=>{sel.has(g.n)?sel.delete(g.n):sel.add(g.n);dim.pinta(null);pGrupos()}},g.nombre,el("small",{},"Grupo "+g.n))));c.append(el("div",{style:"--zc:"+col},el("h3",{},n),r))});
 $("#seltxt").textContent=sel.size?(sel.size===1?"1 grupo seleccionado":sel.size+" grupos seleccionados"):"Nada seleccionado"}
function pPresets(){$("#tipos").replaceChildren(...["4","2","3","5"].map(t=>el("button",{class:"ficha",style:"min-height:38px","aria-pressed":t===tipo,onclick:()=>{tipo=t;pPresets()}},TIPOS[t])));
 const t=C.presets.filter(p=>p.tipo===tipo),sn=t.filter(sinNombre),l=verSN?t:t.filter(p=>!sinNombre(p));
 $("#presets").replaceChildren(...(t.length?l.map(p=>el("button",{class:"ficha",onclick:()=>{if(!sel.size)return aviso("Primero elige un grupo.",true);retiene();manda(G()+" At Preset "+p.tipo+"."+p.n)}},...muestra(p),p.nombre)):[vacio("No hay presets de "+TIPOS[tipo]+".")]));
 const b=$("#vsn");b.style.display=sn.length?"":"none";b.textContent=verSN?"Ocultar sin nombre":"Mostrar "+sn.length+" sin nombre"}
let verSN=false;$("#vsn").onclick=()=>{verSN=!verSN;pPresets()};
const sinNombre=p=>/^(position|gobo|color|beam)\s+\d+\.\d+$/i.test(p.nombre);
const COL=[[/fern green/i,"#4f9a3d"],[/white|blanco|open/i,"#ffffff"],[/\bred\b|rojo/i,"#f01818"],[/green|verde/i,"#1fc93a"],[/blue|azul/i,"#1f46ff"],[/cyan|cian/i,"#19dcf0"],[/magenta/i,"#f01fd0"],[/yellow|amarillo/i,"#ffe11f"],[/\blav/i,"#b79bff"],[/orange|naranja/i,"#ff8a14"],[/[aá]mbar|amber/i,"#ffb01f"],[/\buv\b/i,"#5a18d6"],[/pink|rosad/i,"#ff7ab8"],[/\bcto\b/i,"#ffc98a"],[/\bctb\b/i,"#bcdcff"],[/maroon/i,"#7d1024"]];
function muestra(p){if(p.tipo!=="4")return[];const c=COL.map(x=>[p.nombre.search(x[0]),x[1]]).filter(x=>x[0]>=0).sort((a,b)=>a[0]-b[0]);if(/fern green/i.test(p.nombre))c.length=1;return c.length?[el("i",{class:"sw",style:"background:"+(c.length>1?`linear-gradient(90deg,${c[0][1]} 50%,${c[1][1]} 50%)`:c[0][1])})]:[]}
const retiene=()=>$("#soltar2").classList.add("hay");
function pExecs(){const l=C.ejecutores.slice().sort((a,b)=>a.p-b.p||a.n-b.n);
 $("#execs").replaceChildren(...(l.length?l.map(x=>{const id=x.p+"."+x.n,d=el("div",{class:"fad v"});const c=el("div",{class:"ex"},el("b",{title:x.nombre},x.nombre));
  if(x.n<=90){c.append(d);const f=fader(d,true,x.nombre,v=>{vex[id]=v;suave("e"+id,"Executor "+id+" At "+v)});if(vex[id]!=null)f.pinta(vex[id])}
  c.append(el("button",{onclick:()=>manda("Go Executor "+id)},"Go"),el("button",{onclick:()=>manda("Off Executor "+id)},"Off"),el("small",{style:"color:var(--s)"},id));return c}):[vacio("Aún no hay ejecutores. Conéctate y usa Ajustes → Traer del show.")]))}
function bFav(f){
 if(f.modo==="hold"){const b=el("button",{class:"ficha hold"},f.nombre,el("small",{},"Mantén oprimido · "+f.ejec));
  b.onpointerdown=e=>{if(!e.button)aprieta(b,f.ejec)};b.onkeydown=e=>{if(e.key===" "||e.key==="Enter"){e.preventDefault();if(!e.repeat)aprieta(b,f.ejec)}};b.oncontextmenu=e=>e.preventDefault();return b}
 if(f.modo==="onoff")return el("div",{class:"ficha par"},el("span",{},f.nombre,el("small",{},"Ejecutor "+f.ejec)),el("div",{class:"fila"},el("button",{"aria-label":"Encender "+f.nombre,onclick:()=>manda("Go Executor "+f.ejec)},"Go"),el("button",{"aria-label":"Apagar "+f.nombre,onclick:()=>manda("Off Executor "+f.ejec)},"Off")));
 return el("button",{class:"ficha",onclick:()=>{if(f.confirmar&&!confirm("¿Lanzar «"+f.nombre+"»?"))return;corre(f.cmd)}},f.nombre,el("small",{},f.cmd))}
function pFavs(){$("#favs").replaceChildren(...(C.favoritos.length?C.favoritos.map(bFav):[vacio("Crea aquí tus accesos rápidos desde Ajustes → Mis botones.")]));
 const MM=C.macros.filter(m=>!/color picker/i.test(m.nombre));
 $("#macros").replaceChildren(...(MM.length?MM.map(m=>el("button",{class:"ficha",onclick:()=>{if(confirm("¿Lanzar la macro «"+m.nombre+"»?"))manda("Go Macro "+m.n)}},m.nombre,el("small",{},"Macro "+m.n))):[vacio("Aún no hay macros.")]))}
function filaFav(f={}){const m=f.modo||"cmd",sl=el("select",{"aria-label":"Tipo"},...[["hold","Mantener oprimido"],["onoff","Go y Off"],["cmd","Comando"]].map(o=>el("option",{value:o[0]},o[1])));sl.value=m;
 const v=el("input",{"aria-label":"Ejecutor o comando",value:(m==="cmd"?f.cmd:f.ejec)||"",spellcheck:"false"}),k=el("input",{type:"checkbox",style:"min-height:0"});k.checked=!!f.confirmar;const kl=el("label",{class:"fila",style:"gap:6px"},k,"Confirmar");
 const aj=()=>{v.placeholder=sl.value==="cmd"?"Go Macro 1":"1.120";kl.style.visibility=sl.value==="cmd"?"":"hidden"};sl.onchange=aj;aj();
 const r=el("div",{class:"fav"},el("input",{"aria-label":"Nombre",placeholder:"Nombre",value:f.nombre||""}),sl,v,kl,el("button",{onclick:()=>r.remove()},"Quitar"));$("#edfav").append(r)}
$("#masfav").onclick=()=>filaFav();
$("#gfav").onclick=async()=>{const f=[];for(const r of $$("#edfav .fav")){const i=r.querySelectorAll("input"),modo=r.querySelector("select").value,v=i[1].value.trim(),nombre=i[0].value.trim()||v;if(!v)continue;
 if(modo==="cmd")f.push({nombre,modo,cmd:v,confirmar:i[2].checked});else{if(!/^\d+\.\d+$/.test(v))return aviso("«"+nombre+"»: escribe página.ejecutor, por ejemplo 1.120.");f.push({nombre,modo,ejec:v,cmd:"Toggle Executor "+v})}}
 try{carga((await api("config",{favoritos:f})).config);aviso("Botones guardados.",true)}catch(e){aviso(e.message)}};
function carga(c){C=c;const ids=new Set(C.grupos.map(g=>g.n));[...sel].forEach(n=>ids.has(n)||sel.delete(n));$("#edfav").replaceChildren();C.favoritos.forEach(filaFav);$("#pag").value=C.pagina||1;pGrupos();pPresets();pExecs();pFavs()}
async function conecta(d){const b=[$("#bcon"),$("#bdemo")];b.forEach(x=>x.disabled=true);$("#bcon").textContent="Conectando…";try{const r=await api("conectar",d);vex={};gm.pinta(null);finNegro();carga(r.config);if(!r.ok)aviso(r.error||"No se pudo conectar.");else{aviso("");await sondeo();if(!C.grupos.length)await importa();ver(C.favoritos.length?"operar":C.grupos.length?"zonas":"ajustes")}}catch(e){aviso(e.message)}b.forEach(x=>x.disabled=false);$("#bcon").textContent="Conectar"}
$("#fcon").onsubmit=e=>{e.preventDefault();conecta({ip:$("#ip").value,usuario:$("#usuario").value,clave:$("#clave").value})};
$("#bdemo").onclick=()=>conecta({demo:true});
$("#bdes").onclick=async()=>{try{carga((await api("desconectar")).config);sondeo()}catch(e){aviso(e.message)}};
async function importa(){const b=$("#bimp"),o=$("#impres");b.disabled=true;o.textContent="Leyendo el show…";try{const r=await api("importar",{pagina:+$("#pag").value});carga(r.config);const n=r.cuenta;o.textContent=n.grupos+n.macros+n.presets+n.ejecutores?`${n.grupos} grupos, ${n.presets} presets, ${n.ejecutores} ejecutores, ${n.macros} macros`:"No llegó ningún nombre. Mira la respuesta en Comandos y revisa los permisos del usuario."}catch(e){o.textContent="";aviso(e.message)}b.disabled=false}
$("#bimp").onclick=importa;
const hist=[];let hi=0;$("#fcmd").onsubmit=e=>{e.preventDefault();const c=$("#cmd").value.trim();if(c&&corre(c)){hist.push(c);hi=hist.length;$("#cmd").value=""}};
$("#cmd").onkeydown=e=>{if(e.key==="ArrowUp"&&hi>0){e.preventDefault();$("#cmd").value=hist[--hi]}else if(e.key==="ArrowDown"&&hi<hist.length){e.preventDefault();$("#cmd").value=hist[++hi]||""}};
$("#buscar").onclick=async()=>{const b=$("#buscar");b.disabled=true;$("#actmsg").textContent="Buscando…";try{await api("buscar");await sondeo()}catch(e){aviso(e.message)}b.disabled=false};
$("#nueva").onclick=async()=>{if(!confirm("La app se reinicia y tendrás que conectarte otra vez. Las luces quedan como están.\n\n¿Reiniciar ahora?"))return;try{await api("reiniciar");aviso("Actualizando…",true)}catch(e){aviso(e.message)}};
let son=false;async function sondeo(){if(son)return;son=true;try{const r=await fetch("/api/estado?desde="+ult,{headers:{"X-Luces":TOKEN}});if(r.status===403)return location.reload();E=await r.json();
 const L=$("#log"),abajo=L.scrollHeight-L.scrollTop-L.clientHeight<40;E.log.forEach(l=>{if(l.n<=ult)return;ult=l.n;L.append(el("div",{class:l.t},(l.t==="yo"?"> ":"")+l.x))});while(L.childElementCount>500)L.firstChild.remove();if(abajo)L.scrollTop=L.scrollHeight}
 catch(e){E={estado:"caido"}}finally{son=false}
 const c=E.estado==="conectado",d=$("#est");d.className=c?(E.login==="ok"?"ok":"med"):E.estado==="conectando"?"med":"";
 d.lastElementChild.textContent=E.estado==="caido"?"El programa está cerrado":c?(E.demo?"Demo, sin luces reales":E.login==="ok"?"Conectado":"Conectado, login sin confirmar: mira Comandos"):E.estado==="conectando"?"Conectando…":E.error||"Sin conexión";
 document.body.classList.toggle("des",!c);const nv=$("#nueva");nv.style.display=E.lista?"":"none";nv.textContent="Versión "+E.lista+" lista · Reiniciar";$("#ver").textContent=E.version||"";$("#actmsg").textContent=E.act||"";$$("#operar button,#zonas button,#fcmd button,#bimp,#negro,#soltar2").forEach(b=>{if(b.id!=="bimp"||!c||$("#impres").textContent!=="Leyendo el show…")b.disabled=!c})}
setInterval(sondeo,700);
(async()=>{ver("ajustes");try{const r=await api("leer");carga(r.config);$("#ip").value=r.config.ip||"";$("#usuario").value=r.config.usuario||"";await sondeo();if(E.estado==="conectado")ver(C.favoritos.length?"operar":"zonas")}catch(e){aviso(e.message)}})();
</script></body></html>"""


class Servidor(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # Sin buscar el nombre del equipo: en Mac esa consulta puede tardar muchos segundos
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = self.server_address[:2]


def vigilar_padre(pid):
    """Si la app se cierra de golpe, este programa también se cierra."""
    while os.getppid() == pid:
        time.sleep(1)
    ma.desconectar()
    os._exit(0)


def main():
    global PUERTO_WEB
    try:
        srv = Servidor(("127.0.0.1", PUERTO_WEB), Web)
    except OSError:
        sys.exit("El puerto %d está ocupado. ¿Ya tienes ADC-DMX abierto en otra ventana?" % PUERTO_WEB)
    PUERTO_WEB = srv.server_address[1]
    url = "http://127.0.0.1:%d" % PUERTO_WEB
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    threading.Thread(target=ma.vigilar, daemon=True).start()
    if act.carpeta:
        threading.Thread(target=act.siempre, daemon=True).start()
    if os.environ.get("LUCES_PADRE"):
        threading.Thread(target=vigilar_padre, args=(int(os.environ["LUCES_PADRE"]),), daemon=True).start()
    print("PUERTO %d" % PUERTO_WEB, flush=True)
    if not os.environ.get("LUCES_SIN_NAVEGADOR"):
        print("ADC-DMX %s en %s" % (VERSION, url))
        print("Deja esta ventana abierta. Para cerrar: Control + C", flush=True)
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nCerrado.")
    finally:
        ma.desconectar()


if __name__ == "__main__":
    main()

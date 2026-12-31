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
import io
import json
import math
import os
import re
import secrets
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "7.0.1"
REPO = "Brainwasher77/adc-dmx"
PUERTO_WEB = int(os.environ.get("LUCES_PUERTO", "8765"))
PUERTO_MA = 30000
PUERTO_REMOTO = int(os.environ.get("LUCES_PUERTO_REMOTO", "8766"))
ARCHIVO = os.path.expanduser(os.environ.get("LUCES_CONFIG", "~/.adc-dmx.json"))
ANTERIOR = os.path.expanduser(os.environ.get("LUCES_CONFIG_ANTERIOR", "~/.luces-adc.json"))
TOKEN = secrets.token_urlsafe(24)
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
TIPOS_PRESET = {"2": "Posición", "3": "Gobo", "4": "Color", "5": "Beam"}


def config_vacia():
    return {"ip": "", "usuario": "", "pagina": 1, "grupos": [], "macros": [],
            "presets": [], "ejecutores": [], "favoritos": [],
            "looks": [], "efectos": [],
            "lugar": "", "posiciones": {}, "midi": {}, "ritmo": 50, "probar": True, "lista": [], "seguro": "", "patrones": [], "link": False, "desfase": 0,
            "limitar": False, "cabezas": dict(CABEZAS)}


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


FALLA = re.compile(r"^\W*error\b|unknown (command|object)|illegal|no rights|not allowed|insufficient", re.I)


def arreglar(d):
    """Correcciones del show que pide Revisar show. La copia previa la hace la interfaz."""
    ma.comprobar()
    if d.get("tipo") == "nombre":
        obj, texto = str(d.get("obj") or ""), re.sub(r'["\r\n;$@]', "", str(d.get("texto") or "")).strip()[:40]
        m = re.fullmatch(r"(Preset|Executor) (\d+)\.(\d+)", obj)
        if not m or not texto:
            raise ValueError("falta el nombre")
        ma.enviar('Label %s "%s"' % (obj, texto))
        a, b = int(m.group(2)), int(m.group(3))
        for x in conf_actual()["presets" if m.group(1) == "Preset" else "ejecutores"]:
            if (x.get("tipo") == str(a) if m.group(1) == "Preset" else x.get("p") == a) and x.get("n") == b:
                x["nombre"] = texto
    elif d.get("tipo") == "grupo":
        n, ids = int(d.get("n") or 0), [int(x) for x in d.get("ids") or []]
        if n < 1 or not ids or min(ids) < 1:
            raise ValueError("faltan las luces del grupo")
        with escena.lock:
            ma.enviar_lote(["ClearAll", "Fixture " + " + ".join(str(x) for x in ids[:200]), "Store Group %d /overwrite" % n])
            escena._rehacer()
    else:
        raise ValueError("no sé corregir eso")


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
        self.oprimidos = {}       # botones de mantener que están abajo -> quién los tiene
        self.por_apagar = set()   # Off que todavía no han salido
        self.sondeos = {}         # última señal de vida de cada pantalla
        self.ecos = collections.deque(maxlen=400)   # comandos de efectos que no se muestran
        self.escena = None
        self.captura = None     # líneas @@ mientras se lee el patch
        self.leyendo = threading.Lock()
        self.sin_dmx, self.patch = None, {}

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
                cap = self.captura
                if cap is not None and "@@" in t:
                    if "Executing" not in t:
                        cap.append(t[t.index("@@") + 2:])
                    continue
                if "Executing : " in t and t.split("Executing : ", 1)[1].strip() in self.ecos:
                    continue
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
                try:
                    self.escena.reponer()
                except OSError:
                    pass
                return
            with self.lock:
                if self.sock is not None:
                    return

    def _enviar_crudo(self, cmd):
        with self.lock:
            if not self.sock:
                raise OSError("No hay conexión con grandMA2")
            self.sock.sendall(cmd.encode("utf-8") + b"\r\n")

    def comprobar(self):
        if self.estado != "conectado":
            raise OSError("No hay conexión con grandMA2")

    def enviar_lote(self, cmds, callado=False):
        self.comprobar()
        if cmds:
            if callado:
                self.ecos.extend(cmds)
            self._enviar_crudo("\r\n".join(cmds))
            if not callado:
                for c in cmds:
                    self.anotar("yo", c)

    def enviar(self, cmd, callado=False):
        cmd = re.sub(r"[\r\n]+", " ", cmd).strip()
        if not cmd:
            return
        if self.estado != "conectado":
            raise OSError("No hay conexión con grandMA2")
        self._enviar_crudo(cmd)
        self.anotar("yo", (cmd[:60] + "…") if callado else cmd)

    # ---- botones de mantener: el Off siempre sale, aunque la página se cierre ----
    def oprimir(self, ej, quien=""):
        with self.lock:
            self.por_apagar.discard(ej)
            self.sondeos[quien] = time.time()
            self.enviar("Go Executor " + ej)
            self.oprimidos[ej] = quien

    def soltar(self, ej, quien=""):
        with self.lock:
            self.oprimidos.pop(ej, None)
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
                for ej, quien in list(self.oprimidos.items()):
                    if time.time() - self.sondeos.get(quien, 0) > 3:
                        self.por_apagar.add(ej)
                        del self.oprimidos[ej]
            if self.por_apagar:
                self.apagar_pendientes()

    def desconectar(self):
        self.escena.estabilizar()
        with self.lock:
            self.por_apagar |= set(self.oprimidos)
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
        res = {"grupos": [], "macros": [], "presets": [], "ejecutores": [], "efectos": []}
        for n, nom in self._lua("G", "Group ", 1, 250):
            res["grupos"].append({"n": n, "nombre": nom or "Grupo %s" % n})
        for n, nom in self._lua("M", "Macro ", 1, 200):
            res["macros"].append({"n": n, "nombre": nom or "Macro %s" % n})
        for tipo in TIPOS_PRESET:
            for n, nom in self._lua("P" + tipo, "Preset %s." % tipo, 1, 100):
                res["presets"].append({"tipo": tipo, "n": n, "nombre": nom or "%s.%s" % (tipo, n)})
        for n, nom in self._lua("E", "Executor %d." % pagina, 1, 190):
            res["ejecutores"].append({"p": pagina, "n": n, "nombre": nom or "Exec %d.%s" % (pagina, n)})
        for n, nom in self._lua("F", "Effect ", 1, 200):
            res["efectos"].append({"n": n, "nombre": nom or "Efecto %s" % n})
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

    # ---- leer el patch (solo consulta, no cambia nada)
    def _volcar(self, lua, espera=25):
        """Corre Lua en la consola y devuelve lo que imprime con la marca @@."""
        self.captura = cap = []
        try:
            self.enviar_lote(["Lua \"local g,p=gma.show.getobj,gma.show.property %s gma.feedback('@@F'..'IN')\"" % lua], callado=True)
            fin = time.time() + espera
            while time.time() < fin and "FIN" not in cap:
                time.sleep(0.03)
                self.comprobar()
            return [x for x in cap if x != "FIN"], "FIN" in cap
        finally:
            self.captura = None

    def _consulta(self, x, espera=4):
        sal, ok = self._volcar(x, espera)
        return sal if ok else sal + ["(sin respuesta completa)"]

    def _dmx(self, a):
        """Los 20 canales que salen desde una dirección absoluta, o None si la consola no los dice."""
        return next(([int(float(v)) for v in x[2:].split(",") if v] for x in self._consulta(
            "local t='' for i=%d,%d do t=t..tostring(gma.show.getdmx(i) or 0)..',' end gma.feedback('@@D~'..t)" % (a, a + 19)) if x.startswith("D~")), None)

    def medir(self, n):
        """Salida DMX de una lámpara. Si la consola no responde una vez, no se insiste en esta conexión."""
        if self.sin_dmx == self.gen or self.demo or not self.leyendo.acquire(False):
            return None
        try:
            a = self.patch.get((self.gen, n))
            if not a:
                d = [x for l in self._consulta("for _,s in ipairs({'Fixture %d','Fixture %d.1'}) do local h=g.handle(s) if h then "
                                          "gma.feedback('@@P~'..tostring(p.get(h,'patch'))) end end" % (n, n)) if l.startswith("P~") for x in direcciones(l[2:])]
                if not d:
                    self.sin_dmx = self.gen
                    return None
                a = self.patch[(self.gen, n)] = (d[0][0] - 1) * 512 + d[0][1]
            v = self._dmx(a)
            if v is None:
                self.sin_dmx = self.gen
            return v
        except (OSError, ValueError):
            return None
        finally:
            self.leyendo.release()

    def diagnosticar(self, n, color=None):
        """Prende una lámpara tres segundos y mira qué responde la consola y qué sale por DMX."""
        n = abs(int(n))
        if not self.leyendo.acquire(False):
            raise ValueError("la app está leyendo la consola; intenta en un momento")
        try:
            self.comprobar()
            lua, dmx = self._consulta, self._dmx
            partes = lua("local h=g.handle('Fixture %d') if h then gma.feedback('@@P~'..tostring(p.get(h,'patch'))) for i=1,math.min(g.amount(h) or 0,3) do "
                         "local c=g.handle('Fixture %d.'..i) if c then gma.feedback('@@P~'..tostring(p.get(c,'patch'))) end end else gma.feedback('@@P~noexiste') end" % (n, n))
            existe = "P~noexiste" not in partes
            dirs = [d for x in partes if x.startswith("P~") for d in direcciones(x[2:])]
            a = (dirs[0][0] - 1) * 512 + dirs[0][1] if dirs else None
            antes = dmx(a) if a else None
            marca = self.n
            self.escena.probar(n, color)
            try:
                time.sleep(1.2)
                durante = dmx(a) if a else None
                time.sleep(1.8)
            finally:
                self.escena.probar()
            time.sleep(0.4)
            resp = self.desde(marca)
            fallas = [l["x"] for l in resp if l["t"] == "ma" and FALLA.search(l["x"])]
            faders = []
            for i in range(1, 7):
                faders += lua("local h=g.handle('Executor 1.%d') if h then local t='1.%d '..tostring(g.class(h))..' '..tostring(g.label(h) or g.name(h)) "
                              "for j=0,(p.amount(h) or 0)-1 do t=t..' | '..tostring(p.name(h,j))..'='..tostring(p.get(h,j)) end gma.feedback('@@E~'..t) end" % (i, i))
            if fallas:
                t = "La consola rechazó la orden: " + fallas[0]
            elif not existe:
                t = "La consola dice que no existe la luz %d." % n
            elif not a:
                t = "La luz %d no tiene dirección DMX en la consola, o no se pudo leer." % n
            elif not antes or not durante:
                t = "La consola aceptó la orden, pero no dejó leer la salida DMX."
            elif antes == durante:
                t = "La consola aceptó la orden, pero la salida DMX de la luz %d no cambió. Casi siempre es que la consola está en Blind: apaga la tecla BLIND en el grandMA2. Si no, mira Freeze y los faders en 0." % n
            else:
                t = "La consola sí sacó señal para la luz %d (%d.%03d). Si no prendió, revisa color, obturador o el cable DMX." % (n, dirs[0][0], dirs[0][1])
            hoja = ["ADC-DMX %s  %s" % (VERSION, time.strftime("%Y-%m-%d %H:%M:%S")), t, "", "Luz %d  patch %s" % (n, partes),
                    "DMX antes    %s" % antes, "DMX durante  %s" % durante, "", "Respuestas:"] + ["%s %s" % (l["t"], l["x"]) for l in resp] + ["", "Ejecutores:"] + faders
            hoja += ["", "Últimos comandos:"] + ["%s %s" % (l["t"], l["x"]) for l in self.desde(0)[-150:] if "login" not in l["x"].lower()]
            if not self.demo:
                os.makedirs(carpeta_planos(), exist_ok=True)
                with open(os.path.join(carpeta_planos(), "diagnostico.txt"), "w", encoding="utf-8") as f:
                    f.write("\n".join(hoja) + "\n")
            return t
        finally:
            self.leyendo.release()

    def leer_luces(self):
        if not self.leyendo.acquire(False):
            raise ValueError("ya se están leyendo las luces")
        try:
            fixtures, tipos, completo = [], {}, True
            for clase, palabra in (("F", "Fixture"), ("C", "Channel")):
                for desde in range(1, 10000, 1000):
                    sal, ok = self._volcar(
                        "for i=%d,%d do local h=g.handle('%s '..i) if h then local q=g.parent(h) "
                        "gma.feedback('@@A~'..i..'~'..h..'~'..(g.amount(h) or 0)..'~'..tostring(p.get(h,'patch'))..'~'..tostring(p.get(h,3))"
                        "..'~'..(q and g.label(q) or '')..'~'..(g.label(h) or g.name(h) or '')) end end" % (desde, desde + 999, palabra))
                    if not ok and not sal and not fixtures:
                        raise ValueError("la consola no respondió a la lectura; mira la respuesta en Comandos")
                    completo = completo and ok
                    for x in sal:
                        c = x.split("~", 7)
                        if len(c) == 8 and c[0] == "A":
                            limpio = ["" if v in ("nil", "(-)", "-") else v.strip() for v in c]
                            fixtures.append({"clase": clase, "id": int(c[1]), "h": c[2], "n": int(float(c[3] or 0)), "patch": limpio[4],
                                             "tipo": limpio[5], "capa": limpio[6], "nombre": limpio[7], "partes": []})
            vistos = set()
            for f in fixtures:
                if f["n"] > 0 and f["h"] not in vistos:
                    sal, ok = self._volcar("for i=1,%d do local h=g.handle('%s %d.'..i) if h then gma.feedback('@@I~'..tostring(p.get(h,'patch'))) end end"
                                           % (min(f["n"], 200), "Fixture" if f["clase"] == "F" else "Channel", f["id"]), 8)
                    f["partes"] = [x[2:] for x in sal if x.startswith("I~") and direcciones(x[2:])]
                vistos.add(f["h"])
            for t in sorted({m.group(1) for m in (re.match(r"\s*(\d+)\s", f["tipo"]) for f in fixtures) if m}, key=int):
                sal, ok = self._volcar("local h=g.handle('FixtureType %s') if h then for j=0,(p.amount(h) or 0)-1 do "
                                       "gma.feedback('@@T~'..tostring(p.name(h,j))..'~'..tostring(p.get(h,j))) end end" % t, 5)
                tipos[t] = {x.split("~", 2)[1]: x.split("~", 2)[2] for x in sal if x.startswith("T~") and x.count("~") >= 2}
            sal, ok = self._volcar("gma.feedback('@@S~'..tostring(gma.show.getvar('SHOWFILE')))", 5)
            show = next((x[2:] for x in sal if x.startswith("S~") and x[2:] != "nil"), "")
            if not fixtures:
                raise ValueError("la consola no devolvió luces; revisa en Comandos si el usuario tiene permisos")
            self.crudo = {"fixtures": fixtures, "tipos": tipos, "show": show}
            inf = organizar(self.crudo)
            if not completo:
                inf["avisos"].insert(0, "La consola tardó demasiado en responder: la lista puede estar incompleta.")
            return inf
        finally:
            self.leyendo.release()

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
    "Effect ": ["CIRCULO BEAM", "OLA TILT", "ABANICO"],
    "Executor 1.": ["Infierno", "Purga", "Cielo", "Wash", "Beams", "Strobe", "Movimiento", "Cabina"],
}


DEMO_LUCES = [(1, "INFIERNO BEAM 1", 1, "1.001"), (2, "INFIERNO BEAM 2", 1, "1.021"), (3, "PURGA BEAM 1", 1, "1.041"),
              (4, "PURGA BEAM 2", 1, "nil"), (11, "CIELO WASH 1", 2, "2.001"), (12, "CIELO WASH 2", 2, "2.010"),
              (21, "CABINA DJ PAR", 3, "2.101"), (22, "ESCALERAS PAR", 3, "2.101"), (31, "HUMO", 4, "3.500")]
DEMO_TIPOS = {1: ("Beam 230 Mode 20", 20), 2: ("Wash LED Mode 16", 16), 3: ("Par LED 7ch", 7), 4: ("Haze 2ch", 2)}


def demo_patch(cmd):
    m = re.search(r"for i=(\d+),(\d+) do local h=g.handle\('Fixture '", cmd)
    if m:
        return ["@@A~%d~%d~0~%s~%d %s~%s~%s" % (i, 1000 + i, p, t, DEMO_TIPOS[t][0], "LUCES", nom)
                for i, nom, t, p in DEMO_LUCES if int(m.group(1)) <= i <= int(m.group(2))]
    m = re.search(r"'FixtureType (\d+)'", cmd)
    if m:
        return ["@@T~Name~" + DEMO_TIPOS[int(m.group(1))][0], "@@T~DMX Footprint~%d" % DEMO_TIPOS[int(m.group(1))][1]]
    return ["@@S~show_demo"] if "SHOWFILE" in cmd else []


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
                    m = None if "local g,p=" in cmd else re.match(r"Lua .*?handle\('([^']+)'.*?'@@(\w+)~'", cmd)
                    if m:
                        for i, nom in enumerate(DEMO.get(m.group(1), []), 1):
                            sal.append("@@%s~%d~%s" % (m.group(2), i, nom))
                        sal.append("@@FIN~" + m.group(2))
                    elif cmd.startswith('Lua "local g,p='):
                        sal += demo_patch(cmd) + ["@@FIN"]
                    c.sendall(("\r\n".join(sal) + "\r\n").encode())
            except OSError:
                pass

    def aceptar():
        while True:
            c, _ = srv.accept()
            threading.Thread(target=atender, args=(c,), daemon=True).start()

    threading.Thread(target=aceptar, daemon=True).start()
    return srv.getsockname()[1]


# ------------------------------------------------------------------ escena y efectos
SEL = ("pan", "tilt", "zoom", "prisma")      # se mandan con Attribute "..." At, sobre una selección
ATRIBUTOS = ("dim", "p2", "p3", "p4", "p5", "ef") + SEL
EF_DIM = ("respirar", "ola", "recorrido", "vaiven", "golpe", "chispas", "strobe", "olazonas")
EF_CAB = ("abanico", "tijeras", "barrido", "olacab", "locura", "zoomritmo", "eje")   # mueven las cabezas
FORMAS = ("abanico", "tijeras", "barrido", "locura")     # para un solo eje: pan, tilt o zoom
EF_COLOR = ("color", "cruzado", "relevo")
EF_PASOS = ("pasos",)     # patrón de 16 pasos por compás
EF_MOV = ("mov", "movcruz")     # cambian entre posiciones guardadas en el show


VELOCIDADES = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0)
OFF_CONSOLA = ["Off Page Thru", "Off Sequence Thru", "Off Effect Thru", "Off Timecode Thru"]


def ciclo(ef, bpm, vel=1.0):
    """Tiempos por vuelta. vel acelera o frena todos los efectos.

    Sin tope por defecto (pedido de Frank, 29 dic 2026). Con "Limitar destellos" en Ajustes,
    lo que prende y apaga todo junto no pasa de 3 por segundo."""
    b = ef["tiempos"] / vel
    if OPC["limitar"]:
        if vel > 1:
            while b < ef["tiempos"] and b * 60.0 / bpm < 0.15:
                b *= 2
        if ef["tipo"] in ("golpe", "respirar", "strobe"):
            while b * 60.0 / bpm < 0.34:
                b *= 2
    return b


CABEZAS = {"pan": "Pan", "tilt": "Tilt", "zoom": "Zoom", "prisma": "Prisma1", "zc": 4, "za": 40, "pf": 0, "pd": 50, "ejec": "1.104", "laser": "1.186"}
OPC = {"limitar": False, "cab": dict(CABEZAS)}


def aplicar_opc(c):
    """Lleva a OPC lo de Ajustes: tope de destellos y nombres y valores de las cabezas."""
    OPC["limitar"] = bool(c.get("limitar"))
    cab, o = dict(CABEZAS), c.get("cabezas") or {}
    for k in ("pan", "tilt", "zoom", "prisma"):
        if isinstance(o.get(k), str) and re.fullmatch(r"[\w .\-]{1,24}", o[k].strip()):
            cab[k] = o[k].strip()
    for k, lo, hi in (("zc", 0, 180), ("za", 0, 180), ("pf", 0, 255), ("pd", 0, 255)):
        try:
            cab[k] = max(lo, min(hi, int(o[k])))
        except (KeyError, TypeError, ValueError):
            pass
    for k in ("ejec", "laser"):
        if isinstance(o.get(k), str):
            cab[k] = " ".join(re.findall(r"\d{1,4}\.\d{1,4}", o[k]))[:80]
    OPC["cab"] = cab
    return cab


def limite_atr(a, v):
    v = int(round(float(v)))
    if a == "dim":
        return max(0, min(100, v))
    lim = {"pan": 540, "tilt": 270, "zoom": 180, "prisma": 255}.get(a)
    if lim:
        return max(-lim if a in ("pan", "tilt") else 0, min(lim, v))
    return max(1, min(9999, v))


def abanico(a, b):
    a, b = int(round(a)), int(round(b))
    return a if a == b else (a, b)


def cabezas(ef, pos, bpm, vel=1.0):
    """Pan, tilt o zoom de cada bloque (piso o zona) en este instante. Un par (a, b) se abre en abanico."""
    paso = int(math.floor(pos / ciclo(ef, bpm, vel)))
    t, s = ef["tipo"], paso % 2 == 0
    if t == "eje":          # un solo eje; el zoom va entre fino y abierto
        if ef["eje"] == "zoom":
            zc, za = OPC["cab"]["zc"], OPC["cab"]["za"]
            c, A = (zc + za) / 2.0, (za - zc) / 2.0
        else:
            c, A = ef["centro"], ef["amp"]
        fm = ef["forma"]
        if fm == "abanico":
            v = (c - A, c + A) if s else (c, c)
        elif fm == "tijeras":
            v = (c - A, c + A) if s else (c + A, c - A)
        elif fm == "barrido":
            v = (c - A, c - A) if s else (c + A, c + A)
        else:
            v = ((c - A, c + A), (c + A, c - A), (c + A, c - A * 0.3), (c - A * 0.3, c + A))[paso % 4]
        return {ef["eje"]: abanico(*v)}
    c, A, ti, B = ef["pan"], ef["amp"], ef["tilt"], ef["tamp"]
    if t == "zoomritmo":
        return {"zoom": OPC["cab"]["zc"] if s else OPC["cab"]["za"]}
    if t == "abanico":
        pan, tilt = (c - A, c + A) if s else (c, c), (ti, ti)
    elif t == "tijeras":
        pan, tilt = (c - A, c + A) if s else (c + A, c - A), (ti, ti)
    elif t == "barrido":
        pan, tilt = (c - A, c - A) if s else (c + A, c + A), (ti, ti)
    elif t == "olacab":
        pan, tilt = (c - A, c + A), (ti - B, ti + B) if s else (ti + B, ti - B)
    else:
        pan, tilt = (((c - A, c + A), (ti - B, ti + B)), ((c + A, c - A), (ti + B, ti - B)),
                     ((c + A, c - A * 0.3), (ti, ti - B)), ((c - A * 0.3, c + A), (ti - B, ti)))[paso % 4]
    return {"pan": abanico(*pan), "tilt": abanico(*tilt)}


def golpes(pasos):
    """Pasos donde empieza un golpe: prendido después de apagado. El compás da la vuelta."""
    return [i for i, x in enumerate(pasos) if x and not pasos[i - 1]] or ([0] if any(pasos) else [])


def reparto(ef, bpm):
    """En cuántos turnos se reparten los golpes, para que ninguna luz destelle más de 3 veces por segundo."""
    n, g = len(ef["grupos"]), len(golpes(ef["pasos"]))
    t = {"juntas": 1, "alterna": 2, "una": n}.get(ef.get("modo"), 1)
    while OPC["limitar"] and g > 1 and g / float(t) > 3 * 240.0 / bpm:      # con una sola luz, se salta golpes
        t += 1
    return t


def valores(ef, pos, bpm, vel=1.0):
    """Valor de cada grupo en este instante. La interfaz usa las mismas fórmulas."""
    n, t = len(ef["grupos"]), ef["tipo"]
    f = pos / ciclo(ef, bpm, vel)
    paso = int(math.floor(f))
    if t in EF_COLOR + EF_MOV:
        c = ef["colores"]
        if t in ("color", "mov"):
            return [c[paso % len(c)]] * n
        if t in ("cruzado", "movcruz"):
            return [c[(paso + i) % len(c)] for i in range(n)]
        return [c[((paso + n - 1 - i) // n) % len(c)] for i in range(n)]
    lo, hi = ef["min"], ef["max"]
    if t == "olazonas":     # pasa de zona en zona (de piso en piso), con una cola suave
        bl = ef.get("bloques") or [ef["grupos"]]
        j, idx = paso % len(bl), {g: i for i, b in enumerate(bl) for g in b}
        cola = int(round(lo + (hi - lo) * 0.3))
        return [hi if idx.get(g) == j else cola if len(bl) > 2 and idx.get(g) == (j - 1) % len(bl) else lo for g in ef["grupos"]]
    if t in EF_PASOS:
        ps, g = ef["pasos"], golpes(ef["pasos"])
        q = int(math.floor(pos * 4 + 1e-6))
        i, vuelta = q % 16, q // 16
        if not ps[i]:
            return [lo] * n
        k = sum(1 for x in g if x <= i) - 1              # -1: el golpe empezó en el compás anterior
        turnos = reparto(ef, bpm)
        j = (vuelta * len(g) + k) % turnos
        return [hi if x % turnos == j else lo for x in range(n)]
    if t in ("respirar", "ola"):
        k = [0.5 - 0.5 * math.cos(2 * math.pi * (f - (float(i) / n if t == "ola" else 0))) for i in range(n)]
    elif t == "golpe":
        k = [max(0.0, 1 - (f - paso) * 1.6)] * n
    elif t == "strobe":
        k = [1.0 if f - paso < 0.4 else 0.0] * n
    else:
        if t == "recorrido":
            j = paso % n
        elif t == "vaiven":
            m = max(1, 2 * n - 2)
            j = paso % m
            j = j if j < n else m - j
        else:
            j = ((paso % 9973) * 7919 + 13) % 10007 % n
        k = [1.0 if i == j else 0.0 for i in range(n)]
    return [int(round(lo + (hi - lo) * x)) for x in k]


class Escena:
    """Lo que la app tiene puesto sobre el show: valores fijos y efectos en marcha.

    Cada destino es un número: positivo es un grupo, negativo es una lámpara (fixture).
    """

    def __init__(self, consola):
        self.ma = consola
        self.lock = threading.RLock()
        self.n = 0
        self.bpm, self.pos0, self.t0 = 120.0, 0.0, time.monotonic()
        self.vel = 1.0
        self.limite = 50
        self.vista = None
        self.olvidar()

    def olvidar(self):
        with self.lock:
            self.base, self.efectos, self.ultimo, self.look = {}, [], {}, ""
            self.cambio, self.auto, self.prueba, self.mom = None, None, None, None
            self.hist, self.clave, self.tclave = collections.deque(maxlen=40), None, 0

    def pos(self):
        return self.pos0 + (time.monotonic() - self.t0) * self.bpm / 60.0

    def tempo(self, bpm, ahora=False):
        with self.lock:
            p = self.pos()
            self.pos0, self.t0 = (float(round(p)) if ahora else p), time.monotonic()
            self.bpm = max(30.0, min(240.0, float(bpm)))

    def resumen(self):
        with self.lock:
            return {"base": [[g, a, v] for (g, a), v in sorted(self.base.items())],
                    "efectos": [dict(e) for e in self.efectos],
                    "bpm": self.bpm, "vel": self.vel, "pos": self.pos(), "look": self.look, "mom": self._mom_estado(),
                    "cambiando": bool(self.cambio), "prueba": self.prueba[0] if self.prueba else 0, "atras": self._atras(),
                    "auto": self.auto and {"momento": self.auto["momento"], "compases": self.auto["compases"],
                                           "faltan": max(0, self.auto["sigue"] - self.pos()) / 4.0}}

    # ---- comandos
    @staticmethod
    def comandos(cambios, en_orden=False):
        """Junta los destinos que reciben lo mismo. En orden, lo último que se tocó manda.

        Pan, tilt, zoom y prisma van sobre una selección: ClearSelection, la selección y
        Attribute "Pan" At a Thru b (un par abre en abanico en el orden de la selección)."""
        sel, otros = {}, {}
        for (g, a), v in cambios.items():
            (sel if a in SEL else otros)[(g, a)] = v
        cola = Escena._comandos_sel(sel) if sel else []
        cambios = otros
        juntos, previa = [], {}
        for (g, a), v in cambios.items():
            k = (a, v, g < 0)
            if en_orden:
                if not juntos or juntos[-1][0] != k:
                    juntos.append((k, []))
                juntos[-1][1].append(abs(g))
            else:
                if k not in previa:
                    previa[k] = (k, [])
                    juntos.append(previa[k])
                previa[k][1].append(abs(g))
        if not en_orden:
            juntos.sort(key=lambda x: (x[0][0] != "ef", x[0][2], x[0][0], x[0][1]))
        sal = []
        for (a, v, lampara), gs in juntos:
            destino = str(v) if a == "dim" else "Effect %d" % v if a == "ef" else "Preset %s.%d" % (a[1], v)
            sal.append("%s %s At %s" % ("Fixture" if lampara else "Group", " + ".join(str(g) for g in sorted(gs)), destino))
        return sal + cola

    @staticmethod
    def _comandos_sel(cambios):
        por = {}
        for (g, a), v in cambios.items():
            if isinstance(g, tuple):
                k = g
            else:
                k = None
            por.setdefault((k, a, v), []).append(g)
        selecciones = {}
        for (k, a, v), gs in por.items():
            ids = k if k is not None else tuple(sorted(gs, key=lambda x: (x > 0, abs(x))))
            selecciones.setdefault(ids, []).append((a, v))
        sal = []
        for ids, lista in selecciones.items():
            if all(x < 0 for x in ids) or all(x > 0 for x in ids):
                que = "%s %s" % ("Fixture" if ids[0] < 0 else "Group", " + ".join(str(abs(x)) for x in ids))
            else:
                que = " + ".join(("Fixture %d" if x < 0 else "Group %d") % abs(x) for x in ids)
            sal += ["ClearSelection", que]
            for a, v in sorted(lista, key=lambda x: SEL.index(x[0])):
                sal.append('Attribute "%s" At %s' % (OPC["cab"][a], "%d Thru %d" % v if isinstance(v, tuple) else v))
        return sal

    def _ocupados(self):
        return {(g, a) for e in self.efectos for a in self.atributos(e) for g in e["grupos"]}

    @classmethod
    def atributos(cls, e):
        if e["tipo"] == "eje":
            return (e["eje"],)
        if e["tipo"] in EF_CAB:
            return ("zoom",) if e["tipo"] == "zoomritmo" else ("pan", "tilt")
        return (cls.atributo(e),)

    @staticmethod
    def atributo(e):
        return "p4" if e["tipo"] in EF_COLOR else "p2" if e["tipo"] in EF_MOV else "dim"

    def _rehacer(self):
        """Suelta todo en la consola y vuelve a poner solo lo que sigue vigente, de una vez."""
        oc = self._ocupados()
        fijos = {k: v for k, v in self.base.items() if k not in oc}
        mov = self._instante()
        self.ma.enviar_lote(["ClearAll"] + self.comandos(fijos, True) + self.comandos(mov)
                            + (self.prueba[2] if self.prueba else []))
        self.ultimo = mov

    def _instante(self):
        p, sal = self.pos(), {}
        for e in self.efectos:
            if e["tipo"] in EF_CAB:
                vals = cabezas(e, p, self.bpm, self.vel)
                for b in e.get("bloques") or [e["grupos"]]:
                    b = tuple(g for g in b if not (self.prueba and g == self.prueba[0]))
                    for a, v in vals.items():
                        if b:
                            sal[(b, a)] = v
                continue
            a, n = self.atributo(e), len(e["grupos"])
            q = 1 if n <= 4 else 5 if n <= 8 else 10     # muchas luces: escalones más grandes, menos comandos
            for g, v in zip(e["grupos"], valores(e, p, self.bpm, self.vel)):
                if self.prueba and g == self.prueba[0]:
                    continue
                sal[(g, a)] = v if a != "dim" or q == 1 else min(100, int(round(v / float(q))) * q)
        return sal

    def _medio(self):
        """Valores del cambio suave en este instante, y si ya terminó."""
        f = min(1.0, (time.monotonic() - self.cambio["t0"]) / self.cambio["dur"])
        return {k: int(round(de + (a - de) * f)) for k, (de, a) in self.cambio["dims"].items()}, f >= 1

    # ---- deshacer
    def _recuerda(self, clave=None):
        """Guarda cómo estaba todo. Un mismo fader movido seguido cuenta como un solo paso."""
        t = time.monotonic()
        if clave and clave == self.clave and t - self.tclave < 1.5:
            self.tclave = t
            return
        self.clave, self.tclave = clave, t
        self.hist.append((dict(self.base), [dict(e, grupos=list(e["grupos"])) for e in self.efectos], self.look))

    def deshacer(self):
        with self.lock:
            self.ma.comprobar()
            if not self.hist:
                raise ValueError("no hay nada que deshacer")
            self.base, self.efectos, self.look = self.hist.pop()
            self.cambio, self.auto, self.clave = None, None, None
            self._rehacer()

    def _atras(self):
        if not self.hist:
            return None
        b, ef, _ = self.hist[-1]
        return sorted({g for (g, a), v in b.items() if a == "dim" and v} | {g for e in ef if e["tipo"] in EF_DIM + EF_PASOS for g in e["grupos"]})

    # ---- acciones
    def _quitar(self, grupos, atributo):
        for e in self.efectos:
            if atributo in self.atributos(e):
                e["grupos"] = [g for g in e["grupos"] if g not in grupos]
                e["bloques"] = [b for b in ([g for g in b if g not in grupos] for b in e.get("bloques") or [e["grupos"]]) if b]
        self.efectos = [e for e in self.efectos if e["grupos"]]

    def poner(self, grupos, atributo, valor, junto=False):
        with self.lock:
            grupos, valor = limpiar_grupos(grupos), int(valor)
            if atributo not in ATRIBUTOS or not grupos:
                raise ValueError("elige al menos un grupo")
            valor = limite_atr(atributo, valor)
            self._cerrar_cambio()
            self.ma.comprobar()
            if not junto:
                self._recuerda(("p", atributo, tuple(grupos)))
            self.ma.enviar_lote(self.comandos({(g, atributo): valor for g in grupos}))
            self._quitar(grupos, atributo)
            for g in grupos:
                self.base.pop((g, atributo), None)
                self.base[(g, atributo)] = valor
                self.ultimo.pop((g, atributo), None)
            self.look = ""

    def probar(self, n=None, color=None):
        """Prende una lámpara en blanco hasta tocar otra o soltarla, sin cambiar lo que hay al aire."""
        with self.lock:
            if self.prueba:
                if self.vista and self.vista[0] == self.prueba[0]:
                    threading.Thread(target=self._comparar, args=self.vista, daemon=True).start()
                self.prueba, self.vista = None, None
                if self.ma.estado == "conectado":
                    self._rehacer()
            if not n:
                return
            self.ma.comprobar()
            g = -abs(int(n))
            cmds = {(g, "dim"): 100}
            if color:
                cmds[(g, "p4")] = max(1, min(9999, int(color)))
            cmds = self.comandos(cmds)
            self.ma.enviar_lote(cmds)
            self.prueba = (g, time.monotonic(), cmds)
            if not self.base.get((g, "dim")) and not any(k[0] > 0 for k in self.base) and not self.efectos:
                threading.Thread(target=self._mirar, args=(g,), daemon=True).start()

    def _mirar(self, g):
        time.sleep(0.9)
        if self.prueba and self.prueba[0] == g:
            v = self.ma.medir(-g)
            if v and self.prueba and self.prueba[0] == g:
                self.vista = (g, v)

    def _comparar(self, g, prendida):
        """Si la salida es igual con la luz prendida y suelta, la consola no está sacando lo que manda la app."""
        time.sleep(0.8)
        if not self.prueba and self.ma.medir(-g) == prendida:
            self.ma.anotar("av", "La consola recibe las órdenes pero no las saca a las luces. Revisa si está en Blind: apaga la tecla BLIND en el grandMA2.")

    def _cerrar_cambio(self):
        """Si alguien toca algo a mitad de un cambio suave, se completa ya."""
        if self.cambio:
            self.cambio = None
            self._rehacer()

    def validar(self, d):
        t = d.get("tipo")
        if t not in EF_DIM + EF_COLOR + EF_MOV + EF_PASOS + EF_CAB:
            raise ValueError("efecto desconocido")
        if isinstance(d.get("bloques"), list):
            bl = [b for b in (limpiar_grupos(x) for x in d["bloques"][:12] if isinstance(x, list)) if b]
            d = dict(d, grupos=[g for b in bl for g in b])
        else:
            bl = None
        e = {"tipo": t, "grupos": limpiar_grupos(d.get("grupos")),
             "tiempos": max(0.0625, min(32.0, float(d.get("tiempos") or 1))),
             "min": max(0, min(100, int(d.get("min") or 0))),
             "max": max(0, min(100, int(100 if d.get("max") is None else d["max"]))),
             "colores": [max(1, min(9999, int(c))) for c in (d.get("colores") or [])][:12]}
        if not e["grupos"]:
            raise ValueError("elige al menos un grupo")
        vistos = set()
        e["bloques"] = [[g for g in b if g in e["grupos"] and not (g in vistos or vistos.add(g))] for b in (bl or [e["grupos"]])]
        e["bloques"] = [b for b in e["bloques"] if b]
        if t == "eje":
            if d.get("eje") not in ("pan", "tilt", "zoom") or d.get("forma") not in FORMAS:
                raise ValueError("movimiento no válido")
            e.update(eje=d["eje"], forma=d["forma"])
        if t in EF_CAB:
            num = lambda k, dv, lo, hi: max(lo, min(hi, int(round(float(d[k]))))) if d.get(k) is not None else dv
            e.update(pan=num("pan", 0, -270, 270), amp=num("amp", 60, 0, 270), tilt=num("tilt", 40, -135, 135), tamp=num("tamp", 20, 0, 135),
                     centro=num("centro", 0, -270, 270))
        if t in EF_COLOR and len(e["colores"]) < 2:
            raise ValueError("elige al menos dos colores")
        if t in EF_MOV and len(e["colores"]) < 2:
            raise ValueError("elige al menos dos posiciones")
        if t in EF_PASOS:
            ps = d.get("pasos")
            if not isinstance(ps, list) or len(ps) != 16 or not any(ps):
                raise ValueError("el patrón no tiene pasos")
            e.update(pasos=[1 if x else 0 for x in ps], pat=str(d.get("pat") or "")[:40],
                     modo=d["modo"] if d.get("modo") in ("juntas", "alterna", "una") else "juntas")
        return e

    def iniciar(self, d):
        with self.lock:
            e = self.validar(d)
            self._cerrar_cambio()
            viejo = next((x for x in self.efectos if x["id"] == d.get("id")), None)
            self._recuerda(("ef", d.get("id")) if viejo else None)
            if viejo:
                if set(viejo["grupos"]) == set(e["grupos"]):
                    viejo["grupos"] = e["grupos"]      # solo cambió el orden del recorrido
                    viejo["bloques"] = e["bloques"]
                viejo.update({k: e[k] for k in ("tiempos", "min", "max", "colores", "pasos", "modo", "pan", "amp", "tilt", "tamp", "centro", "forma") if k in e})
            else:
                self.ma.comprobar()
                for a in self.atributos(e):
                    self._quitar(e["grupos"], a)
                self.n += 1
                e["id"] = self.n
                self.efectos.append(e)
            self.look = ""

    def patron(self, filas):
        """Cambia el patrón entero sin soltar lo demás. Sin filas, lo para."""
        with self.lock:
            nuevos = [self.validar(dict(f, tipo="pasos")) for f in (filas or [])[:12]]
            self.ma.comprobar()
            self._cerrar_cambio()
            self._recuerda()
            antes = {g for e in self.efectos if e["tipo"] in EF_PASOS for g in e["grupos"]}
            self.efectos = [e for e in self.efectos if e["tipo"] not in EF_PASOS]
            for e in nuevos:
                self._quitar(e["grupos"], "dim")
                self.n += 1
                e["id"] = self.n
                self.efectos.append(e)
            self.look = ""
            if antes - {g for e in nuevos for g in e["grupos"]}:
                self._rehacer()

    def velocidad(self, vel=None, paso=0):
        """Más rápido o más lento para todos los efectos. Los patrones siguen el compás."""
        with self.lock:
            i = VELOCIDADES.index(self.vel)
            if vel is not None:
                v = float(vel)
                if v not in VELOCIDADES:
                    raise ValueError("velocidad no válida")
                i = VELOCIDADES.index(v)
            i = max(0, min(len(VELOCIDADES) - 1, i + int(paso)))
            self.vel = VELOCIDADES[i]

    def tomar(self):
        """Apaga lo que corre en la consola (ejecutores, secuencias, efectos, timecode) y deja solo lo de la app."""
        with self.lock:
            self.ma.comprobar()
            self._cerrar_cambio()
            self.ma.enviar_lote(OFF_CONSOLA)
            self._rehacer()

    # ---- momentos: drop con cuenta, corte
    def momento(self, d):
        with self.lock:
            acc = d.get("accion")
            if acc == "parar":
                return self._fin_momento()
            if acc not in ("drop", "corte"):
                raise ValueError("momento desconocido")
            self.ma.comprobar()
            luces = limpiar_grupos(d.get("luces") or [])
            if not luces:
                raise ValueError("elige dónde")
            cab = [b for b in (limpiar_grupos(x) for x in (d.get("cab") or [])[:12] if isinstance(x, list)) if b]
            self._cerrar_cambio()
            self._fin_momento(rehacer=False)
            self._recuerda()
            p = self.pos()
            m = {"tipo": acc, "luces": luces, "cab": cab, "go": False}
            if acc == "corte":
                m.update(t0=math.floor(p) + 1, drop=math.floor(p) + 1, fin=math.floor(p) + 2, corte=True)
            else:
                sub = int(d.get("tiempos") or 0)
                if sub not in (0, 4, 8, 16, 32):
                    raise ValueError("subida no válida")
                t0 = math.ceil(p / 4.0 - 0.02) * 4 if sub else math.floor(p) + 1
                golpe = max(1, min(32, int(d.get("golpe") or 4)))
                ejec = re.findall(r"\d{1,4}\.\d{1,4}", " ".join(str(x) for x in d.get("ejec") or []))[:6]
                desp = d.get("despues") if isinstance(d.get("despues"), dict) else None
                m.update(t0=t0, drop=t0 + sub, fin=t0 + sub + golpe, corte=bool(sub) and d.get("corte", True) is not False,
                         color=max(0, min(9999, int(d.get("color") or 0))), prisma=bool(d.get("prisma")), ejec=ejec,
                         despues=desp, amp=max(0, min(270, int(d.get("amp") or 70))), tilt=max(-135, min(135, int(d.get("tilt") or 40))))
            self.auto = None
            self.mom = m

    def _mom_estado(self):
        m = self.mom
        if not m:
            return None
        p = self.pos()
        fase = ("espera" if p < m["t0"] else "corte" if m["corte"] and m["drop"] - 1 <= p < m["drop"]
                else "subida" if p < m["drop"] else "golpe")
        return {"tipo": m["tipo"], "fase": fase, "faltan": max(0.0, m["drop"] - p), "sub": m["drop"] - m["t0"]}

    def _mom_valores(self, p):
        m, sal = self.mom, {}
        if not m or p < m["t0"]:
            return sal
        luces = [g for g in m["luces"] if not (self.prueba and g == self.prueba[0])]
        cab = OPC["cab"]
        if m["tipo"] == "corte" or (m["corte"] and m["drop"] - 1 <= p < m["drop"]):
            return {(g, "dim"): 0 for g in luces}
        if p < m["drop"]:           # subida: destellos cada vez más rápidos, sube la luz, se cierran las cabezas
            largo = max(1.0, m["drop"] - m["t0"] - (1 if m["corte"] else 0))
            r = min(1.0, (p - m["t0"]) / largo)
            div = 1.0 if r < 0.25 else 0.5 if r < 0.5 else 0.25 if r < 0.75 else 0.125 if r < 0.9 else 0.0625
            if OPC["limitar"]:
                while div * 60.0 / self.bpm < 0.34:
                    div *= 2
            nivel = int(round(40 + 60 * r))
            prendida = (p % div) / div < 0.5
            sal.update({(g, "dim"): nivel if prendida else 0 for g in luces})
            a = m["amp"] * (1 - r)
            for b in m["cab"]:
                sal[(tuple(b), "pan")] = abanico(-a, a)
                sal[(tuple(b), "tilt")] = m["tilt"]
                sal[(tuple(b), "zoom")] = int(round(cab["za"] + (cab["zc"] - cab["za"]) * r))
            return sal
        sal.update({(g, "dim"): 100 for g in luces})   # el golpe
        if m.get("color"):
            sal.update({(g, "p4"): m["color"] for g in luces})
        s = int(math.floor(p)) % 2 == 0
        for b in m["cab"]:
            sal[(tuple(b), "pan")] = abanico(-m["amp"], m["amp"]) if s else abanico(m["amp"], -m["amp"])
            sal[(tuple(b), "tilt")] = m["tilt"]
            sal[(tuple(b), "zoom")] = cab["za"]
            if m.get("prisma"):
                sal[(tuple(b), "prisma")] = cab["pd"]
        return sal

    def _mom_tick(self):
        m = self.mom
        if not m:
            return
        p = self.pos()
        if m["tipo"] == "drop" and not m["go"] and p >= m["drop"]:
            m["go"] = True
            if m.get("ejec"):
                self.ma.enviar_lote(["Go Executor " + x for x in m["ejec"]])
        if p >= m["fin"]:
            self._fin_momento()

    def _fin_momento(self, rehacer=True):
        m, self.mom = self.mom, None
        if not m:
            return
        if m.get("go") and m.get("ejec") and self.ma.estado == "conectado":
            self.ma.enviar_lote(["Off Executor " + x for x in m["ejec"]])
        if rehacer and m.get("despues"):
            try:
                return self.aplicar(m["despues"], 0, True)
            except (ValueError, TypeError, KeyError):
                pass
        if rehacer and self.ma.estado == "conectado":
            self._rehacer()

    def sincroniza(self, bpm, tiempo):
        """Pega el pulso de la app a un reloj de afuera, sin perder en qué tiempo del compás va."""
        with self.lock:
            p = self.pos()
            d = (tiempo - p + 2) % 4 - 2
            if abs(bpm - self.bpm) > 0.005 or abs(d) > 0.004:
                self.pos0, self.t0, self.bpm = p + d, time.monotonic(), max(30.0, min(240.0, bpm))

    def parar(self, ident=None):
        with self.lock:
            self.ma.comprobar()
            self._recuerda()
            self.cambio = None
            self.efectos = [e for e in self.efectos if ident is not None and e["id"] != ident]
            self.look = ""
            self._rehacer()

    def soltar(self, grupos=None):
        with self.lock:
            self.ma.comprobar()
            self._recuerda()
            self.cambio = None
            if grupos is None:
                self._fin_momento(rehacer=False)
                self.base, self.efectos, self.auto, self.prueba = {}, [], None, None
            else:
                grupos = limpiar_grupos(grupos)
                self.base = {k: v for k, v in self.base.items() if k[0] not in grupos}
                for a in ("dim", "p4", "p2") + SEL:
                    self._quitar(grupos, a)
            self.look = ""
            self._rehacer()

    def aplicar(self, look, suave=0.0, desde_auto=False):
        with self.lock:
            self.ma.comprobar()
            base = {}
            for g, a, v in look.get("base") or []:
                if a in ATRIBUTOS and int(g):
                    base[(int(g), a)] = limite_atr(a, v)
            efectos = [self.validar(e) for e in look.get("efectos") or []]
            if not base and not efectos:
                raise ValueError("ese look está vacío")
            for e in efectos:
                self.n += 1
                e["id"] = self.n
            if not desde_auto:
                self._recuerda()
            antes = dict(self.base)
            antes.update(self.ultimo)
            if self.cambio:
                antes.update(self._medio()[0])
            self.base, self.efectos, self.cambio = base, efectos, None
            if look.get("bpm") and efectos and not desde_auto:
                self.tempo(look["bpm"])
            if not desde_auto:
                self.auto = None
            self.look = str(look.get("id") or "")
            oc = self._ocupados()
            suave = max(0.0, min(30.0, float(suave or 0)))
            dims = {k: (antes[k], v) for k, v in base.items()
                    if k[1] == "dim" and k not in oc and k in antes and antes[k] != v} if suave else {}
            if suave:   # las luces que salen bajan a 0 y al final se sueltan
                dims.update({k: (v, 0) for k, v in antes.items() if k[1] == "dim" and k not in base and k not in oc and v})
            if not dims:
                return self._rehacer()
            self.cambio = {"dims": dims, "t0": time.monotonic(), "dur": suave}
            self.ma.enviar_lote(self.comandos({k: v for k, v in base.items() if k not in oc and k not in dims}, True))
            self.ultimo = {k: de for k, (de, _) in dims.items()}

    def automatico(self, d):
        """Cambia de look cada cierto número de compases."""
        with self.lock:
            if not d or not d.get("looks"):
                self.auto = None
                return
            compases = max(1, min(256, int(d.get("compases") or 8)))
            a = {"looks": d["looks"][:60], "i": 0, "compases": compases, "suave": d.get("suave") or 0,
                 "momento": str(d.get("momento") or "")[:40], "sigue": self.pos() + compases * 4}
            self.aplicar(a["looks"][0], a["suave"], True)
            self.auto = a

    def _avanzar(self):
        a = self.auto
        if a and len(a["looks"]) > 1 and self.pos() >= a["sigue"]:
            a["i"] = (a["i"] + 1) % len(a["looks"])
            a["sigue"] = self.pos() + a["compases"] * 4
            try:
                self.aplicar(a["looks"][a["i"]], a["suave"], True)
            except (ValueError, TypeError, KeyError):
                pass

    def estabilizar(self):
        """Al cerrar: nada queda a medias ni a oscuras por un efecto congelado."""
        with self.lock:
            self.auto = None
            try:
                self.probar()
            except OSError:
                pass
            if self.cambio and self.ma.estado == "conectado":
                try:
                    self._cerrar_cambio()
                except OSError:
                    pass
            fin = {(g, "dim"): e["max"] for e in self.efectos if e["tipo"] in EF_DIM for g in e["grupos"]}
            if fin and self.ma.estado == "conectado":
                try:
                    self.ma.enviar_lote(self.comandos(fin))
                except OSError:
                    pass
            self.olvidar()

    def reponer(self):
        """Tras una caída de red, vuelve a mandar todo lo vigente."""
        with self.lock:
            self.ultimo = {}
            oc = self._ocupados()
            fijos = {k: v for k, v in self.base.items() if k not in oc}
            if fijos:
                self.ma.enviar_lote(self.comandos(fijos, True))

    def girar(self):
        while True:
            espera = 1 / 12.0
            with self.lock:
                if self.prueba and time.monotonic() - self.prueba[1] > 120:   # por si la dejaron prendida
                    try:
                        self.probar()
                    except OSError:
                        pass
                if self.ma.estado == "conectado" and (self.efectos or self.cambio or self.auto or self.mom):
                    try:
                        self._avanzar()
                        self._mom_tick()
                        ahora, fin = self._instante(), False
                        ahora.update(self._mom_valores(self.pos()))
                        if self.cambio:
                            medio, fin = self._medio()
                            ahora.update(medio)
                        cambios = {k: v for k, v in ahora.items() if self.ultimo.get(k) != v}
                        if cambios:
                            c = self.comandos(cambios)
                            self.ma.enviar_lote(c, callado=True)
                            self.ultimo.update(cambios)
                            espera = max(espera, len(c) / float(self.limite))   # no saturar la consola
                        if fin:
                            self.cambio = None
                            self._rehacer()
                    except OSError:
                        pass
                if self.mom or any(e["tipo"] in EF_PASOS + ("strobe",) for e in self.efectos):   # despierta justo en el próximo paso
                    k = 16 if self.mom or any(e["tipo"] == "strobe" for e in self.efectos) else 4
                    q = self.pos() * k
                    espera = min(espera, max(0.004, (math.floor(q) + 1 - q) * 60.0 / k / self.bpm + 0.001))
            time.sleep(espera)


def limpiar_grupos(g):
    if not isinstance(g, list):
        raise ValueError("faltan los grupos")
    sal = []
    for x in g:
        x = int(x)
        if 1 <= abs(x) <= 99999 and x not in sal:
            sal.append(x)
    return sal[:120]


# ------------------------------------------------------------------ informe de luces
def direcciones(texto):
    """'1.001' -> [(1, 1)]. También acepta la dirección absoluta (513 -> 2.001)."""
    texto = str(texto or "")
    sal = [(int(u), int(a)) for u, a in re.findall(r"(\d+)\.(\d+)", texto)]
    if not sal and re.fullmatch(r"\s*\d+\s*", texto) and int(texto) > 0:
        n = int(texto) - 1
        sal = [(n // 512 + 1, n % 512 + 1)]
    return [(u, a) for u, a in sal if u > 0 and 1 <= a <= 512]


def zona_de(texto):
    for nom, pat in (("Infierno", "infierno"), ("Purgatorio", "purga"), ("Cielo", "cielo"), ("Paraíso", "para[ií]so"),
                     ("Inframundo", "inframundo"), ("Tierra", "tierra"), ("Cabina DJ", r"cabina|\bdj\b"), ("Escaleras", "escalera")):
        if re.search(pat, texto, re.I):
            return nom
    return ""


def organizar(crudo):
    """Convierte lo leído de la consola en una lista de luces con sus avisos."""
    canales = {}
    for t, props in crudo["tipos"].items():
        for k, v in props.items():
            if re.search(r"foot|dmx.*(chan|count|size)|^channels?$", k, re.I) and re.fullmatch(r"\d+", v.strip()) and 0 < int(v) <= 512:
                canales[t] = int(v)
                break
    luces, vistos = [], set()
    for f in crudo["fixtures"]:
        if f["h"] in vistos:
            continue
        vistos.add(f["h"])
        m = re.match(r"\s*(\d+)\s+(.*)", f["tipo"])
        num, tipo = (m.group(1), m.group(2).strip()) if m else ("", f["tipo"].strip())
        dirs = direcciones(f["patch"])
        for p in f["partes"]:
            dirs += [d for d in direcciones(p) if d not in dirs]
        dirs.sort()
        luces.append({"id": f["id"], "clase": f["clase"], "nombre": f["nombre"], "tipo": tipo, "capa": f["capa"],
                      "zona": zona_de(f["nombre"] + " " + f["capa"]), "dirs": dirs, "canales": canales.get(num, 0),
                      "partes": len(f["partes"])})
    luces.sort(key=lambda x: (x["dirs"][0] if x["dirs"] else (9999, 0), x["clase"], x["id"]))
    avisos = []
    con = [x for x in luces if x["dirs"]]
    iguales = {}
    for x in con:
        iguales.setdefault(x["dirs"][0], []).append(x)
    for (u, a), xs in sorted(iguales.items()):
        if len(xs) > 1:
            avisos.append("%d.%03d la comparten %s." % (u, a, ", ".join(rotulo(x) for x in xs)))
    for i, x in enumerate(con):
        u, a = x["dirs"][0]
        fin = a + x["canales"] - 1
        if x["canales"] and fin > 512:
            avisos.append("%s empieza en %d.%03d y se pasa del canal 512." % (rotulo(x), u, a))
        for y in con[i + 1:]:
            if y["dirs"][0][0] != u or y["dirs"][0][1] > fin:
                break
            if x["canales"] and y["dirs"][0][1] > a:
                avisos.append("%s (%d.%03d a %03d) se cruza con %s, que empieza en %d.%03d."
                              % (rotulo(x), u, a, fin, rotulo(y), u, y["dirs"][0][1]))
    return {"show": crudo["show"], "fecha": time.strftime("%Y-%m-%d %H:%M"), "luces": luces, "avisos": avisos}


def rotulo(x):
    return "%s %d%s" % ("Fixture" if x["clase"] == "F" else "Channel", x["id"], " " + x["nombre"] if x["nombre"] else "")


def carpeta_planos():
    return os.path.join(os.path.expanduser(os.environ.get("LUCES_INFORMES", "~/ADC-DMX")), "planos")


def leer_planos():
    """Imágenes PNG o JPG de la carpeta de planos. Se quedan en este equipo, nunca van al repositorio."""
    sal, carpeta = {}, carpeta_planos()
    try:
        archivos = sorted(os.listdir(carpeta))
    except OSError:
        return sal
    areas = {}
    try:
        with open(os.path.join(carpeta, "zonas.json"), encoding="utf-8") as f:
            areas = json.load(f)
    except (OSError, ValueError):
        pass
    for a in archivos:
        nombre, ext = os.path.splitext(a)
        if ext.lower() in (".png", ".jpg", ".jpeg") and not a.startswith("."):
            # macOS puede guardar las tildes separadas de la letra
            z = areas.get(unicodedata.normalize("NFC", nombre)) if isinstance(areas, dict) else None
            sal[unicodedata.normalize("NFC", nombre)] = {"archivo": a, "areas": z if isinstance(z, dict) else {}}
    return sal


def guardar_informe(inf, crudo=None):
    carpeta = os.path.expanduser(os.environ.get("LUCES_INFORMES", "~/ADC-DMX"))
    os.makedirs(carpeta, exist_ok=True)
    base = os.path.join(carpeta, "Informe de luces " + time.strftime("%Y-%m-%d %H.%M"))
    with open(base + ".docx", "wb") as f:
        f.write(docx_informe(inf))
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(dict(inf, crudo=crudo), f, ensure_ascii=False, indent=1)
    return base + ".docx"


def docx_informe(inf):
    def esc(t):
        t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(t))
        return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def txt(t, negrita=False, color="", tam=0):
        p = ("<w:b/>" if negrita else "") + ('<w:color w:val="%s"/>' % color if color else "") + ('<w:sz w:val="%d"/>' % tam if tam else "")
        return '<w:r><w:rPr>%s</w:rPr><w:t xml:space="preserve">%s</w:t></w:r>' % (p, esc(t))

    def par(t, estilo=""):
        return "<w:p>%s%s</w:p>" % ('<w:pPr><w:pStyle w:val="%s"/></w:pPr>' % estilo if estilo else "", t if t.startswith("<w:r>") else txt(t))

    def tabla(cab, filas, anchos):
        def celda(t, an, fondo="", neg=False, color=""):
            return ('<w:tc><w:tcPr><w:tcW w:w="%d" w:type="dxa"/>%s<w:vAlign w:val="center"/></w:tcPr><w:p><w:pPr><w:spacing w:before="40" w:after="40"/></w:pPr>%s</w:p></w:tc>'
                    % (an, '<w:shd w:val="clear" w:color="auto" w:fill="%s"/>' % fondo if fondo else "", txt(t, neg, color, 19)))
        bor = "".join('<w:%s w:val="single" w:sz="4" w:space="0" w:color="D5CCDD"/>' % k for k in ("top", "left", "bottom", "right", "insideH", "insideV"))
        s = '<w:tbl><w:tblPr><w:tblW w:w="%d" w:type="dxa"/><w:tblBorders>%s</w:tblBorders><w:tblLayout w:type="fixed"/><w:tblCellMar><w:left w:w="90" w:type="dxa"/><w:right w:w="90" w:type="dxa"/></w:tblCellMar></w:tblPr><w:tblGrid>%s</w:tblGrid>' % (
            sum(anchos), bor, "".join('<w:gridCol w:w="%d"/>' % a for a in anchos))
        s += '<w:tr><w:trPr><w:cantSplit/><w:tblHeader/></w:trPr>%s</w:tr>' % "".join(celda(c, a, "6B3F91", True, "FFFFFF") for c, a in zip(cab, anchos))
        for i, f in enumerate(filas):
            s += '<w:tr><w:trPr><w:cantSplit/></w:trPr>%s</w:tr>' % "".join(
                celda(c, a, "F1F9E9" if i % 2 else "", j == 0) for j, (c, a) in enumerate(zip(f, anchos)))
        return s + "</w:tbl>" + par("")

    L = inf["luces"]
    con = [x for x in L if x["dirs"]]
    sin = [x for x in L if not x["dirs"]]
    univ = sorted({d[0] for x in con for d in x["dirs"]})
    hay_can = any(x["canales"] for x in con)
    c = [par("Informe de luces", "Title"),
         par("Show: %s. Leído de grandMA2 el %s." % (inf["show"] or "sin nombre", inf["fecha"])),
         par("Resumen", "Heading1"),
         tabla(["Dato", "Valor"], [["Luces en el show", len(L)], ["Con dirección DMX", len(con)], ["Sin dirección DMX", len(sin)],
                                   ["Universos en uso", ", ".join(map(str, univ)) or "ninguno"], ["Avisos para revisar", len(inf["avisos"])]], [4200, 5000]),
         par("La dirección se lee universo.canal: 2.101 es el canal 101 del universo 2. Es el canal donde empieza la luz."
             + ("" if hay_can else " La consola no informó cuántos canales usa cada luz, así que no se calculó dónde termina."))]
    if inf["avisos"]:
        c += [par("Para revisar", "Heading1"), par("Compartir dirección puede ser a propósito: esas luces hacen siempre lo mismo.")]
        c += [par(a, "Lista") for a in inf["avisos"]]
    c.append(par("Luces por universo", "Heading1"))
    for u in univ:
        xs = sorted(((d, x) for x in con for d in x["dirs"][:1] if d[0] == u), key=lambda p: p[0])
        otros = [x for x in con if x["dirs"][0][0] != u and any(d[0] == u for d in x["dirs"])]
        c.append(par("Universo %d" % u, "Heading2"))
        filas = []
        for (uu, a), x in xs:
            hasta = "%d.%03d" % (uu, min(512, a + x["canales"] - 1)) if x["canales"] else "—"
            filas.append(["%d.%03d" % (uu, a), hasta, "%s%d" % ("" if x["clase"] == "F" else "Ch ", x["id"]), x["nombre"] or "—", x["tipo"] or "—", x["zona"] or "—", x["capa"] or "—"])
        cab, an = ["Dirección", "Hasta", "ID", "Nombre", "Tipo de luz", "Zona", "Capa"], [1250, 1150, 950, 3100, 4100, 1500, 1900]
        if not hay_can:
            filas, cab, an = [f[:1] + f[2:] for f in filas], cab[:1] + cab[2:], [1350, 1050, 3400, 4600, 1600, 1950]
        c.append(par("%d luces empiezan en este universo." % len(xs)) if len(xs) != 1 else par("1 luz empieza en este universo."))
        if filas:
            c.append(tabla(cab, filas, an))
        if otros:
            c.append(par("También usan canales de este universo: " + ", ".join(rotulo(x) for x in otros) + "."))
    if sin:
        c += [par("Luces sin dirección", "Heading1"), par("Están en el show pero la consola no les envía señal."),
              tabla(["ID", "Nombre", "Tipo de luz", "Zona", "Capa"], [["%s%d" % ("" if x["clase"] == "F" else "Ch ", x["id"]), x["nombre"] or "—", x["tipo"] or "—", x["zona"] or "—", x["capa"] or "—"] for x in sin], [1100, 3900, 5000, 1800, 2150])]
    tipos = {}
    for x in L:
        tipos.setdefault(x["tipo"] or "Sin tipo", []).append(x)
    c += [par("Cuántas hay de cada tipo", "Heading1"),
          tabla(["Tipo de luz", "Cantidad", "ID"], [[t, len(xs), ", ".join(str(x["id"]) for x in xs)] for t, xs in sorted(tipos.items(), key=lambda p: (-len(p[1]), p[0]))], [5200, 1300, 7450])]
    W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    cuerpo = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document %s><w:body>%s<w:sectPr><w:pgSz w:w="15840" w:h="12240" w:orient="landscape"/><w:pgMar w:top="1000" w:right="940" w:bottom="1000" w:left="940" w:header="600" w:footer="600" w:gutter="0"/></w:sectPr></w:body></w:document>' % (W, "".join(c))

    def est(i, nom, ppr, rpr, base="Normal"):
        return '<w:style w:type="paragraph" w:styleId="%s"><w:name w:val="%s"/><w:basedOn w:val="%s"/><w:next w:val="Normal"/><w:qFormat/><w:pPr>%s</w:pPr><w:rPr>%s</w:rPr></w:style>' % (i, nom, base, ppr, rpr)
    estilos = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:styles %s><w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:cs="Calibri"/><w:sz w:val="22"/><w:lang w:val="es-CO"/></w:rPr></w:rPrDefault></w:docDefaults>'
               '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:pPr><w:spacing w:after="120"/></w:pPr></w:style>' % W
               + est("Title", "Title", '<w:spacing w:after="80"/>', '<w:b/><w:color w:val="6B3F91"/><w:sz w:val="52"/>')
               + est("Heading1", "heading 1", '<w:keepNext/><w:spacing w:before="320" w:after="120"/><w:outlineLvl w:val="0"/>', '<w:b/><w:color w:val="6B3F91"/><w:sz w:val="32"/>')
               + est("Heading2", "heading 2", '<w:keepNext/><w:spacing w:before="240" w:after="80"/><w:outlineLvl w:val="1"/>', '<w:b/><w:color w:val="4B7A22"/><w:sz w:val="26"/>')
               + est("Lista", "Lista", '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr><w:spacing w:after="60"/>', "") + "</w:styles>")
    num = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:numbering %s><w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="•"/><w:lvlJc w:val="left"/><w:pPr><w:ind w:left="460" w:hanging="260"/></w:pPr></w:lvl></w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num></w:numbering>' % W
    R, CT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships", "application/vnd.openxmlformats-officedocument.wordprocessingml."
    X = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    RP = "http://schemas.openxmlformats.org/package/2006/relationships"
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", X + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="%sdocument.main+xml"/><Override PartName="/word/styles.xml" ContentType="%sstyles+xml"/><Override PartName="/word/numbering.xml" ContentType="%snumbering+xml"/></Types>' % (CT, CT, CT))
        z.writestr("_rels/.rels", X + '<Relationships xmlns="%s"><Relationship Id="r1" Type="%s/officeDocument" Target="word/document.xml"/></Relationships>' % (RP, R))
        z.writestr("word/_rels/document.xml.rels", X + '<Relationships xmlns="%s"><Relationship Id="r1" Type="%s/styles" Target="styles.xml"/><Relationship Id="r2" Type="%s/numbering" Target="numbering.xml"/></Relationships>' % (RP, R, R))
        z.writestr("word/document.xml", cuerpo)
        z.writestr("word/styles.xml", estilos)
        z.writestr("word/numbering.xml", num)
    return b.getvalue()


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
class Remoto:
    """Entrada desde iPad o celular: apagada por defecto, con PIN y sin permisos de configuración."""

    def __init__(self):
        self.srv, self.pin, self.pases, self.fallos, self.hasta = None, "", set(), 0, 0
        self.lock = threading.Lock()

    def prender(self):
        if self.srv:
            return
        for puerto in (PUERTO_REMOTO, 0):
            try:
                self.srv = Servidor(("0.0.0.0", puerto), WebRemota)
                break
            except OSError:
                continue
        self.pin = "%06d" % secrets.randbelow(1000000)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def apagar(self):
        srv, self.srv = self.srv, None
        self.pases.clear()
        if srv:
            srv.shutdown()
            srv.server_close()

    def entrar(self, pin):
        with self.lock:
            if time.time() < self.hasta:
                return None
            if secrets.compare_digest(str(pin).encode(), self.pin.encode()):
                self.fallos = 0
                pase = secrets.token_urlsafe(24)
                self.pases.add(pase)
                return pase
            self.fallos += 1
            if self.fallos >= 5:
                self.fallos, self.hasta = 0, time.time() + 60
            return None

    def resumen(self):
        if not self.srv:
            return {"activo": False}
        return {"activo": True, "pin": self.pin, "url": "http://%s:%d" % (mi_ip(), self.srv.server_address[1])}


class Enlace(threading.Thread):
    """Escucha Ableton Link: tempo y pulso de rekordbox y otros programas de la misma red.

    Solo escucha; nunca cambia el tempo de nadie. Formato: github.com/Ableton/link (discovery v1 y link v1).
    """
    GRUPO, PUERTO = "224.76.78.75", 20808

    def __init__(self):
        threading.Thread.__init__(self, daemon=True)
        self.activo, self.pares, self.error, self.desfase, self.giro = False, {}, "", 0, 0
        self.sesion, self.dif, self.medidas, self.tmed, self.s, self.u, self.tred, self.redes = None, None, [], 0, None, None, 0, set()

    @staticmethod
    def micros():
        return time.monotonic_ns() // 1000

    @staticmethod
    def partes(b):
        """Entradas clave-tamaño-valor de un mensaje."""
        sal, i = {}, 0
        while i + 8 <= len(b):
            n = struct.unpack(">I", b[i + 4:i + 8])[0]
            sal[b[i:i + 4]] = b[i + 8:i + 8 + n]
            i += 8 + n
        return sal

    def prender(self, si):
        self.activo = bool(si)
        if si and not self.is_alive():
            self.start()

    def resumen(self):
        p = self._par()
        return {"activo": self.activo, "pares": len(self.pares), "listo": bool(self.activo and p and self.dif is not None),
                "bpm": round(60e6 / p["tl"][0], 2) if p else 0, "error": self.error}

    def _par(self):
        return next((p for p in list(self.pares.values()) if p["sesion"] == self.sesion), None)

    def _interfaces(self):
        ips = {"127.0.0.1", mi_ip()}
        try:
            ips |= set(re.findall(r"inet (?:addr:)?(\d+\.\d+\.\d+\.\d+)", subprocess.run(["/sbin/ifconfig"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3).stdout.decode("utf-8", "replace")))
        except (OSError, subprocess.SubprocessError):
            pass
        return ips

    def _abrir(self):
        if not self.s:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            s.bind(("", self.PUERTO))
            self.s, self.redes = s, set()
            self.u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.u.bind(("", 0))
        for ip in self._interfaces() - self.redes:       # el Mac pudo cambiar de red
            try:
                self.s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(self.GRUPO) + socket.inet_aton(ip))
            except OSError:
                pass
            self.redes.add(ip)
        self.tred = time.monotonic()

    def _cerrar(self):
        for x in (self.s, self.u):
            if x:
                x.close()
        self.s = self.u = None
        self.pares, self.sesion, self.dif, self.medidas = {}, None, None, []

    def _anuncio(self, b):
        if len(b) < 20 or b[:8] != b"_asdp_v\x01":
            return
        tipo, ttl, nodo = b[8], b[9], b[12:20]
        if tipo == 3:
            self.pares.pop(nodo, None)
        elif tipo in (1, 2):
            e = self.partes(b[20:])
            if len(e.get(b"tmln", b"")) != 24 or len(e.get(b"mep4", b"")) != 6:
                return
            tl = struct.unpack(">qqq", e[b"tmln"])
            if tl[0] > 0:
                self.pares[nodo] = {"tl": tl, "sesion": e.get(b"sess", nodo), "t": time.monotonic() + max(ttl, 2),
                                    "dir": (socket.inet_ntoa(e[b"mep4"][:4]), struct.unpack(">H", e[b"mep4"][4:])[0])}

    def _respuesta(self, b):
        t = self.micros()
        if len(b) < 9 or b[:8] != b"_link_v\x01" or b[8] != 2:
            return
        e = self.partes(b[9:])
        if e.get(b"sess") != self.sesion or len(e.get(b"__gt", b"")) != 8 or len(e.get(b"__ht", b"")) != 8:
            return
        ida = struct.unpack(">q", e[b"__ht"])[0]
        if 0 <= t - ida < 200000:
            self.medidas.append((t - ida, struct.unpack(">q", e[b"__gt"])[0] - (t + ida) // 2))
            if len(self.medidas) >= 12:                  # las respuestas más rápidas son las más exactas
                m = sorted(x[1] for x in sorted(self.medidas)[:5])
                self.dif, self.medidas, self.tmed = m[2], [], time.monotonic()

    def tiempo(self):
        """Tempo y pulso de la sesión en este instante, o None."""
        p = self._par()
        if not p or self.dif is None:
            return None
        mpb, b0, t0 = p["tl"]
        return 60e6 / mpb, b0 / 1e6 + (self.micros() + self.dif - t0) / float(mpb)

    def uno(self):
        """Marca este instante como el primer tiempo del compás."""
        a = self.tiempo() if self.activo else None
        if a:
            self.giro = -int(round(a[1])) % 4
        else:
            with escena.lock:
                p = escena.pos()
                escena.pos0, escena.t0 = p + (round(p / 4.0) * 4 - round(p)), time.monotonic()

    def run(self):
        while True:
            if not self.activo:
                self._cerrar()
                time.sleep(0.3)
                continue
            try:
                if not self.s or time.monotonic() - self.tred > 10:
                    self._abrir()
                self.error = ""
                for x in select.select([self.s, self.u], [], [], 0.03)[0]:
                    b = x.recv(2048)
                    self._anuncio(b) if x is self.s else self._respuesta(b)
                t = time.monotonic()
                self.pares = {k: v for k, v in self.pares.items() if v["t"] > t}
                if not self._par():
                    cuenta = collections.Counter(v["sesion"] for v in self.pares.values()).most_common(1)
                    self.sesion, self.dif, self.medidas = cuenta[0][0] if cuenta else None, None, []
                p = self._par()
                if p and (self.dif is None or t - self.tmed > 8):
                    self.u.sendto(b"_link_v\x01\x01" + b"__ht" + struct.pack(">Iq", 8, self.micros()), p["dir"])
                a = self.tiempo()
                if a:
                    escena.sincroniza(a[0], a[1] + self.giro + self.desfase * a[0] / 60000.0)
            except (OSError, struct.error) as e:
                self.error = "No pude abrir Link: %s" % (getattr(e, "strerror", None) or e)
                self._cerrar()
                time.sleep(2)


def mi_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((ma.datos[0] if ma.datos and not ma.demo else "10.255.255.255", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


remoto = Remoto()
ma = MA()
enlace = Enlace()
informe = {"datos": None}
escena = ma.escena = Escena(ma)
act = Actualizador()
conf = leer_config()
aplicar_opc(conf)
conf_demo = config_vacia()
puerto_demo = None
conf_lock = threading.Lock()


def conf_actual():
    return conf_demo if ma.demo else conf


class Web(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    remota = False

    def _pase_ok(self):
        return self.headers.get("X-Luces") == TOKEN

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
            return self._resp(200, HTML.replace("__TOKEN__", TOKEN).replace("__REMOTA__", "false").replace("__MICRO__", "no" if os.environ.get("LUCES_PADRE") and not os.environ.get("LUCES_MICRO") else "si").encode(), "text/html; charset=utf-8")
        if self.path.startswith("/api/estado"):
            if not self._pase_ok():
                return self._resp(403, {"error": "Recarga la página"})
            m = re.search(r"desde=(\d+)", self.path)
            ma.sondeos[self.headers.get("X-Luces")] = time.time()
            return self._resp(200, {"estado": ma.estado, "login": ma.login, "error": ma.error,
                                    "demo": ma.demo, "version": VERSION,
                                    "lista": act.lista, "act": act.mensaje,
                                    "escena": escena.resumen(), "link": enlace.resumen(), "remoto": remoto.resumen() if not self.remota else None,
                                    "log": ma.desde(int(m.group(1)) if m else 0) if not self.remota else []})
        if self.path.startswith("/api/plano"):
            if not self._pase_ok():
                return self._resp(403, {"error": "Recarga la página"})
            planos = leer_planos()
            if self.path == "/api/planos":
                return self._resp(200, {"planos": {k: v["areas"] for k, v in planos.items()}})
            p = planos.get(urllib.parse.unquote(self.path[len("/api/plano/"):]))
            try:
                with open(os.path.join(carpeta_planos(), p["archivo"]), "rb") as f:
                    return self._resp(200, f.read(20000000), "image/png" if p["archivo"].lower().endswith("png") else "image/jpeg")
            except (OSError, TypeError):
                pass
        return self._resp(404, {"error": "No existe"})

    def do_POST(self):
        global puerto_demo
        largo = int(self.headers.get("Content-Length") or 0)
        if largo > 2000000:
            self.close_connection = True
            return self._resp(413, {"error": "Demasiado grande"})
        crudo = self.rfile.read(largo)
        if not self._host_ok() or not self._pase_ok():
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
                escena.limite = conf_actual().get("ritmo") or 50
                return self._resp(200, {"ok": ok, "error": ma.error, "config": conf_actual()})
            if self.path == "/api/desconectar":
                ma.desconectar()
                return self._resp(200, {"ok": True, "config": conf})
            if self.path == "/api/cmd":
                cmd = str(d.get("cmd", ""))
                if self.remota and not self.SEGURO.fullmatch(cmd):
                    return self._resp(403, {"error": "Esto solo se puede hacer desde el Mac"})
                if re.fullmatch(r"\s*clearall\s*", cmd, re.I):
                    escena.soltar()
                else:
                    ma.enviar(cmd)
                return self._resp(200, {"ok": True})
            if self.path in ("/api/poner", "/api/probar", "/api/soltar", "/api/efecto", "/api/parar", "/api/look", "/api/bpm", "/api/auto", "/api/deshacer", "/api/patron", "/api/uno", "/api/vel", "/api/tomar", "/api/momento"):
                if self.path == "/api/poner":
                    escena.poner(d.get("grupos"), d.get("attr"), d.get("val"), bool(d.get("junto")))
                elif self.path == "/api/probar":
                    escena.probar(d.get("n"), d.get("color"))
                elif self.path == "/api/uno":
                    enlace.uno()
                elif self.path == "/api/vel":
                    escena.velocidad(d.get("vel"), d.get("paso") or 0)
                elif self.path == "/api/tomar":
                    escena.tomar()
                elif self.path == "/api/momento":
                    escena.momento(d)
                elif self.path == "/api/patron":
                    escena.patron(d.get("filas"))
                elif self.path == "/api/deshacer":
                    escena.deshacer()
                elif self.path == "/api/soltar":
                    escena.soltar(d.get("grupos"))
                elif self.path == "/api/efecto":
                    escena.iniciar(d)
                elif self.path == "/api/parar":
                    escena.parar(d.get("id"))
                elif self.path == "/api/look":
                    escena.aplicar(d, d.get("suave"))
                elif self.path == "/api/auto":
                    escena.automatico(d)
                else:
                    escena.tempo(d.get("bpm"), bool(d.get("ahora")))
                return self._resp(200, {"escena": escena.resumen()})
            if self.path == "/api/boton":
                ej = str(d.get("ejec", ""))
                if not re.fullmatch(r"\d{1,4}\.\d{1,4}", ej):
                    return self._resp(400, {"error": "Ejecutor no válido"})
                (ma.oprimir if d.get("abajo") else ma.soltar)(ej, self.headers.get("X-Luces"))
                return self._resp(200, {"ok": True})
            if self.path == "/api/arreglar":
                arreglar(d)
                c = conf_actual()
                with conf_lock:
                    if not ma.demo:
                        guardar_config(c)
                return self._resp(200, {"config": c})
            if self.path == "/api/copia":
                nombre = "ADC copia " + time.strftime("%Y-%m-%d %H.%M")
                ma.enviar('SaveShow "%s"' % nombre)
                return self._resp(200, {"nombre": nombre})
            if self.path == "/api/carpeta":
                os.makedirs(carpeta_planos(), exist_ok=True)
                if sys.platform == "darwin":
                    subprocess.Popen(["/usr/bin/open", carpeta_planos()])
                return self._resp(200, {"ok": True})
            if self.path == "/api/remoto":
                (remoto.prender if d.get("activo") else remoto.apagar)()
                return self._resp(200, {"remoto": remoto.resumen()})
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
                    for k in ("grupos", "macros", "presets", "ejecutores", "favoritos", "looks", "lista", "patrones"):
                        if isinstance(d.get(k), list):
                            c[k] = d[k]
                    if isinstance(d.get("lugar"), str):
                        c["lugar"] = d["lugar"][:20000]
                    for k in ("posiciones", "midi"):
                        if isinstance(d.get(k), dict):
                            c[k] = d[k]
                    if isinstance(d.get("seguro"), str):
                        c["seguro"] = d["seguro"][:40]
                    if isinstance(d.get("link"), bool):
                        c["link"] = d["link"]
                        enlace.prender(c["link"])
                    if d.get("desfase") is not None:
                        c["desfase"] = enlace.desfase = max(-300, min(300, int(d["desfase"])))
                    if isinstance(d.get("probar"), bool):
                        c["probar"] = d["probar"]
                    if isinstance(d.get("limitar"), bool):
                        c["limitar"] = d["limitar"]
                    if isinstance(d.get("cabezas"), dict):
                        c["cabezas"] = dict(c.get("cabezas") or {}, **d["cabezas"])
                    c["cabezas"] = aplicar_opc(c)
                    if d.get("ritmo") in (50, 100, 200):
                        c["ritmo"] = escena.limite = d["ritmo"]
                    if not ma.demo:
                        guardar_config(c)
                return self._resp(200, {"ok": True, "config": c})
            if self.path == "/api/leer":
                c = conf_actual()
                return self._resp(200, {"config": {k: v for k, v in c.items() if k not in ("ip", "usuario")} if self.remota else c})
            if self.path == "/api/diagnostico":
                return self._resp(200, {"texto": ma.diagnosticar(d.get("n"), d.get("color"))})
            if self.path == "/api/luces":
                informe["datos"] = ma.leer_luces()
                return self._resp(200, {"informe": informe["datos"]})
            if self.path == "/api/informe":
                if not informe["datos"]:
                    return self._resp(400, {"error": "Primero lee las luces"})
                ruta = guardar_informe(informe["datos"], ma.crudo)
                if sys.platform == "darwin":
                    subprocess.Popen(["/usr/bin/open", ruta])
                return self._resp(200, {"ruta": ruta})
            if self.path == "/api/importar":
                pagina = max(1, min(999, int(d.get("pagina") or 1)))
                r = ma.importar(pagina)
                c = conf_actual()
                with conf_lock:
                    c["pagina"] = pagina
                    c["ejecutores"] = [e for e in c["ejecutores"] if e.get("p") != pagina] + r["ejecutores"]
                    for k in ("grupos", "macros", "presets", "efectos"):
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


class WebRemota(Web):
    """Lo mismo, para iPad y celular: solo operar. Nada de conexión, ajustes ni comandos libres."""
    remota = True
    PERMITIDO = {"/api/" + x for x in ("leer", "poner", "soltar", "efecto", "parar", "look", "bpm", "auto", "boton", "cmd", "deshacer", "patron", "uno", "vel", "tomar", "momento")}
    SEGURO = re.compile(r'SpecialMaster "grandmaster"\."grand" At \d{1,3}|Executor \d+\.\d+ At \d{1,3}|(Go|Off) Executor \d+\.\d+|Go Macro \d+')

    def _pase_ok(self):
        return self.headers.get("X-Luces") in remoto.pases

    def _host_ok(self):
        # Solo por dirección IP: evita que una página web se haga pasar por este servidor
        return bool(re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}:\d+", self.headers.get("Host", "")))

    def do_GET(self):
        if self._host_ok() and self.path == "/":
            return self._resp(200, HTML.replace("__TOKEN__", "").replace("__REMOTA__", "true").encode(), "text/html; charset=utf-8")
        return Web.do_GET(self)

    def do_POST(self):
        if self.path == "/api/entrar":
            largo = min(1000, int(self.headers.get("Content-Length") or 0))
            try:
                pin = json.loads(self.rfile.read(largo) or b"{}").get("pin", "")
            except (ValueError, AttributeError):
                pin = ""
            pase = remoto.entrar(pin) if self._host_ok() else None
            return self._resp(200, {"pase": pase}) if pase else self._resp(403, {"error": "PIN incorrecto. Tras 5 intentos hay que esperar un minuto."})
        if self.path not in self.PERMITIDO:
            self.close_connection = True
            return self._resp(403, {"error": "Esto solo se puede hacer desde el Mac"})
        return Web.do_POST(self)


HTML = r"""<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ADC-DMX</title>
<style>
:root{--f:#191919;--p:#212121;--p2:#2b2b2b;--p3:#363636;--l:#3a3a3a;--t:#f4f2f6;--s:#aaa5b0;--m:#c17fed;--m2:#3a2b45;--v:#ace775;--v2:#2f3a25;--r:#ff6f66;--mono:ui-monospace,"SF Mono",Menlo,monospace}
*{box-sizing:border-box}
body{margin:0;background:var(--f);color:var(--t);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Helvetica Neue",sans-serif;height:100vh;display:grid;grid-template:minmax(0,1fr) auto/196px minmax(0,1fr);overflow:hidden}
button,input,select{font:inherit;color:inherit}
button{background:var(--p2);border:1px solid transparent;border-radius:10px;padding:8px 14px;cursor:pointer;min-height:38px;transition:background .12s,border-color .12s}
button:hover:not(:disabled){background:var(--p3)}
button:disabled{opacity:.4;cursor:not-allowed}
:focus-visible{outline:2px solid var(--m);outline-offset:2px}
button.pri{background:var(--m);color:#1d1126;font-weight:600}button.pri:hover:not(:disabled){background:#d09af4}
button.lim{background:none;border-color:var(--l)}
button.chi{min-height:30px;padding:4px 10px;border-radius:8px;font-size:13px}
input,select{background:var(--f);border:1px solid var(--l);border-radius:10px;padding:8px 12px;min-height:38px;min-width:0}
input::placeholder{color:#8d8893}
aside{background:var(--p);border-right:1px solid var(--l);padding:18px 12px 14px;display:flex;flex-direction:column;gap:4px}
aside h1{font:700 17px/1 var(--mono);margin:0 10px 18px;letter-spacing:-.02em}aside h1 b{color:var(--m)}
nav{display:grid;gap:4px}
nav button{background:none;display:flex;align-items:center;gap:11px;text-align:left;color:var(--s);font-weight:500;min-height:42px;padding:8px 11px}
nav button svg{width:19px;height:19px;flex:none;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}
nav button[aria-current=true],nav button[aria-current=true]:hover:not(:disabled){background:var(--m2);color:var(--t)}nav button[aria-current=true] svg{color:var(--m)}
#est{margin-top:auto;display:flex;gap:9px;padding:10px;color:var(--s);font-size:13px;line-height:1.35}
#est i{width:9px;height:9px;border-radius:50%;background:var(--r);flex:none;margin-top:4px}
#est.ok i{background:var(--v)}#est.med i{background:var(--m)}
main{overflow:auto;padding:22px 24px 30px;position:relative}
section{display:none}section.ver{display:block}
h2{font-size:20px;margin:0;letter-spacing:-.01em}h3{font-size:14px;margin:0;font-weight:600}
.cab{display:flex;align-items:center;gap:12px;margin:0 0 12px;min-height:38px}.caja .cab h3{margin:0}.cab .der{margin-left:auto;display:flex;gap:8px}
.zona{margin-bottom:30px}
.nota{color:var(--s);max-width:64ch;margin:0 0 12px}
.vacio{background:var(--p);border-radius:14px;padding:20px;color:var(--s);display:flex;gap:16px;align-items:center;flex-wrap:wrap;grid-column:1/-1}
.rej{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.fila{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
#aviso{position:fixed;left:50%;bottom:104px;transform:translateX(-50%);background:#4d2422;border:1px solid var(--r);border-radius:12px;padding:11px 18px;max-width:min(620px,80vw);z-index:9;display:none}
#aviso.ver{display:block}#aviso.info{background:var(--m2);border-color:var(--m)}
.pad{text-align:left;min-height:84px;padding:12px 14px;border-radius:14px;display:flex;flex-direction:column;justify-content:space-between;gap:10px;background:var(--p2);overflow-wrap:anywhere;font-weight:600;line-height:1.25}
.pad small,.gr small{font:400 12px/1.3 var(--mono);color:var(--s)}
.pad.on,.pad.on:hover:not(:disabled){background:var(--v);color:#15200b}.pad.on small{color:#2c3d1b}
.tira{display:flex;height:12px;border-radius:6px;overflow:hidden;background:#111}.tira i{flex:1}
.hold{touch-action:none;user-select:none;-webkit-user-select:none;border-color:var(--m)}
.par div{display:flex;gap:6px}.par button{flex:1;padding:4px;background:var(--p3);min-height:34px}.par button:hover:not(:disabled){background:#454545}
.execs{display:flex;gap:10px;overflow-x:auto;padding-bottom:10px}
.ex{width:92px;flex:none;background:var(--p);border-radius:14px;padding:10px;display:flex;flex-direction:column;gap:7px}
.ex b{font-size:12.5px;height:34px;overflow:hidden;overflow-wrap:anywhere;line-height:17px}.ex small{font:12px var(--mono);color:var(--s)}
.ex button{padding:4px;min-height:34px}
.fad{position:relative;background:#111;border-radius:10px;overflow:hidden;touch-action:none;cursor:pointer;user-select:none;-webkit-user-select:none}
.fad.v{height:168px}.fad.h{height:44px;flex:1;min-width:120px}
.fad div{position:absolute;left:0;bottom:0;background:var(--m)}
.fad.v div{width:100%}.fad.h div{height:100%}
.fad span{position:absolute;inset:0;display:grid;place-items:center;font:600 14px var(--mono);pointer-events:none}.fad em{font-style:normal;background:#111c;color:#fff;border-radius:6px;padding:1px 8px}
.des .fad{opacity:.4;pointer-events:none}
details summary{cursor:pointer;font-weight:600;padding:8px 0;margin-bottom:8px}
/* crear */
.crear{display:grid;grid-template-columns:minmax(320px,1.6fr) minmax(310px,1.3fr) minmax(190px,.7fr);gap:16px;align-items:start}
.caja{background:var(--p);border-radius:16px;padding:16px}
.caja>.cab{margin-bottom:14px}
.zn{color:var(--s);font-size:13px;margin:14px 0 6px}
.grs{display:grid;grid-template-columns:repeat(auto-fill,minmax(104px,1fr));gap:7px}
.gr{position:relative;text-align:left;padding:9px 10px 14px;min-height:54px;font-size:13px;font-weight:600;line-height:1.2;overflow:hidden;overflow-wrap:anywhere;border-width:2px}
.gr[aria-pressed=true]{border-color:var(--m);background:var(--m2)}
.gr i{position:absolute;left:0;right:0;bottom:0;height:5px;background:#111}.gr i b{display:block;height:100%;background:var(--t);opacity:0}
.tabs{display:flex;gap:2px;background:var(--f);border-radius:11px;padding:3px;margin:16px 0}
.tabs button{flex:1;background:none;color:var(--s);padding:5px 4px;min-height:34px;border-radius:8px}
.tabs button[aria-selected=true]{background:var(--p3);color:var(--t);font-weight:600}
.pre{display:grid;grid-template-columns:repeat(auto-fill,minmax(88px,1fr));gap:7px}
.pre button{padding:8px;font-size:12.5px;line-height:1.2;min-height:48px;text-align:left;overflow-wrap:anywhere;border-width:2px}
.pre button[aria-pressed=true]{border-color:var(--m);background:var(--m2)}
.sw{display:block;height:16px;border-radius:5px;margin-bottom:6px}
.efs{display:grid;grid-template-columns:repeat(auto-fill,minmax(132px,1fr));gap:9px}
.efc{text-align:left;padding:11px 12px;border-radius:13px;border-width:2px;font-weight:600}
.efc small{display:block;font-weight:400;color:var(--s);font-size:12px;line-height:1.3;margin-top:2px}
.efc .pv{display:flex;gap:5px;margin-bottom:10px;height:20px;align-items:center}.pv i{flex:1;height:18px;border-radius:4px;background:var(--t)}
.efc[aria-pressed=true],.efc[aria-pressed=true]:hover:not(:disabled){border-color:var(--v);background:var(--v2)}
.aj{display:grid;grid-template-columns:86px 1fr;gap:10px 12px;align-items:center;margin:18px 0 0;padding-top:16px;border-top:1px solid var(--l)}
.aj>span{color:var(--s)}
.seg{display:flex;gap:4px}.seg button{flex:1;padding:4px;min-height:32px;font-family:var(--mono)}.seg button[aria-pressed=true],.seg button[aria-pressed=true]:hover:not(:disabled){background:var(--m);color:#1d1126;font-weight:700}
.cols{display:flex;gap:6px;flex-wrap:wrap}.cols button{width:32px;height:32px;min-height:0;padding:0;border-radius:9px;border:2px solid var(--f);position:relative;font:700 12px var(--mono)}
.cols button[aria-pressed=true]{outline:2px solid var(--m);outline-offset:1px}
.cols button span{background:#000b;color:#fff;border-radius:4px;padding:0 4px}
.it{display:grid;grid-template-columns:1fr auto;gap:2px 8px;align-items:center;padding:10px 0;border-bottom:1px solid var(--l)}
.it small{color:var(--s);grid-column:1;overflow-wrap:anywhere}.it button{grid-row:1/3;grid-column:2}.it b.ef{color:var(--v)}
#log{background:#111;border-radius:14px;height:calc(100vh - 300px);min-height:220px;overflow:auto;padding:14px;font:13px/1.55 var(--mono);white-space:pre-wrap;overflow-wrap:anywhere}
#log .yo{color:var(--m)}#log .ma{color:#cfe8b8}
.aju{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;margin-bottom:16px;align-items:start}
.caja h3{margin-bottom:12px}.caja label.c{display:grid;gap:5px;color:var(--s);margin-bottom:12px}
.fav{display:grid;grid-template-columns:1fr auto 1fr auto auto;gap:8px;margin-bottom:8px;max-width:860px}
code{font-family:var(--mono);color:var(--v)}
.datos{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:16px}.datos div{background:var(--p);border-radius:12px;padding:10px 16px;color:var(--s)}.datos b{display:block;color:var(--t);font:600 20px var(--mono)}
.avs{background:#2f2a1c;border-radius:12px;padding:12px 16px;margin-bottom:16px}.avs ul{margin:6px 0 0;padding-left:18px}
table{width:100%;border-collapse:collapse;margin-bottom:22px}th{text-align:left;color:var(--s);font-weight:500;padding:6px 10px;position:sticky;top:-22px;background:var(--f)}td{padding:8px 10px;border-top:1px solid var(--l)}td.d{font:600 14px var(--mono);color:var(--v);white-space:nowrap}td.n{font-family:var(--mono)}
/* barra */
footer{grid-column:1/-1;background:var(--p);border-top:1px solid var(--l);display:flex;gap:18px;align-items:center;padding:11px 16px}
footer .fila{flex-wrap:nowrap}footer label{color:var(--s);white-space:nowrap}
#luzb{width:12px;height:12px;border-radius:50%;background:var(--v);opacity:.15;flex:none}
#bpm{width:68px;font:600 16px var(--mono);text-align:center;padding:6px}
#gmc{flex:1}
#soltar2,#tomar{white-space:nowrap}.moah{position:sticky;top:-1px;z-index:3;margin:14px 0 18px;padding:12px 14px;box-shadow:0 8px 18px #0006}.moah .cab{margin-bottom:8px}.moah h3{margin:0;font-size:15px}
.lzs{display:flex;flex-wrap:wrap;gap:5px;margin-bottom:10px}.lzs i{flex:none;width:13px;height:13px;border-radius:50%;transition:opacity .08s}.lzs i.no{background:none;border:1.5px solid var(--l)}
.chips{display:flex;flex-wrap:wrap;gap:6px}.chipa{display:inline-flex;align-items:center;gap:4px;background:var(--m2);border-radius:999px;padding:3px 4px 3px 12px;font-size:13.5px;min-height:30px}.chipa.fijo{background:none;border:1px solid var(--l);padding-right:12px;color:var(--s)}.chipa button{min-height:24px;min-width:24px;padding:0 6px;background:none;border-radius:999px;font-size:16px;line-height:1}.chipa.mo{background:#acE77522;border:1px solid var(--v)}.chipa.mo.ya{background:var(--v);color:#15200b}.chipa.mo button{font-size:13px}
.mog{display:grid;gap:10px}.mof{display:grid;grid-template-columns:62px minmax(0,1fr);align-items:center;gap:10px}.mol{color:var(--s);font-size:13px;font-weight:600;text-transform:uppercase;letter-spacing:.04em}.mob{display:flex;flex-wrap:wrap;gap:6px;align-items:center}.mob button{min-height:42px;padding:6px 14px}.mob button.go{border:1px solid var(--v);color:var(--v);font-weight:600}.mob button.num{min-width:48px;font-family:var(--mono)}.mob button.sw{width:34px;min-height:34px;padding:0;border-radius:50%}.mob button[aria-pressed=true]{background:var(--m);color:#1d1126;font-weight:600}.mob select{min-height:42px;max-width:240px}
.moop{display:grid;gap:8px;margin:-2px 0 4px 72px;padding:10px;border:1px solid var(--l);border-radius:12px}.mor{display:inline-flex;align-items:center;gap:6px;color:var(--s);font-size:13px;margin-left:6px}.mor input{width:110px;accent-color:var(--m)}.mor small{font-family:var(--mono);min-width:36px}
@media(max-width:640px){.mof{grid-template-columns:1fr;gap:4px}.moop{margin-left:0}.mor input{width:90px}}#velc{gap:4px;align-items:center;flex-wrap:nowrap}#velc button{min-width:40px;padding:6px;font:600 18px var(--mono)}#vel{font:600 14px var(--mono);min-width:64px;text-align:center}#soltar2.hay,#soltar2.hay:hover:not(:disabled){background:var(--v);color:#15200b;font-weight:600}
#negro{background:#3d2322;border-color:var(--r);position:relative;overflow:hidden;min-width:172px;min-height:44px;touch-action:none;user-select:none;-webkit-user-select:none}
#negro i{position:absolute;inset:0;background:var(--r);transform:scaleX(0);transform-origin:left}
#negro.carga i{transform:scaleX(1);transition:transform .6s linear}#negro span{position:relative}
#negro:hover:not(:disabled){background:#4d2b29}#negro.act,#negro.act:hover:not(:disabled){background:var(--v);border-color:var(--v);color:#15200b;font-weight:700}
@media(max-width:1120px){.crear{grid-template-columns:minmax(200px,1fr) minmax(320px,1.6fr)}.crear .air{grid-column:1/-1}}
@media(max-width:900px){body{grid-template-columns:62px minmax(0,1fr)}aside h1,nav span,#est span{display:none}aside{padding:14px 8px}nav button{justify-content:center}.crear{grid-template-columns:1fr}footer{gap:10px}#gml,.bl{display:none}}
.mapa h4{margin:16px 0 6px;font-size:13px;font-weight:500;color:var(--s)}.mapa h4:first-child{margin-top:0}
.sala{background:var(--f);border-radius:12px;padding:10px;margin-bottom:8px}.sala .fila{gap:5px;margin-bottom:8px}
.sala .nz{background:none;padding:2px 4px;min-height:26px;font-weight:600;margin-right:auto}
.plano{position:relative}
.foco{position:absolute;width:36px;height:36px;min-height:0;padding:0;transform:translate(-50%,-50%);border:2px solid #6b6376;border-radius:50%;background:radial-gradient(circle at 50% 32%,#3a3443,#100d14 72%);overflow:hidden;font:600 11px var(--mono);color:#fff;touch-action:manipulation;box-shadow:0 2px 6px #000a;z-index:3}
.foco:hover:not(:disabled){background:radial-gradient(circle at 50% 32%,#4b4357,#1a1620 72%)}
.foco i{position:absolute;inset:0;opacity:0}.foco span{position:relative;text-shadow:0 0 3px #000,0 0 3px #000,0 0 2px #000}
.foco.q{border-radius:7px}.foco.b{border-radius:6px;width:46px;height:24px}.foco.v{border-radius:8px;width:70px;height:30px;font-family:inherit}.foco.l{border-radius:10px 10px 50% 50%}
.foco[aria-pressed=true]{border-color:#fff;box-shadow:0 0 0 3px var(--m),0 0 16px var(--m)}
.foco:disabled{opacity:1;cursor:default}
.plano img{display:block;width:100%;border-radius:14px;pointer-events:none;user-select:none;-webkit-user-select:none}
.cp{container-type:inline-size;margin:auto;border-radius:14px;box-shadow:0 0 0 1px #3b3345,0 14px 34px #0008;user-select:none;-webkit-user-select:none}
.uno .cp{max-width:max(300px,calc((100vh - 345px)/var(--r)))}.uno .cp+.fila{margin-top:14px}.mueve .fila{display:none!important}.mueve .sala{padding:0;background:none}
.cp .foco{width:30px;height:30px;width:clamp(22px,5.4cqw,38px);height:clamp(22px,5.4cqw,38px);font-size:10px;font-size:clamp(8px,1.75cqw,12px);letter-spacing:-.04em}
.cp .foco.b{width:38px;height:20px;width:clamp(30px,7.4cqw,54px);height:clamp(16px,3.7cqw,27px)}
.halos{position:absolute;inset:0;overflow:hidden;border-radius:14px;pointer-events:none;mix-blend-mode:screen;z-index:2}
.halo{position:absolute;width:38%;-webkit-mask:radial-gradient(closest-side,#000,transparent);mask:radial-gradient(closest-side,#000,transparent);aspect-ratio:1;transform:translate(-50%,-50%);opacity:0;border-radius:50%;background:radial-gradient(closest-side,var(--c,#f4f2f6),transparent);will-change:opacity}
.halo.q{width:44%;background:radial-gradient(closest-side,var(--c,#f4f2f6) 4%,transparent 78%)}.halo.b{width:30%;aspect-ratio:2.2}.halo.h{width:20%;background:radial-gradient(closest-side,#fff 8%,var(--c,#f4f2f6) 26%,transparent)}
.halo.l{width:46%;background:repeating-conic-gradient(from 0deg,var(--c,#ace775) 0 2deg,transparent 2deg 18deg)}
.zp{position:absolute;border:1.5px solid #ace77566;border-radius:10px;background:#ace7750d;cursor:pointer;z-index:1;transition:background .15s,border-color .15s}
.zp:hover{background:#ace7751f;border-color:var(--v)}.zp.si{border-color:var(--m);background:#c17fed24}
.zp b{position:absolute;left:0;bottom:calc(100% + 4px);font:600 11px/1 -apple-system,sans-serif;color:var(--v);white-space:nowrap;text-shadow:0 0 4px #000,0 0 4px #000}.zp.ab b{bottom:auto;top:calc(100% + 4px)}.zp.der b{left:auto;right:0}.zp.si b{color:#e3c4fb}
.pisos{display:flex;gap:2px 18px;flex-wrap:wrap;margin:0 2px 14px;border-bottom:1px solid var(--l)}.pisos button,.pisos button:hover:not(:disabled){background:none;border:0;border-bottom:2px solid transparent;border-radius:0;padding:4px 1px 8px;margin-bottom:-1px;min-height:34px;color:var(--s);font-size:13.5px;display:flex;gap:6px;align-items:center}.pisos button:hover:not(:disabled){color:var(--t)}.pisos button[aria-pressed=true],.pisos button[aria-pressed=true]:hover:not(:disabled){color:var(--t);font-weight:600;border-color:var(--m)}
.pisos i{width:7px;height:7px;border-radius:50%;background:var(--v);display:none}.pisos .hay i{display:block}
.herr{display:flex;flex-wrap:wrap;align-items:stretch;gap:2px;background:#111;border:1px solid var(--m2);border-radius:14px;padding:5px;margin:0 auto 14px;width:max-content;max-width:100%}
.herr button{background:none;min-height:50px;min-width:76px;padding:6px 9px 5px;border-radius:10px;font-size:11.5px;line-height:1.2;color:var(--t);display:grid;justify-items:center;gap:4px}.herr button:hover:not(:disabled){background:var(--p3)}.herr button:disabled{opacity:.32}
.herr svg{width:19px;height:19px;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}.herr hr{border:0;width:1px;background:var(--l);margin:7px 5px}
.herr button[aria-pressed=true],.herr button[aria-pressed=true]:hover:not(:disabled){background:var(--v2);color:var(--v)}
#pista{color:var(--s);font-size:13px;margin:-6px 0 12px;display:none}.edita #pista{display:block}.edita #amplia,.edita #quitar,.edita #acomoda{display:none}#listo{display:none}.edita #listo{display:block}
.lazo{position:absolute;border:1.5px dashed var(--m);background:#c17fed22;border-radius:4px;z-index:5;pointer-events:none}
.guia{position:absolute;background:var(--m);z-index:4;pointer-events:none;box-shadow:0 0 6px var(--m);display:none}.guia.x{width:1px;top:0;bottom:0}.guia.y{height:1px;left:0;right:0}
.todos{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:12px;align-items:start}.todos .sala{margin:0}.todos .sala .chi,.todos .zp b,.todos .foco span{display:none}.todos .cp .foco{width:13px;height:13px;border-width:1.5px}.todos .cp .foco.b{width:18px;height:9px}.todos .nz{text-align:left}
.grande{grid-template-columns:minmax(0,1fr) 330px!important}.grande>:first-child{grid-row:1/3}.grande .air{grid-column:auto!important}.grande #vistas{display:none!important}
@media(max-width:900px){.grande{grid-template-columns:1fr!important}.grande>:first-child{grid-row:auto}}
.mueve .foco{cursor:grab;touch-action:none}.mueve .foco:active{cursor:grabbing}.mueve .zp{cursor:crosshair}
#alerta{display:none;background:#5a2320;border:1px solid var(--r);border-radius:12px;padding:10px 16px;margin-bottom:16px;align-items:center;gap:14px}#alerta.ver{display:flex}#alerta b{flex:1}
#seguro{min-width:44px;padding:8px}#seguro svg{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:1.8;display:block;margin:auto}
#gm.cerrado{cursor:not-allowed}#gm.cerrado div{background:#6d5580}
.mom{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px;align-items:center}.mom button[aria-pressed=true]{background:var(--m);color:#1d1126;font-weight:600}.mom select{min-height:32px;padding:4px 8px}.mom label{color:var(--s)}.aut{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-left:auto}#bplan{border:1px solid #ace77588;color:var(--v)}
textarea{width:100%;min-height:170px;background:var(--f);color:var(--t);border:1px solid var(--l);border-radius:10px;padding:10px 12px;font:13px/1.5 var(--mono);resize:vertical}
.qr{width:210px;border-radius:14px;overflow:hidden}.qr svg{display:block}
.pin{font:700 30px var(--mono);letter-spacing:.14em;color:var(--v)}
#entra{position:fixed;inset:0;background:var(--f);z-index:20;display:none;place-items:center}#entra.ver{display:grid}#entra form{display:grid;gap:14px;width:min(320px,86vw);text-align:center}#entra input{font:600 28px var(--mono);text-align:center;letter-spacing:.2em}
.rem .solo{display:none!important}
@media(max-width:640px){body{grid-template:auto minmax(0,1fr) auto/minmax(0,1fr)}aside{flex-direction:row;align-items:center;border-right:0;border-bottom:1px solid var(--l);padding:6px 10px;overflow-x:auto;min-width:0;scrollbar-width:none}nav{display:flex}nav button span{display:inline!important}#est{margin:0 0 0 auto;padding:4px}main{padding:14px}footer{flex-wrap:wrap}#gmc{order:-1;flex-basis:100%}footer>.fila:first-child{flex-basis:100%}#tap{flex:1}#soltar2,#negro,#tomar{flex:1;min-width:0;min-height:48px;padding:6px}footer>.fila:first-child{flex-wrap:wrap;gap:8px}footer>*{min-width:0}#oir{flex:1}#velc{flex:1 1 100%;justify-content:space-between}#vel{flex:1}#tomar,#soltar2,#negro{font-size:13px}#bpm{width:58px}#aviso{bottom:150px;width:90vw;max-width:none}.caja{padding:12px}}
.show{display:grid;grid-template-columns:minmax(0,1fr) 370px;gap:20px;align-items:start}.sh2{position:sticky;top:0}.ahora{display:flex;gap:14px;align-items:center;flex-wrap:wrap;background:linear-gradient(110deg,#2b2133,var(--p) 60%);border:1px solid var(--m2);border-radius:18px;padding:16px 18px;margin-bottom:24px}
.ahora>.q{flex:1;min-width:190px}.ahora small{display:block;color:var(--s);font-size:12.5px}.ahora .nom{font-size:23px;font-weight:700;line-height:1.2;margin:2px 0 8px;overflow-wrap:anywhere}.ahora .tira{max-width:240px}
.ahora .sig{min-height:62px;min-width:190px;background:var(--m);color:#1d1126;border-radius:14px;font-weight:700;font-size:16px;text-align:left;padding:9px 16px;line-height:1.25}.ahora .sig:hover:not(:disabled){background:#d09bf2}.ahora .sig small{color:#3d2751}.ahora .ant{min-height:62px;width:50px;padding:0;border-radius:14px;font-size:20px}.ahora .dos{display:grid;gap:6px}.ahora .dos button{min-height:28px;padding:3px 12px;font-size:13px}
.padw{position:relative;display:grid}.padw .ojo{position:absolute;right:7px;bottom:7px;min-height:30px;width:36px;padding:0;background:#0006;border-radius:9px;display:grid;place-items:center}.padw .ojo svg{width:18px;height:18px;fill:none;stroke:var(--s);stroke-width:1.7}.padw .ojo[aria-pressed=true]{background:var(--m)}.padw .ojo[aria-pressed=true] svg{stroke:#1d1126}.padw .pad{padding-right:46px}.pad.on{box-shadow:0 0 0 2px var(--v)}
.rap{display:grid;grid-template-columns:auto minmax(0,1fr);gap:12px 16px;align-items:center}.rap>span{color:var(--s);font-size:13.5px}.rap .op{display:flex;gap:7px;flex-wrap:wrap}.rap .op button{min-height:40px}.rap .op button[aria-pressed=true]{background:var(--m);color:#1d1126;font-weight:600}.rap .col button{width:46px;height:40px;padding:0;border-radius:11px;border:2px solid transparent}.rap .col button[aria-pressed=true]{border-color:#fff;box-shadow:0 0 0 2px var(--m)}
.lis{display:flex;gap:7px;flex-wrap:wrap;align-items:center}.lis button{border-radius:18px;min-height:36px;padding:5px 13px;font-size:13.5px}.lis .va{background:var(--v);color:#15200a;font-weight:600}.lis .it2{display:flex;background:var(--p2);border-radius:18px;align-items:center}.lis .it2 button{background:none;padding:5px 9px;min-width:34px}.lis .it2 span{padding:0 2px 0 13px;font-size:13.5px}
#mini.todos{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}#mini .sala{padding:8px}#mini .nz{font-size:12.5px;margin-bottom:6px;display:block}#mini .pto{position:absolute;width:9px;height:9px;border-radius:50%;background:#100d14;border:1px solid #6b6376;transform:translate(-50%,-50%);z-index:3;overflow:hidden}#mini .pto i{position:absolute;inset:0;opacity:0}#mini .halo{width:46%}
.pps{display:flex;gap:9px;flex-wrap:wrap}.pps button{width:104px;min-height:0;padding:6px;border-radius:13px;border:2px solid transparent;display:grid;gap:5px;justify-items:center;font-size:12.5px;line-height:1.2;background:var(--p2)}.pps button>span{width:100%;height:78px;border-radius:8px;background:#15121a center/contain no-repeat;display:grid;place-items:center;font-size:22px;color:var(--s)}.pps button[aria-pressed=true],.pps button[aria-pressed=true]:hover:not(:disabled){border-color:var(--m);background:var(--m2);color:#fff;font-weight:600}.zzs{display:flex;gap:6px;flex-wrap:wrap;margin-top:9px}.zzs button{min-height:32px;padding:4px 11px;border-radius:16px;font-size:13px}.zzs button[aria-pressed=true]{background:var(--m);color:#1d1126;font-weight:600}
.pefe{display:grid;gap:4px;margin:0 0 16px;padding:0 0 14px;border-bottom:1px solid var(--l)}.pefe>b{font-size:13.5px;margin-bottom:4px}.pefe>b:not(:first-child){margin-top:10px}#mini .sala{cursor:pointer;border:2px solid transparent}#mini .sala.si{border-color:var(--m)}
.cu4{display:flex;gap:7px}.cu4 i{width:38px;height:9px;border-radius:5px;background:#453b50}.cu4 i.va{background:var(--v)}.cu4 i:first-child.va{background:var(--m)}.rdos{display:flex;gap:8px;flex-wrap:wrap}.rdos button{min-height:48px}.rdos button[aria-pressed=true]{background:var(--v2);color:var(--v);box-shadow:inset 0 0 0 1px var(--v)}
.mp{display:grid;grid-template-columns:repeat(16,1fr);gap:2px;width:100%}.mp i{height:6px;border-radius:2px;background:#48404f}.mp i.on{background:var(--m)}.pad.on .mp i{background:#15200a33}.pad.on .mp i.on{background:#15200a}
.gr{display:grid;grid-template-columns:minmax(150px,auto) minmax(0,1fr) auto;gap:10px 14px;align-items:center}.gr .ps{display:grid;grid-template-columns:repeat(16,minmax(0,1fr));gap:5px}.gr .ps button{min-height:44px;padding:0;border-radius:8px;background:#34303a;min-width:0}.gr .ps button:nth-child(4n+1){background:#443d4c}.gr .ps button[aria-pressed=true]{background:var(--m)}.gr .ps button.ya{box-shadow:0 0 0 2px var(--v)}.gr .sel2{display:flex;gap:6px}.gr select{min-width:0;max-width:130px}
@media(max-width:820px){.gr{grid-template-columns:minmax(0,1fr) auto}.gr .ps{grid-column:1/-1;gap:3px;margin-bottom:8px}}
input[type=range]{accent-color:var(--m)}
#verq{display:none;gap:8px;align-items:center;margin-bottom:12px;background:#c17fed24;border:1px solid var(--m2);border-radius:12px;padding:9px 12px}#verq.ver{display:flex}#verq span{flex:1}.rev{display:grid;gap:10px;margin:0 0 24px}.rev .caja{padding:14px 16px}.rev h4{margin:0 0 4px;font-size:15px}.rev p{margin:0 0 10px;color:var(--s);font-size:14px}.rev .fila{margin-bottom:7px}.rev .fila input{width:190px;max-width:100%}.rev code{min-width:104px}.rev .bien{border-left:3px solid var(--v)}.rev .mal{border-left:3px solid #ffb01f}
#oir[aria-pressed=true]{background:var(--v2);color:var(--v)}
@media(max-width:1120px){.show{grid-template-columns:1fr}.sh2{position:static}#mini.todos{grid-template-columns:repeat(auto-fill,minmax(160px,1fr))}}@media(max-width:640px){.ahora .sig{flex:1;min-width:140px}.rap{grid-template-columns:1fr;gap:6px}.rap>span{margin-top:6px}}

/* ADC-DMX 7: cabecera, modos y mesa */
body{grid-template:"h f" auto "m m" minmax(0,1fr)/auto minmax(0,1fr)!important}
#cab0{grid-area:h;display:flex;align-items:center;gap:14px;padding:8px 16px;background:var(--p);border-bottom:1px solid var(--l);min-width:0}
#cab0 h1{font:700 17px/1 var(--mono);margin:0;letter-spacing:-.02em;white-space:nowrap}#cab0 h1 b{color:var(--m)}
#modos{display:flex;gap:2px;background:var(--f);border-radius:10px;padding:3px}
#modos button{min-height:34px;padding:6px 14px;background:none;color:var(--s);font-weight:500;border-radius:8px}
#modos button[aria-selected=true],#modos button[aria-selected=true]:hover:not(:disabled){background:var(--m);color:#1d1126;font-weight:600}
#cab0 #est{margin:0;padding:0;align-items:center;white-space:nowrap}#cab0 #est.ok span{display:none}footer{gap:10px!important}#cab0 #est i{margin:0}
main{grid-area:m}
footer{grid-area:f;grid-column:auto!important;border-top:0!important;border-bottom:1px solid var(--l);justify-content:flex-end;flex-wrap:wrap;gap:12px!important;padding:8px 16px!important;min-width:0}
#pulso{display:flex;gap:5px}#pulso i{width:10px;height:10px;border-radius:50%;background:var(--l)}#pulso i.on{background:var(--v)}#pulso i.on:first-child{background:var(--m)}
#sub{display:flex;gap:0;margin:-10px 0 18px;border-bottom:1px solid var(--l);overflow-x:auto;scrollbar-width:none}
#sub button,#sub button:hover:not(:disabled){background:none;border-radius:0;border-bottom:2px solid transparent;padding:8px 2px;margin:0 18px -1px 0;min-height:40px;color:var(--s);font-weight:500;white-space:nowrap}
#sub button:hover:not(:disabled){color:var(--t)}
#sub button[aria-current=true],#sub button[aria-current=true]:hover:not(:disabled){color:var(--t);font-weight:600;border-color:var(--m)}
#sub button.fuera{display:none}
#crear .crear{grid-template-columns:minmax(0,1fr) minmax(330px,400px)!important;grid-template-areas:"m a" "m p" "k k" "d d";align-items:start}
#crear .crear>.caja:nth-child(1){grid-area:m!important}
#crear .crear>.caja:nth-child(2){grid-area:p}
#crear .crear>.air{grid-area:a!important}
#perillas{grid-area:k}#pads{grid-area:d}#amplia{display:none!important}
.ptit{display:flex;align-items:center;gap:12px;margin-bottom:10px}.ptit b{font-size:12.5px;letter-spacing:.06em;text-transform:uppercase;color:var(--s)}.ptit small{color:var(--m)}
.per{display:flex;flex-wrap:wrap;align-items:center;gap:14px}.per .ptit{margin:0;flex-direction:column;align-items:flex-start;gap:2px;min-width:120px}
#pdim{flex:1 1 280px}#pdim .fila{flex-wrap:nowrap}
.pcab{display:flex;flex-wrap:wrap;gap:10px;flex:2 1 560px;align-items:center}
.pk{display:flex;align-items:center;gap:8px;background:var(--f);border-radius:12px;padding:8px 12px;color:var(--s);font-size:13px;flex:1 1 150px}
.pk input{flex:1;min-width:70px;accent-color:var(--m)}.pk output{font:600 14px var(--mono);color:var(--t);min-width:46px;text-align:right}
.pkb{flex-wrap:nowrap!important}
#bancos{display:flex;gap:4px}#bancos button{min-height:32px;min-width:38px;padding:4px 10px;font-weight:600}#bancos button[aria-pressed=true]{background:var(--m);color:#1d1126}
.padsg{display:grid;grid-template-columns:repeat(8,minmax(0,1fr));gap:8px}
.padsg>button,.pad{min-height:78px;border-radius:12px;display:flex;flex-direction:column;justify-content:space-between;align-items:flex-start;text-align:left;padding:10px 12px;gap:6px}
.pad b{font-size:14px}.pad small{color:var(--s);font-size:11.5px;font-family:inherit}
footer .bl,footer #gml{display:none}footer .acc{gap:10px;flex-wrap:nowrap}footer #gm{width:120px!important;flex:none!important}footer #negro{min-width:0!important;width:auto!important;padding:6px 14px}@media(min-width:1420px){footer{flex-wrap:nowrap}}
@media(max-width:1419px) and (min-width:641px){body{grid-template:"h" auto "f" auto "m" minmax(0,1fr)/minmax(0,1fr)!important}#cab0{border-bottom:0}#cab0 #est{margin-left:auto}footer{justify-content:flex-start;flex-wrap:wrap!important;row-gap:8px!important;padding-top:4px!important}footer .acc{margin-left:auto}}footer #tap{white-space:nowrap}
.pad[aria-pressed=true]{background:var(--m2);box-shadow:inset 0 0 0 1.5px var(--m)}
.pad.go{box-shadow:inset 0 0 0 1.5px var(--v)}.pad.go b{color:var(--v)}
.pad.peligro{box-shadow:inset 0 0 0 1.5px var(--r)}.pad.peligro b{color:#ffb3b3}
.padsg .nota{grid-column:1/-1;margin:0}
.uno .plano{max-width:min(100%,calc((100vh - 250px)/var(--r)))}
.salaf{display:flex;gap:16px;align-items:flex-start}.salaf>.sala{flex:1 1 auto;min-width:0}.salaf>.sala .plano{margin:0 auto}
.otros{display:flex;flex-direction:column;gap:8px;flex:0 0 230px;min-width:0}.otros h4{margin:0 0 2px;font-size:11px;letter-spacing:.06em;color:var(--s);text-transform:uppercase}
.otro{display:flex;gap:10px;align-items:center;text-align:left;padding:8px;border-radius:12px}.otro img{width:64px;border-radius:6px;flex:none}.otro b{display:block;font-size:13.5px}.otro small{color:var(--s);font-size:12px}.otro small.va{color:var(--v)}
.pisos .gp{font-size:10.5px;letter-spacing:.06em;color:var(--s);align-self:center;text-transform:uppercase;margin-left:8px}
#aire .it .vx{display:flex;gap:2px}#aire .it .vx button{min-height:28px;padding:2px 7px;font:600 12px var(--mono)}
#aire .it.mo{background:#ace77514;border-radius:10px;padding:6px 10px}#aire .it.mo b{color:var(--v)}
@media(max-width:1100px){#crear .crear{grid-template-columns:minmax(0,1fr)!important;grid-template-areas:"m" "d" "k" "a" "p"}.padsg{grid-template-columns:repeat(4,minmax(0,1fr))}.salaf{flex-direction:column}.otros{flex-direction:row;flex-wrap:wrap}.otro{flex:1 1 200px}}
@media(max-width:640px){body{grid-template:"h" auto "m" minmax(0,1fr) "f" auto/minmax(0,1fr)!important}footer{border-top:1px solid var(--l)!important;border-bottom:0;justify-content:flex-start}#cab0{padding:6px 10px;gap:8px}#cab0 h1{font-size:15px}#modos button{padding:6px 9px;font-size:13px}#cab0 #est span{display:none}#cab0 #est{margin-left:auto}#sub{margin:-4px 0 12px}.padsg{grid-template-columns:repeat(2,minmax(0,1fr))}#pulso{display:none}.uno .plano{max-width:100%}footer .acc{flex-basis:100%;margin:0}footer #bpm{min-width:58px;flex:none}footer #oir{white-space:nowrap}.otros h4{flex-basis:100%}}
</style></head><body class="des"><div id="entra"><form id="fpin"><h1 style="font:700 22px var(--mono);margin:0">ADC<span style="color:var(--m)">-DMX</span></h1><label for="pin">Escribe el PIN que muestra la app del Mac, en Ajustes</label><input id="pin" inputmode="numeric" maxlength="6" autocomplete="off"><button class="pri">Entrar</button><p id="pinmsg" role="alert" style="margin:0;color:var(--r)"></p></form></div>
<header id="cab0"><h1>ADC<b>-DMX</b></h1><div id="modos" role="tablist" aria-label="Modo"><button role="tab" data-m="show">Show</button><button role="tab" data-m="prog">Programar</button><button role="tab" class="solo" data-m="patch">Patch</button></div><button id="nueva" class="pri" style="display:none"></button><div id="est" role="status"><i></i><span>Sin conexión</span></div></header>
<main>
<nav id="sub" aria-label="Secciones">
<button data-s="crear" data-m="show">Mesa</button>
<button data-s="vivo" data-m="show">Looks y lista</button>
<button data-s="momentos" data-m="show">Momentos</button>
<button data-s="compas" data-m="prog">Ritmo y patrones</button>
<button data-s="crear" data-m="prog" data-a="1" class="solo">Acomodar luces</button>
<button class="solo" data-s="luces" data-m="patch">Luces y revisión</button>
<button class="solo" data-s="consola" data-m="patch">Comandos</button>
<button class="solo" data-s="ajustes" data-m="patch">Ajustes</button>
</nav>
<div id="alerta" role="alert"><b>Grand Master en 0: el lugar está a oscuras.</b><button id="subir" class="pri">Subir a 100</button></div>
<section id="vivo"><div class="show"><div>
 <div class="ahora"><div class="q"><small id="adet">Al aire</small><div class="nom" id="anom"></div><div id="atira"></div></div>
  <button class="ant" id="bant" title="Look anterior (flecha izquierda)" aria-label="Look anterior">‹</button><button class="sig" id="bsig" title="Flecha derecha"></button>
  <div class="dos"><button id="batras">Deshacer</button><button id="bplan" title="Prende una luz segura y sube el Grand Master a 100">Luz segura</button></div></div>
 <div class="zona"><div class="cab"><h2>Looks</h2><div class="der"><button id="edl" class="lim chi solo">Editar</button><button id="masl" class="lim chi solo">Agregar looks de ejemplo</button></div></div><div id="moms" class="mom"></div><div id="looks" class="rej"></div></div>
 <div class="zona" id="zlista"><div class="cab"><h2>Lista del show</h2></div><div id="lista" class="lis"></div></div>
 <div class="zona" id="zrap"><div class="cab"><h2>Rápido</h2></div><div class="rap" id="rap"></div></div>
 <div class="zona"><div class="cab"><h2>Botones</h2></div><div id="favs" class="rej"></div></div>
 <details><summary>Ejecutores y macros de la consola</summary><div id="execs" class="execs"></div><p class="nota" style="margin:8px 0 16px">«—» es un fader que aún no has movido desde aquí: al tocarlo salta a donde hagas clic.</p><div id="macros" class="rej"></div></details>
 </div><div class="caja sh2" id="zmini"><div class="cab"><h3 id="mtit">En las luces ahora</h3></div><div id="verq"><span></span><button class="chi pri" id="vlanza">Lanzar</button><button class="chi libre" id="vcierra">Cerrar</button></div><div id="mini" class="todos"></div></div></div>
</section>
<section id="compas">
 <div class="ahora"><div class="q"><small id="rfu"></small><div class="nom" id="rbpm"></div><div class="cu4" id="rcu"><i></i><i></i><i></i><i></i></div></div>
  <div class="rdos"><button id="rlink" class="libre solo" aria-pressed="false">Seguir a rekordbox</button><button id="roir" class="libre solo" aria-pressed="false">Oír música</button><button id="runo" title="Púlsalo justo en el primer golpe del compás">El 1 es ahora</button></div></div>
 <p class="nota" id="rnota"></p>
 <div class="zona"><div class="cab"><h2>Patrones</h2><div class="der"><button id="rpara">Parar patrón</button><button id="rnuevo" class="lim chi solo libre">Nuevo patrón</button></div></div><div id="rpis"></div><div class="rap" style="margin-top:14px"><span>Color</span><div class="op col" id="rcol"></div></div><div id="rpat" class="rej" style="margin-top:14px"></div></div>
 <div class="zona" id="redz"></div>
 <div class="zona solo"><div class="cab"><h2>Seguir la energía</h2></div><p class="nota" style="margin-top:0">Oye los graves con el micrófono. Cuando el bombo se va, entra el patrón suave; cuando vuelve, el fuerte.</p><div class="fila" id="rene"></div></div>
</section>
<section id="momentos">
 <div id="mopis"></div>
 <div class="caja moah" id="moah"><div class="cab"><h3 id="motit">Ahora</h3><div class="der"><button id="mosol" class="chi">Soltar zona</button></div></div><div class="lzs" id="motira"></div><div class="chips" id="mochips"></div></div>
 <div class="mog" id="mog"></div>
</section>
<section id="crear"><div class="crear">
 <div class="caja"><div class="cab"><h3 id="seltxt">Elige luces</h3><div class="der"><button id="acomoda" class="lim chi solo">Acomodar</button><button id="listo" class="pri chi">Listo</button><button id="amplia" class="lim chi">Ampliar</button><button id="quitar" class="lim chi">Ninguna</button></div></div><p id="pista"></p><div class="tabs" id="vistas" style="margin:0 0 14px"></div><div id="mapa" class="mapa"></div><div id="grupos"></div></div>
 <div class="caja"><div class="cab"><h3>Paletas y efectos</h3><div class="der solo"><button id="diag" class="lim chi" style="white-space:nowrap">¿No prenden?</button></div></div><p class="nota" id="diagt" style="margin:0 0 12px;display:none"></p>
  <div class="fila"><div id="dim" class="fad h"></div><button data-dim="0">0</button><button data-dim="50">50</button><button data-dim="100">Full</button></div>
  <div class="tabs" id="tabs" role="tablist"></div><div id="panel"></div></div>
 <div class="caja air"><div class="cab"><h3>Corriendo</h3><div class="der"><button id="soltar3" class="chi lim libre">Soltar todo</button></div></div><div id="aire"></div>
  <form id="fl" class="solo" style="margin-top:16px"><label class="c">Guardar esto como look<input id="nl" placeholder="Ej.: Infierno rojo" maxlength="40" autocomplete="off"></label><label class="c" style="margin-bottom:12px;display:grid;gap:5px;color:var(--s)">Momento de la noche<select id="ml"></select></label><button class="pri" style="width:100%">Guardar look</button></form></div>
 <div class="caja per" id="perillas"><div class="ptit"><b>Perillas</b><small id="persel">Elige luces en el plano</small></div><div id="pdim"></div><div id="pcab" class="pcab"></div></div>
 <div class="caja pads" id="pads"><div class="ptit"><b>Pads</b><div id="bancos" role="group" aria-label="Banco de pads"><button class="libre" data-b="A" title="Momentos">A</button><button class="libre" data-b="B" title="Looks">B</button><button class="libre" data-b="C" title="Botones del show">C</button><button class="libre" data-b="D" title="Patrones">D</button></div><small id="banconom"></small></div><div id="padsg" class="padsg"></div></div>
</div></section>
<section id="luces"><div class="cab"><h2>Luces y revisión del show</h2><div class="der"><button id="lword" style="display:none">Guardar informe en Word</button><button id="lleer" class="pri">Revisar show</button></div></div>
 <p class="nota" id="lmsg">Lee cada luz con su dirección DMX y busca errores del show. No cambia nada hasta que tú lo pidas.</p><div id="rev" class="rev"></div><div id="lres"></div></section>
<section id="consola"><div class="cab"><h2>Comandos</h2></div>
 <form id="fcmd" class="fila" style="margin-bottom:12px"><input id="cmd" aria-label="Comando" placeholder="Group 1 At 50" style="flex:1;font-family:var(--mono)" autocomplete="off" spellcheck="false"><button class="pri">Enviar</button></form>
 <div id="log" tabindex="0" aria-label="Respuestas de grandMA2"></div></section>
<section id="ajustes"><div class="cab"><h2>Ajustes</h2></div><div class="aju">
 <form id="fcon" class="caja"><h3>Conexión</h3>
 <label class="c">IP del PC con grandMA2<input id="ip" placeholder="192.168.1.50" autocomplete="off"></label>
 <label class="c">Usuario de grandMA2<input id="usuario" autocomplete="off" spellcheck="false"></label>
 <label class="c">Contraseña (no se guarda)<input id="clave" type="password" autocomplete="off"></label>
 <div class="fila"><button class="pri" id="bcon">Conectar</button><button type="button" id="bdemo">Probar en demo</button><button type="button" class="lim" id="bdes">Desconectar</button></div></form>
 <div><div class="caja" style="margin-bottom:16px"><h3>Nombres del show</h3><p class="nota">Lee grupos, presets, efectos, macros y los ejecutores de una página. No cambia el show.</p>
 <div class="fila"><label>Página <input id="pag" type="number" min="1" max="999" value="1" style="width:76px"></label><button id="bimp" class="pri">Traer del show</button></div><p id="impres" role="status" class="nota" style="margin:10px 0 0"></p></div>
 <div class="caja"><h3>ADC-DMX <span id="ver" style="font-family:var(--mono);color:var(--v)"></span></h3><p class="nota">Las versiones nuevas se bajan solas y se aplican al volver a abrir la app.</p>
 <div class="fila"><button id="buscar">Buscar actualización</button><span id="actmsg" role="status" class="nota" style="margin:0"></span></div></div></div></div>
 <div class="aju">
 <div class="caja"><h3>Zonas y luces del lugar</h3><p class="nota">Una línea por zona. Así Crear muestra el mapa y los efectos van de lámpara en lámpara.</p><textarea id="lugar" spellcheck="false" aria-label="Zonas y luces" placeholder="Piso 1 / Pista: wash 201-206; beam 1-4; laser 401"></textarea><div class="fila" style="margin-top:10px"><button id="glugar" class="pri">Guardar zonas</button><span id="lugarmsg" role="status" class="nota" style="margin:0"></span></div><h3 style="margin:22px 0 6px">Planos</h3><p class="nota">Pon en la carpeta una imagen por zona o piso, con el mismo nombre. Se quedan en este Mac.</p><div class="fila"><button id="pcarp">Ver la carpeta en Finder</button><button id="pleer">Leer planos</button><span id="pmsg" role="status" class="nota" style="margin:0"></span></div></div>
 <div><div class="caja" style="margin-bottom:16px"><h3>iPad y celular</h3><p class="nota">Para operar desde otro equipo en la misma red. Se apaga al cerrar la app.</p><div id="rem0"></div></div>
 <div class="caja" style="margin-bottom:16px"><h3>Cabezas y destellos</h3><p class="nota">Nombres de los atributos en el show (en la consola: <code>List Attribute</code>) y valores para el zoom, el prisma y el drop.</p><div class="rap" id="ajcab"></div><div class="fila" style="margin-top:12px"><button id="gcab" class="pri">Guardar</button><button id="lattr" title="La respuesta sale en Comandos">Ver atributos en la consola</button></div></div>
 <div class="caja" style="margin-bottom:16px"><h3>Copia del show</h3><p class="nota">Guarda el show con la fecha en el nombre. La consola sigue trabajando en esa copia y el archivo anterior queda como estaba.</p><button id="copia">Guardar copia</button></div>
 <div class="caja"><h3>Rapidez de los efectos</h3><p class="nota">Más rápido se ve más suave, pero exige más a la consola. Si se pone lenta, baja a Normal.</p><div class="seg" id="ritmo"></div></div></div></div>
 <div class="caja" style="margin-bottom:16px"><h3>Controlador MIDI</h3><p class="nota" id="midimsg"></p><div class="fila" id="midiadd"><select id="mdest" aria-label="Qué controlar"></select><button id="mapr">Asignar control</button></div><div id="mlista" style="margin-top:12px"></div></div>
 <div class="caja"><h3>Botones del Show</h3><p class="nota">Para un ejecutor escribe su número, como <code>1.120</code>. También sirve cualquier comando, como <code>Go Macro 1</code>.</p>
 <div id="edfav"></div><div class="fila"><button id="masfav">Agregar botón</button><button id="gfav" class="pri">Guardar botones</button></div></div>
</section></main>
<div id="aviso" role="alert"></div>
<footer><div id="pulso" aria-hidden="true"><i></i><i></i><i></i><i></i></div><div class="fila"><span id="luzb"></span><input id="bpm" type="number" min="30" max="240" value="120" aria-label="Tempo en BPM"><label class="bl" for="bpm">BPM</label><button id="tap" title="Marcar el tempo a mano (tecla T)">Tap</button><button id="oir" class="solo" aria-pressed="false" title="Sigue el tempo con el micrófono. No graba nada">Oír música</button><div id="velc" class="fila" role="group" aria-label="Velocidad de los efectos"><button id="vmenos" class="libre" title="Efectos más lentos (tecla ,)" aria-label="Más lento">−</button><span id="vel" title="Velocidad de los efectos">Vel. 1×</span><button id="vmas" class="libre" title="Efectos más rápidos (tecla .)" aria-label="Más rápido">+</button></div></div>
<div id="gmc" class="fila"><label id="gml">Grand Master</label><div id="gm" class="fad h cerrado"></div><button id="seguro" aria-pressed="false" title="Seguro del Grand Master"></button></div>
<div class="fila acc"><button id="tomar" title="Apaga lo que corre en la consola y deja mandar solo a la app">Tomar control</button><button id="soltar2" title="Quita todo lo que puso la app y vuelve al show">Soltar todo</button><button id="negro" title="Mantén apretado para apagar todo"><i></i><span>Apagón</span></button></div></footer>
<script>
let TOKEN="__TOKEN__";const REM=__REMOTA__,$=q=>document.querySelector(q),$$=q=>[...document.querySelectorAll(q)];
const ZONAS=[["Todo",/\btodo|\ball\b/i],["Infierno",/infierno/i],["Purgatorio",/purga|royal|absolut/i],["Cielo",/cielo|ni[nñ]os/i],["Paraíso",/para[ií]so/i],["Inframundo",/inframundo/i],["Tierra",/tierra/i],["Cabina DJ",/cabina|\bdj\b/i],["Escaleras",/escalera/i],["Humo y láser",/humo|l[aá]ser|haze|smoke/i]];
const COL=[[/fern green/i,"#4f9a3d"],[/white|blanco|open/i,"#ffffff"],[/\bred\b|rojo/i,"#f01818"],[/green|verde/i,"#1fc93a"],[/blue|azul/i,"#1f46ff"],[/cyan|cian/i,"#19dcf0"],[/magenta/i,"#f01fd0"],[/yellow|amarillo/i,"#ffe11f"],[/\blav/i,"#b79bff"],[/orange|naranja/i,"#ff8a14"],[/[aá]mbar|amber/i,"#ffb01f"],[/\buv\b/i,"#5a18d6"],[/pink|rosad/i,"#ff7ab8"],[/\bcto\b/i,"#ffc98a"],[/\bctb\b/i,"#bcdcff"],[/maroon/i,"#7d1024"]];
const EFS=[["respirar","Respirar","Todas suben y bajan juntas"],["ola","Ola","La luz pasa de una a otra, suave"],["recorrido","Recorrido","Prende una luz a la vez"],["vaiven","Ida y vuelta","Recorre y se devuelve"],["golpe","Golpe","Destello al ritmo que se apaga"],["chispas","Chispas","Una luz al azar en cada tiempo"],["strobe","Strobe","Destellos rápidos, todas juntas"],["color","Cambio de color","Todas cambian juntas"],["cruzado","Color cruzado","Cada luz con un color distinto"],["relevo","Relevo","El color nuevo entra luz por luz"]],EFM=[["mov","Mover juntas","Todas van a la misma posición"],["movcruz","Cruzar","Cada cabeza va a una posición distinta"]],MOVS=["mov","movcruz"],EFC=[["abanico","Abanico","Se abren y se cierran"],["tijeras","Tijeras","Se cruzan de lado a lado"],["barrido","Barrido","Todas barren juntas"],["olacab","Ola","Suben y bajan en ola"],["locura","Locura","Cambian de figura en cada paso"],["zoomritmo","Zoom al ritmo","Haz fino y abierto al ritmo"]],CABS=[...EFC.map(x=>x[0]),"eje"];
const NEF=Object.fromEntries([...EFS,...EFM,...EFC.map(x=>[x[0],"Cabezas: "+x[1]]),["pasos","Patrón rítmico"],["olazonas","Ola entre pisos"]].map(e=>[e[0],e[1]])),ESC=["color","cruzado","relevo"],TP={p2:"Posición",p3:"Gobo",p4:"Color",p5:"Beam",ef:"Efecto del show"};
let C={grupos:[],macros:[],presets:[],ejecutores:[],favoritos:[],looks:[],efectos:[],lugar:"",posiciones:{},midi:{}},E={estado:"desconectado"},S={base:[],efectos:[],bpm:120,pos:0,look:""},sel=new Set(),tab="p4",ult=0,vex={},edl=false,verSN=false;
const aj={tiempos:1,min:0,max:100,colores:[],movs:[],mt:8};
function el(t,p={},...h){const e=document.createElement(t);for(const k in p){if(k.startsWith("on"))e[k]=p[k];else if(k==="style")e.style.cssText=p[k];else if(p[k]!=null)e.setAttribute(k,p[k])}e.append(...h);return e}
async function api(r,d){let x;try{x=await fetch("/api/"+r,{method:"POST",headers:{"X-Luces":TOKEN,"Content-Type":"application/json"},body:JSON.stringify(d||{})})}catch(e){throw Error("El programa se cerró. Vuelve a abrir la app.")}const j=await x.json();if(!x.ok)throw Error((j.error||"Error").replace(/^Dato no válido: /,"No se pudo: "));if(j.escena)escena(j.escena);return j}
let avT;function aviso(t,info){const a=$("#aviso");a.textContent=t||"";a.className=t?"ver"+(info?" info":""):"";clearTimeout(avT);if(t)avT=setTimeout(()=>a.className="",6000)}
let cadena=Promise.resolve();const orden=(r,d)=>cadena=cadena.then(()=>api(r,d).then(()=>true,e=>(aviso(e.message),false)));
const manda=c=>orden("cmd",{cmd:c});
/* botones de mantener: el programa se encarga de que el Off siempre salga */
let hold=null;function suelta(){if(!hold)return;const h=hold;hold=null;h.b.classList.remove("on");orden("boton",{ejec:h.id,abajo:false})}
["pointerup","pointercancel","keyup"].forEach(e=>addEventListener(e,suelta,true));addEventListener("blur",suelta);document.addEventListener("visibilitychange",()=>document.hidden&&suelta());
function aprieta(b,id){if(hold||E.estado!=="conectado")return;hold={b,id};b.classList.add("on");orden("boton",{ejec:id,abajo:true})}
const cola={};function suave(k,r,d){const q=cola[k]||(cola[k]={});q.p=[r,d];if(q.b)return;q.b=true;(async()=>{while(q.p){const[r,d]=q.p;q.p=null;await orden(r,d);await new Promise(r=>setTimeout(r,50))}q.b=false})()}
function fader(d,vert,nombre,cb,puede=()=>true){const b=el("div"),s=el("span");d.replaceChildren(b,s);let v=null;
 d.tabIndex=0;d.setAttribute("role","slider");d.setAttribute("aria-label",nombre);d.setAttribute("aria-valuemin",0);d.setAttribute("aria-valuemax",100);
 const pinta=x=>{v=x;s.replaceChildren(el("em",{},x==null?"—":x));b.style[vert?"height":"width"]=(x||0)+"%";x==null?d.removeAttribute("aria-valuenow"):d.setAttribute("aria-valuenow",x)};
 const pon=x=>{x=Math.max(0,Math.min(100,Math.round(x)));if(x===v)return;pinta(x);cb(x)};
 const mov=e=>{const r=d.getBoundingClientRect();pon(vert?(r.bottom-e.clientY)/r.height*100:(e.clientX-r.left)/r.width*100)};
 d.onpointerdown=e=>{if(e.button||!puede())return;d.setPointerCapture(e.pointerId);mov(e)};
 d.onpointermove=e=>{if(!d.hasPointerCapture(e.pointerId))return;if(!e.buttons)return d.releasePointerCapture(e.pointerId);mov(e)};
 d.onkeydown=e=>{if(E.estado!=="conectado"||v==null)return;const p={ArrowUp:1,ArrowRight:1,ArrowDown:-1,ArrowLeft:-1,PageUp:10,PageDown:-10}[e.key];if(p){e.preventDefault();if(puede())pon(v+p)}};
 pinta(null);return{pinta,get v(){return v}}}
/* grand master y apagón */
const GMC=x=>({cmd:'SpecialMaster "grandmaster"."grand" At '+x});let negro=false,antes=100;
const CAND='<svg viewBox="0 0 24 24"><rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0',ABRE=CAND.replace("0 0 1 8 0","0 0 1 7.500-2");
let gmLibre=false,gmT;function seguro(ab){gmLibre=ab;clearTimeout(gmT);if(ab)gmT=setTimeout(()=>seguro(false),10000);$("#gm").classList.toggle("cerrado",!ab);const b=$("#seguro");b.setAttribute("aria-pressed",ab);b.setAttribute("aria-label",ab?"Poner seguro al Grand Master":"Quitar seguro al Grand Master");b.innerHTML=(ab?ABRE:CAND)+(ab?'"/></svg>':'v3"/></svg>');b.style.color=ab?"var(--v)":""}
const alerta=()=>$("#alerta").classList.toggle("ver",gm.v===0&&!negro&&E.estado==="conectado");
const gm=fader($("#gm"),false,"Grand Master",x=>{if(negro)finNegro();seguro(true);suave("gm","cmd",GMC(x));alerta()},()=>gmLibre||(aviso("El Grand Master tiene seguro. Toca el candado para moverlo; se cierra solo a los 10 segundos.",true),false));
seguro(false);$("#seguro").onclick=()=>seguro(!gmLibre);$("#subir").onclick=()=>{gm.pinta(100);suave("gm","cmd",GMC(100));alerta()};
function finNegro(){negro=false;$("#negro").classList.remove("act");$("#negro span").textContent="Apagón"}
function ponNegro(){antes=gm.v||100;negro=true;gm.pinta(0);suave("gm","cmd",GMC(0));$("#negro").classList.add("act");$("#negro span").textContent="Volver a "+antes+" %"}
let nt,recien=false;const ng=$("#negro");
function ini(){if(E.estado!=="conectado"||negro||nt)return;ng.classList.add("carga");nt=setTimeout(()=>{nt=null;ng.classList.remove("carga");recien=true;ponNegro()},600)}
function can(){clearTimeout(nt);nt=null;ng.classList.remove("carga")}
ng.onpointerdown=()=>{recien=false;ini()};ng.onpointerup=ng.onpointerleave=ng.onpointercancel=can;
ng.onkeydown=e=>{if(e.repeat)return e.preventDefault();if(e.key===" "||e.key==="Enter"){recien=false;ini()}};ng.onkeyup=can;
ng.onclick=()=>{if(recien){recien=false;return}if(negro){gm.pinta(antes);suave("gm","cmd",GMC(antes));finNegro();alerta()}};
/* color */
const colorDe=nom=>{const c=COL.map(x=>[nom.search(x[0]),x[1]]).filter(x=>x[0]>=0).sort((a,b)=>a[0]-b[0]);if(/fern green/i.test(nom))c.length=1;return c.slice(0,2).map(x=>x[1])};
const fondo=c=>c.length>1?`linear-gradient(90deg,${c[0]} 50%,${c[1]} 50%)`:c[0];
const preset=(t,n)=>C.presets.find(p=>p.tipo===t&&p.n===n),cssP=n=>{const p=preset("4",n);return p&&colorDe(p.nombre)[0]||"#8a8590"},nomG=n=>n<0?(LAMP[-n]?(LAMP[-n].nombre||LAMP[-n].tipo+" "+-n)+" · "+LAMP[-n].zona:"Luz "+-n):(C.grupos.find(g=>g.n===n)||{nombre:"Grupo "+n}).nombre;
const sinNombre=p=>/^(position|gobo|color|beam)\s+\d+\.\d+$/i.test(p.nombre);
/* mismas fórmulas que el motor */
const lim=()=>{try{return!!C.limitar}catch(e){return false}};
function ciclo(e,b,v=(S&&S.vel)||1){let t=e.tiempos/v;if(lim()){if(v>1)while(t<e.tiempos&&t*60/b<.15)t*=2;if(e.tipo==="golpe"||e.tipo==="respirar"||e.tipo==="strobe")while(t*60/b<.34)t*=2}return t}
const golpes=p=>{const g=p.map((x,i)=>x&&!p[(i+15)%16]?i:-1).filter(i=>i>=0);return g.length?g:p.some(Boolean)?[0]:[]};
function reparto(e,n,b){const g=golpes(e.pasos).length;let t={juntas:1,alterna:2,una:n}[e.modo]||1;while(lim()&&g>1&&g/t>720/b)t++;return t}
function valores(e,n,pos,bpm){if(e.tipo==="pasos"){const g=golpes(e.pasos),q=Math.floor(pos*4+1e-6),i=((q%16)+16)%16,v=Math.floor(q/16);if(!e.pasos[i])return Array(n).fill(e.min);const t=reparto(e,n,bpm),j=(((v*g.length+g.filter(x=>x<=i).length-1)%t)+t)%t;return[...Array(n).keys()].map(x=>x%t===j?e.max:e.min)}const f=pos/ciclo(e,bpm),p=Math.floor(f),t=e.tipo,mod=(a,b)=>((a%b)+b)%b,A=[...Array(n).keys()];
 if(ESC.includes(t)||MOVS.includes(t)){const c=e.colores,m=c.length;return A.map(i=>c[mod(t==="color"||t==="mov"?p:t==="cruzado"||t==="movcruz"?p+i:Math.floor((p+n-1-i)/n),m)])}
 if(t==="olazonas"){const bl=e.bloques&&e.bloques.length?e.bloques:[e.grupos],j=mod(p,bl.length),ix=new Map(),cola=Math.round(e.min+(e.max-e.min)*.3);bl.forEach((b,i)=>b.forEach(g=>ix.set(g,i)));return e.grupos.map(g=>ix.get(g)===j?e.max:bl.length>2&&ix.get(g)===mod(j-1,bl.length)?cola:e.min)}
 let k;if(t==="strobe")k=A.map(()=>f-p<.4?1:0);else if(t==="respirar"||t==="ola")k=A.map(i=>.5-.5*Math.cos(2*Math.PI*(f-(t==="ola"?i/n:0))));else if(t==="golpe")k=A.map(()=>Math.max(0,1-(f-p)*1.6));
 else{let j;if(t==="recorrido")j=mod(p,n);else if(t==="vaiven"){const m=Math.max(1,2*n-2);j=mod(p,m);if(j>=n)j=m-j}else j=(mod(p,9973)*7919+13)%10007%n;k=A.map(i=>i===j?1:0)}
 return k.map(x=>e.min+(e.max-e.min)*x)}
/* escena que llega del motor */
let firma="",tS=performance.now();const pos=()=>S.pos+(performance.now()-tS)/60000*S.bpm;
function escena(x){S=x;tS=performance.now();if(probada!=null&&x.prueba!==probada&&tS-probT>2500){probada=null;pHerr()}const f=JSON.stringify([x.base,x.efectos,x.look,!!x.auto,!!x.mom]);if(document.activeElement!==$("#bpm"))$("#bpm").value=Math.round(x.bpm);$("#vel").textContent=VTXT(x.vel||1);$("#vmas").disabled=(x.vel||1)>=16;$("#vmenos").disabled=(x.vel||1)<=.25;if(f!==firma){firma=f;pAire();pPanel();pLooks();pRitmo();pPads();pOtros();pPer();if($("#momentos").classList.contains("ver"))pMomentos();sincDim();estados()}else $("#batras").disabled=!x.atras||E.estado!=="conectado"}
const suyo=(g,a)=>{const b=S.base.find(x=>x[0]===g&&x[1]===a);return b&&b[2]};
function sincDim(){if(cola.dim&&cola.dim.b)return;const v=[...sel].map(g=>suyo(g,"dim"));dim.pinta(v.length&&v.every(x=>x===v[0])&&v[0]!=null?v[0]:null)}
/* lugar: "Piso / Zona: tipo 1-4, 7=Nombre; otro 10" */
let LUG=[],LAMP={};
function leeLugar(t){const Z=[],M={},mal=[];t.split("\n").forEach((ln,i)=>{if(!ln.trim())return;const m=ln.match(/^\s*(?:([^/:]+)\/)?([^:]+):(.+)$/);if(!m)return mal.push(i+1);const z={piso:(m[1]||"").trim(),nombre:m[2].trim(),tipos:[]};
  m[3].split(";").forEach(p=>{if(!p.trim())return;const q=p.trim().match(/^([^\d]+?)\s+(\d.*)$/);if(!q)return mal.push(i+1);const ids=[];q[2].split(",").forEach(x=>{const a=x.trim().match(/^(\d+)(?:\s*-\s*(\d+)|=(.+))?$/);if(!a||a[2]&&(+a[2]<+a[1]||a[2]-a[1]>200))return mal.push(i+1);for(let n=+a[1];n<=+(a[2]||a[1]);n++){if(M[n]){mal.push(i+1);continue}M[n]={zona:z.nombre,tipo:q[1].trim(),nombre:a[3]&&a[3].trim()};ids.push(n)}});if(ids.length)z.tipos.push({tipo:q[1].trim(),ids})});if(z.tipos.length)Z.push(z)});return{Z,M,mal:[...new Set(mal)]}}
const idsZ=(z,f=()=>true)=>z.tipos.filter(t=>f(t.tipo)).flatMap(t=>t.ids.map(n=>-n)),NOLUZ=/l[aá]ser|video|humo|resolume/i;
const esLaser=g=>g<0?!!LAMP[-g]&&/l[aá]ser/i.test(LAMP[-g].tipo):/l[aá]ser/i.test(nomG(g));
let laserT=-1e9;function okLaser(gs){if(!gs.some(esLaser)||performance.now()-laserT<30000)return true;if(!confirm("Vas a prender un láser.\n\n¿No hay nadie en su recorrido?"))return false;laserT=performance.now();return true}
const okNombre=n=>!/l[aá]ser/i.test(n)||okLaserN();function okLaserN(){if(performance.now()-laserT<30000)return true;if(!confirm("Vas a prender un láser.\n\n¿No hay nadie en su recorrido?"))return false;laserT=performance.now();return true}
const lookLaser=l=>l.base.some(([g,a,v])=>a==="dim"&&v>0&&esLaser(g))||l.efectos.some(e=>!ESC.includes(e.tipo)&&!MOVS.includes(e.tipo)&&e.max>0&&e.grupos.some(esLaser));
function nombres(gs){const k={};gs.forEach(g=>{const n=g<0&&LAMP[-g]?LAMP[-g].tipo+" "+LAMP[-g].zona:nomG(g);k[n]=(k[n]||0)+1});return Object.entries(k).map(([n,c])=>c>1?n+" ×"+c:n).join(", ")}
/* mapa */
let vista="mapa",moviendo=false;
function pVistas(){const hay=LUG.length>0;if(!hay)vista="grupos";$("#vistas").style.display=hay?"":"none";$("#vistas").replaceChildren(...[["mapa","Mapa"],["grupos","Grupos del show"]].map(([k,n])=>el("button",{"aria-selected":vista===k,onclick:()=>{vista=k;sel.clear();pGrupos();pPanel()}},n)));$("#mapa").style.display=vista==="mapa"?"":"none";$("#grupos").style.display=vista==="grupos"?"":"none"}
function alterna(ids){const t=ids.every(n=>sel.has(n));ids.forEach(n=>t?sel.delete(n):sel.add(n));marcaSel();cambioSel()}
let PLANOS={},IMG={};
async function leePlanos(aviso_){try{const h={headers:{"X-Luces":TOKEN}},x=await fetch("/api/planos",h);if(!x.ok)return;const P=(await x.json()).planos;Object.values(IMG).forEach(u=>URL.revokeObjectURL(u.src));IMG={};
  for(const n in P){const b=await(await fetch("/api/plano/"+encodeURIComponent(n),h)).blob(),i=new Image;i.src=URL.createObjectURL(b);try{await i.decode();IMG[n]={src:i.src,r:i.naturalHeight/i.naturalWidth}}catch(e){delete P[n]}}PLANOS=P;if(vista==="mapa")pMapa();else calculaPos();pMini();pRap();pRitmo();if(tab==="fx")pPanel();estados();const n=Object.keys(P);$("#pmsg").textContent=n.length?"Planos: "+n.join(", ")+".":aviso_?"No encontré imágenes en la carpeta.":""}catch(e){}}
$("#pcarp").onclick=()=>api("carpeta").catch(e=>aviso(e.message));$("#pleer").onclick=()=>leePlanos(true);
$("#amplia").onclick=()=>{const g=$(".crear").classList.toggle("grande");$("#amplia").textContent=g?"Reducir":"Ampliar"};
const planoDe=z=>Object.keys(PLANOS).find(p=>PLANOS[p][z.nombre])||(PLANOS[z.nombre]&&z.nombre)||(PLANOS[z.piso]&&z.piso)||"";
/* acomodar luces: se arrastran, se alinean solas y quedan guardadas al soltarlas */
let yaGrande=false,piso="",pasos=[],probada=null;const halos=new Map(),R1=x=>Math.round(x*100)/100,tope=x=>Math.max(1.5,Math.min(98.5,x));
const claseL=t=>/atomic|strike|strobe/i.test(t)?" q":/barra/i.test(t)?" b":/video/i.test(t)?" v":/l[aá]ser/i.test(t)?" l":"";
function marcaSel(){$$(".foco").forEach(b=>b.setAttribute("aria-pressed",sel.has(+b.dataset.n)));$$(".zp").forEach(z=>z.classList.toggle("si",z._ids.length>0&&z._ids.every(n=>sel.has(n))))}
function ponSel(ids){sel.clear();ids.forEach(n=>sel.add(n));marcaSel();cambioSel()}
const copiaPos=()=>JSON.stringify(C.posiciones||{});
function apunta(antes){if(antes===copiaPos())return;pasos.push(antes);if(pasos.length>60)pasos.shift();pHerr();api("config",{posiciones:C.posiciones}).catch(e=>aviso("No se guardó la posición. "+e.message))}
const lee=b=>[parseFloat(b.style.left),parseFloat(b.style.top)];
function pon(b,x,y){x=R1(tope(x));y=R1(tope(y));b.style.left=x+"%";b.style.top=y+"%";const h=halos.get(+b.dataset.n);if(h){h.style.left=x+"%";h.style.top=y+"%"}(C.posiciones=C.posiciones||{})[b._k]=[x,y]}
const blancoP=()=>{const B=coloresP().filter(p=>colorDe(p.nombre)[0]==="#ffffff"&&!/warm|c[aá]lid|medium|cold|fr[ií]o|frost|diffus|\d{4}/i.test(p.nombre)),p=B.find(p=>/^\W*(white|blanco)\W*$/i.test(p.nombre))||B[0];return p&&p.n};
let probT=0;function prueba(n){if(C.probar===false||E.estado!=="conectado"||n>=0||NOLUZ.test(LAMP[-n].tipo)){finPrueba();return}if(probada===n)return;probada=n;probT=performance.now();orden("probar",{n:-n,color:blancoP()}).then(ok=>{if(!ok&&probada===n)probada=null;pHerr()})}
function finPrueba(){if(probada==null)return;probada=null;orden("probar",{});pHerr()};
function foco(t,n,p,pl,guardaK,H){const luz=el("i"),cl=claseL(t.tipo);luces.set(-n,luz);
 if(H){const h=el("div",{class:"halo"+(cl||(/beam/i.test(t.tipo)?" h":"")),style:`left:${p[0]}%;top:${p[1]}%`});halos.set(-n,h);H.append(h)}
 const b=el("button",{class:"foco"+cl,"data-n":-n,title:nomG(-n),"aria-label":nomG(-n),"aria-pressed":sel.has(-n),style:`left:${p[0]}%;top:${p[1]}%`},luz,el("span",{},LAMP[n].nombre||n));b._k=guardaK;let a=null;
 b.onclick=()=>{if(!moviendo)alterna([-n])};
 b.onpointerdown=e=>{if(!moviendo||e.button)return;b.setPointerCapture(e.pointerId);const mas=e.shiftKey||e.metaKey,ya=sel.has(-n);if(!ya)ponSel(mas?[...sel,-n]:[-n]);
  const bs=[...pl.querySelectorAll(".foco")],m=bs.filter(x=>sel.has(+x.dataset.n));a={x:e.clientX,y:e.clientY,antes:copiaPos(),m:m.map(x=>[x,...lee(x)]),o:bs.filter(x=>!m.includes(x)).map(lee),yo:lee(b),mas,ya,movio:false,era:probada===-n};prueba(-n)};
 b.onpointermove=e=>{if(!a||!b.hasPointerCapture(e.pointerId))return;const r=pl.getBoundingClientRect();let dx=(e.clientX-a.x)/r.width*100,dy=(e.clientY-a.y)/r.height*100;if(!a.movio&&Math.hypot(e.clientX-a.x,e.clientY-a.y)<4)return;a.movio=true;
  let gx=null,gy=null;if(!e.altKey){const ix=7/r.width*100,iy=7/r.height*100;let mx=ix,my=iy;a.o.forEach(([x,y])=>{const u=Math.abs(a.yo[0]+dx-x),v=Math.abs(a.yo[1]+dy-y);if(u<mx){mx=u;gx=x}if(v<my){my=v;gy=y}});if(gx!=null)dx=gx-a.yo[0];if(gy!=null)dy=gy-a.yo[1]}
  const xs=a.m.map(q=>q[1]),ys=a.m.map(q=>q[2]);dx=Math.max(1.5-Math.min(...xs),Math.min(98.5-Math.max(...xs),dx));dy=Math.max(1.5-Math.min(...ys),Math.min(98.5-Math.max(...ys),dy));a.m.forEach(([q,x,y])=>pon(q,x+dx,y+dy));guia(pl,gx,gy)};
 const fin=e=>{if(!a)return;const q=a;a=null;guia(pl);if(e.type==="pointercancel"){C.posiciones=JSON.parse(q.antes);return pMapa()}if(q.movio)return apunta(q.antes);if(q.era&&!q.mas)return finPrueba();if(q.ya)ponSel(q.mas?[...sel].filter(x=>x!==-n):[-n])};b.onpointerup=b.onpointercancel=fin;
 b.onkeydown=e=>{const d={ArrowLeft:[-1,0],ArrowRight:[1,0],ArrowUp:[0,-1],ArrowDown:[0,1]}[e.key];if(!moviendo||!d)return;e.preventDefault();if(!sel.has(-n))ponSel([-n]);const antes=copiaPos(),k=e.shiftKey?2:.4;[...pl.querySelectorAll(".foco")].filter(x=>sel.has(+x.dataset.n)).forEach(x=>{const q=lee(x);pon(x,q[0]+d[0]*k,q[1]+d[1]*k)});apunta(antes)};pl.append(b)}
function guia(pl,x,y){pl.querySelectorAll(".guia").forEach(g=>{const v=g.classList.contains("x")?x:y;g.style.display=v==null?"none":"block";if(v!=null)g.style[g.classList.contains("x")?"left":"top"]=v+"%"})}
/* recuadro de selección sobre el plano; un toque en una zona la elige completa */
function lazo(pl){pl.onpointerdown=e=>{if(e.button||e.target.closest(".foco")||e.pointerType!=="mouse"&&!moviendo)return;const r=pl.getBoundingClientRect(),x0=e.clientX,y0=e.clientY,mas=e.shiftKey||e.metaKey,z=e.target.closest(".zp");let L=null;pl.setPointerCapture(e.pointerId);
  pl.onpointermove=m=>{if(!L&&Math.hypot(m.clientX-x0,m.clientY-y0)<5)return;if(!L)pl.append(L=el("div",{class:"lazo"}));const a=Math.min(x0,m.clientX)-r.left,b=Math.min(y0,m.clientY)-r.top;Object.assign(L.style,{left:a+"px",top:b+"px",width:Math.abs(m.clientX-x0)+"px",height:Math.abs(m.clientY-y0)+"px"})};
  pl.onpointerup=pl.onpointercancel=u=>{pl.onpointermove=pl.onpointerup=pl.onpointercancel=null;if(L){const q=L.getBoundingClientRect();L.remove();if(u.type==="pointerup"){const d=[...pl.querySelectorAll(".foco")].filter(b=>{const f=b.getBoundingClientRect(),x=f.left+f.width/2,y=f.top+f.height/2;return x>=q.left&&x<=q.right&&y>=q.top&&y<=q.bottom}).map(b=>+b.dataset.n).filter(n=>moviendo||!esLaser(n));ponSel(mas?[...sel,...d]:d)}}
   else if(u.type==="pointerup"){if(moviendo){ponSel([]);finPrueba()}else if(z)alterna(z._ids)}}}}
function enPlano(){const pl=$("#mapa .cp");return pl?[...pl.querySelectorAll(".foco")].filter(b=>sel.has(+b.dataset.n)):[]}
function ordena(reparte){const b=enPlano(),r=$("#mapa .cp")&&$("#mapa .cp").getBoundingClientRect();if(b.length<(reparte?3:2))return aviso(reparte?"Elige tres luces o más para repartirlas.":"Elige dos luces o más para ponerlas en fila.",true);const antes=copiaPos(),P=b.map(x=>[x,...lee(x)]),an=k=>Math.max(...P.map(q=>q[k]))-Math.min(...P.map(q=>q[k])),hor=an(1)*r.width>=an(2)*r.height;
 if(reparte){const k=hor?1:2;P.sort((x,y)=>x[k]-y[k]);const a=P[0][k],d=(P[P.length-1][k]-a)/(P.length-1);P.forEach((q,i)=>pon(q[0],hor?a+d*i:q[1],hor?q[2]:a+d*i))}
 else{const k=hor?2:1,m=P.reduce((t,q)=>t+q[k],0)/P.length;P.forEach(q=>pon(q[0],hor?q[1]:m,hor?m:q[2]))}apunta(antes)}
const ICO={desh:"M8 5L4 9l4 4M4 9h10a5 5 0 0 1 0 10h-4",fila:"M3 12h18M6 9v6M12 9v6M18 9v6",rep:"M4 5v14M20 5v14M9 12h6M9 12l1.500-1.500M9 12l1.500 1.500M15 12l-1.500-1.500M15 12l-1.500 1.500",foco:"M9 18h6M10 21h4M8 14a6 6 0 1 1 8 0c-.7.7-1 1.300-1 2H9c0-.7-.3-1.300-1-2z",cero:"M4 12a8 8 0 1 0 2.500-5.800M4 4v4h4"};
function acomoda(si){moviendo=si;finPrueba();const c=$(".crear");if(si){yaGrande=c.classList.contains("grande");if(piso==="*"||!planos().includes(piso))piso=planos()[0]||""}c.classList.toggle("grande",si||yaGrande);$("#amplia").textContent=si||yaGrande?"Reducir":"Ampliar";pMapa();cambioSel(true);if($("#crear").classList.contains("ver")){modoUI=si?"prog":"show";ultimo[modoUI]="crear";pSub("crear")}}
$("#acomoda").onclick=()=>acomoda(true);$("#listo").onclick=()=>acomoda(false);
function herramientas(){const b=(id,ico,n,t,f)=>{const x=el("button",{id,title:t,onclick:f});x.innerHTML=`<svg viewBox="0 0 24 24"><path d="${ICO[ico]}"/></svg>`;x.append(n);return x},pr=b("hprueba","foco","Prender al tocar","Al tocar una luz en el plano, la de verdad se prende en blanco hasta que toques otra o un espacio vacío. No aplica a láser ni video",()=>{C.probar=C.probar===false;finPrueba();api("config",{probar:C.probar}).catch(e=>aviso(e.message));pHerr()});
 return el("div",{class:"herr",role:"toolbar","aria-label":"Herramientas para acomodar"},b("desh","desh","Deshacer","Deshacer el último movimiento",()=>{if(!pasos.length)return;C.posiciones=JSON.parse(pasos.pop());api("config",{posiciones:C.posiciones}).catch(e=>aviso(e.message));pMapa()}),el("hr"),
  b("hfila","fila","Poner en fila","Alinea las luces elegidas",()=>ordena(false)),b("hrep","rep","Repartir igual","Deja el mismo espacio entre las luces elegidas",()=>ordena(true)),el("hr"),pr,el("hr"),
  b("hcero","cero","Empezar de cero","Devuelve este plano a como salió. Se puede deshacer",()=>{const a=copiaPos();$$("#mapa .cp .foco").forEach(b=>{if(C.posiciones)delete C.posiciones[b._k]});apunta(a);pMapa()}))}
function pHerr(){const E_=$(".crear");E_.classList.toggle("edita",moviendo);$("#acomoda").style.display=vista==="mapa"&&LUG.length?"":"none";if(!moviendo)return;const n=enPlano().length;$("#seltxt").textContent="Acomodar luces";
 $("#pista").textContent=probada!=null?nomG(probada)+" prendida en blanco. Tócala otra vez, o un espacio vacío, para apagarla.":E.demo?"Estás en demo: lo que muevas aquí no se guarda al salir.":n>1?n+" luces elegidas. Arrastra una y se mueven todas.":"Arrastra cada luz a su sitio; se guarda sola. Para mover varias, enciérralas con el mouse."+(E.estado==="conectado"?"":" Conecta la consola para que se prendan al tocarlas.");
 if(!$("#desh"))return;$("#desh").disabled=!pasos.length;$("#hfila").disabled=n<2;$("#hrep").disabled=n<3;$("#hprueba").setAttribute("aria-pressed",C.probar!==false);$("#hprueba").disabled=E.estado!=="conectado"}
const planos=()=>[...new Set(LUG.map(planoDe).filter(Boolean))];
const cabZ=z=>el("div",{class:"fila"},el("button",{class:"nz",title:"Elegir toda la zona, sin láser ni video",onclick:()=>alterna(idsZ(z,t=>!NOLUZ.test(t)).length?idsZ(z,t=>!NOLUZ.test(t)):idsZ(z))},z.nombre),...z.tipos.map(t=>el("button",{class:"chi",onclick:()=>alterna(t.ids.map(n=>-n))},t.ids.length+" "+t.tipo)));
function filasZ(z,por){const F=[];z.tipos.forEach(t=>{const m=por||(/video/i.test(t.tipo)?3:/barra/i.test(t.tipo)?5:7);for(let i=0;i<t.ids.length;i+=m)F.push([t,t.ids.slice(i,i+m)])});return F}
function pMapa(){const M=$("#mapa"),PL=planos(),sueltas=LUG.filter(z=>!planoDe(z));calculaPos();M.replaceChildren();luces.clear();halos.clear();if(!LUG.length)return;
 if(PL.length){if(piso!=="*"&&piso!=="-"&&!PL.includes(piso)||piso==="-"&&!sueltas.length)piso=PL[0];const idsDe=p=>LUG.filter(z=>p==="-"?!planoDe(z):planoDe(z)===p).flatMap(z=>idsZ(z));
  const pz=p=>{const c={};LUG.filter(z=>planoDe(z)===p).forEach(z=>c[z.piso||p]=(c[z.piso||p]||0)+1);return(Object.entries(c).sort((a,b)=>b[1]-a[1])[0]||[p])[0]},cu={};PL.forEach(p=>cu[pz(p)]=(cu[pz(p)]||0)+1);let an="";
  M.append(el("div",{class:"pisos"},...[...PL.map(p=>[p,p]),...(sueltas.length?[["-",sueltas.length===1?sueltas[0].nombre:"Sin plano"]]:[]),["*","Todo"]].flatMap(([k,n])=>{const g=PL.includes(k)?pz(k):"",lab=g&&cu[g]>1&&g!==an?[el("span",{class:"gp"},g)]:[];an=g;const b=el("button",{"aria-pressed":piso===k,onclick:()=>{piso=k;if(k==="*"&&moviendo)return acomoda(false);pMapa()}},el("i"),n);b._ids=k==="*"?[]:idsDe(k);return[...lab,b]})))}else piso="";
 M.classList.toggle("mueve",moviendo);M.classList.toggle("uno",piso!=="*");if(moviendo)M.append(herramientas());const D=piso==="*"?el("div",{class:"todos"}):M;if(D!==M)M.append(D);
 (piso==="*"?PL:PL.filter(p=>p===piso)).forEach(pn=>{const Z=LUG.filter(x=>planoDe(x)===pn),H=el("div",{class:"halos"}),pl=el("div",{class:"plano cp",style:`--r:${IMG[pn].r};aspect-ratio:1/${IMG[pn].r}`},el("img",{src:IMG[pn].src,alt:"Plano de "+pn,draggable:"false"}));
  Z.forEach(x=>{const A=PLANOS[pn][x.nombre];if(!A)return;const d=el("div",{class:"zp"+(A[1]<.05?" ab":"")+(A[0]>.6?" der":""),title:"Elegir toda la zona, sin láser",style:`left:${A[0]*100}%;top:${A[1]*100}%;width:${A[2]*100}%;height:${A[3]*100}%`},el("b",{},x.nombre));d._ids=idsZ(x,t=>!NOLUZ.test(t));pl.append(d)});
  pl.append(H,el("div",{class:"guia x"}),el("div",{class:"guia y"}));
  Z.forEach((x,k)=>{const A=PLANOS[pn][x.nombre]||[.08,(k+.1)/Z.length,.84,.8/Z.length],F=filasZ(x,Math.max(1,Math.round(A[2]*12)));F.forEach(([t,ids],f)=>ids.forEach((n,i)=>foco(t,n,posDe(n),pl,"p"+n,H)))});lazo(pl);
  const sa=el("div",{class:"sala"},...(piso==="*"?[el("button",{class:"nz",onclick:()=>{piso=pn;pMapa()}},pn)]:[]),pl,...(piso==="*"?[]:Z.map(cabZ)));D.append(piso!=="*"&&!moviendo&&PL.length>1?el("div",{class:"salaf"},sa,el("div",{class:"otros",id:"otros"})):sa)});
 if(!PL.length||piso==="-")sueltas.forEach(z=>{const F=filasZ(z),pl=el("div",{class:"plano",style:"height:"+(F.length*44+6)+"px"});F.forEach(([t,ids],f)=>ids.forEach((n,i)=>foco(t,n,posDe(n),pl,n)));M.append(el("div",{class:"sala"},cabZ(z),pl))});
 marcaSel();pHerr();pOtros();setTimeout(pPads);estados()}
/* dónde está cada luz: lo usan el mapa, la vista previa y los efectos que recorren */
let POSI={};const ORD=[["lr","De izquierda a derecha"],["rl","De derecha a izquierda"],["tb","De arriba a abajo del plano"],["bt","De abajo a arriba del plano"],["cen","Del centro hacia afuera"],["id","Por número de luz"]];
function calculaPos(){POSI={};planos().forEach(pn=>{const Z=LUG.filter(x=>planoDe(x)===pn);Z.forEach((x,k)=>{const A=PLANOS[pn][x.nombre]||[.08,(k+.1)/Z.length,.84,.8/Z.length],F=filasZ(x,Math.max(1,Math.round(A[2]*12)));F.forEach(([t,ids],f)=>ids.forEach((n,i)=>{POSI[n]={p:pn,k:"p"+n,x:(A[0]+A[2]*(i+.5)/ids.length)*100,y:(A[1]+A[3]*(f+.5)/F.length)*100}}))})});
 LUG.filter(z=>!planoDe(z)).forEach(z=>{const F=filasZ(z);F.forEach(([t,ids],f)=>ids.forEach((n,i)=>{POSI[n]={p:"",k:n,x:(i+.5)/ids.length*100,y:(f+.5)/F.length*100}}))})}
const posDe=n=>{const q=POSI[n];if(!q)return[50,50];return(C.posiciones||{})[q.k]||[q.x,q.y]};
function ordenaPos(g){const m=PREF.orden;if(m==="id"||!g.every(n=>n<0&&POSI[-n]))return g;const F={};g.forEach(n=>(F[POSI[-n].p]=F[POSI[-n].p]||[]).push([n,...posDe(-n)]));const V=new Map();
 /* cada piso se mide aparte, de 0 a 1: así el efecto avanza en todos los pisos al tiempo */
 Object.values(F).forEach(L=>{const cx=L.reduce((t,q)=>t+q[1],0)/L.length,cy=L.reduce((t,q)=>t+q[2],0)/L.length,v=L.map(([,x,y])=>m==="lr"?x:m==="rl"?-x:m==="tb"?y:m==="bt"?-y:Math.hypot(x-cx,y-cy)),a=Math.min(...v),d=Math.max(...v)-a||1;L.forEach((q,k)=>V.set(q[0],(v[k]-a)/d))});
 return g.map((n,k)=>[n,V.get(n),k]).sort((a,b)=>a[1]-b[1]||a[2]-b[2]).map(x=>x[0])}
/* 1. luces */
const luces=new Map();
function pGrupos(){const c=$("#grupos");c.replaceChildren();luces.clear();pVistas();if(vista==="mapa"){pMapa();return cambioSel(true)}if(!C.grupos.length)c.append(el("p",{class:"nota"},"Aún no hay grupos. Conéctate y usa Ajustes → Traer del show."));
 const z=ZONAS.map(x=>[x[0],[]]);z.push(["Otras",[]]);C.grupos.forEach(g=>{const i=ZONAS.findIndex(x=>x[1].test(g.nombre));z[i<0?z.length-1:i][1].push(g)});
 z.filter(x=>x[1].length).forEach(([n,gs])=>{const r=el("div",{class:"grs"});gs.forEach(g=>{const b=el("b");luces.set(g.n,b);const corto=g.nombre.replace(ZONAS.find(x=>x[0]===n)?.[1]||/$^/,"").trim();
  r.append(el("button",{class:"gr","aria-pressed":sel.has(g.n),"aria-label":g.nombre,title:g.nombre,onclick:e=>{sel.has(g.n)?sel.delete(g.n):sel.add(g.n);e.currentTarget.setAttribute("aria-pressed",sel.has(g.n));cambioSel()}},n==="Todo"||corto.length<2?g.nombre:corto,el("i",{},b)))});
  c.append(el("button",{class:"zn",style:"background:none;padding:0;min-height:0",title:"Elegir toda la zona",onclick:()=>{const t=gs.every(g=>sel.has(g.n));gs.forEach(g=>t?sel.delete(g.n):sel.add(g.n));pGrupos();cambioSel()}},n),r)});cambioSel(true)}
function cambioSel(q){$("#seltxt").textContent=sel.size?(sel.size===1?nomG([...sel][0]):nombres([...sel])):"Elige luces";sincDim();pHerr();pPer();if(!q)pPanel()}
function headsSel(){return[...sel].filter(n=>n>0||(LAMP[-n]&&/wash|beam|spot|m[oó]vil|cabeza/i.test(LAMP[-n].tipo)))}
function pPer(){if(!$("#persel"))return;const h=headsSel(),n=sel.size;$("#persel").textContent=n?n+(n===1?" luz":" luces")+(h.length?h.length<n?" · "+h.length+" se mueven":" · se mueven":""):"Elige luces en el plano";
 const val=(a,d)=>{const v=h.map(g=>suyo(g,a)).filter(x=>x!=null);return v.length?v[0]:d};[["pan",0],["tilt",40],["zoom",(C.cabezas||{}).za??40]].forEach(([a,d])=>{const r=$("#k"+a);if(!r)return;if(document.activeElement!==r){r.value=val(a,d);r.nextSibling.textContent=r.value+"°"}r.disabled=!h.length});$$(".pkb button").forEach(b=>b.disabled=!h.length)}
const G=()=>{const o=[...C.grupos.map(g=>g.n),...LUG.flatMap(z=>idsZ(z))].filter(n=>sel.has(n));if(!o.length)aviso("Primero elige un piso o unas luces.",true);return o.length?o:null};
$("#quitar").onclick=()=>{sel.clear();pGrupos();pPanel()};
const dim=fader($("#dim"),false,"Intensidad",x=>{const g=G();if(!g||x>0&&!okLaser(g))return dim.pinta(null);suave("dim","poner",{grupos:g,attr:"dim",val:x})});
$$("[data-dim]").forEach(b=>b.onclick=()=>{const g=G();if(g&&(b.dataset.dim==="0"||okLaser(g)))orden("poner",{grupos:g,attr:"dim",val:+b.dataset.dim}).then(sincDim)});
/* 2. panel */
const TABS=[["p4","Color"],["fx","Efectos"],["cab","Cabezas"],["p2","Posición"],["p3","Gobo"],["p5","Beam"]];
const mismos=(a,b)=>a.length===b.length&&a.every(x=>b.includes(x)),corre1=t=>S.efectos.find(e=>e.tipo===t&&mismos(e.grupos,[...sel]));
function pPanel(){$("#tabs").replaceChildren(...TABS.map(([k,n])=>el("button",{role:"tab","aria-selected":k===tab,onclick:()=>{tab=k;pPanel()}},n)));const P=$("#panel");
 if(tab==="fx")return pEfectos(P);if(tab==="cab")return pCabSel(P);const t=tab[1],L=C.presets.filter(p=>p.tipo===t),sn=L.filter(sinNombre),ver=verSN?L:L.filter(p=>!sinNombre(p));
 P.replaceChildren(el("div",{class:"pre"},...(L.length?ver.map(p=>{const c=t==="4"?colorDe(p.nombre):[],on=sel.size&&[...sel].every(g=>suyo(g,tab)===p.n);return el("button",{"aria-pressed":!!on,title:p.nombre,onclick:()=>{const g=G();if(g)orden("poner",{grupos:g,attr:tab,val:p.n})}},...(c.length?[el("span",{class:"sw",style:"background:"+fondo(c)})]:[]),p.nombre)}):[el("p",{class:"nota",style:"grid-column:1/-1"},"El show no tiene presets de este tipo.")])));
 if(sn.length)P.append(el("button",{class:"lim chi",style:"margin-top:12px",onclick:()=>{verSN=!verSN;pPanel()}},verSN?"Ocultar los que no tienen nombre":"Mostrar "+sn.length+" sin nombre"))}
const coloresP=()=>C.presets.filter(p=>p.tipo==="4"&&colorDe(p.nombre).length===1&&!/atomic|scroll|fade|change/i.test(p.nombre));
function coloresIni(){const ids=new Set(coloresP().map(p=>p.n));aj.colores=aj.colores.filter(n=>ids.has(n));if(aj.colores.length<2)aj.colores=[/\bred\b|rojo/i,/\bblue\b|azul/i,/magenta/i].map(r=>coloresP().find(p=>r.test(p.nombre))).filter(Boolean).map(p=>p.n)}
const DEMO={colores:[1,2,3]},CDEMO={1:"#c17fed",2:"#ace775",3:"#f4f2f6"};let prev=[];
function vivos(){const g=[...sel],mios=S.efectos.filter(e=>mismos(e.grupos,g));mios.forEach(e=>suave("aj"+e.id,"efecto",{...e,tiempos:aj.tiempos,min:aj.min,max:aj.max,...(MOVS.includes(e.tipo)?{tiempos:aj.mt,colores:aj.movs}:{colores:ESC.includes(e.tipo)?aj.colores:[]}),grupos:ordenaPos(e.grupos)}))}
function elegirPiso(){const util=z=>idsZ(z,t=>!NOLUZ.test(t)),act=z=>util(z).some(n=>sel.has(n)),Z=ZL(),A=Z.filter(act),ts=[...new Set(A.flatMap(z=>z.tipos.map(t=>t.tipo)).filter(t=>!NOLUZ.test(t)))],el1=[...new Set([...sel].filter(n=>n<0&&LAMP[-n]).map(n=>LAMP[-n].tipo))],uno=el1.length===1&&ts.length>1?el1[0]:"",de=z=>{const i=uno?idsZ(z,t=>t===uno):[];return i.length?i:util(z)},
 todos=Z.every(z=>util(z).every(n=>sel.has(n))),ir=ids=>{[...ids].forEach(n=>n>0&&ids.delete(n));vista="mapa";const p=[...ids].map(n=>POSI[-n]&&POSI[-n].p).filter(Boolean);sel.clear();ids.forEach(n=>sel.add(n));if(p.length&&!p.includes(piso))piso=p[p.length-1];pGrupos();pPanel();estados()};
 return el("div",{class:"pefe"},el("b",{},"¿En qué piso?"),pickPiso(act,(zs,pon)=>{const s=new Set(sel);zs.forEach(z=>pon?de(z).forEach(n=>s.add(n)):z.tipos.forEach(t=>t.ids.forEach(n=>s.delete(-n))));if(pon&&zs.length&&planoDe(zs[0]))piso=planoDe(zs[0]);ir(s)},{on:todos,f:()=>ir(new Set(todos?[]:Z.flatMap(util)))}),
  ...(ts.length>1?[el("b",{},"¿Qué luces?"),el("div",{class:"zzs",style:"margin:0"},...["",...ts].map(t=>el("button",{class:"libre","aria-pressed":uno===t,onclick:()=>ir(new Set(A.flatMap(z=>t?idsZ(z,x=>x===t):util(z))))},t?t[0].toUpperCase()+t.slice(1):"Todas")))]:[]))}
function pEfectos(P){prev=[];coloresIni();const act=S.efectos.find(e=>sel.size&&!MOVS.includes(e.tipo)&&mismos(e.grupos,[...sel]));if(act&&act.id!==pEfectos.u){aj.tiempos=act.tiempos;aj.min=act.min;aj.max=act.max;if(act.colores.length)aj.colores=[...act.colores]}pEfectos.u=act&&act.id;
 const tarjeta=([t,n,d])=>{const pv=el("div",{class:"pv"},...[0,1,2,3,4].map(()=>el("i")));prev.push([t,[...pv.children]]);const on=corre1(t);return el("button",{class:"efc","aria-pressed":!!on,onclick:()=>{const g=G();if(!g)return;if(on)return orden("parar",{id:on.id});if(!okLaser(g))return;const de=ESC.includes(t);if(de&&aj.colores.length<2)return aviso("Elige al menos dos colores abajo.",true);if(["ola","recorrido","vaiven","chispas","cruzado","relevo"].includes(t)&&g.length<2)return aviso("«"+n+"» se mueve entre luces: elige dos o más.",true);orden("efecto",{tipo:t,grupos:ordenaPos(g),tiempos:aj.tiempos,min:aj.min,max:aj.max,colores:de?aj.colores:[]})}},pv,n,el("small",{},on?"Corriendo. Toca para parar":d))};
 const rng=(k,n)=>{const d=el("div",{class:"fad h",style:"height:32px"}),f=fader(d,false,n,x=>{aj[k]=x;vivos()});f.pinta(aj[k]);return d};
 P.replaceChildren(...(LUG.length?[elegirPiso()]:[]),el("div",{class:"efs"},...EFS.map(tarjeta)),
  el("div",{class:"aj"},el("span",{},"Dura"),el("div",{class:"seg",role:"group","aria-label":"Tiempos por paso"},...[[.125,"⅛"],[.25,"¼"],[.5,"½"],[1,"1"],[2,"2"],[4,"4"],[8,"8"]].map(([v,n])=>el("button",{"aria-pressed":aj.tiempos===v,"aria-label":n+" tiempos",onclick:()=>{aj.tiempos=v;vivos();pPanel()}},n))),
   ...(LUG.length?[el("span",{},"Recorre"),(()=>{const q=el("select",{"aria-label":"Por dónde recorre",onchange:()=>{pref("orden",q.value);vivos()}},...ORD.map(([v,n])=>el("option",{value:v},n)));q.value=PREF.orden;return q})()]:[]),
   el("span",{},"Baja hasta"),rng("min","Intensidad mínima"),el("span",{},"Sube hasta"),rng("max","Intensidad máxima"),
   el("span",{},"Colores"),el("div",{class:"cols"},...coloresP().map(p=>{const i=aj.colores.indexOf(p.n);return el("button",{title:p.nombre,"aria-label":p.nombre,"aria-pressed":i>=0,style:"background:"+colorDe(p.nombre)[0],onclick:()=>{if(i>=0){if(aj.colores.length<=2)return aviso("Deja al menos dos colores.",true);aj.colores.splice(i,1)}else if(aj.colores.length<12)aj.colores.push(p.n);vivos();pPanel()}},...(i>=0?[el("span",{},i+1)]:[]))}))));
 const MP=C.presets.filter(p=>p.tipo==="2");P.append(el("h3",{style:"margin:22px 0 4px"},"Movimiento de cabezas"));
 if(MP.length<2)P.append(el("p",{class:"nota"},"Hacen falta al menos dos posiciones guardadas en el show (Preset Position)."));else{const hay=new Set(MP.map(p=>p.n));aj.movs=aj.movs.filter(n=>hay.has(n));if(aj.movs.length<2)aj.movs=MP.slice(0,2).map(p=>p.n);
  const cab=()=>{const g=G();if(!g)return null;const c=g.filter(n=>n>0||/wash|beam|spot|m[oó]vil|cabeza/i.test(LAMP[-n].tipo));if(!c.length)aviso("Esas luces no se mueven: elige wash o beam.",true);return c.length?ordenaPos(c):null};
  P.append(el("p",{class:"nota"},"Usa posiciones de tu show, en el orden en que las toques. Prueba primero que ninguna apunte a los ojos del público."),el("div",{class:"pre",style:"margin-bottom:10px"},...MP.map(p=>{const i=aj.movs.indexOf(p.n);return el("button",{"aria-pressed":i>=0,onclick:()=>{if(i>=0){if(aj.movs.length<=2)return aviso("Deja al menos dos posiciones.",true);aj.movs.splice(i,1)}else if(aj.movs.length<12)aj.movs.push(p.n);vivos();pPanel()}},(i>=0?i+1+". ":"")+(sinNombre(p)?"Posición 2."+p.n:p.nombre))})),
   el("div",{class:"aj"},el("span",{},"Cambia cada"),el("div",{class:"seg",role:"group"},...[4,8,16,32].map(v=>el("button",{"aria-pressed":aj.mt===v,onclick:()=>{aj.mt=v;vivos();pPanel()}},v+" t")))),
   el("div",{class:"efs",style:"margin-top:10px"},...EFM.map(([t,n,d])=>{const on=S.efectos.find(e=>e.tipo===t&&e.grupos.some(g=>sel.has(g)));return el("button",{class:"efc","aria-pressed":!!on,onclick:()=>{if(on)return orden("parar",{id:on.id});const g=cab();if(!g)return;if(t==="movcruz"&&g.length<2)return aviso("Elige dos cabezas o más.",true);orden("efecto",{tipo:t,grupos:g,tiempos:aj.mt,colores:aj.movs})}},n,el("small",{},on?"Corriendo. Toca para parar":d))})))}
 if(C.efectos.length)P.append(el("h3",{style:"margin:22px 0 4px"},"Efectos guardados en el show"),el("p",{class:"nota"},"Los mueve la propia consola. Para quitarlos, suelta las luces en Al aire."),el("div",{class:"pre"},...C.efectos.map(f=>el("button",{"aria-pressed":!!(sel.size&&[...sel].every(g=>suyo(g,"ef")===f.n)),onclick:()=>{const g=G();if(g)orden("poner",{grupos:g,attr:"ef",val:f.n})}},f.nombre))))}
/* 3. al aire */
function pAire(){const A=$("#aire"),por={};S.base.forEach(([g,a,v])=>(por[g]=por[g]||[]).push([a,v]));const it=[];
 if(S.mom&&S.mom.tipo)it.push(el("div",{class:"it mo"},el("b",{id:"airemom"},moTxt()),el("small",{},"Momento"),el("button",{class:"chi",onclick:()=>orden("momento",{accion:"parar"})},"Cancelar")));
 S.efectos.forEach(e=>{const nm=e.tipo==="eje"?nomEf(e):NEF[e.tipo],vel=k=>orden("efecto",{...e,tiempos:Math.max(.0625,Math.min(32,e.tiempos*k)),id:e.id});it.push(el("div",{class:"it"},el("b",{class:"ef"},nm),el("small",{},nombres(e.grupos)+(e.tipo!=="pasos"?" · cada "+(+e.tiempos.toFixed(3))+" t":"")),...(e.tipo!=="pasos"?[el("div",{class:"vx",role:"group","aria-label":"Velocidad de "+nm},el("button",{class:"libre",title:"Más lento","aria-label":"Más lento",onclick:()=>vel(2)},"½×"),el("button",{class:"libre",title:"Más rápido","aria-label":"Más rápido",onclick:()=>vel(.5)},"2×"))]:[]),el("button",{class:"chi","aria-label":"Parar "+nm,onclick:()=>orden("parar",{id:e.id})},"Parar")))});
 const J={};Object.entries(por).forEach(([g,vs])=>{g=+g;const k=(g<0&&LAMP[-g]?LAMP[-g].zona+LAMP[-g].tipo:g)+JSON.stringify(vs);(J[k]=J[k]||{gs:[],vs}).gs.push(g)});
 Object.values(J).forEach(({gs,vs})=>it.push(el("div",{class:"it"},el("b",{},nombres(gs)),el("small",{},vs.map(([a,v])=>a==="dim"?v+" %":a==="ef"?(C.efectos.find(f=>f.n===v)||{nombre:"Efecto "+v}).nombre:(preset(a[1],v)||{nombre:TP[a]+" "+v}).nombre).join(", ")),el("button",{class:"chi lim","aria-label":"Soltar "+nombres(gs),onclick:()=>orden("soltar",{grupos:gs})},"Soltar"))));
 A.replaceChildren(...(it.length?it:[el("p",{class:"nota",style:"margin:0"},"Nada por ahora. Manda el show de la consola.")]));$("#soltar2").classList.toggle("hay",!!it.length);$("#fl").style.display=it.length?"":"none";$("#soltar2").textContent=S.auto?"Parar y soltar":"Soltar todo"}
$("#soltar2").onclick=()=>orden("soltar",{});
const VTXT=v=>"Vel. "+({0.25:"¼",0.5:"½"}[v]||v)+"×";
function tomar(){if(!confirm("Tomar control\n\nApaga todo lo que está corriendo en la consola: ejecutores de todas las páginas, secuencias, efectos y timecode (también humo, láser o visuales si salen de ahí). Queda solo lo que manda la app.\n\nSi la app no tiene nada al aire, las luces quedan apagadas.\n\n¿Seguir?"))return;orden("tomar",{}).then(ok=>ok&&aviso("Listo: ahora manda la app. Si alguna luz no obedece, pulsa Clear 3 veces en el grandMA2.",true))}
$("#tomar").onclick=tomar;$("#vmas").onclick=()=>orden("vel",{paso:1});$("#vmenos").onclick=()=>orden("vel",{paso:-1});
document.addEventListener("keydown",e=>{if(e.target.closest&&e.target.closest("input,textarea,select")||e.metaKey||e.ctrlKey)return;if(e.key===".")orden("vel",{paso:1});if(e.key===",")orden("vel",{paso:-1})});
/* looks */
const MOM=["Cena","Previa","Fiesta","Show en vivo","Cumpleaños","Cierre"];$("#ml").append(el("option",{value:""},"Sin momento"),...MOM.map(m=>el("option",{},m)));
let mom="";const PREF={suave:"2",comp:"8",orden:"lr",pSuave:"suave",pFuerte:"house"};try{Object.assign(PREF,JSON.parse(localStorage.adcpref||"{}"))}catch(e){}const pref=(k,v)=>{PREF[k]=v;try{localStorage.adcpref=JSON.stringify(PREF)}catch(e){}};
const lanza=l=>okLook(l)&&orden("look",{...l,suave:+PREF.suave}),okLook=l=>!lookLaser(l)||okLaserN();
function pMoms(){const hay=MOM.filter(m=>C.looks.some(l=>l.momento===m)),D=$("#moms");if(mom&&!hay.includes(mom))mom="";D.style.display=C.looks.length?"":"none";const opc=(k,xs,n)=>{const q=el("select",{"aria-label":n,onchange:()=>pref(k,q.value)},...xs.map(([v,t])=>el("option",{value:v},t)));q.value=PREF[k];return q};
 const A=S.auto;D.replaceChildren(...(hay.length?["",...hay].map(m=>el("button",{class:"chi","aria-pressed":mom===m,onclick:()=>{mom=m;pLooks();estados()}},m||"Todos")):[]),el("div",{class:"aut"},el("label",{},"Cambio ",opc("suave",[["0","de golpe"],["1","en 1 s"],["2","en 2 s"],["4","en 4 s"],["8","en 8 s"]],"Duración del cambio")),el("label",{},"cada ",opc("comp",[["4","4 compases"],["8","8 compases"],["16","16 compases"],["32","32 compases"]],"Compases por look")),
  el("button",{class:"chi"+(A?"":" pri"),onclick:()=>{if(A)return orden("auto",{});const L=C.looks.filter(l=>(!mom||l.momento===mom)&&!lookLaser(l));if(L.length<2)return aviso("El automático necesita al menos dos looks sin láser.",true);orden("auto",{looks:L,compases:+PREF.comp,suave:+PREF.suave,momento:mom||"Todos"})}},A?"Parar automático: "+A.momento:"Automático")))}
const guarda=async(d,m)=>{try{C=(await api("config",d)).config;pLooks();if(m)aviso(m,true);return true}catch(e){aviso(e.message)}};
$("#fl").onsubmit=async e=>{e.preventDefault();const n=$("#nl").value.trim();if(!n)return aviso("Ponle un nombre al look.",true);const l={id:Date.now().toString(36),nombre:n,base:S.base,efectos:S.efectos.map(({id,...x})=>x),bpm:S.bpm,momento:$("#ml").value};if(await guarda({looks:[...C.looks,l]},"Look «"+n+"» guardado en Show.")){$("#nl").value=""}};
function tira(l){const c=[];l.efectos.forEach(e=>ESC.includes(e.tipo)&&e.colores.forEach(n=>c.push(cssP(n))));l.base.forEach(([g,a,v])=>a==="p4"&&c.push(cssP(v)));const u=[...new Set(c)].slice(0,6);return el("div",{class:"tira"},...(u.length?u:["#f4f2f6"]).map(x=>el("i",{style:"background:"+x})))}
const OJO='<svg viewBox="0 0 24 24"><path d="M2 12c3-5 6-7 10-7s7 2 10 7c-3 5-6 7-10 7s-7-2-10-7z"/><circle cx="12" cy="12" r="3"/></svg>';
let verL=null;const VID=()=>LUG.flatMap(z=>z.tipos.filter(t=>/video/i.test(t.tipo)).flatMap(t=>t.ids));
const visible=()=>C.looks.filter(l=>!mom||l.momento===mom),listaL=()=>{const L=(C.lista||[]).map(id=>C.looks.find(l=>l.id===id)).filter(Boolean);return L.length?L:visible()};
function paso(d,sinPreg){const L=listaL();if(!L.length)return aviso("Todavía no hay looks.",true);const i=L.findIndex(l=>l.id===S.look),l=L[i<0?(d>0?0:L.length-1):(i+d+L.length)%L.length];if(sinPreg&&lookLaser(l))return aviso("«"+l.nombre+"» tiene láser: lánzalo con el mouse.",true);if(S.look===l.id)return;lanza(l)}
function deshaz(){const a=S.atras;if(!a)return;const ya=new Set(S.base.filter(b=>b[1]==="dim"&&b[2]>0).map(b=>b[0]));if(a.some(g=>esLaser(g)&&!ya.has(g))&&!okLaserN())return;orden("deshacer")}
function planB(){const l=C.looks.find(l=>l.id===C.seguro&&!lookLaser(l));finPrueba();if(negro)finNegro();gm.pinta(100);suave("gm","cmd",GMC(100));alerta();if(l)return orden("look",{...l,suave:0});
 const ids=LUG.length?LUG.flatMap(z=>idsZ(z,t=>/wash|par\b|par led/i.test(t))):C.grupos.filter(g=>/wash/i.test(g.nombre)).map(g=>g.n),b=blancoP();if(!ids.length)return aviso("Marca un look como luz segura desde Editar.",true);orden("look",{id:"plan-b",base:[...ids.map(n=>[n,"dim",70]),...(b?ids.map(n=>[n,"p4",b]):[])],efectos:[],suave:0})}
$("#bsig").onclick=()=>paso(1);$("#bant").onclick=()=>paso(-1);$("#batras").onclick=deshaz;$("#bplan").onclick=planB;
addEventListener("keydown",e=>{if(!$("#vivo").classList.contains("ver")||E.estado!=="conectado"||e.repeat||e.metaKey||e.ctrlKey||e.altKey||/INPUT|SELECT|TEXTAREA/.test(e.target.tagName)||e.target.getAttribute("role")==="slider")return;if(e.key==="ArrowRight")paso(1);else if(e.key==="ArrowLeft")paso(-1)});
function pAhora(){const l=C.looks.find(l=>l.id===S.look),algo=S.base.length||S.efectos.length,L=listaL(),i=L.findIndex(x=>x.id===S.look),s=L.length?L[i<0?0:(i+1)%L.length]:null;
 $("#adet").textContent=S.auto?"Al aire, en automático":algo?"Al aire":"La app no está mandando nada";$("#anom").textContent=l?l.nombre:S.look==="plan-b"?"Luz segura":algo?"Armado a mano":"Manda la consola";$("#atira").replaceChildren(...(algo?[tira(l||S)]:[]));
 $("#bsig").replaceChildren(el("small",{},"Siguiente"),s?s.nombre:"Sin looks");$("#batras").disabled=!S.atras||E.estado!=="conectado"}
function pLista(){const Z=$("#zlista"),L=(C.lista||[]).map(id=>C.looks.find(l=>l.id===id)).filter(Boolean);Z.style.display=L.length||edl?"":"none";const mueve=(i,d)=>{const x=L.map(l=>l.id),j=i+d;if(j<0||j>=x.length)return;[x[i],x[j]]=[x[j],x[i]];guarda({lista:x})};
 $("#lista").replaceChildren(...(L.length?L.map((l,i)=>edl?el("div",{class:"it2"},el("span",{},i+1+". "+l.nombre),el("button",{class:"libre","aria-label":"Antes",onclick:()=>mueve(i,-1)},"‹"),el("button",{class:"libre","aria-label":"Después",onclick:()=>mueve(i,1)},"›"),el("button",{class:"libre","aria-label":"Quitar de la lista",onclick:()=>guarda({lista:L.map(x=>x.id).filter((_,k)=>k!==i)})},"×")):el("button",{class:S.look===l.id?"va":"",onclick:()=>lanza(l)},i+1+". "+l.nombre)):[el("p",{class:"nota",style:"margin:0"},"Pulsa «A la lista» en los looks, en el orden del show. Con Siguiente los vas lanzando.")]))}
/* escoger el piso por su plano. Z: zonas que sirven; activa(z); cambia(zonas, poner) */
const ZL=()=>LUG.filter(z=>idsZ(z,t=>!NOLUZ.test(t)).length);
function pickPiso(activa,cambia,todo){const Z=ZL(),P=[...planos().map(p=>[p,Z.filter(z=>planoDe(z)===p)]),...Z.filter(z=>!planoDe(z)).map(z=>[z.nombre,[z]])].filter(x=>x[1].length),sal=[];
 const b=(n,on,f,img,txt)=>{const s=el("span",{},txt||"");if(img)s.style.backgroundImage=`url("${img}")`;return el("button",{class:"libre","aria-pressed":on,title:n,onclick:f},s,n)};
 sal.push(el("div",{class:"pps"},b("Todo",todo.on,todo.f,"","✦"),...P.map(([n,zs])=>{const on=!todo.solo&&zs.some(activa);return b(n,on,()=>cambia(zs,!on),IMG[n]&&IMG[n].src,IMG[n]?"":"▦")})));
 if(!todo.solo){const v=P.filter(([,zs])=>zs.some(activa)&&zs.length>1).flatMap(x=>x[1]);if(v.length)sal.push(el("div",{class:"zzs"},...v.map(z=>el("button",{class:"libre","aria-pressed":activa(z),onclick:()=>cambia([z],!activa(z))},z.nombre))))}return el("div",{},...sal)}
/* rápido: zona, color y movimiento, de una vez */
const rz={zonas:new Set(),dim:100};const rzCambia=(zs,pon)=>{zs.forEach(z=>pon?rz.zonas.add(z.nombre):rz.zonas.delete(z.nombre));if(ZL().every(z=>rz.zonas.has(z.nombre)))rz.zonas.clear();pRap();estados()};const rIds=()=>LUG.filter(z=>!rz.zonas.size||rz.zonas.has(z.nombre)).flatMap(z=>idsZ(z,t=>!NOLUZ.test(t)));
function pRap(){const R=$("#rap");$("#zrap").style.display=LUG.length?"":"none";if(!LUG.length)return;[...rz.zonas].forEach(n=>LUG.some(z=>z.nombre===n)||rz.zonas.delete(n));$$("#mini .sala").forEach(x=>x.classList.toggle("si",rz.zonas.size>0&&x._z.some(z=>rz.zonas.has(z.nombre))));const ids=rIds(),vistos=new Set(),cols=coloresP().filter(p=>{const c=colorDe(p.nombre)[0];return!vistos.has(c)&&vistos.add(c)}),movi=S.efectos.find(e=>!ESC.includes(e.tipo)&&!MOVS.includes(e.tipo)&&mismos(e.grupos,ids));
 const fijo=()=>orden("poner",{grupos:ids,attr:"dim",val:rz.dim}),d=el("div",{class:"fad h",style:"height:40px;max-width:360px"}),f=fader(d,false,"Intensidad de la zona",x=>{rz.dim=x;const m=S.efectos.find(e=>e.id===(movi&&movi.id));m?suave("rap","efecto",{...m,max:x,min:Math.min(m.min,x)}):suave("rap","poner",{grupos:ids,attr:"dim",val:x})});f.pinta(rz.dim);
 const V=VID(),vOn=V.filter(n=>suyo(-n,"dim")>0);
 R.replaceChildren(el("span",{},"Dónde"),pickPiso(z=>rz.zonas.has(z.nombre),rzCambia,{on:!rz.zonas.size,solo:!rz.zonas.size,f:()=>{rz.zonas.clear();pRap();estados()}}),
  ...(cols.length?[el("span",{},"Color"),el("div",{class:"op col"},...cols.map(p=>el("button",{title:p.nombre,"aria-label":p.nombre,"aria-pressed":ids.length>0&&ids.every(n=>suyo(n,"p4")===p.n),style:"background:"+colorDe(p.nombre)[0],onclick:()=>{const luz=ids.filter(n=>!(suyo(n,"dim")>0)&&!S.efectos.some(e=>!ESC.includes(e.tipo)&&!MOVS.includes(e.tipo)&&e.grupos.includes(n)));orden("poner",{grupos:ids,attr:"p4",val:p.n});if(luz.length)orden("poner",{grupos:luz,attr:"dim",val:rz.dim||100,junto:true})}})))]:[]),
  el("span",{},"Movimiento"),el("div",{class:"op"},el("button",{"aria-pressed":!movi&&ids.length>0&&ids.every(n=>suyo(n,"dim")>0),onclick:fijo},"Fija"),...[["respirar",8,25],["ola",4,10],["recorrido",1,0],["vaiven",1,0],["golpe",1,10],["chispas",.5,10]].map(([t,ti,mi])=>el("button",{"aria-pressed":!!movi&&movi.tipo===t,onclick:()=>orden("efecto",{tipo:t,grupos:ordenaPos(ids),tiempos:ti,min:Math.min(mi,rz.dim),max:rz.dim||100,colores:[]})},NEF[t]))),
  el("span",{},"Intensidad"),d,...(V.length?[el("span",{},"Visuales"),el("div",{class:"op"},...V.map(n=>el("button",{"aria-pressed":vOn.includes(n),onclick:()=>{const on=vOn.includes(n);if(on)return orden("soltar",{grupos:V.map(x=>-x)});const o=vOn.filter(x=>x!==n);orden("poner",{grupos:[-n],attr:"dim",val:100});if(o.length)orden("poner",{grupos:o.map(x=>-x),attr:"dim",val:0,junto:true})}},LAMP[n].nombre||n)))]:[]))}
/* ritmo: patrones de 16 pasos sobre el pulso de rekordbox, la música o el tempo a mano */
const pp=t=>[...t.replace(/\s/g,"")].map(x=>x==="x"?1:0),QUE=[["todo","Todas las luces",/./],["wash","Wash",/wash|par\b|par led/i],["beam","Beam",/beam/i],["golpe","Atomic y strike",/atomic|strike|strobe/i],["barra","Barras",/barra/i]],MODO=[["juntas","Juntas"],["alterna","Se turnan por mitades"],["una","Una por una"]],fl=(que,t,modo,min)=>({que,pasos:pp(t),modo:modo||"juntas",min:min||0});
const PATS=[{id:"suave",nombre:"Suave",filas:[fl("wash","xxxxxxx. xxxxxxx.","alterna",15)]},
 {id:"piso",nombre:"Cuatro al piso",filas:[fl("wash","x...x...x...x...","juntas",10),fl("beam","..x...x...x...x.","alterna")]},
 {id:"house",nombre:"House",filas:[fl("wash","x...x...x...x...","juntas",10),fl("golpe","....x.......x..."),fl("beam","..x...x...x...x.","una"),fl("barra","x.x.x.x.x.x.x.x.","una")]},
 {id:"reggaeton",nombre:"Reggaetón",filas:[fl("wash","x...x...x...x...","juntas",10),fl("golpe","...x..x....x..x."),fl("beam","x.......x.......","alterna"),fl("barra","...x..x....x..x.","una")]},
 {id:"clave",nombre:"Salsa (clave 3-2)",filas:[fl("wash","x..x..x...x.x...","alterna",15),fl("beam","x.......x.......","alterna"),fl("barra","x.x.x.x.x.x.x.x.","una")]},
 {id:"cumbia",nombre:"Cumbia",filas:[fl("wash","x.......x.......","juntas",20),fl("beam","..x.x.x.x.x.x.x.","una"),fl("barra","x.xxx.xxx.xxx.xx","una")]},
 {id:"subida",nombre:"Subida",filas:[fl("todo","x.x.x.x.x.x.x.x.","una")]},
 {id:"golpe",nombre:"Golpe fuerte",filas:[fl("todo","x...x...x...x...","juntas")]}];
const pats=()=>[...(C.patrones||[]),...PATS.filter(p=>!(C.patrones||[]).some(x=>x.id===p.id))];
const ri={zonas:new Set(),ed:null};const patVa=()=>{const e=S.efectos.find(e=>e.tipo==="pasos");return e?e.pat:""};
const riZ=()=>ZL().filter(z=>!ri.zonas.size||ri.zonas.has(z.nombre));
function filasDe(p){const usadas=new Set(),F=p.filas.map(f=>{const q=QUE.find(x=>x[0]===f.que)||QUE[0],g=riZ().flatMap(z=>idsZ(z,t=>q[2].test(t)&&!NOLUZ.test(t))).filter(n=>!usadas.has(n));g.forEach(n=>usadas.add(n));return{f,g}});return F.filter(x=>x.g.length&&x.f.pasos.some(Boolean)).map(({f,g})=>({grupos:ordenaPos(g),pasos:f.pasos,modo:f.modo,min:f.min||0,max:100,pat:p.id}))}
async function lanzaPat(p,seguro){if(!LUG.length)return aviso("Primero escribe tus zonas en Ajustes → Zonas y luces del lugar.",true);const F=filasDe(p);if(!F.length)return aviso("En ese piso no hay luces para «"+p.nombre+"».",true);return orden("patron",{filas:F})}
const paraPat=()=>patVa()&&orden("patron",{filas:[]});
const rCambia=(zs,pon)=>{zs.forEach(z=>pon?ri.zonas.add(z.nombre):ri.zonas.delete(z.nombre));if(ZL().every(z=>ri.zonas.has(z.nombre)))ri.zonas.clear();rOtra()};
const rOtra=()=>{const v=patVa(),p=pats().find(p=>p.id===v);pRitmo();if(p)lanzaPat(p)};
const mini16=p=>el("div",{},...p.filas.slice(0,4).map(f=>el("div",{class:"mp",style:"margin-bottom:3px"},...f.pasos.map(x=>el("i",{class:x?"on":""})))));
let rVivo=0;function guardaPat(){const p=ri.ed,L=C.patrones||[],i=L.findIndex(x=>x.id===p.id),n=L.slice();i<0?n.push(p):n[i]=p;C.patrones=n;clearTimeout(rVivo);rVivo=setTimeout(async()=>{api("config",{patrones:C.patrones}).catch(e=>aviso(e.message));if(patVa()===p.id&&p.filas.some(f=>f.pasos.some(Boolean)))await lanzaPat(p)},180)}
function pRitmo(){const va=patVa();[...ri.zonas].forEach(n=>LUG.some(z=>z.nombre===n)||ri.zonas.delete(n));
 $("#rpis").replaceChildren(...(LUG.length?[pickPiso(z=>ri.zonas.has(z.nombre),rCambia,{on:!ri.zonas.size,solo:!ri.zonas.size,f:()=>{ri.zonas.clear();rOtra()}})]:[el("p",{class:"nota"},"Para usar patrones, escribe tus zonas en Ajustes → Zonas y luces del lugar.")]));
 $("#rpat").replaceChildren(...pats().map(p=>{const o=el("button",{class:"ojo libre solo","aria-pressed":!!ri.ed&&ri.ed.id===p.id,"aria-label":"Editar «"+p.nombre+"»",title:"Editar",onclick:()=>{ri.ed=ri.ed&&ri.ed.id===p.id?null:JSON.parse(JSON.stringify(p));pRitmo()}});o.innerHTML='<svg viewBox="0 0 24 24"><path d="M4 20l1-4L16 5l3 3L8 19z"/></svg>';return el("div",{class:"padw"},el("button",{class:"pad"+(va===p.id?" on":""),"aria-pressed":va===p.id,onclick:()=>va===p.id?paraPat():lanzaPat(p)},mini16(p),p.nombre,el("small",{},va===p.id?"Sonando. Toca para parar":p.filas.map(f=>(QUE.find(q=>q[0]===f.que)||QUE[0])[1]).join(", "))),o)}));
 {const ids=riZ().flatMap(z=>idsZ(z,t=>!NOLUZ.test(t))),vi=new Set();$("#rcol").replaceChildren(...coloresP().filter(p=>{const c=colorDe(p.nombre)[0];return!vi.has(c)&&vi.add(c)}).map(p=>el("button",{title:p.nombre,"aria-label":p.nombre,"aria-pressed":ids.length>0&&ids.every(n=>suyo(n,"p4")===p.n),style:"background:"+colorDe(p.nombre)[0],onclick:()=>orden("poner",{grupos:ids,attr:"p4",val:p.n})})));$("#rcol").parentNode.style.display=ids.length&&$("#rcol").children.length?"":"none"}
 const E_=$("#redz"),p=ri.ed;E_.style.display=p?"":"none";if(p){const el2=(v,ops,f,n)=>{const q=el("select",{"aria-label":n,onchange:()=>{f(q.value);guardaPat();pRitmo()}},...ops.map(o=>el("option",{value:o[0]},o[1])));q.value=v;return q},nom=el("input",{value:p.nombre,maxlength:30,"aria-label":"Nombre del patrón",onchange:()=>{p.nombre=nom.value.trim()||p.nombre;guardaPat();pRitmo()}}),propio=(C.patrones||[]).some(x=>x.id===p.id),base=PATS.some(x=>x.id===p.id);
  E_.replaceChildren(el("div",{class:"cab"},nom,el("div",{class:"der"},el("button",{class:"chi",onclick:()=>lanzaPat(p)},"Lanzar"),...(propio?[el("button",{class:"chi libre",onclick:()=>{if(!confirm(base?"¿Vuelvo «"+p.nombre+"» a como venía?":"¿Borrar «"+p.nombre+"»?"))return;ri.ed=null;guarda({patrones:C.patrones.filter(x=>x.id!==p.id)}).then(pRitmo)}},base?"Volver al original":"Borrar")]:[]),el("button",{class:"chi pri libre",onclick:()=>{ri.ed=null;pRitmo()}},"Listo"))),
   el("p",{class:"nota",style:"margin-top:0"},"Cada cuadro es un cuarto de tiempo; los más claros son los tiempos 1, 2, 3 y 4. Si el patrón está sonando, los cambios se ven de una vez."),
   el("div",{class:"gr"},...p.filas.flatMap((f,i)=>[el("div",{class:"sel2"},el2(f.que,QUE,v=>f.que=v,"Qué luces"),el2(f.modo,MODO,v=>f.modo=v,"Cómo se reparten")),el("div",{class:"ps","data-f":i},...f.pasos.map((x,k)=>el("button",{class:"libre","aria-pressed":!!x,"aria-label":"Paso "+(k+1),onclick:e=>{f.pasos[k]=f.pasos[k]?0:1;e.currentTarget.setAttribute("aria-pressed",!!f.pasos[k]);guardaPat()}}))),el("button",{class:"chi lim libre","aria-label":"Quitar fila",disabled:p.filas.length<2,onclick:()=>{p.filas.splice(i,1);guardaPat();pRitmo()}},"×")])),
   el("button",{class:"chi lim libre",style:"margin-top:12px",onclick:()=>{if(p.filas.length<6){p.filas.push(fl(["beam","golpe","barra","wash"].find(q=>!p.filas.some(f=>f.que===q))||"todo","................"));guardaPat();pRitmo()}}},"Agregar fila"))}
 const N=$("#rene"),ops=pats().map(p=>[p.id,p.nombre]),s2=(k,n)=>{const q=el("select",{"aria-label":n,onchange:()=>pref(k,q.value)},...ops.map(o=>el("option",{value:o[0]},o[1])));q.value=PREF[k];return q};N.replaceChildren(el("button",{id:"renb","aria-pressed":ene.on,onclick:()=>energia(!ene.on)},ene.on?"Siguiendo":"Seguir la energía"),"Suave",s2("pSuave","Patrón suave"),"Fuerte",s2("pFuerte","Patrón fuerte"),el("small",{id:"renv",style:"color:var(--s)"}));estados();pReloj()}
function pReloj(){const k=E.link||{},on=!!C.link;$("#rlink").setAttribute("aria-pressed",on);$("#roir").setAttribute("aria-pressed",!!oido);$("#rbpm").textContent=(Math.round(S.bpm*10)/10).toLocaleString("es")+" BPM";$("#rfu").textContent=k.listo?"Pulso de rekordbox (Link)":on?"Buscando a rekordbox…":oido?"Pulso de la música":"Pulso a mano";
 const kk=[k.error,k.listo,on,C.desfase===undefined].join();if(pReloj.k===kk)return;pReloj.k=kk;$("#rnota").replaceChildren(...(k.error?[k.error]:on&&!k.listo?["En rekordbox, modo Performance: prende el botón LINK de arriba y también LINK en cada deck. Si está en otro computador, los dos deben estar en la misma red."]:k.listo?[el("label",{class:"solo",style:"display:inline-flex;gap:8px;align-items:center;flex-wrap:wrap"},"Si las luces llegan tarde o temprano, ajusta: ",(()=>{const q=el("input",{type:"range",min:-200,max:200,step:5,value:C.desfase||0,"aria-label":"Ajuste en milisegundos",oninput:()=>{C.desfase=+q.value;t.textContent=tx();clearTimeout(q._t);q._t=setTimeout(()=>api("config",{desfase:+q.value}),150)}}),tx=()=>{const v=C.desfase||0;return v?Math.abs(v)+" ms "+(v>0?"antes":"después"):"sin ajuste"},t=el("span",{},tx());const h=el("span",{style:"display:inline-flex;gap:8px;align-items:center"},q,t);return h})())]:["Para que las luces sigan lo que tocas, pulsa «Seguir a rekordbox»."]))}
$("#rlink").onclick=()=>{const v=!C.link;if(v&&oido&&!ene.on)callaOido();C.link=v;api("config",{link:v}).catch(e=>aviso(e.message));pReloj()};
$("#roir").onclick=()=>{if(!oido&&C.link){C.link=false;api("config",{link:false})}$("#oir").click()};$("#runo").onclick=()=>orden("uno",{});$("#rpara").onclick=paraPat;
$("#rnuevo").onclick=()=>{ri.ed={id:"p"+Date.now().toString(36),nombre:"Mi patrón",filas:[fl("wash","x...x...x...x...","juntas",10)]};guardaPat();pRitmo()};
/* energía: graves de ahora contra lo más fuerte de los últimos segundos */
const ene={on:false,rap:0,pico:0,fuerte:null,t:0};
async function energia(v){ene.on=v;if(v){Object.assign(ene,{rap:0,pico:0,fuerte:null,t:performance.now()});if(!oido)await $("#oir").onclick();if(!oido)ene.on=false}else if(oido&&C.link)callaOido();pRitmo()}
function pasoEnergia(v,dt){if(!ene.on)return;ene.rap+=(v-ene.rap)*Math.min(1,dt/1.1);ene.pico=Math.max(ene.rap,ene.pico*Math.exp(-dt/45));const t=performance.now(),k=ene.pico>1e-7?ene.rap/ene.pico:0,f=ene.fuerte?k>.3:k>.55;if(t-ene.t<3500||f===ene.fuerte)return;ene.fuerte=f;ene.t=t;const p=pats().find(p=>p.id===(f?PREF.pFuerte:PREF.pSuave));const q=$("#renv");if(q)q.textContent=f?"Ahora: fuerte":"Ahora: suave";if(p&&E.estado==="conectado"&&!negro)lanzaPat(p)}
/* plano pequeño: lo que está al aire, o un look antes de lanzarlo */
const mpt=new Map(),mha=new Map();
function pMini(){const M=$("#mini");M.replaceChildren();mpt.clear();mha.clear();$("#zmini").style.display=LUG.length?"":"none";const punto=(n,pl,H)=>{const[x,y]=posDe(n),cl=claseL(LAMP[n].tipo),i=el("i"),st=`left:${x}%;top:${y}%`,h=el("div",{class:"halo"+(cl||(/beam/i.test(LAMP[n].tipo)?" h":"")),style:st});H.append(h);pl.append(el("div",{class:"pto",style:st,title:nomG(-n)},i));mpt.set(-n,i);mha.set(-n,h)};
 planos().forEach(pn=>{const H=el("div",{class:"halos"}),pl=el("div",{class:"plano cp",style:`aspect-ratio:1/${IMG[pn].r}`},el("img",{src:IMG[pn].src,alt:"Plano de "+pn,draggable:"false"}),H);Object.keys(POSI).filter(n=>POSI[n].p===pn).forEach(n=>punto(+n,pl,H));const zs=ZL().filter(z=>planoDe(z)===pn),q=el("div",{class:"sala",title:"Usar este piso en Rápido",onclick:()=>zs.length&&rzCambia(zs,!zs.some(z=>rz.zonas.has(z.nombre)))},el("b",{class:"nz"},pn),pl);q._z=zs;M.append(q)});
 LUG.filter(z=>!planoDe(z)&&idsZ(z,t=>!/video/i.test(t)).length).forEach(z=>{const H=el("div",{class:"halos"}),pl=el("div",{class:"plano",style:"height:70px"},H);z.tipos.forEach(t=>t.ids.forEach(n=>punto(n,pl,H)));const q=el("div",{class:"sala"},el("b",{class:"nz"},z.nombre),pl);q._z=[z];M.append(q)})}
function previa(l){verL=l;$("#verq").classList.toggle("ver",!!l);$("#mtit").textContent=l?"Vista previa":"En las luces ahora";if(l)$("#verq span").textContent=l.nombre+(l.base.some(([g,a,v])=>g<0&&a==="dim"&&v>0&&LAMP[-g]&&/video/i.test(LAMP[-g].tipo))?" · "+l.base.filter(([g,a,v])=>g<0&&a==="dim"&&v>0&&LAMP[-g]&&/video/i.test(LAMP[-g].tipo)).map(b=>LAMP[-b[0]].nombre).join(", "):"");pLooks();estados()}
$("#vcierra").onclick=()=>previa(null);$("#vlanza").onclick=()=>{const l=verL;previa(null);if(l)lanza(l)};
function pLooks(){pMoms();pLista();pAhora();pRap();$("#masl").style.display=C.looks.length&&!edl?"":"none";const L=$("#looks");$("#edl").style.display=C.looks.length?"":"none";$("#edl").textContent=edl?"Listo":"Editar";
 if(!C.looks.length)return L.replaceChildren(el("div",{class:"vacio"},el("span",{style:"flex:1;min-width:220px"},"Un look guarda luces, colores y efectos para lanzarlos con un toque. Ármalos en Crear o empieza con unos de ejemplo."),el("button",{class:"pri solo",onclick:ejemplos},"Crear looks de ejemplo")));
 const V=VID(),cambia=(l,x,m)=>guarda({looks:C.looks.map(y=>y.id===l.id?{...y,...x}:y)},m),elige=(n,v,ops,f)=>{const q=el("select",{"aria-label":n,onchange:()=>f(q.value)},...ops.map(([a,b])=>el("option",{value:a},b)));q.value=v;return q};
 L.replaceChildren(...C.looks.filter(l=>edl||!mom||l.momento===mom).map(l=>{if(edl){const i=el("input",{value:l.nombre,"aria-label":"Nombre del look",maxlength:40,onchange:()=>cambia(l,{nombre:i.value.trim()||l.nombre})}),v=V.find(n=>l.base.some(b=>b[0]===-n&&b[1]==="dim"&&b[2]>0));
   return el("div",{class:"pad"},tira(l),i,elige("Momento",l.momento||"",[["","Sin momento"],...MOM.map(m=>[m,m])],x=>cambia(l,{momento:x})),...(V.length?[elige("Visuales",v?String(v):"",[["","Visuales: sin cambio"],...V.map(n=>[String(n),"Visuales: "+(LAMP[n].nombre||n)])],x=>cambia(l,{base:[...l.base.filter(b=>!V.includes(-b[0])),...(x?V.map(n=>[-n,"dim",n===+x?100:0]):[])]}))]:[]),
    el("button",{class:"chi",onclick:()=>guarda({lista:[...(C.lista||[]),l.id]})},"A la lista"),el("button",{class:"chi","aria-pressed":C.seguro===l.id,onclick:()=>lookLaser(l)?aviso("La luz segura no puede tener láser.",true):guarda({seguro:C.seguro===l.id?"":l.id},C.seguro===l.id?"":"«"+l.nombre+"» es ahora tu luz segura.")},C.seguro===l.id?"Es la luz segura":"Usar como luz segura"),el("button",{class:"chi",onclick:()=>confirm("¿Borrar el look «"+l.nombre+"»?")&&guarda({looks:C.looks.filter(x=>x.id!==l.id),lista:(C.lista||[]).filter(x=>x!==l.id)})},"Borrar"))}
  const on=S.look===l.id,o=el("button",{class:"ojo libre","aria-pressed":verL===l,"aria-label":"Ver «"+l.nombre+"» en el plano sin lanzarlo",title:"Ver en el plano sin lanzarlo",onclick:()=>previa(verL===l?null:l)});o.innerHTML=OJO;
  return el("div",{class:"padw"},el("button",{class:"pad"+(on?" on":""),"aria-pressed":on,onclick:()=>on?orden("soltar",{}):lanza(l)},tira(l),l.nombre,el("small",{},on?(S.auto?"Al aire, en automático":"Al aire. Toca para soltar"):(l.momento&&!mom?l.momento+" · ":"")+(l.efectos.length?l.efectos.map(e=>NEF[e.tipo]).join(" + "):"Fijo"))),...(LUG.length?[o]:[]))}))}
$("#edl").onclick=()=>{edl=!edl;pLooks();estados()};
async function ejemplos(){const pc=r=>{const p=coloresP().find(p=>r.test(p.nombre));return p&&p.n},ro=pc(/\bred\b|rojo/i),az=pc(/\bblue\b|azul/i),ma=pc(/magenta/i),na=pc(/orange|naranja/i),bl=pc(/^white|^blanco/i),vi=pc(/\blav|violeta|morado/i)||ma,ve=pc(/^green|verde/i),cy=pc(/cyan|cian/i),ca=pc(/\bcto\b|[aá]mbar|amber/i)||na;
 const t=LUG.length?LUG.flatMap(z=>idsZ(z,x=>/wash|par\b|par led/i.test(x))):C.grupos.filter(g=>/wash/i.test(g.nombre)&&!/\ball\b|todo|simetric/i.test(g.nombre)).map(g=>g.n);
 const L=[],dim=d=>t.map(n=>[n,"dim",d]),col=c=>t.map(n=>[n,"p4",c]),ef=(tipo,x)=>({tipo,grupos:t,tiempos:2,min:0,max:100,colores:[],...x}),add=(ok,momento,nombre,base,efectos=[])=>ok.every(Boolean)&&L.push({id:Date.now().toString(36)+L.length,nombre,momento,base,efectos,bpm:S.bpm});
 if(t.length<2||!bl)return aviso("No encontré luces wash y colores con nombres conocidos. Arma los looks en Crear.",true);
 add([na],"Cena","Cena cálida",[...dim(45),...col(na)]);add([ca],"Cena","Cena de velas",col(ca),[ef("respirar",{tiempos:16,min:25,max:45})]);
 add([vi],"Previa","Previa violeta",[...dim(60),...col(vi)]);add([az],"Previa","Previa en ola",col(az),[ef("ola",{tiempos:16,min:30,max:80})]);
 add([ro,az,ma],"Fiesta","Fiesta cruzada",dim(100),[ef("cruzado",{colores:[ro,az,ma,...(ve?[ve]:[])]})]);add([ro],"Fiesta","Carrera roja",col(ro),[ef("recorrido",{tiempos:.5,min:10})]);add([az,ma],"Fiesta","Relevo",dim(100),[ef("relevo",{tiempos:1,colores:[az,ma,...(cy?[cy]:[])]})]);add([bl],"Fiesta","Golpe blanco",col(bl),[ef("golpe",{tiempos:1,min:20})]);
 add([bl],"Show en vivo","Show blanco",[...dim(80),...col(bl)]);add([az],"Show en vivo","Balada",col(az),[ef("respirar",{tiempos:8,min:35,max:70})]);
 add([ro,ma,ve],"Cumpleaños","Cumpleaños",[],[ef("chispas",{tiempos:.5,min:45}),ef("relevo",{tiempos:1,colores:[ro,na||ro,ve,az||ve,ma]})]);
 add([bl],"Cierre","Cierre",[...dim(90),...col(bl)]);
 const ya=new Set(C.looks.map(l=>l.nombre)),n=L.filter(l=>!ya.has(l.nombre));if(!n.length)return aviso("Ya tienes todos los looks de ejemplo.",true);guarda({looks:[...C.looks,...n]},n.length+" looks creados. Pruébalos y edítalos a tu gusto.")}
$("#masl").onclick=ejemplos;
/* en vivo */
const PELIGRO=/^\s*(del|sto|shut|reb|rest|loads|news|saves|upd|ass|rem|cop|mov|cle\w*\s+sh|psr|imp|sel.*dr|edi|cut|pas|lab|setip|update)/i;
function corre(c){if(PELIGRO.test(c)&&!confirm("Este comando puede cambiar el show o el equipo:\n\n"+c+"\n\n¿Enviarlo?"))return false;manda(c);return true}
const vacio=t=>el("p",{class:"nota",style:"grid-column:1/-1;margin:0"},t);
function bFav(f){
 if(f.modo==="hold"){const b=el("button",{class:"pad hold"},f.nombre,el("small",{},"Mantén · "+f.ejec));b.onpointerdown=e=>{if(!e.button&&okNombre(f.nombre))aprieta(b,f.ejec)};b.onkeydown=e=>{if(e.key===" "||e.key==="Enter"){e.preventDefault();if(!e.repeat)aprieta(b,f.ejec)}};b.oncontextmenu=e=>e.preventDefault();return b}
 if(f.modo==="onoff")return el("div",{class:"pad par"},f.nombre,el("div",{},el("button",{"aria-label":"Encender "+f.nombre,onclick:()=>okNombre(f.nombre)&&manda("Go Executor "+f.ejec)},"Go"),el("button",{"aria-label":"Apagar "+f.nombre,onclick:()=>manda("Off Executor "+f.ejec)},"Off")));
 return el("button",{class:"pad",onclick:()=>{if(f.confirmar&&!confirm("¿Lanzar «"+f.nombre+"»?"))return;corre(f.cmd)}},f.nombre,el("small",{},f.cmd))}
function pVivo(){$("#favs").replaceChildren(...(C.favoritos.length?C.favoritos.map(bFav):[vacio("Agrega humo, destellos o macros desde Ajustes → Botones del Show.")]));
 const M=C.macros.filter(m=>!/color picker/i.test(m.nombre));$("#macros").replaceChildren(...(M.length?M.map(m=>el("button",{class:"pad",onclick:()=>{if(confirm("¿Lanzar la macro «"+m.nombre+"»?"))manda("Go Macro "+m.n)}},m.nombre,el("small",{},"Macro "+m.n))):[vacio("No hay macros.")]));
 const l=C.ejecutores.slice().sort((a,b)=>a.p-b.p||a.n-b.n);$("#execs").replaceChildren(...(l.length?l.map(x=>{const id=x.p+"."+x.n,d=el("div",{class:"fad v"}),c=el("div",{class:"ex"},el("b",{title:x.nombre},x.nombre));
  if(x.n<=90){c.append(d);const f=fader(d,true,x.nombre,v=>{vex[id]=v;suave("e"+id,"cmd",{cmd:"Executor "+id+" At "+v})});if(vex[id]!=null)f.pinta(vex[id])}
  c.append(el("button",{onclick:()=>okNombre(x.nombre)&&manda("Go Executor "+id)},"Go"),el("button",{onclick:()=>manda("Off Executor "+id)},"Off"),el("small",{},id));return c}):[vacio("Aún no hay ejecutores. Usa Ajustes → Traer del show.")]))}
/* ajustes */
function filaFav(f={}){const m=f.modo||"cmd",sl=el("select",{"aria-label":"Tipo"},...[["hold","Mantener oprimido"],["onoff","Go y Off"],["cmd","Comando"]].map(o=>el("option",{value:o[0]},o[1])));sl.value=m;
 const v=el("input",{"aria-label":"Ejecutor o comando",value:(m==="cmd"?f.cmd:f.ejec)||"",spellcheck:"false"}),k=el("input",{type:"checkbox",style:"min-height:0"});k.checked=!!f.confirmar;const kl=el("label",{class:"fila",style:"gap:6px"},k,"Confirmar");
 const a=()=>{v.placeholder=sl.value==="cmd"?"Go Macro 1":"1.120";kl.style.visibility=sl.value==="cmd"?"":"hidden"};sl.onchange=a;a();
 const r=el("div",{class:"fav"},el("input",{"aria-label":"Nombre",placeholder:"Nombre",value:f.nombre||""}),sl,v,kl,el("button",{class:"lim",onclick:()=>r.remove()},"Quitar"));$("#edfav").append(r)}
$("#masfav").onclick=()=>filaFav();
$("#gfav").onclick=async()=>{const f=[];for(const r of $$("#edfav .fav")){const i=r.querySelectorAll("input"),modo=r.querySelector("select").value,v=i[1].value.trim(),nombre=i[0].value.trim()||v;if(!v)continue;
 if(modo==="cmd")f.push({nombre,modo,cmd:v,confirmar:i[2].checked});else{if(!/^\d+\.\d+$/.test(v))return aviso("«"+nombre+"»: escribe página.ejecutor, por ejemplo 1.120.");f.push({nombre,modo,ejec:v,cmd:"Toggle Executor "+v})}}
 try{carga((await api("config",{favoritos:f})).config);aviso("Botones guardados.",true)}catch(e){aviso(e.message)}};
function carga(c){C=c;C.looks=C.looks||[];const q=leeLugar(C.lugar||"");LUG=q.Z;LAMP=q.M;if(document.activeElement!==$("#lugar"))$("#lugar").value=C.lugar||"";[...sel].forEach(n=>n<0&&!LAMP[-n]&&sel.delete(n));pRapidez();pMidi();const ids=new Set(C.grupos.map(g=>g.n));[...sel].forEach(n=>n<0||ids.has(n)||sel.delete(n));$("#edfav").replaceChildren();C.favoritos.forEach(filaFav);$("#pag").value=C.pagina||1;calculaPos();pGrupos();pPanel();pVivo();pAire();pMini();pLooks();pRitmo();pCab();pMomentos();pPads();estados()}
/* momentos: rápido de lanzar, un eje por fila, y siempre a la vista lo que tiene la zona */
const mo={zonas:new Set(),golpe:+(PREF.moGolpe||4),color:0,desp:"",strobe:PREF.moStrobe!=="0",laser:false,prisma:PREF.moPrisma!=="0",panAmp:+(PREF.moPanAmp||60),tiltC:+(PREF.moTilt||40),tiltAmp:+(PREF.moTiltAmp||25),tiem:+(PREF.moTiem||1),cumPos:0,op:false};
const EJES=[["pan","Pan"],["tilt","Tilt"],["zoom","Zoom"]],FORM=[["abanico","Abanico"],["tijeras","Tijeras"],["barrido","Barrido"],["locura","Locura"]],FZ={abanico:"Abanico",tijeras:"Cruce",barrido:"Al ritmo",locura:"Locura"};
const nomEf=e=>e.tipo==="eje"?(EJES.find(x=>x[0]===e.eje)||[0,e.eje])[1]+": "+(e.eje==="zoom"?FZ[e.forma]:(FORM.find(x=>x[0]===e.forma)||[0,e.forma])[1]):(NEF[e.tipo]||e.tipo);
const moZ=()=>ZL().filter(z=>!mo.zonas.size||mo.zonas.has(z.nombre)),moLuces=()=>moZ().flatMap(z=>idsZ(z,t=>!NOLUZ.test(t))),esCab=t=>/wash|beam/i.test(t),moCab=()=>moZ().map(z=>ordenaPos(idsZ(z,esCab))).filter(b=>b.length),moHeads=()=>moCab().flat();
const moCambia=(zs,pon)=>{zs.forEach(z=>pon?mo.zonas.add(z.nombre):mo.zonas.delete(z.nombre));if(ZL().every(z=>mo.zonas.has(z.nombre)))mo.zonas.clear();pMomentos()};
const ejDe=k=>((C.cabezas||{})[k]||"").split(/\s+/).filter(Boolean),pColor=re=>coloresP().find(p=>re.test(p.nombre)),nomP=(t,n)=>{const p=C.presets.find(p=>p.tipo===t&&p.n===n);return p?p.nombre:t+"."+n};
function lanzaDrop(sub,midi,extra={}){const L=moLuces();if(!L.length)return aviso("Primero escribe tus zonas en Ajustes → Zonas y luces del lugar.",true);let las=mo.laser;if(las&&(midi?performance.now()-laserT>30000:!okLaserN())){las=false;if(midi)aviso("Drop sin láser: confírmalo una vez con el mouse.",true)}
 const l=C.looks.find(x=>x.id===mo.desp);return orden("momento",{accion:"drop",tiempos:sub,golpe:mo.golpe,luces:L,cab:moCab(),color:mo.color,prisma:mo.prisma,ejec:[...(mo.strobe?ejDe("ejec"):[]),...(las?ejDe("laser"):[])],despues:l||null,amp:mo.panAmp,tilt:mo.tiltC,...extra})}
const corteYa=()=>{const L=moLuces();if(L.length)orden("momento",{accion:"corte",luces:L})};
const ejeVa=(ax,h=moHeads())=>{return S.efectos.find(e=>e.tipo==="eje"&&e.eje===ax&&e.grupos.some(g=>h.includes(g)))};
const parEje=ax=>({centro:ax==="tilt"?mo.tiltC:0,amp:ax==="pan"?mo.panAmp:ax==="tilt"?mo.tiltAmp:0});
function eje(ax,forma,forzar,b=moCab()){const h=b.flat();if(!h.length)return aviso("En esa zona no hay cabezas (wash o beam).",true);const va=ejeVa(ax,h);if(va&&va.forma===forma&&!forzar)return orden("parar",{id:va.id});return orden("efecto",{tipo:"eje",eje:ax,forma,bloques:b,tiempos:mo.tiem,...parEje(ax),...(va&&mismos(va.grupos,h)?{id:va.id}:{})})}
function ejeQuieto(ax,val,h=moHeads()){if(!h.length)return aviso("En esa zona no hay cabezas (wash o beam).",true);orden("poner",{grupos:h,attr:ax,val:val??(ax==="tilt"?mo.tiltC:0)})}
let moT;const moAjusta=(ax,B)=>{clearTimeout(moT);moT=setTimeout(()=>{const b=B||moCab(),h=b.flat();(ax?[ax]:["pan","tilt","zoom"]).forEach(a=>{const v=ejeVa(a,h);if(v)eje(a,v.forma,true,b)})},120)};
function olaPisos(){const Z=moZ(),P=[];Z.forEach(z=>{const k=mo.zonas.size&&new Set(Z.map(x=>x.piso)).size<2?z.nombre:(z.piso||z.nombre);let b=P.find(x=>x[0]===k);if(!b)P.push(b=[k,[]]);b[1].push(...idsZ(z,t=>!NOLUZ.test(t)))});const bl=P.map(x=>x[1]).filter(b=>b.length);if(bl.length<2)return aviso("Elige dos pisos o zonas o más.",true);const va=S.efectos.find(e=>e.tipo==="olazonas");if(va)return orden("parar",{id:va.id});orden("efecto",{tipo:"olazonas",bloques:bl,tiempos:mo.tiem,min:0,max:100})}
function strobeYa(){const L=moLuces();const va=S.efectos.find(e=>e.tipo==="strobe"&&e.grupos.some(g=>L.includes(g)));if(va)return orden("parar",{id:va.id});if(L.length)orden("efecto",{tipo:"strobe",grupos:L,tiempos:.25,min:0,max:100})}
function prismaYa(){const h=moHeads(),cab=C.cabezas||{};if(!h.length)return;const on=h.every(n=>suyo(n,"prisma")===(cab.pd??50));orden("poner",{grupos:h,attr:"prisma",val:on?(cab.pf??0):(cab.pd??50)})}
function cumplePrepara(){const L=moLuces(),c=pColor(/orange|amber|naranja|cto|warm|ambar|ámbar/i)||pColor(/yellow|amarill/i);if(!L.length)return;orden("soltar",{grupos:L});orden("poner",{grupos:L,attr:"dim",val:25,junto:true});if(c)orden("poner",{grupos:L,attr:"p4",val:c.n,junto:true});if(mo.cumPos&&moHeads().length)orden("poner",{grupos:moHeads(),attr:"p2",val:mo.cumPos,junto:true})}
function cumpleAhora(){const w=pColor(/white|blanco/i),c0=mo.color,d=mo.desp;mo.color=w?w.n:0;mo.desp="";lanzaDrop(0,false,{golpe:8});mo.color=c0;mo.desp=d}
const PCOL=()=>Object.fromEntries(C.presets.filter(p=>p.tipo==="4").map(p=>[p.n,colorDe(p.nombre)[0]||"#fff"]));
function pAhora(){const ids=[...new Set([...moLuces(),...moHeads()])],Z=moZ(),cuantas=ZL().length;const pis=[...new Set(Z.map(z=>z.piso||z.nombre))],todoPiso=pis.every(pi=>ZL().filter(z=>(z.piso||z.nombre)===pi).every(z=>mo.zonas.has(z.nombre)));$("#motit").textContent="Ahora en "+(!mo.zonas.size?"todo el lugar":Z.length<=2?Z.map(z=>z.nombre).join(" y "):todoPiso&&pis.length<=2?pis.join(" y "):Z.length+" zonas");
 const ch=[],chip=(t,f,extra)=>ch.push(el("span",{class:"chipa"+(extra||"")},t,...(f?[el("button",{class:"libre","aria-label":"Quitar "+t,title:"Quitar",onclick:f},"×")]:[])));
 if(S.mom&&S.mom.tipo)ch.push(el("span",{class:"chipa mo",id:"mochm"},el("b",{id:"mocnt"},"Drop"),el("button",{class:"libre",onclick:()=>orden("momento",{accion:"parar"})},"Cancelar")));
 S.efectos.filter(e=>e.grupos.some(g=>ids.includes(g))).forEach(e=>chip(nomEf(e)+(e.grupos.some(g=>!ids.includes(g))?" · y otras zonas":""),()=>orden("parar",{id:e.id})));
 const B=S.base.filter(([g])=>ids.includes(g)),vals=a=>[...new Set(B.filter(b=>b[1]===a).map(b=>b[2]))],rango=(v,u)=>v.length===1?v[0]+u:Math.min(...v)+"–"+Math.max(...v)+u;
 {const v=vals("dim");if(v.length)chip("Intensidad "+rango(v," %"),0," fijo")}{const v=vals("p4");if(v.length)chip("Color "+v.map(n=>nomP("4",n)).join(", "),0," fijo")}{const v=vals("p2");if(v.length)chip("Posición "+v.map(n=>nomP("2",n)).join(", "),0," fijo")}
 [["pan","Pan","°"],["tilt","Tilt","°"],["zoom","Zoom","°"],["prisma","Prisma",""]].forEach(([a,n,u])=>{const v=vals(a);if(v.length)chip(n+" "+rango(v,u),0," fijo")});
 if(!ch.length)ch.push(el("span",{class:"nota",style:"margin:0"},"La app no tiene nada aquí: estas luces siguen lo que mande la consola."));
 $("#mochips").replaceChildren(...ch);$("#mosol").style.display=ch.length&&(B.length||S.efectos.some(e=>e.grupos.some(g=>ids.includes(g))))?"":"none";
 $("#motira").replaceChildren(...moLuces().map(n=>{const i=el("i");i._n=n;i.title=(LAMP[-n]&&(LAMP[-n].nombre||LAMP[-n].tipo+" "+(-n)))||n;return i}));pMoReloj()}
function pMoReloj(){const m=S.mom,c=$("#mocnt"),p=pos();let fase="";if(m&&m.tipo){const f=Math.max(0,m.faltan-(p-S.pos)),sub=m.sub||0;fase=m.tipo==="corte"?"corte":f<=0?"golpe":sub&&f<=1?"corte":"subida";if(c){c.textContent=m.tipo==="corte"?"Negro":f<=0?"¡DROP!":(f>sub&&sub?"Drop en "+Math.ceil(f)+" · esperando el 1":"Drop en "+Math.ceil(f));$("#mochm").classList.toggle("ya",f<=0)}}
 const D={},K={};S.base.forEach(([g,a,v])=>{if(a==="dim")D[g]=v;if(a==="p4")K[g]=v});S.efectos.forEach(e=>{if(MOVS.includes(e.tipo)||CABS.includes(e.tipo))return;const v=valores(e,e.grupos.length,p,S.bpm);e.grupos.forEach((g,i)=>(ESC.includes(e.tipo)?K:D)[g]=v[i])});
 const ML=m&&m.tipo?new Set(moLuces()):null,PC=pColor._c||(pColor._c=PCOL());$$("#motira i").forEach(i=>{let d=D[i._n],k=K[i._n];if(ML&&ML.has(i._n)&&fase==="corte")d=0;else if(ML&&ML.has(i._n)&&fase==="golpe")d=100;const nada=d==null&&k==null;i.className=nada?"no":"";i.style.background=nada?"":PC[k]||"#fff";i.style.opacity=nada?1:Math.max(.12,(d??100)/100)})}
function pMomentos(){if(!$("#mopis"))return;pColor._c=null;[...mo.zonas].forEach(n=>LUG.some(z=>z.nombre===n)||mo.zonas.delete(n));
 $("#mopis").replaceChildren(LUG.length?pickPiso(z=>mo.zonas.has(z.nombre),moCambia,{on:!mo.zonas.size,solo:!mo.zonas.size,f:()=>{mo.zonas.clear();pMomentos()}}):el("p",{class:"nota"},"Escribe tus zonas en Ajustes → Zonas y luces del lugar."));
 const b=(t,on,f,cl)=>el("button",{class:"libre"+(cl?" "+cl:""),"aria-pressed":!!on,onclick:f},t),fila=(n,...x)=>el("div",{class:"mof"},el("span",{class:"mol"},n),el("div",{class:"mob"},...x)),
  rg=(n,min,max,v,f,ax)=>el("label",{class:"mor"},n,(()=>{const r=el("input",{type:"range",min,max,value:v,"aria-label":n,oninput:()=>{f(+r.value);r.nextSibling.textContent=r.value+"°";moAjusta(ax)}});return r})(),el("small",{},v+"°")),
  h=moHeads(),fijo=(ax,val)=>!ejeVa(ax)&&h.length>0&&h.every(n=>suyo(n,ax)===val),cab=C.cabezas||{},vis=new Set(),cols=coloresP().filter(p=>{const c=colorDe(p.nombre)[0];return!vis.has(c)&&vis.add(c)});
 const ejeF=(ax,lab)=>FORM.map(([f,n])=>{const v=ejeVa(ax);return b(lab?lab[f]:n,v&&v.forma===f,()=>eje(ax,f))});
 const sl=el("select",{"aria-label":"Después del drop",onchange:()=>mo.desp=sl.value},el("option",{value:""},"Al terminar: como estaba"),...C.looks.map(l=>el("option",{value:l.id},"Al terminar: "+l.nombre)));sl.value=mo.desp;
 const ps=C.presets.filter(p=>p.tipo==="2"),sp=el("select",{"aria-label":"Posición del cumpleañero",onchange:()=>mo.cumPos=+sp.value},el("option",{value:0},"Cabezas: no moverlas"),...ps.map(p=>el("option",{value:p.n},"Cabezas a: "+p.nombre)));sp.value=mo.cumPos;
 const rr=()=>{pMomentos()};
 $("#mog").replaceChildren(
  fila("Drop",b("8",0,()=>lanzaDrop(8),"num"),b("16",0,()=>lanzaDrop(16),"num"),b("32",0,()=>lanzaDrop(32),"num"),b("Ya",0,()=>lanzaDrop(0),"go"),b("Negro",0,corteYa),b("⚙",mo.op,()=>{mo.op=!mo.op;rr()},"gear")),
  ...(mo.op?[el("div",{class:"moop"},el("div",{class:"mob"},b("Sin color",!mo.color,()=>{mo.color=0;rr()}),...cols.map(p=>el("button",{class:"libre sw",title:p.nombre,"aria-label":p.nombre,"aria-pressed":mo.color===p.n,style:"background:"+colorDe(p.nombre)[0],onclick:()=>{mo.color=p.n;rr()}}))),
   el("div",{class:"mob"},b("Strobe",mo.strobe,()=>{mo.strobe=!mo.strobe;pref("moStrobe",mo.strobe?"1":"0");rr()}),b("Láser",mo.laser,()=>{mo.laser=!mo.laser;rr()}),b("Prisma",mo.prisma,()=>{mo.prisma=!mo.prisma;pref("moPrisma",mo.prisma?"1":"0");rr()}),...[[2,"Golpe ½"],[4,"1 compás"],[8,"2"],[16,"4"]].map(([v,t])=>b(t,mo.golpe===v,()=>{mo.golpe=v;pref("moGolpe",v);rr()})),sl))]:[]),
  fila("Pan",b("Quieto",fijo("pan",0),()=>ejeQuieto("pan",0)),...ejeF("pan"),rg("Abre",0,180,mo.panAmp,v=>{mo.panAmp=v;pref("moPanAmp",v)},"pan")),
  fila("Tilt",b("Quieto",fijo("tilt",mo.tiltC),()=>ejeQuieto("tilt")),...ejeF("tilt"),rg("Altura",-90,90,mo.tiltC,v=>{mo.tiltC=v;pref("moTilt",v)},"tilt"),rg("Abre",0,90,mo.tiltAmp,v=>{mo.tiltAmp=v;pref("moTiltAmp",v)},"tilt")),
  fila("Zoom",b("Fino",fijo("zoom",cab.zc??4),()=>ejeQuieto("zoom",cab.zc??4)),b("Abierto",fijo("zoom",cab.za??40),()=>ejeQuieto("zoom",cab.za??40)),...ejeF("zoom",FZ)),
  fila("Luz",b("Strobe",S.efectos.some(e=>e.tipo==="strobe"&&e.grupos.some(g=>moLuces().includes(g))),strobeYa),b("Ola entre pisos",S.efectos.some(e=>e.tipo==="olazonas"),olaPisos),b("Prisma",h.length>0&&h.every(n=>suyo(n,"prisma")===(cab.pd??50)),prismaYa)),
  fila("Ritmo",...[[.25,"¼"],[.5,"½"],[1,"1"],[2,"2"],[4,"4"]].map(([v,t])=>b(t,mo.tiem===v,()=>{mo.tiem=v;pref("moTiem",v);moAjusta();rr()},"num")),el("small",{class:"nota",style:"margin:0 0 0 6px"},"tiempos por paso")),
  fila("Cumple",sp,b("Preparar",0,cumplePrepara),b("¡Ahora!",0,cumpleAhora,"go")));
 pAhora();estados()}
$("#mosol").onclick=()=>{const ids=[...new Set([...moLuces(),...moHeads()])];if(ids.length)orden("soltar",{grupos:ids})};
const cabFig=t=>{const m={abanico:["pan","abanico"],tijeras:["pan","tijeras"],barrido:["pan","barrido"],locura:["pan","locura"],olacab:["tilt","tijeras"],zoomritmo:["zoom","barrido"]}[t];if(m)eje(...m)};

function pCab(){const c=C.cabezas||{},inp=(k,n,t)=>{const i=el("input",{id:"cab_"+k,value:c[k]??"","aria-label":n,style:"max-width:200px",...(t?{type:"number"}:{})});return[el("span",{},n),i]},ch=el("input",{type:"checkbox",id:"cab_lim"});ch.checked=!!C.limitar;
 $("#ajcab").replaceChildren(...inp("pan","Pan"),...inp("tilt","Tilt"),...inp("zoom","Zoom"),...inp("prisma","Prisma"),...inp("zc","Zoom fino (°)",1),...inp("za","Zoom abierto (°)",1),...inp("pd","Prisma dentro",1),...inp("pf","Prisma fuera",1),...inp("ejec","Ejecutores del strobe"),...inp("laser","Ejecutor del láser"),el("span",{},"Destellos"),el("label",{class:"fila"},ch,"Limitar a 3 por segundo"))}
$("#gcab").onclick=async()=>{const v=k=>$("#cab_"+k).value.trim(),n=k=>+$("#cab_"+k).value;try{C=(await api("config",{limitar:$("#cab_lim").checked,cabezas:{pan:v("pan"),tilt:v("tilt"),zoom:v("zoom"),prisma:v("prisma"),zc:n("zc"),za:n("za"),pd:n("pd"),pf:n("pf"),ejec:v("ejec"),laser:v("laser")}})).config;pCab();pMomentos();aviso("Guardado.",true)}catch(e){aviso(e.message)}};
$("#lattr").onclick=()=>{manda("List Attribute");aviso("Mira la respuesta en Comandos.",true)};
/* mesa: perillas, cabezas, pads y los demás pisos */
(()=>{$("#pdim").append($("#dim").parentElement);const t={},k=(a,n,min,max)=>{const r=el("input",{type:"range",id:"k"+a,min,max,value:0,"aria-label":n,oninput:()=>{r.nextSibling.textContent=r.value+"°";clearTimeout(t[a]);t[a]=setTimeout(()=>{const h=headsSel();if(h.length)orden("poner",{grupos:h,attr:a,val:+r.value})},120)}});return el("label",{class:"pk"},n,r,el("output",{},"0°"))},pz=v=>()=>{const h=headsSel();if(h.length)orden("poner",{grupos:h,attr:"prisma",val:v()})};
 $("#pcab").append(k("pan","Pan",-270,270),k("tilt","Tilt",-135,135),k("zoom","Zoom",0,60),el("div",{class:"fila pkb"},el("button",{class:"chi",onclick:pz(()=>(C.cabezas||{}).pd??50)},"Prisma"),el("button",{class:"chi",onclick:pz(()=>(C.cabezas||{}).pf??0)},"Sin prisma")));pPer()})();
function bloquesSel(){const h=headsSel();if(!h.length)return[];const u=new Set(),B=LUG.map(z=>ordenaPos(idsZ(z).filter(n=>h.includes(n)&&!u.has(n)&&u.add(n)))).filter(b=>b.length),r=h.filter(n=>!u.has(n));if(r.length)B.push(r);return B}
function pCabSel(P){const B=bloquesSel(),h=B.flat(),cab=C.cabezas||{};if(!h.length){P.replaceChildren(el("p",{class:"nota"},"Elige wash o beam en el plano: son las luces que se mueven."));return}
 const b=(t,on,f,cl)=>el("button",{class:"libre"+(cl?" "+cl:""),"aria-pressed":!!on,onclick:f},t),fila=(n,...x)=>el("div",{class:"mof"},el("span",{class:"mol"},n),el("div",{class:"mob"},...x)),
  rg=(n,min,max,v,f,ax)=>el("label",{class:"mor"},n,(()=>{const r=el("input",{type:"range",min,max,value:v,"aria-label":n,oninput:()=>{f(+r.value);r.nextSibling.textContent=r.value+"°";moAjusta(ax,bloquesSel())}});return r})(),el("small",{},v+"°")),
  ejeF=(ax,lab)=>FORM.map(([f,n])=>{const v=ejeVa(ax,h);return b(lab?lab[f]:n,v&&v.forma===f,()=>eje(ax,f,false,bloquesSel()))});
 P.replaceChildren(el("p",{class:"nota",style:"margin:0 0 10px"},"Pan, tilt y zoom van por separado y se combinan. Cada zona abre su propio abanico, en el orden del plano."),el("div",{class:"mog"},
  fila("Pan",b("Quieto",0,()=>ejeQuieto("pan",0,h)),...ejeF("pan"),rg("Abre",0,180,mo.panAmp,v=>{mo.panAmp=v;pref("moPanAmp",v)},"pan")),
  fila("Tilt",b("Quieto",0,()=>ejeQuieto("tilt",undefined,h)),...ejeF("tilt"),rg("Altura",-90,90,mo.tiltC,v=>{mo.tiltC=v;pref("moTilt",v)},"tilt"),rg("Abre",0,90,mo.tiltAmp,v=>{mo.tiltAmp=v;pref("moTiltAmp",v)},"tilt")),
  fila("Zoom",b("Fino",0,()=>ejeQuieto("zoom",cab.zc??4,h)),b("Abierto",0,()=>ejeQuieto("zoom",cab.za??40,h)),...ejeF("zoom",FZ)),
  fila("Ritmo",...[[.25,"¼"],[.5,"½"],[1,"1"],[2,"2"],[4,"4"]].map(([v,t])=>b(t,mo.tiem===v,()=>{mo.tiem=v;pref("moTiem",v);moAjusta(null,bloquesSel());pPanel()},"num")))))}
const BANCOS={A:"Momentos",B:"Looks",C:"Botones del show",D:"Patrones"};
function enPiso(f){const zs=piso&&piso!=="*"&&piso!=="-"?LUG.filter(z=>planoDe(z)===piso).map(z=>z.nombre):[],a=new Set(mo.zonas),b=new Set(ri.zonas);mo.zonas=new Set(zs);ri.zonas=new Set(zs);try{return f()}finally{mo.zonas=a;ri.zonas=b}}
function pPads(){const P=$("#padsg");if(!P)return;const bk=PREF.banco||"A",dn=piso&&piso!=="*"&&piso!=="-"?piso:"todo el lugar";$$("#bancos button").forEach(b=>b.setAttribute("aria-pressed",b.dataset.b===bk));$("#banconom").textContent=BANCOS[bk]+(bk==="A"||bk==="D"?" · en "+dn:"");
 const pad=(n,d,f,on,cl)=>el("button",{class:"pad libre"+(cl?" "+cl:""),"aria-pressed":!!on,onclick:f},el("b",{},n),el("small",{},d)),vacio=t=>[el("p",{class:"nota"},t)];let L;
 if(bk==="A")L=[pad("Drop 8","subida y golpe al 1",()=>enPiso(()=>lanzaDrop(8)),0,"go"),pad("Drop 16","subida y golpe al 1",()=>enPiso(()=>lanzaDrop(16)),0,"go"),pad("Drop 32","subida larga",()=>enPiso(()=>lanzaDrop(32)),0,"go"),pad("Drop ya","golpe ahora",()=>enPiso(()=>lanzaDrop(0)),0,"go"),
  pad("Negro","1 tiempo",()=>enPiso(corteYa)),pad("Strobe","todas juntas",()=>enPiso(strobeYa),S.efectos.some(e=>e.tipo==="strobe")),pad("Ola entre pisos","de piso en piso",olaPisos,S.efectos.some(e=>e.tipo==="olazonas")),pad("Cumpleaños","golpe en blanco",()=>enPiso(cumpleAhora))];
 else if(bk==="B")L=C.looks.length?C.looks.map(l=>pad(l.nombre,l.momento||"Look",()=>lanza(l),S.look===l.id,lookLaser(l)?"peligro":"")):vacio("Aún no hay looks: arma uno y guárdalo con «Guardar look» en Corriendo.");
 else if(bk==="C")L=C.favoritos.length?C.favoritos.map(f=>{const x=bFav(f);x.classList.add("pad");return x}):vacio("Agrega humo, destellos o macros desde Patch → Ajustes → Botones del Show.");
 else L=pats().map(p=>pad(p.nombre,"Patrón al compás",()=>enPiso(()=>patVa()===p.id?paraPat():lanzaPat(p)),patVa()===p.id));
 P.replaceChildren(...L)}
$$("#bancos button").forEach(b=>b.onclick=()=>{pref("banco",b.dataset.b);pPads()});$("#soltar3").onclick=()=>orden("soltar",{});
function pOtros(){const O=$("#otros");if(!O)return;O.replaceChildren(el("h4",{},"Los demás pisos"),...planos().filter(p=>p!==piso&&IMG[p]).map(p=>{const ids=LUG.filter(z=>planoDe(z)===p).flatMap(z=>idsZ(z)),efs=S.efectos.filter(e=>e.grupos.some(g=>ids.includes(g))),fx=S.base.some(([g])=>ids.includes(g)),t=efs.length?efs.slice(0,2).map(e=>e.tipo==="eje"?nomEf(e):NEF[e.tipo]).join(" · "):fx?"Valores fijos de la app":"Sigue la consola";
  return el("button",{class:"otro",onclick:()=>{piso=p;pMapa()}},el("img",{src:IMG[p].src,alt:"",draggable:"false"}),el("span",{},el("b",{},p),el("small",{class:efs.length||fx?"va":""},t)))}))}
function moTxt(){const m=S.mom;if(!m||!m.tipo)return"";const f=Math.max(0,m.faltan-(pos()-S.pos)),sub=m.sub||0;return m.tipo==="corte"?"Negro":f<=0?"¡DROP!":f>sub&&sub?"Drop en "+Math.ceil(f)+" · esperando el 1":"Drop en "+Math.ceil(f)}
function ver(s){if(s==="momentos")pMomentos();if(s!=="crear")finPrueba();if(s==="vivo"){calculaPos();pMini()}$$("section").forEach(x=>x.classList.toggle("ver",x.id===s));modoUI=s==="crear"?(moviendo?"prog":"show"):SECMODO[s]||modoUI;ultimo[modoUI]=s;pSub(s);$("main").scrollTop=0}
const SECMODO={crear:"show",vivo:"show",momentos:"show",compas:"prog",luces:"patch",consola:"patch",ajustes:"patch"},ultimo={};let modoUI="show";
function pSub(s){$$("#sub button").forEach(b=>{b.classList.toggle("fuera",b.dataset.m!==modoUI);b.setAttribute("aria-current",b.dataset.s===s&&!!b.dataset.a===!!moviendo)});$$("#modos button").forEach(b=>b.setAttribute("aria-selected",b.dataset.m===modoUI))}
$$("#sub button").forEach(b=>b.onclick=()=>{if(b.dataset.a){ver("crear");if(!moviendo)acomoda(true);return pSub("crear")}if(moviendo&&b.dataset.s==="crear")acomoda(false);ver(b.dataset.s)});
$$("#modos button").forEach(b=>b.onclick=()=>{const m=b.dataset.m;if(moviendo&&m!=="prog")acomoda(false);modoUI=m;const t=ultimo[m]||{show:"crear",prog:"compas",patch:"ajustes"}[m];if(t==="crear"&&m==="prog"){ver("crear");if(!moviendo)acomoda(true);return pSub("crear")}ver(t)});
let leyendo=false;
async function conecta(d){const b=[$("#bcon"),$("#bdemo")];b.forEach(x=>x.disabled=true);$("#bcon").textContent="Conectando…";try{const r=await api("conectar",d);vex={};gm.pinta(null);finNegro();carga(r.config);if(!r.ok)aviso(r.error||"No se pudo conectar.");else{aviso("");await sondeo();if(!C.grupos.length||!C.efectos.length)await importa();ver(C.grupos.length?"vivo":"ajustes")}}catch(e){aviso(e.message)}b.forEach(x=>x.disabled=false);$("#bcon").textContent="Conectar"}
$("#fcon").onsubmit=e=>{e.preventDefault();conecta({ip:$("#ip").value,usuario:$("#usuario").value,clave:$("#clave").value})};
$("#bdemo").onclick=()=>conecta({demo:true});
$("#bdes").onclick=async()=>{try{carga((await api("desconectar")).config);sondeo()}catch(e){aviso(e.message)}};
async function importa(){const o=$("#impres");leyendo=true;$("#bimp").disabled=true;o.textContent="Leyendo el show…";try{const r=await api("importar",{pagina:+$("#pag").value});carga(r.config);const n=r.cuenta;o.textContent=n.grupos+n.macros+n.presets+n.ejecutores?`${n.grupos} grupos, ${n.presets} presets, ${n.efectos} efectos, ${n.ejecutores} ejecutores, ${n.macros} macros`:"No llegó ningún nombre. Mira la respuesta en Comandos y revisa los permisos del usuario."}catch(e){o.textContent="";aviso(e.message)}leyendo=false;estados()}
$("#bimp").onclick=importa;
$("#buscar").onclick=async()=>{const b=$("#buscar");b.disabled=true;$("#actmsg").textContent="Buscando…";try{await api("buscar");await sondeo()}catch(e){aviso(e.message)}b.disabled=false};
$("#nueva").onclick=async()=>{if(!confirm("La app se reinicia y tendrás que conectarte otra vez. Los efectos se detienen y las luces quedan fijas.\n\n¿Reiniciar ahora?"))return;try{await api("reiniciar");aviso("Actualizando…",true)}catch(e){aviso(e.message)}};
/* luces */
let INF=null,fu="";const dir=d=>d[0]+"."+String(d[1]).padStart(3,"0");
let copiado=false;async function corrige(d,msg){if(E.estado!=="conectado")return aviso("Conéctate a la consola para corregir.",true);if(!copiado){if(!confirm("Antes de corregir guardo una copia del show en la consola, con la fecha en el nombre. La consola sigue trabajando en esa copia.\n\n¿Sigo?"))return;try{const r=await api("copia");copiado=true;aviso("Copia guardada: "+r.nombre,true);await new Promise(r=>setTimeout(r,1500))}catch(e){return aviso(e.message)}}
 try{const r=await api("arreglar",d);carga(r.config);aviso(msg,true);pRev()}catch(e){aviso(e.message)}}
const llano=t=>t.normalize("NFD").replace(/[\u0300-\u036f]/g,"").trim().toLowerCase();let hechos=new Set();
function pRev(){const R=$("#rev");if(!INF)return R.replaceChildren();const T=[],caja=(t,d,...h)=>T.push(el("div",{class:"caja mal"},el("h4",{},t),el("p",{},d),...h)),L=INF.luces,num=x=>x.id+(x.nombre?" "+x.nombre:""),ids=new Set(L.map(x=>x.id));
 const sd=L.filter(x=>!x.dirs.length);if(sd.length)caja(sd.length===1?"Una luz no tiene dirección DMX":sd.length+" luces no tienen dirección DMX",sd.map(num).join(", ")+". Nunca van a prender. Si no existen, bórralas en la consola: Setup → Patch & Fixture Schedule. Si existen, ponles ahí su dirección.");
 if(INF.avisos.length)caja("Direcciones que se cruzan",INF.avisos.join(" ")+" Revisa en la luz qué dirección y modo tiene.");
 const fa=Object.keys(LAMP).map(Number).filter(n=>!ids.has(n));if(fa.length)caja("Luces de tus zonas que no están en la consola",fa.join(", ")+". Corrige los números en Ajustes → Zonas y luces del lugar.");
 const so=LUG.length?L.filter(x=>x.dirs.length&&!LAMP[x.id]&&!/humo|haze|smoke|resolume|\bres\b|canal|video|fog/i.test(x.nombre+" "+x.tipo+" "+x.capa)):[];if(so.length)caja("Luces que no están en ninguna zona",so.map(num).join(", ")+". Agrégalas en Ajustes → Zonas y luces del lugar para verlas en el plano.");
 const U={};L.forEach(x=>x.dirs.length&&(U[x.dirs[0][0]]=(U[x.dirs[0][0]]||0)+x.canales));Object.entries(U).filter(x=>x[1]>=460).forEach(([u,n])=>caja("El universo "+u+" está casi lleno","Usa "+n+" de 512 canales. Pon las luces nuevas en otro universo."));
 const gr=C.grupos.map(g=>{const Z=LUG.filter(z=>llano(z.nombre)===llano(g.nombre)||llano(z.piso)===llano(g.nombre));return[g,Z.flatMap(z=>idsZ(z,t=>!NOLUZ.test(t))).map(n=>-n)]}).filter(([g,i])=>i.length&&!hechos.has(g.n));
 if(gr.length)caja("Grupos de piso o zona","No puedo leer qué luces tiene cada grupo, pero puedo rehacerlos con las luces de tus zonas, sin láser ni humo. Si un grupo ya funciona bien, déjalo.",...gr.map(([g,i])=>el("div",{class:"fila"},el("code",{},"Grupo "+g.n),el("span",{style:"flex:1;min-width:180px"},g.nombre+": "+nombres(i.map(n=>-n))),el("button",{class:"chi",onclick:()=>confirm("El grupo «"+g.nombre+"» va a quedar solo con:\n\n"+i.join(", ")+"\n\n¿Lo rehago?")&&(hechos.add(g.n),corrige({tipo:"grupo",n:g.n,ids:i},"Grupo "+g.nombre+" rehecho. Pruébalo."))},"Rehacer"))));
 const fila=(obj,nom,extra)=>{const i=el("input",{placeholder:"Nombre nuevo",maxlength:40,"aria-label":"Nombre para "+obj});return el("div",{class:"fila"},el("code",{},obj),...extra,i,el("button",{class:"chi",onclick:()=>i.value.trim()?corrige({tipo:"nombre",obj,texto:i.value},obj+" ahora se llama "+i.value.trim()+"."):aviso("Escribe el nombre.",true)},"Guardar"))};
 const ex=C.ejecutores.filter(x=>/^(exec(utor)?)?\s*[\d.]*$/i.test(x.nombre.trim()));if(ex.length)caja(ex.length===1?"Un ejecutor sin nombre":ex.length+" ejecutores sin nombre","Lánzalos para ver qué hacen y ponles nombre.",...ex.map(x=>fila("Executor "+x.p+"."+x.n,"",[el("button",{class:"chi lim",onclick:()=>okLaserN()&&manda("Go Executor "+x.p+"."+x.n)},"Go"),el("button",{class:"chi lim",onclick:()=>manda("Off Executor "+x.p+"."+x.n)},"Off")])));
 const pr=C.presets.filter(p=>sinNombre(p)&&!(p.tipo==="1"));if(pr.length){const d=el("details",{},el("summary",{},"Ver los "+pr.length));pr.forEach(p=>d.append(fila("Preset "+p.tipo+"."+p.n,"",[el("span",{style:"min-width:70px"},TP["p"+p.tipo]||"")])));caja(pr.length===1?"Un preset sin nombre":pr.length+" presets sin nombre","Con nombre los encuentras rápido en Crear.",d)}
 const no={};C.presets.filter(p=>p.tipo==="4"&&!sinNombre(p)).forEach(p=>(no[llano(p.nombre)]=no[llano(p.nombre)]||[]).push("4."+p.n));const re=Object.entries(no).filter(x=>x[1].length>1);if(re.length)caja("Colores con el mismo nombre",re.map(([n,x])=>n+" ("+x.join(", ")+")").join("; ")+". Cámbiale el nombre a uno o borra el que sobre en la consola.");
 R.replaceChildren(...(T.length?[el("p",{class:"nota",style:"margin:0"},T.length===1?"Encontré una cosa por revisar.":"Encontré "+T.length+" cosas por revisar."),...T]:[el("div",{class:"caja bien"},el("h4",{},"Todo en orden"),el("p",{style:"margin:0"},"No encontré errores en el show."))]));estados()}
$("#lleer").onclick=async()=>{const b=$("#lleer");b.disabled=true;b.textContent="Leyendo…";$("#lmsg").textContent="Leyendo el patch. Puede tardar hasta un minuto.";try{INF=(await api("luces")).informe;fu="";$("#lmsg").textContent="Show: "+(INF.show||"sin nombre")+". Leído el "+INF.fecha+"."}catch(e){$("#lmsg").textContent=e.message}b.textContent=INF?"Revisar otra vez":"Revisar show";b.disabled=false;pLuces();pRev()};
$("#lword").onclick=async()=>{try{const r=await api("informe");aviso("Informe guardado en tu carpeta ADC-DMX: "+r.ruta.split("/").pop(),true)}catch(e){aviso(e.message)}};
function pLuces(){$("#lword").style.display=INF?"":"none";if(!INF)return;const L=INF.luces,us=[...new Set(L.filter(x=>x.dirs.length).map(x=>x.dirs[0][0]))].sort((a,b)=>a-b),sin=L.filter(x=>!x.dirs.length).length;
 const d=(n,t)=>el("div",{},el("b",{},n),t),ver=L.filter(x=>fu===""||(fu==="sin"?!x.dirs.length:x.dirs.some(y=>y[0]===fu)));
 $("#lres").replaceChildren(el("div",{class:"datos"},d(L.length,"luces"),d(us.length,us.length===1?"universo":"universos"),d(sin,"sin dirección")),
  ...(INF.avisos.length?[el("div",{class:"avs"},el("b",{},"Para revisar"),el("ul",{},...INF.avisos.map(a=>el("li",{},a))))]:[]),
  el("div",{class:"tabs",style:"max-width:720px;overflow-x:auto"},...[["","Todas"],...us.map(u=>[u,"Universo "+u]),...(sin?[["sin","Sin dirección"]]:[])].map(([k,n])=>el("button",{style:"white-space:nowrap","aria-selected":fu===k,onclick:()=>{fu=k;pLuces()}},n))),
  el("table",{},el("thead",{},el("tr",{},...["Dirección","Canales","ID","Nombre","Tipo","Capa"].map(h=>el("th",{},h)))),el("tbody",{},...ver.map(x=>el("tr",{},el("td",{class:"d"},x.dirs.length?dir(x.dirs[0]):"—"),el("td",{class:"n"},x.canales||"—"),el("td",{class:"n"},(x.clase==="F"?"":"Ch ")+x.id),el("td",{},x.nombre||"—"),el("td",{},x.tipo||"—"),el("td",{},x.capa||"—"))))))}
/* zonas, copia, rapidez, iPad */
$("#glugar").onclick=async()=>{const q=leeLugar($("#lugar").value),o=$("#lugarmsg");if(q.mal.length)return o.textContent="Revisa la línea "+q.mal.join(", ")+". Puede ser el formato o una luz repetida.";$("#lugar").blur();vista="mapa";try{carga((await api("config",{lugar:$("#lugar").value})).config);o.textContent=q.Z.length?q.Z.length+" zonas y "+Object.keys(q.M).length+" luces. Míralas en Crear.":"Sin zonas."}catch(e){o.textContent=e.message}};
$("#copia").onclick=async()=>{if(!confirm("La consola va a guardar el show con un nombre nuevo y a seguir trabajando en esa copia.\n\n¿Guardar copia?"))return;try{const r=await api("copia");aviso("Comando enviado. El show debe llamarse ahora «"+r.nombre+"»: compruébalo en la consola.",true)}catch(e){aviso(e.message)}};
function pRapidez(){$("#ritmo").replaceChildren(...[[50,"Normal"],[100,"Alta"],[200,"Máxima"]].map(([v,n])=>el("button",{"aria-pressed":(C.ritmo||50)===v,onclick:async()=>{try{C=(await api("config",{ritmo:v})).config;pRapidez()}catch(e){aviso(e.message)}}},n)))}
/* código QR, versión 3 con corrección M: caben 42 letras */
function qr(t){const N=29,d=[...new TextEncoder().encode(t)];if(d.length>42)return null;let bits="0100"+d.length.toString(2).padStart(8,"0")+d.map(x=>x.toString(2).padStart(8,"0")).join("");bits+="0".repeat(Math.min(4,352-bits.length));bits+="0".repeat(-bits.length&7);const W=bits.match(/.{8}/g).map(x=>parseInt(x,2));for(let i=0;W.length<44;i++)W.push(i%2?17:236);
 const mul=(a,b)=>{let z=0;for(let i=7;i>=0;i--){z=z<<1^(z>>7)*285;z^=(b>>i&1)*a}return z},gen=Array(26).fill(0);gen[25]=1;let raiz=1;for(let i=0;i<26;i++){for(let j=0;j<26;j++){gen[j]=mul(gen[j],raiz);if(j<25)gen[j]^=gen[j+1]}raiz=mul(raiz,2)}const R=Array(26).fill(0);W.forEach(b=>{const f=b^R.shift();R.push(0);gen.forEach((c,i)=>R[i]^=mul(c,f))});const T=[...W,...R];
 const M=[...Array(N)].map(()=>Array(N).fill(false)),F=M.map(x=>x.slice()),pon=(x,y,v)=>{if(x>=0&&y>=0&&x<N&&y<N){M[y][x]=!!v;F[y][x]=true}};for(let i=0;i<N;i++){pon(6,i,i%2===0);pon(i,6,i%2===0)}
 [[3,3],[N-4,3],[3,N-4]].forEach(([a,b])=>{for(let y=-4;y<5;y++)for(let x=-4;x<5;x++){const k=Math.max(Math.abs(x),Math.abs(y));pon(a+x,b+y,k!==2&&k!==4)}});for(let y=-2;y<3;y++)for(let x=-2;x<3;x++)pon(22+x,22+y,Math.max(Math.abs(x),Math.abs(y))!==1);
 const formato=m=>{let e=m;for(let i=0;i<10;i++)e=e<<1^(e>>9)*1335;const b=(m<<10|e)^21522,g=i=>b>>i&1;for(let i=0;i<6;i++)pon(8,i,g(i));pon(8,7,g(6));pon(8,8,g(7));pon(7,8,g(8));for(let i=9;i<15;i++)pon(14-i,8,g(i));for(let i=0;i<8;i++)pon(N-1-i,8,g(i));for(let i=8;i<15;i++)pon(8,N-15+i,g(i));pon(8,N-8,1)};formato(0);
 let i=0;for(let c=N-1;c>=1;c-=2){if(c===6)c=5;for(let v=0;v<N;v++)for(let j=0;j<2;j++){const x=c-j,y=(c+1&2)===0?N-1-v:v;if(!F[y][x]){if(i<T.length*8)M[y][x]=!!(T[i>>3]>>(7-(i&7))&1);i++}}}
 const X=[(x,y)=>(x+y)%2,(x,y)=>y%2,(x,y)=>x%3,(x,y)=>(x+y)%3,(x,y)=>((x/3|0)+(y/2|0))%2,(x,y)=>x*y%2+x*y%3,(x,y)=>(x*y%2+x*y%3)%2,(x,y)=>((x+y)%2+x*y%3)%2],masc=m=>{for(let y=0;y<N;y++)for(let x=0;x<N;x++)if(!F[y][x]&&X[m](x,y)===0)M[y][x]=!M[y][x]};
 const pena=()=>{let z=0,n=0;const L=[...M,...M.map((_,x)=>M.map(f=>f[x]))].map(f=>f.map(v=>+v).join(""));L.forEach(f=>{(f.match(/0{5,}|1{5,}/g)||[]).forEach(q=>z+=q.length-2);for(let k=0;k<N-10;k++){const q=f.substr(k,11);if(q==="10111010000"||q==="00001011101")z+=40}});for(let y=0;y<N;y++)for(let x=0;x<N;x++){n+=M[y][x];if(x&&y&&M[y][x]===M[y-1][x]&&M[y][x]===M[y][x-1]&&M[y][x]===M[y-1][x-1])z+=3}return z+10*Math.floor(Math.abs(n*20-N*N*10)/(N*N))};
 let mejor=0,min=1e9;for(let m=0;m<8;m++){masc(m);formato(m);const z=pena();if(z<min){min=z;mejor=m}masc(m)}masc(mejor);formato(mejor);let p="";M.forEach((f,y)=>f.forEach((v,x)=>{if(v)p+=`M${x+4} ${y+4}h1v1h-1z`}));
 const q=el("div",{class:"qr",role:"img","aria-label":"Código QR para entrar desde el iPad o celular"});q.innerHTML=`<svg viewBox="0 0 37 37" shape-rendering="crispEdges"><path fill="#fff" d="M0 0h37v37H0z"/><path fill="#111" d="${p}"/></svg>`;return q}
let firmaR="";function pRemoto(r){const f=JSON.stringify(r);if(REM||!r||f===firmaR)return;firmaR=f;$("#rem0").replaceChildren(...(r.activo&&/127\.0\.0\.1/.test(r.url)?[el("p",{class:"nota"},"Este Mac no está en ninguna red. Conéctalo al WiFi o al cable del trabajo.")]:r.activo?[el("p",{style:"margin:0 0 10px"},"Escanea con la cámara y entras directo. El otro equipo debe estar en la misma red que este Mac."),qr(r.url+"/#"+r.pin)||"",el("p",{style:"margin:12px 0 6px"},"O abre ",el("code",{},r.url)," y escribe el PIN:"),el("div",{class:"pin"},r.pin),el("p",{class:"nota"},"Quien vea el código puede manejar las luces: no lo dejes a la vista. La conexión no va cifrada: úsala solo en la red del trabajo, nunca en la de invitados.")]:[]),el("button",{onclick:async()=>{try{pRemoto((await api("remoto",{activo:!r.activo})).remoto)}catch(e){aviso(e.message)}}},r.activo?"Apagar acceso":"Permitir acceso"))}
/* MIDI: lo alimenta la ventana de la app */
let mdev=null,apr=null;window.midiListo=d=>{mdev=d;pMidi()};
const DEST=()=>[["sig","Siguiente look"],["ant","Look anterior"],["atras","Deshacer"],["planb","Luz segura"],["tap","Marcar tempo"],["uno","El 1 es ahora"],["patpara","Parar patrón"],...pats().map(p=>["pat:"+p.id,"Patrón "+p.nombre]),["soltar","Soltar todo"],["tomar","Tomar control (sin preguntar)"],["drop8","Drop en 8 tiempos"],["drop16","Drop en 16 tiempos"],["drop32","Drop en 32 tiempos"],["dropya","Drop ya"],["corte","Negro 1 tiempo"],["mocancel","Cancelar drop"],["olapisos","Ola entre pisos"],["strobe","Strobe"],...["pan","tilt","zoom"].flatMap(a=>[["ej:"+a+":quieto",a[0].toUpperCase()+a.slice(1)+": quieto"],...FORM.map(([f,n])=>["ej:"+a+":"+f,a[0].toUpperCase()+a.slice(1)+": "+(a==="zoom"?FZ[f]:n)])]),["cabpara","Parar cabezas"],["vmas","Efectos más rápidos"],["vmenos","Efectos más lentos"],["auto","Parar automático"],...LUG.filter(z=>idsZ(z,t=>!NOLUZ.test(t)).length).map(z=>["zona:"+z.nombre,"Intensidad de "+z.nombre+" (fader)"]),...C.looks.map(l=>["look:"+l.id,"Look "+l.nombre]),...C.favoritos.map(f=>["fav:"+f.nombre,"Botón "+f.nombre])];
function pMidi(){const m=$("#midimsg"),q=$("#mdest"),v=q.value;m.textContent=mdev===null?"Esta función necesita la ventana nueva de la app: repite una vez el comando de instalación.":mdev.length?"Conectado: "+mdev.join(", ")+". Elige qué controlar, pulsa Asignar y mueve un control.":"No veo ningún controlador. Conéctalo por USB y ponlo en modo MIDI.";$("#midiadd").style.display=mdev&&mdev.length?"":"none";
 q.replaceChildren(...DEST().map(([k,n])=>el("option",{value:k},n)));if(v)q.value=v;$("#mapr").textContent=apr?"Mueve el control…":"Asignar control";const N=Object.fromEntries(DEST());
 $("#mlista").replaceChildren(...Object.entries(C.midi||{}).map(([k,d])=>el("div",{class:"it"},el("b",{},N[d]||"Ya no existe"),el("small",{},"Control "+k),el("button",{class:"chi lim",onclick:()=>{const x={...C.midi};delete x[k];guardaM(x)}},"Quitar"))))}
async function guardaM(x){try{C=(await api("config",{midi:x})).config;pMidi()}catch(e){aviso(e.message)}}
$("#mapr").onclick=()=>{apr=apr?null:$("#mdest").value;pMidi()};
window.midi=(s,n,v)=>{const suelto=(s&240)===128||(s&240)===144&&!v,k=((s&240)===128?s+16:s)+":"+n;if(apr){if(suelto)return;const d=apr;apr=null;return guardaM({...C.midi,[k]:d})}const d=(C.midi||{})[k];if(!d||E.estado!=="conectado")return;const x=d.slice(d.indexOf(":")+1);
 if(d.startsWith("zona:")){const z=LUG.find(z=>z.nombre===x);if(z)suave("z"+x,"poner",{grupos:idsZ(z,t=>!NOLUZ.test(t)),attr:"dim",val:Math.round(v/127*100)});return}
 if(d.startsWith("fav:")){const f=C.favoritos.find(f=>f.nombre===x);if(!f)return;if(/l[aá]ser/i.test(f.nombre))return suelto||aviso("El láser solo se prende con el mouse.",true);if(f.modo==="hold")return suelto?suelta():aprieta(document.createElement("i"),f.ejec);if(suelto||!v)return;return f.modo==="onoff"?manda("Go Executor "+f.ejec):f.confirmar||PELIGRO.test(f.cmd)?aviso("Ese botón pide confirmar: lánzalo con el mouse.",true):manda(f.cmd)}
 if(suelto||!v)return;if(d==="tap")return tap();if(d==="sig")return paso(1,true);if(d==="uno")return orden("uno",{});if(d==="patpara")return paraPat();if(d.startsWith("pat:")){const p=pats().find(p=>"pat:"+p.id===d);return p&&(patVa()===p.id?paraPat():lanzaPat(p))}if(d==="ant")return paso(-1,true);if(d==="planb")return planB();if(d==="atras")return S.atras&&S.atras.some(esLaser)?aviso("Eso tiene láser: deshazlo con el mouse.",true):orden("deshacer");if(d==="soltar")return orden("soltar",{});if(d==="tomar")return orden("tomar",{});{const m=d.match(/^drop(\d+|ya)$/);if(m)return lanzaDrop(m[1]==="ya"?0:+m[1],true)}if(d==="corte")return corteYa();if(d==="mocancel")return orden("momento",{accion:"parar"});if(d==="olapisos")return olaPisos();if(d==="strobe")return strobeYa();if(d==="cabpara"){const h=moHeads();return S.efectos.filter(e=>CABS.includes(e.tipo)&&e.grupos.some(g=>h.includes(g))).forEach(e=>orden("parar",{id:e.id}))}if(d.startsWith("cab:"))return cabFig(d.slice(4));if(d.startsWith("ej:")){const[,a,f]=d.split(":");return f==="quieto"?ejeQuieto(a,a==="zoom"?(C.cabezas||{}).zc:undefined):eje(a,f)}if(d==="vmas")return orden("vel",{paso:1});if(d==="vmenos")return orden("vel",{paso:-1});if(d==="auto")return orden("auto",{});const l=C.looks.find(l=>l.id===x);if(l)lookLaser(l)?aviso("Ese look tiene láser: lánzalo con el mouse.",true):S.look===l.id?orden("soltar",{}):orden("look",{...l,suave:+PREF.suave})};
/* comandos */
const hist=[];let hi=0;$("#cmd").addEventListener("paste",e=>{const t=(e.clipboardData.getData("text")||"").split(/[\r\n]+/).map(x=>x.trim()).filter(Boolean);if(t.length<2)return;e.preventDefault();if(confirm("¿Enviar estos "+t.length+" comandos, uno por uno?\n\n"+t.join("\n")))t.forEach(c=>{hist.push(c);manda(c)});hi=hist.length});$("#fcmd").onsubmit=e=>{e.preventDefault();const c=$("#cmd").value.trim();if(c&&corre(c)){hist.push(c);hi=hist.length;$("#cmd").value=""}};
$("#cmd").onkeydown=e=>{if(e.key==="ArrowUp"&&hi>0){e.preventDefault();$("#cmd").value=hist[--hi]}else if(e.key==="ArrowDown"&&hi<hist.length){e.preventDefault();$("#cmd").value=hist[++hi]||""}};
/* tempo */
let taps=[];function tap(){if(E.link&&E.link.listo)return aviso("El tempo lo está poniendo rekordbox. Para marcarlo a mano, apaga «Seguir a rekordbox» en Ritmo.",true);const t=performance.now();taps=taps.filter(x=>t-x<2500).slice(-7);if(taps.length&&t-taps[taps.length-1]>2000)taps=[];taps.push(t);if(taps.length>2)orden("bpm",{bpm:Math.max(30,Math.min(240,60000*(taps.length-1)/(t-taps[0]))),ahora:true})}
$("#tap").onpointerdown=tap;$("#tap").onkeydown=e=>{if((e.key==="Enter"||e.key===" ")&&!e.repeat)tap()};
$("#bpm").onchange=e=>{const v=+e.target.value;if(v)orden("bpm",{bpm:v});e.target.blur()};
addEventListener("keydown",e=>{if(e.key.toLowerCase()==="t"&&!e.repeat&&!e.metaKey&&!e.ctrlKey&&!e.altKey&&!/INPUT|SELECT/.test(e.target.tagName))tap()});
/* tempo con el micrófono: busca golpes graves y mide cada cuánto se repiten. Nada se graba ni sale del equipo */
const MICRO="__MICRO__"==="si";let oido=null;
function tempoDe(env,fr){const n=env.length,m=env.reduce((a,b)=>a+b,0)/n,x=env.map(v=>v-m),ac=l=>{let t=0;const a=Math.floor(l),f=l-a;for(let i=0;i+a+1<n;i++)t+=x[i]*(x[i+a]*(1-f)+x[i+a+1]*f);return t/(n-a)};let mejor=0,bp=0,tot=ac(0);if(!(tot>0))return null;
 for(let b=70;b<=180;b+=.25){const l=fr*60/b;if(l*4+2>n)continue;const p=(ac(l)+ac(l*2)*.8+ac(l*4)*.8)*Math.exp(-.5*Math.pow(Math.log2(b/122)/.6,2));if(p>mejor){mejor=p;bp=b}}if(!bp||mejor<tot*.25)return null;
 const l=fr*60/bp;let fase=0,mf=-1;for(let f=0;f<l;f+=.5){let t=0;for(let k=n-1-f;k>=0;k-=l)t+=env[Math.round(k)]||0;if(t>mf){mf=t;fase=f}}return{bpm:bp,hace:fase/fr}}
function callaOido(t){if(!oido)return;const o=oido;oido=null;o.flujo.getTracks().forEach(x=>x.stop());o.ctx.close();$("#oir").setAttribute("aria-pressed",false);$("#oir").textContent="Oír música";if(ene.on){ene.on=false;pRitmo()}else pReloj();if(t)aviso(t,true)}
$("#oir").onclick=async()=>{if(oido)return callaOido();if(!MICRO)return aviso("Para oír la música hay que reinstalar la app una vez con el comando de instalación.",true);if(!navigator.mediaDevices)return aviso("Este equipo no deja usar el micrófono.");
 try{const flujo=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:false,noiseSuppression:false,autoGainControl:false}}),ctx=new(window.AudioContext||window.webkitAudioContext)();await ctx.resume();const src=ctx.createMediaStreamSource(flujo),lp=ctx.createBiquadFilter(),sp=ctx.createScriptProcessor(512,1,1),cero=ctx.createGain();lp.type="lowpass";lp.frequency.value=160;cero.gain.value=0;src.connect(lp);lp.connect(sp);sp.connect(cero);cero.connect(ctx.destination);
  const fr=ctx.sampleRate/512,max=Math.round(fr*8),env=[];let ant=-9,k=0,ult3=[];oido={flujo,ctx};$("#oir").setAttribute("aria-pressed",true);$("#oir").textContent="Oyendo…";pReloj();
  sp.onaudioprocess=e=>{if(!oido)return;const d=e.inputBuffer.getChannelData(0);let t=0;for(let i=0;i<d.length;i++)t+=d[i]*d[i];pasoEnergia(t/d.length,512/ctx.sampleRate);if(C.link){env.length=0;$("#oir").textContent="Oyendo…";return}const n=Math.log10(t/d.length+1e-7);env.push(Math.max(0,n-ant));ant=n;if(env.length>max)env.shift();if(env.length<max*.7||++k%Math.round(fr)!==0)return;const ahora=performance.now(),r=tempoDe(env,fr);if(!r){$("#oir").textContent="Buscando ritmo…";ult3=[];return}ult3.push(r.bpm);if(ult3.length>3)ult3.shift();if(ult3.length<3||Math.max(...ult3)-Math.min(...ult3)>2.5)return;
   const b=ult3.slice().sort((a,b)=>a-b)[1],per=60000/b;$("#oir").textContent="Sigue "+Math.round(b);if(E.estado!=="conectado"||negro)return;let en=per-(r.hace*1000)%per;while(en<40)en+=per;setTimeout(()=>{if(oido)orden("bpm",{bpm:Math.round(b*10)/10,ahora:true})},Math.max(0,en-(performance.now()-ahora)-15))}}
 catch(e){callaOido();aviso("No pude usar el micrófono. Dale permiso en Ajustes del Sistema → Privacidad → Micrófono.")}};
/* vista viva: cada grupo y cada tarjeta muestran lo que está pasando */
const quieto=matchMedia("(prefers-reduced-motion:reduce)");let cuadro=0;
function anima(){requestAnimationFrame(anima);if(++cuadro%2)return;if($("#momentos").classList.contains("ver"))pMoReloj();{const bt=((Math.floor(pos())%4)+4)%4;$$("#pulso i").forEach((i,k)=>i.classList.toggle("on",k<=bt));const am=$("#airemom");if(am)am.textContent=moTxt()}const p=pos(),fr=p-Math.floor(p);$("#luzb").style.opacity=quieto.matches?.5:Math.max(.15,1-fr*1.5);if($("#compas").classList.contains("ver")){const t=((Math.floor(p)%4)+4)%4,q=((Math.floor(p*4)%16)+16)%16;[...$("#rcu").children].forEach((x,i)=>x.classList.toggle("va",i===t));if(ri.ed)$$("#redz .ps").forEach(f=>[...f.children].forEach((b,i)=>b.classList.toggle("ya",i===q)));return}const enShow=$("#vivo").classList.contains("ver");if(!enShow&&!$("#crear").classList.contains("ver"))return;
 const est=(base,efs)=>{const D={},K={};base.forEach(([g,a,v])=>{if(a==="dim")D[g]=v;if(a==="p4")K[g]=v});efs.forEach(e=>{if(MOVS.includes(e.tipo)||CABS.includes(e.tipo))return;const v=valores(e,e.grupos.length,p,S.bpm);e.grupos.forEach((g,i)=>(ESC.includes(e.tipo)?K:D)[g]=v[i])});return[D,K]};
 const pinta=(m,hs,D,K)=>m.forEach((b,g)=>{const o=D[g]!=null?D[g]/100:K[g]!=null?1:0,c=K[g]!=null?cssP(K[g]):esLaser(g)?"#ace775":"#f4f2f6",h=hs.get(g),f=o.toFixed(2)+c;if(b._f===f)return;b._f=f;b.style.opacity=o;b.style.background=c;if(h){h.style.opacity=o;h.style.setProperty("--c",c)}});
 if(enShow){const[D,K]=verL?est(verL.base,verL.efectos):est(S.base,S.efectos);return pinta(mpt,mha,D,K)}
 const[D,K]=est(S.base,S.efectos);if(probada!=null){D[probada]=100;delete K[probada]}pinta(luces,halos,D,K);
 if(cuadro%20===0)$$(".pisos button").forEach(b=>b.classList.toggle("hay",b._ids.some(n=>D[n]!=null?D[n]>0:K[n]!=null)));
 if(tab==="fx"&&!quieto.matches)prev.forEach(([t,is])=>{const v=valores({tipo:t,tiempos:t==="respirar"||t==="ola"?4:1,min:8,max:100,...DEMO},5,p,S.bpm);is.forEach((x,i)=>{if(ESC.includes(t))x.style.background=CDEMO[v[i]];else x.style.opacity=v[i]/100})})}
anima();
let son=false;function estados(){const c=E.estado==="conectado";document.body.classList.toggle("des",!c);$$("#vivo button,#crear button,#fcmd button,#tap,#negro,#soltar2,#tomar,#seguro,#copia").forEach(b=>{if(!["edl"].includes(b.id)&&!b.closest("#tabs,#vistas,#mapa")&&!["amplia","quitar","acomoda","listo"].includes(b.id))b.disabled=b.id==="batras"?!c||!S.atras:!c&&!b.classList.contains("libre")&&!(b.closest("#looks")&&edl)});const hp=$("#hprueba");if(hp)hp.disabled=!c;$("#bimp").disabled=!c||leyendo;if($("#lleer").textContent!=="Leyendo…")$("#lleer").disabled=!c}
async function sondeo(){if(son)return;son=true;try{const r=await fetch("/api/estado?desde="+ult,{headers:{"X-Luces":TOKEN}});if(r.status===403)return REM?pidePin():location.reload();E=await r.json();escena(E.escena);pRemoto(E.remoto);alerta();if($("#compas").classList.contains("ver"))pReloj();
 const L=$("#log"),abajo=L.scrollHeight-L.scrollTop-L.clientHeight<40,vieja=!ult;E.log.forEach(l=>{if(l.n<=ult)return;ult=l.n;if(!vieja&&l.t==="ma"&&/^\W*error\b|unknown (command|object)|illegal|no rights|not allowed|insufficient/i.test(l.x))aviso("La consola respondió: "+l.x);if(!vieja&&l.t==="av")aviso(l.x);L.append(el("div",{class:l.t},(l.t==="yo"?"> ":"")+l.x))});while(L.childElementCount>500)L.firstChild.remove();if(abajo)L.scrollTop=L.scrollHeight}
 catch(e){E={estado:"caido"}}finally{son=false}
 const c=E.estado==="conectado",d=$("#est");d.className=c?(E.login==="ok"?"ok":"med"):E.estado==="conectando"?"med":"";d.title=d.lastElementChild.textContent=E.estado==="caido"?"El programa está cerrado":c?(E.demo?"Demo, sin luces reales":E.login==="ok"?"Conectado":"Conectado, login sin confirmar: mira Comandos"):E.estado==="conectando"?"Conectando…":E.error||"Sin conexión";
 const nv=$("#nueva");nv.style.display=E.lista?"":"none";nv.textContent="Reiniciar en "+E.lista;$("#ver").textContent=E.version||"";$("#actmsg").textContent=E.act||"";estados()}
$("#diag").onclick=async()=>{const ok=n=>n<0&&LAMP[-n]&&!NOLUZ.test(LAMP[-n].tipo),n=[...sel].find(ok)||(Object.keys(LAMP).map(x=>-x).find(ok));if(!n)return aviso("Primero elige una luz en el mapa.",true);const t=$("#diagt");finPrueba();if(!confirm("Voy a prender "+nomG(n)+" en blanco durante 3 segundos para ver qué responde la consola. ¿Listo?"))return;t.style.display="block";t.textContent="Revisando "+nomG(n)+"…";try{t.textContent=(await api("diagnostico",{n:-n,color:blancoP()})).texto+" Guardé el detalle en ADC-DMX/planos/diagnostico.txt."}catch(e){t.textContent=e.message}};
setInterval(()=>TOKEN&&sondeo(),700);
function pidePin(){try{delete sessionStorage.adcpase}catch(e){}$("#entra").classList.add("ver");$("#pin").focus()}
$("#fpin").onsubmit=async e=>{e.preventDefault();try{const x=await fetch("/api/entrar",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({pin:$("#pin").value})}),j=await x.json();if(!x.ok)throw Error(j.error);TOKEN=j.pase;try{sessionStorage.adcpase=TOKEN}catch(e){}$("#entra").classList.remove("ver");$("#pinmsg").textContent="";arranca()}catch(e){$("#pinmsg").textContent=e.message;$("#pin").value=""}};
async function arranca(){carga((await api("leer")).config);await sondeo();ver("crear");leePlanos()}
if(REM){document.body.classList.add("rem");const pq=/^#(\d{6})$/.exec(location.hash);if(pq)history.replaceState(null,"",location.pathname);try{TOKEN=sessionStorage.adcpase||""}catch(e){}if(pq){pidePin();$("#pin").value=pq[1];$("#fpin").requestSubmit()}else TOKEN?arranca().catch(pidePin):pidePin()}
REM||(async()=>{ver("ajustes");pPanel();pAire();try{const r=await api("leer");carga(r.config);$("#ip").value=r.config.ip||"";$("#usuario").value=r.config.usuario||"";await sondeo();leePlanos();if(E.estado==="conectado")ver("crear")}catch(e){aviso(e.message)}})();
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
    threading.Thread(target=escena.girar, daemon=True).start()
    aplicar_opc(conf)
    enlace.desfase = conf.get("desfase") or 0
    enlace.prender(conf.get("link"))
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

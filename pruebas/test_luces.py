"""Pruebas con un grandMA2 simulado. Uso: python3 -m unittest discover pruebas"""
import hashlib, json, os, re, shutil, socket, struct, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.request

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CODIGO = open(os.path.join(RAIZ, "luces.py"), encoding="utf-8").read()
sys.path.insert(0, RAIZ)
import luces  # noqa: E402


class Consola:
    def __init__(self):
        self.recibido, self.conexiones, self.freno, self.falla = [], [], False, False
        self.s = socket.socket()
        self.s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.s.bind(("127.0.0.1", 30000))
        self.s.listen()
        threading.Thread(target=self._aceptar, daemon=True).start()

    def _aceptar(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            self.conexiones.append(c)
            threading.Thread(target=self._atender, args=(c,), daemon=True).start()

    def _atender(self, c):
        try:
            for l in c.makefile(encoding="utf-8"):
                self.recibido.append(l.strip())
                if "getdmx" in l:
                    v = 255 if any("Fixture 201 At 100" in x for x in self.recibido) and not self.freno else 0
                    c.sendall(b"@@D~%d,0,\r\n" % v)
                elif "Fixture 201'" in l:
                    c.sendall(b"@@P~1.297\r\n")
                if "@@F" in l:
                    c.sendall(b"@@FIN\r\n")
                    continue
                if self.falla and l.startswith("Fixture"):
                    c.sendall(b"Error #72: COMMAND NOT EXECUTED\r\n")
                    continue
                c.sendall(b"Logged in as User 'frank'\r\n" if l.startswith("Login") else b"ok\r\n")
        except OSError:
            pass


class Pruebas(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ma = Consola()

    @classmethod
    def tearDownClass(cls):
        cls.ma.s.close()

    def abrir(self, **extra):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = dict(os.environ, LUCES_SIN_NAVEGADOR="1", LUCES_PUERTO="0",
                   LUCES_CONFIG=os.path.join(self.tmp, "c.json"), **extra)
        self.p = subprocess.Popen([sys.executable, os.path.join(RAIZ, "luces.py")], env=env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.p.stdout.close)
        self.addCleanup(self.p.wait)
        self.addCleanup(self.p.kill)
        self.url = "http://127.0.0.1:%s" % self.p.stdout.readline().split()[1]
        self.web = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.leer_token()

    def leer_token(self):
        self.token = re.search(r'TOKEN="([^"]+)"', self.web.open(self.url).read().decode()).group(1)

    def api(self, ruta, datos=None, **cab):
        r = urllib.request.Request(self.url + "/api/" + ruta, None if datos is None else json.dumps(datos).encode(),
                                   dict({"X-Luces": self.token}, **cab))
        return json.load(self.web.open(r))

    def conectar(self):
        r = self.api("conectar", {"ip": "127.0.0.1", "usuario": "frank", "clave": "secreta9"})
        self.assertTrue(r["ok"], r)
        self.ma.recibido.clear()

    def espera(self, f, seg=8):
        fin = time.time() + seg
        while time.time() < fin:
            if f():
                return
            time.sleep(0.1)
        self.fail("No pasó a tiempo. Recibido: %s" % self.ma.recibido)

    def test_seguridad(self):
        self.abrir()
        for cab in ({"X-Luces": "mal"}, {"Host": "otro.com"}):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.api("cmd", {"cmd": "x"}, **cab)
            self.assertEqual(e.exception.code, 403)
            e.exception.close()
        self.conectar()
        self.assertNotIn("secreta9", open(os.path.join(self.tmp, "c.json")).read())
        self.assertNotIn("secreta9", json.dumps(self.api("estado?desde=0")))

    def test_conserva_configuracion_anterior(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        viejo = os.path.join(d, "v.json")
        with open(viejo, "w") as f:
            json.dump({"usuario": "frank", "favoritos": [{"nombre": "HUMO"}]}, f)
        self.abrir(LUCES_CONFIG_ANTERIOR=viejo)
        c = self.api("leer", {})["config"]
        self.assertEqual((c["usuario"], c["favoritos"]), ("frank", [{"nombre": "HUMO"}]))

    def test_boton_normal(self):
        self.abrir(); self.conectar()
        self.api("boton", {"ejec": "1.120", "abajo": True})
        self.api("boton", {"ejec": "1.120", "abajo": False})
        self.espera(lambda: self.ma.recibido == ["Go Executor 1.120", "Off Executor 1.120"])

    def test_boton_si_la_pagina_desaparece(self):
        self.abrir(); self.conectar()
        self.api("boton", {"ejec": "1.120", "abajo": True})
        self.espera(lambda: "Off Executor 1.120" in self.ma.recibido, 6)

    def test_boton_si_se_cierra_la_app(self):
        self.abrir(); self.conectar()
        self.api("boton", {"ejec": "1.120", "abajo": True})
        self.p.terminate()
        self.espera(lambda: "Off Executor 1.120" in self.ma.recibido, 2)

    def test_boton_con_red_caida(self):
        self.abrir(); self.conectar()
        self.api("boton", {"ejec": "1.120", "abajo": True})
        self.ma.conexiones[-1].shutdown(socket.SHUT_RDWR)
        time.sleep(0.5)
        self.api("boton", {"ejec": "1.120", "abajo": False})
        self.espera(lambda: self.ma.recibido[-1:] == ["Off Executor 1.120"], 12)

    def test_valor_fijo_efecto_y_parar(self):
        self.abrir(); self.conectar()
        self.api("poner", {"grupos": [5, 6], "attr": "dim", "val": 40})
        self.api("poner", {"grupos": [5], "attr": "p4", "val": 2})
        self.espera(lambda: self.ma.recibido[:2] == ["Group 5 + 6 At 40", "Group 5 At Preset 4.2"])
        self.api("bpm", {"bpm": 240})
        e = self.api("efecto", {"tipo": "recorrido", "grupos": [5, 6], "tiempos": 1, "min": 0, "max": 80})["escena"]["efectos"][0]
        self.espera(lambda: {"Group 5 At 80", "Group 6 At 80", "Group 5 At 0", "Group 6 At 0"} <= set(self.ma.recibido))
        self.ma.recibido.clear()
        self.api("parar", {"id": e["id"]})
        time.sleep(0.6)
        i = self.ma.recibido.index("ClearAll")
        self.assertEqual(self.ma.recibido[i:], ["ClearAll", "Group 5 + 6 At 40", "Group 5 At Preset 4.2"])
        self.ma.recibido.clear()
        self.api("soltar", {})
        time.sleep(0.3)
        self.assertEqual(self.ma.recibido, ["ClearAll"])

    def test_velocidad_de_efectos(self):
        ef = {"tipo": "recorrido", "grupos": [1, 2], "tiempos": 1, "min": 0, "max": 100, "colores": []}
        self.assertEqual(luces.ciclo(ef, 120, 2.0), 0.5)
        self.assertEqual(luces.ciclo(ef, 120, 0.25), 4.0)
        self.assertEqual(luces.ciclo(dict(ef, tiempos=0.5), 200, 16.0), 0.5 / 16)                # sin tope
        luces.OPC["limitar"] = True
        try:
            self.assertGreaterEqual(luces.ciclo(dict(ef, tiempos=0.5), 200, 4.0) * 60 / 200, 0.15)
            self.assertGreaterEqual(luces.ciclo(dict(ef, tipo="golpe"), 240, 4.0) * 60 / 240, 0.34)
        finally:
            luces.OPC["limitar"] = False
        self.abrir(); self.conectar()
        self.assertEqual(self.api("vel", {"paso": 1})["escena"]["vel"], 2.0)
        self.assertEqual(self.api("vel", {"paso": 9})["escena"]["vel"], 16.0)
        self.assertEqual(self.api("vel", {"vel": 0.5})["escena"]["vel"], 0.5)
        self.assertEqual(self.api("vel", {"paso": -9})["escena"]["vel"], 0.25)
        with self.assertRaises(urllib.error.HTTPError):
            self.api("vel", {"vel": 3})
        self.api("vel", {"vel": 1})

    def test_cabezas_en_abanico(self):
        self.abrir(); self.conectar()
        self.api("bpm", {"bpm": 240})
        self.api("efecto", {"tipo": "tijeras", "bloques": [[-201, -202], [-203]], "tiempos": 1, "amp": 60, "tilt": 40})
        self.espera(lambda: 'Attribute "Pan" At -60 Thru 60' in self.ma.recibido and 'Attribute "Pan" At 60 Thru -60' in self.ma.recibido)
        r = self.ma.recibido
        i = r.index("Fixture 201 + 202")
        self.assertEqual(r[i - 1], "ClearSelection")
        self.assertIn('Attribute "Tilt" At 40', r)
        self.assertIn("Fixture 203", r)
        self.api("config", {"cabezas": {"zoom": "ZOOM", "zc": 3, "za": 45}})
        self.ma.recibido.clear()
        self.api("efecto", {"tipo": "zoomritmo", "grupos": [-201, -202], "tiempos": 1})
        self.espera(lambda: {'Attribute "ZOOM" At 3', 'Attribute "ZOOM" At 45'} <= set(self.ma.recibido))
        self.api("poner", {"grupos": [-204], "attr": "pan", "val": -30})
        self.espera(lambda: 'Attribute "Pan" At -30' in self.ma.recibido)

    def test_ejes_por_separado(self):
        self.abrir(); self.conectar()
        self.api("bpm", {"bpm": 240})
        b = [[-201, -202], [-203]]
        p = self.api("efecto", {"tipo": "eje", "eje": "pan", "forma": "tijeras", "bloques": b, "tiempos": 1, "amp": 50})["escena"]["efectos"][0]
        self.api("efecto", {"tipo": "eje", "eje": "tilt", "forma": "barrido", "bloques": b, "tiempos": 1, "centro": 30, "amp": 10})
        self.api("efecto", {"tipo": "eje", "eje": "zoom", "forma": "barrido", "bloques": b, "tiempos": 1})
        self.espera(lambda: {'Attribute "Pan" At -50 Thru 50', 'Attribute "Tilt" At 20', 'Attribute "Tilt" At 40',
                             'Attribute "Zoom" At 4', 'Attribute "Zoom" At 40'} <= set(self.ma.recibido))
        e = self.api("efecto", {"tipo": "eje", "eje": "pan", "forma": "abanico", "bloques": b, "tiempos": 1, "amp": 50, "id": p["id"]})["escena"]["efectos"]
        self.assertEqual(len(e), 3)
        self.assertEqual(next(x for x in e if x["id"] == p["id"])["forma"], "abanico")
        with self.assertRaises(urllib.error.HTTPError):
            self.api("efecto", {"tipo": "eje", "eje": "color", "forma": "abanico", "bloques": b})

    def test_drop_con_cuenta(self):
        self.abrir(); self.conectar()
        self.api("bpm", {"bpm": 240})
        self.api("poner", {"grupos": [5], "attr": "dim", "val": 30})
        r = self.api("momento", {"accion": "drop", "tiempos": 4, "luces": [5, 6], "cab": [[-201, -202]],
                                 "ejec": ["1.104"], "golpe": 2, "color": 3, "prisma": True})["escena"]["mom"]
        self.assertEqual(r["tipo"], "drop")
        self.assertGreater(r["faltan"], 3.9)
        self.espera(lambda: "Go Executor 1.104" in self.ma.recibido, 6)
        rec = self.ma.recibido
        i = rec.index("Go Executor 1.104")
        antes = rec[:i]
        self.assertIn("Group 5 + 6 At 0", antes)             # destellos y corte antes del drop
        self.assertTrue(any(x.startswith('Attribute "Zoom" At') for x in antes))
        self.espera(lambda: "Off Executor 1.104" in self.ma.recibido, 4)
        rec = self.ma.recibido
        self.assertIn("Group 5 + 6 At 100", rec)
        self.assertIn("Group 5 + 6 At Preset 4.3", rec)
        self.assertIn('Attribute "Prisma1" At 50', rec)
        j = rec.index("Off Executor 1.104")
        self.espera(lambda: "Group 5 At 30" in self.ma.recibido[j:])  # vuelve a como estaba
        self.assertIsNone(self.api("vel", {"paso": 0})["escena"]["mom"])

    def test_tomar_control(self):
        self.abrir(); self.conectar()
        self.api("poner", {"grupos": [5], "attr": "dim", "val": 60})
        self.espera(lambda: "Group 5 At 60" in self.ma.recibido)
        self.ma.recibido.clear()
        self.api("tomar", {})
        self.espera(lambda: "Group 5 At 60" in self.ma.recibido)
        r = self.ma.recibido
        self.assertEqual(r[:4], luces.OFF_CONSOLA)
        self.assertLess(r.index("ClearAll"), r.index("Group 5 At 60"))

    def test_golpe_no_pasa_de_3_por_segundo_y_no_satura(self):
        self.abrir(); self.conectar()
        self.api("config", {"limitar": True})
        self.api("bpm", {"bpm": 240})
        self.api("efecto", {"tipo": "golpe", "grupos": [1], "tiempos": 0.25, "min": 0, "max": 100})
        time.sleep(3)
        v = [int(x.split()[-1]) for x in self.ma.recibido]
        subidas = sum(1 for a, b in zip(v, v[1:]) if b > a)
        self.assertLessEqual(subidas, 10)
        self.ma.recibido.clear()
        self.api("efecto", {"tipo": "ola", "grupos": list(range(2, 14)), "tiempos": 2})
        time.sleep(3)
        self.assertLess(len(self.ma.recibido), 240)

    def test_look_y_cierre_sin_dejar_a_oscuras(self):
        self.abrir(); self.conectar()
        self.api("look", {"id": "a", "base": [[5, "p4", 3]], "bpm": 240, "efectos": [
            {"tipo": "recorrido", "grupos": [5, 6], "tiempos": 1, "min": 0, "max": 90}]})
        self.assertEqual(self.api("estado?desde=0")["escena"]["look"], "a")
        self.p.terminate()
        self.espera(lambda: self.ma.recibido[-1:] == ["Group 5 + 6 At 90"], 3)

    def test_efecto_sigue_tras_caida_de_red(self):
        self.abrir(); self.conectar()
        self.api("poner", {"grupos": [7], "attr": "p4", "val": 4})
        self.api("efecto", {"tipo": "cruzado", "grupos": [5, 6], "tiempos": 1, "colores": [1, 2]})
        time.sleep(0.5)
        self.ma.conexiones[-1].shutdown(socket.SHUT_RDWR)
        time.sleep(1); self.ma.recibido.clear()
        self.espera(lambda: "Group 7 At Preset 4.4" in self.ma.recibido and "Group 5 At Preset 4.1" in self.ma.recibido, 12)

    def test_informe_de_luces(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        self.abrir(LUCES_INFORMES=d, PATH="/nada")
        self.api("conectar", {"demo": True})
        inf = self.api("luces", {})["informe"]
        self.assertEqual(len(inf["luces"]), 9)
        self.assertEqual(inf["luces"][0]["dirs"], [[1, 1]])
        self.assertEqual([x["id"] for x in inf["luces"] if not x["dirs"]], [4])
        av = " ".join(inf["avisos"])
        self.assertIn("2.101 la comparten", av)
        self.assertIn("se cruza con Fixture 12", av)
        ruta = self.api("informe", {})["ruta"]
        import zipfile, xml.dom.minidom
        with zipfile.ZipFile(ruta) as z:
            for n in z.namelist():
                xml.dom.minidom.parseString(z.read(n))
            self.assertIn(b"INFIERNO BEAM 2", z.read("word/document.xml"))

    def test_lamparas_y_orden(self):
        self.abrir(); self.conectar()
        self.api("poner", {"grupos": [-201, -202, 5], "attr": "dim", "val": 70})
        self.espera(lambda: sorted(self.ma.recibido) == ["Fixture 201 + 202 At 70", "Group 5 At 70"])
        self.api("poner", {"grupos": [-201], "attr": "dim", "val": 10})
        self.api("poner", {"grupos": [5], "attr": "dim", "val": 99})
        self.ma.recibido.clear()
        self.api("parar", {"id": 0})
        time.sleep(0.3)
        self.assertEqual(self.ma.recibido, ["ClearAll", "Fixture 202 At 70", "Fixture 201 At 10", "Group 5 At 99"])

    def test_probar_lampara(self):
        self.abrir(); self.conectar()
        self.api("poner", {"grupos": [-201], "attr": "dim", "val": 30})
        self.espera(lambda: "Fixture 201 At 30" in self.ma.recibido)
        self.ma.recibido.clear()
        self.api("probar", {"n": 201, "color": 7})
        self.espera(lambda: sorted(self.ma.recibido) == ["Fixture 201 At 100", "Fixture 201 At Preset 4.7"])
        self.ma.recibido.clear()
        self.api("probar", {})                      # al soltarla vuelve a como estaba
        self.espera(lambda: self.ma.recibido == ["ClearAll", "Fixture 201 At 30"])
        self.ma.recibido.clear()
        self.api("probar", {}); time.sleep(0.3)
        self.assertEqual(self.ma.recibido, [])
        self.api("config", {"probar": False})
        self.assertIs(self.api("leer", {})["config"]["probar"], False)

    def test_diagnostico(self):
        self.abrir(LUCES_INFORMES=tempfile.gettempdir() + "/adc-diag"); self.conectar()
        self.addCleanup(shutil.rmtree, tempfile.gettempdir() + "/adc-diag", True)
        self.assertIn("sacó señal para la luz 201 (1.297)", self.api("diagnostico", {"n": 201, "color": 1})["texto"])
        self.assertEqual(self.ma.recibido.count("ClearAll"), 1)
        self.ma.freno = True; self.addCleanup(setattr, self.ma, "freno", False)
        self.assertIn("no cambió", self.api("diagnostico", {"n": 201})["texto"])
        self.ma.falla = True; self.addCleanup(setattr, self.ma, "falla", False)
        self.assertIn("Error #72", self.api("diagnostico", {"n": 201})["texto"])
        self.assertNotIn("secreta9", open(tempfile.gettempdir() + "/adc-diag/planos/diagnostico.txt", encoding="utf-8").read())

    def test_deshacer_y_movimiento(self):
        self.abrir(); self.conectar()
        for v in (20, 40, 60):                       # un fader seguido es un solo paso
            self.api("poner", {"grupos": [-1, -2], "attr": "dim", "val": v})
        self.api("poner", {"grupos": [-1, -2], "attr": "p4", "val": 3})
        self.api("poner", {"grupos": [-1], "attr": "dim", "val": 99, "junto": True})
        self.assertEqual(self.api("deshacer", {})["escena"]["base"], [[-2, "dim", 60], [-1, "dim", 60]])
        e = self.api("deshacer", {})["escena"]
        self.assertEqual((e["base"], e["atras"]), ([], None))
        with self.assertRaises(urllib.error.HTTPError) as c:
            self.api("deshacer", {})
        c.exception.close()
        self.ma.recibido.clear()
        self.api("efecto", {"tipo": "movcruz", "grupos": [-1, -2], "tiempos": 8, "colores": [1, 5]})
        self.espera(lambda: "Fixture 1 At Preset 2.1" in self.ma.recibido and "Fixture 2 At Preset 2.5" in self.ma.recibido)
        i = self.api("estado?desde=0")["escena"]["efectos"][0]["id"]
        self.assertEqual(self.api("efecto", {"id": i, "tipo": "movcruz", "grupos": [-2, -1], "tiempos": 8, "colores": [1, 5]})["escena"]["efectos"][0]["grupos"], [-2, -1])

    def test_demo_trae_los_nombres(self):
        self.abrir()
        self.assertTrue(self.api("conectar", {"demo": True})["ok"])
        c = self.api("importar", {"pagina": 1})["cuenta"]
        self.assertTrue(c["grupos"] and c["presets"] and c["ejecutores"], c)

    def test_patron(self):
        piso = {"tipo": "pasos", "tiempos": 1, "grupos": [-1, -2], "min": 0, "max": 100, "modo": "juntas", "pasos": [1, 0, 0, 0] * 4}
        v = lambda e, paso, bpm=120: luces.valores(e, paso / 4.0, bpm)
        self.assertEqual([v(piso, i) for i in range(5)], [[100, 100], [0, 0], [0, 0], [0, 0], [100, 100]])
        rapido = dict(piso, pasos=[1, 0] * 8)        # 8 golpes por compás a 128: se turnan para no destellar
        self.assertEqual([v(rapido, i, 128) for i in (0, 2, 4)], [[100, 100]] * 3)      # sin tope: todas golpean
        luces.OPC["limitar"] = True
        try:
            self.assertEqual([v(rapido, i, 128) for i in (0, 2, 4)], [[100, 0], [0, 100], [100, 0]])
            self.assertEqual([sum(v(dict(rapido, grupos=[-1]), i, 128)) for i in (0, 2, 4, 6)], [100, 0, 100, 0])
        finally:
            luces.OPC["limitar"] = False
        self.assertEqual(v(dict(piso, pasos=[1] * 16), 37), [100, 100])
        self.abrir(); self.conectar()
        self.api("poner", {"grupos": [-1, -2], "attr": "p4", "val": 3})
        e = self.api("patron", {"filas": [dict(piso, pat="piso"), dict(piso, grupos=[-5], pasos=[0, 0, 1, 0] * 4)]})["escena"]
        self.assertEqual([(x["tipo"], x["grupos"], x["pat"]) for x in e["efectos"]], [("pasos", [-1, -2], "piso"), ("pasos", [-5], "")])
        self.espera(lambda: "Fixture 1 + 2 At 100" in self.ma.recibido and "Fixture 5 At 100" in self.ma.recibido)
        e = self.api("patron", {"filas": []})["escena"]
        self.assertEqual((e["efectos"], len(e["base"])), ([], 2))     # el color se queda
        with self.assertRaises(urllib.error.HTTPError) as c:
            self.api("patron", {"filas": [dict(piso, pasos=[0] * 16)]})
        c.exception.close()

    def test_link(self):
        """Un programa Link de mentira: anuncia su tempo y responde las medidas de reloj."""
        x = luces.Enlace(); x.activo = True
        nodo, t = b"NODO1234", luces.Enlace.micros()
        campo = lambda k, b: k + struct.pack(">I", len(b)) + b
        anuncio = b"_asdp_v\x01\x01\x05\x00\x00" + nodo + campo(b"tmln", struct.pack(">qqq", 500000, 8000000, 777)) + campo(b"sess", nodo) + campo(b"mep4", socket.inet_aton("127.0.0.1") + struct.pack(">H", 5000))
        for malo in (b"", b"x" * 30, anuncio[:40], anuncio[:-3]):
            x._anuncio(malo)
        self.assertEqual(x.pares, {})
        x._anuncio(anuncio); x.sesion = nodo
        self.assertIsNone(x.tiempo())
        for _ in range(12):
            h = luces.Enlace.micros()
            x._respuesta(b"_link_v\x01\x02" + campo(b"sess", nodo) + campo(b"__gt", struct.pack(">q", h - t + 777)) + campo(b"__ht", struct.pack(">q", h)))
        bpm, p = x.tiempo()
        self.assertEqual(bpm, 120)
        self.assertAlmostEqual(p, 8 + (luces.Enlace.micros() - t) / 5e5, delta=0.01)
        x._anuncio(b"_asdp_v\x01\x03\x00\x00\x00" + nodo)
        self.assertIsNone(x.tiempo())

    def test_arreglar(self):
        self.abrir(); self.conectar()
        self.api("config", {"ejecutores": [{"p": 1, "n": 107, "nombre": "Exec 1.107"}]})
        self.api("poner", {"grupos": [-9], "attr": "dim", "val": 50}); self.ma.recibido.clear()
        c = self.api("arreglar", {"tipo": "nombre", "obj": "Executor 1.107", "texto": 'Ca"ñón;\n'})["config"]
        self.assertEqual(c["ejecutores"][0]["nombre"], "Cañón")
        self.api("arreglar", {"tipo": "grupo", "n": 7, "ids": [5, 6]})
        self.espera(lambda: self.ma.recibido == ['Label Executor 1.107 "Cañón"', "ClearAll", "Fixture 5 + 6", "Store Group 7 /overwrite", "ClearAll", "Fixture 9 At 50"])
        for d in ({"tipo": "nombre", "obj": "Root 1.1", "texto": "x"}, {"tipo": "grupo", "n": 7, "ids": []}, {}):
            with self.assertRaises(urllib.error.HTTPError) as x:
                self.api("arreglar", d)
            x.exception.close()

    def test_avisa_blind(self):
        self.abrir(); self.conectar()
        aviso = lambda: any(l["t"] == "av" for l in self.api("estado?desde=0")["log"])
        self.api("probar", {"n": 201}); time.sleep(1.6)
        self.ma.recibido.clear(); self.api("probar", {}); time.sleep(1.5)
        self.assertFalse(aviso())                    # la salida sí cambió
        self.ma.freno = True; self.addCleanup(setattr, self.ma, "freno", False)
        self.api("probar", {"n": 201}); time.sleep(1.6)
        self.api("probar", {}); self.espera(aviso)

    def test_cambio_suave(self):
        self.abrir(); self.conectar()
        self.api("look", {"id": "a", "base": [[-1, "dim", 0], [-2, "dim", 80]]})
        self.espera(lambda: "Fixture 2 At 80" in self.ma.recibido)
        self.ma.recibido.clear()
        self.api("look", {"id": "b", "base": [[-1, "dim", 100], [-1, "p4", 3]], "suave": 1})
        self.espera(lambda: "ClearAll" in self.ma.recibido, 4)
        i = self.ma.recibido.index("ClearAll")
        v = [int(x.split()[-1]) for x in self.ma.recibido[:i] if x.startswith("Fixture 1 At") and "Preset" not in x]
        self.assertEqual(v, sorted(v)); self.assertGreater(len(v), 5); self.assertEqual(v[-1], 100)
        self.assertIn("Fixture 2 At 0", self.ma.recibido[:i])
        time.sleep(0.2)
        self.assertEqual(self.ma.recibido[i:], ["ClearAll", "Fixture 1 At 100", "Fixture 1 At Preset 4.3"])

    def test_automatico(self):
        self.abrir(); self.conectar()
        self.api("bpm", {"bpm": 240})
        L = [{"id": x, "base": [[-1, "p4", n]]} for x, n in (("a", 1), ("b", 2))]
        self.api("auto", {"looks": L, "compases": 1})
        self.espera(lambda: "Fixture 1 At Preset 4.2" in self.ma.recibido, 4)
        self.espera(lambda: self.ma.recibido.count("Fixture 1 At Preset 4.1") > 1, 4)
        self.api("look", L[0])
        self.assertIsNone(self.api("estado?desde=0")["escena"]["auto"])

    def test_remoto_con_pin(self):
        self.abrir(LUCES_PUERTO_REMOTO="0"); self.conectar()
        r = self.api("remoto", {"activo": True})["remoto"]
        local, tok = self.url, self.token
        self.url = "http://127.0.0.1:" + r["url"].rsplit(":", 1)[1]
        self.assertNotIn(tok, self.web.open(self.url).read().decode())
        def codigo(ruta, datos, **c):
            try:
                self.api(ruta, datos, **c); return 200
            except urllib.error.HTTPError as e:
                e.close(); return e.code
        self.assertEqual(codigo("poner", {"grupos": [1], "attr": "dim", "val": 5}), 403)     # el pase local no sirve
        self.assertEqual(codigo("entrar", {"pin": "x"}), 403)
        self.token = self.api("entrar", {"pin": r["pin"]})["pase"]
        self.assertEqual(codigo("poner", {"grupos": [1], "attr": "dim", "val": 5}), 200)
        for ruta, d in (("cmd", {"cmd": "Delete Group 1"}), ("cmd", {"cmd": "Go Executor 1.1 ; Delete Group 1"}), ("config", {"looks": []}), ("conectar", {}), ("copia", {}), ("remoto", {})):
            self.assertEqual(codigo(ruta, d), 403, ruta)
        self.assertEqual(codigo("cmd", {"cmd": "Go Executor 1.120"}), 200)
        self.assertNotIn("usuario", self.api("leer", {})["config"])
        self.assertEqual(codigo("leer", {}, Host="malo.com"), 403)
        # el humo del iPad se apaga solo aunque el Mac siga vivo
        self.ma.recibido.clear()
        self.api("boton", {"ejec": "1.120", "abajo": True})
        self.url, self.token = local, tok
        for _ in range(12):
            self.api("estado?desde=0"); time.sleep(0.4)
        self.assertIn("Off Executor 1.120", self.ma.recibido)
        for _ in range(5):
            pass
        self.api("remoto", {"activo": False})

    def test_planos(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, "planos"))
        with open(os.path.join(d, "planos", "Pista Nin\u0303os.png"), "wb") as f:
            f.write(b"\x89PNG")
        with open(os.path.join(d, "secreto.txt"), "w") as f:
            f.write("no")
        self.abrir(LUCES_INFORMES=d)
        self.assertEqual(self.api("planos"), {"planos": {"Pista Niños": {}}})
        def bajar(n, tok=None):
            q = urllib.request.Request(self.url + "/api/plano/" + n, None, {"X-Luces": tok or self.token})
            try:
                return self.web.open(q).read()
            except urllib.error.HTTPError as e:
                e.close(); return e.code
        self.assertEqual(bajar("Pista%20Ni%C3%B1os"), b"\x89PNG")
        self.assertEqual(bajar("Pista%20Ni%C3%B1os", "malo"), 403)
        for n in ("..%2Fsecreto", "..%2Fsecreto.txt", "..%2F..%2Fetc%2Fpasswd"):
            self.assertEqual(bajar(n), 404)

    def test_pin_se_bloquea(self):
        self.abrir(LUCES_PUERTO_REMOTO="0")
        r = self.api("remoto", {"activo": True})["remoto"]
        self.url = "http://127.0.0.1:" + r["url"].rsplit(":", 1)[1]
        for pin in ["malo"] * 5 + [r["pin"]]:
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.api("entrar", {"pin": pin})
            e.exception.close()

    def publicar(self, version, malo=False):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        cod = re.sub(r'VERSION = "[^"]+"', 'VERSION = "%s"' % version, CODIGO, count=1).encode()
        open(os.path.join(d, "luces.py"), "wb").write(cod)
        json.dump({"version": version, "sha256": "0" if malo else hashlib.sha256(cod).hexdigest()}, open(os.path.join(d, "version.json"), "w"))
        a = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, a, True)
        return dict(LUCES_APP_DIR=a, LUCES_ACTUALIZAR_DE="file://" + d)

    def test_actualiza_y_reinicia(self):
        self.abrir(**self.publicar("99.0.0"))
        self.espera(lambda: self.api("estado?desde=0")["lista"] == "99.0.0")
        self.api("reiniciar", {})
        def nueva():
            try:
                self.leer_token()
                return self.api("estado?desde=0")["version"] == "99.0.0"
            except (OSError, AttributeError):
                return False
        self.espera(nueva)

    def test_no_instala_archivo_danado_ni_viejo(self):
        for v, malo in (("99.0.0", True), ("0.1.0", False)):
            env = self.publicar(v, malo)
            self.abrir(**env)
            self.espera(lambda: self.api("estado?desde=0")["act"])
            self.assertEqual(self.api("estado?desde=0")["lista"], "")
            self.assertEqual(os.listdir(env["LUCES_APP_DIR"]), [])


if __name__ == "__main__":
    unittest.main()

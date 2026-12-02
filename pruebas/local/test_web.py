"""La interfaz web local: servidor, rutas y seguridad básica."""
import json
import threading
import urllib.error
import urllib.request
from datetime import date

import pytest

from evaluador.contenido import ruta_privada
from local.partida import Partida
from local.trabajador import TRABAJOS
from local.web import crear_manejador, estado_completo
from http.server import ThreadingHTTPServer

HOY = date(2026, 11, 21)


def directo(tipo, **datos):
    return TRABAJOS[tipo](**datos)


class Servidor:
    def __init__(self, tmp_path):
        partida = Partida(datos=tmp_path, privado=ruta_privada(), hoy=lambda: HOY, evaluar=directo)
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), crear_manejador(partida))
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.partida = partida

    def pedir(self, ruta, cuerpo=None, cabeceras=None):
        datos = None if cuerpo is None else json.dumps(cuerpo).encode("utf-8")
        peticion = urllib.request.Request(self.url + ruta, data=datos, headers=cabeceras or {})
        if datos is not None:
            peticion.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(peticion) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def json(self, ruta, cuerpo=None):
        codigo, cuerpo = self.pedir(ruta, cuerpo)
        return codigo, json.loads(cuerpo.decode("utf-8"))

    def cerrar(self):
        self.http.shutdown()
        self.http.server_close()


def test_la_pagina_y_el_estado_se_sirven(tmp_path):
    s = Servidor(tmp_path)
    try:
        codigo, cuerpo = s.pedir("/")
        assert codigo == 200 and b"PYTHON LEVEL UP" in cuerpo
        codigo, estado = s.json("/api/estado")
        assert codigo == 200 and estado["nivel_actual"] == 1
        assert [n["numero"] for n in estado["niveles"]] == [1, 2, 3]
        assert len(estado["niveles"][0]["misiones"]) == 6
        assert estado["jefe"]["nombre"] == "Maestro Roshi" and not estado["jefe"]["disponible"]
        assert estado == estado_completo(s.partida)
    finally:
        s.cerrar()


def test_la_teoria_llega_completa_y_los_ejemplos_se_ejecutan(tmp_path):
    s = Servidor(tmp_path)
    try:
        _, nivel = s.json("/api/nivel/1")
        assert "## Para niños" in nivel["teoria"]
        _, salida = s.json("/api/ejemplos/ejecutar", {"numero": 1})
        assert salida["error"] is None and salida["salida"]
    finally:
        s.cerrar()


def test_abrir_guardar_y_practicar_una_mision(tmp_path):
    s = Servidor(tmp_path)
    try:
        _, mision = s.json("/api/mision/n1_ficha_goku")
        assert mision["ejercicio"]["id"] == "n1_ficha_goku" and "casos" not in mision["ejercicio"]
        assert mision["total_pistas"] == s.partida.catalogo.config.pistas_por_nivel and mision["pistas"] == []
        _, practica = s.json("/api/mision/practicar", {"id": "n1_ficha_goku", "codigo": mision["codigo"]})
        assert not practica["informe"]["aprobado"]
        codigo = ('# === TU CÓDIGO ===\nnombre = "Goku"\npoder = 9001\n'
                  'altura = 1.75\nes_saiyajin = True\n')
        _, practica = s.json("/api/mision/practicar", {"id": "n1_ficha_goku", "codigo": codigo})
        assert practica["informe"]["aprobado"]
        assert any(v["nombre"] == "poder" and v["valor"] == "9001" for v in practica["ejecucion"]["variables"])
        assert s.partida.ruta("n1_ficha_goku.py").read_text(encoding="utf-8") == codigo
        assert s.partida.estado.xp == 0                     # practicar no paga
        _, reinicio = s.json("/api/mision/reiniciar", {"id": "n1_ficha_goku"})
        assert "..." in reinicio["codigo"]
    finally:
        s.cerrar()


def test_las_pistas_se_piden_una_a_una(tmp_path):
    s = Servidor(tmp_path)
    try:
        _, primera = s.json("/api/mision/pista", {"id": "n1_ficha_goku"})
        assert len(primera["pistas"]) == 1 and primera["pagado"] == 0
        assert primera["pistas_nivel_usadas"] == 1
        _, mision = s.json("/api/mision/n1_ficha_goku")
        assert len(mision["pistas"]) == 1 and mision["pistas_nivel_usadas"] == 1
    finally:
        s.cerrar()


@pytest.mark.skipif(ruta_privada() is None, reason="falta el contenido privado")
def test_las_pistas_se_comparten_entre_las_misiones_del_nivel(tmp_path):
    s = Servidor(tmp_path)
    try:
        s.partida.estado.puntos = 100
        s.partida.guardar()
        # Pedimos 2 pistas en la misión 1 (la 1.ª gratis, la 2.ª cuesta 10 pts)
        _, p1 = s.json("/api/mision/pista", {"id": "n1_ficha_goku"})
        _, p2 = s.json("/api/mision/pista", {"id": "n1_ficha_goku"})
        assert p1["pagado"] == 0 and p2["pagado"] == 10
        assert p2["pistas_nivel_usadas"] == 2

        # Entregamos la misión 1 para desbloquear la misión 2
        ok = '# === TU CÓDIGO ===\nnombre = "Goku"\npoder = 9001\naltura = 1.75\nes_saiyajin = True\n'
        s.json("/api/mision/entregar", {"id": "n1_ficha_goku", "codigo": ok})

        # En la misión 2 ya figuran 2 pistas usadas en el nivel y la siguiente cuesta 10 pts
        _, m2 = s.json("/api/mision/n1_radar_del_dragon")
        assert m2["pistas"] == [] and m2["pistas_nivel_usadas"] == 2
        limite = m2["pistas_nivel_max"]
        for esperado in range(3, limite + 1):
            _, px = s.json("/api/mision/pista", {"id": "n1_radar_del_dragon"})
            assert px["pagado"] == 10 and px["pistas_nivel_usadas"] == esperado

        # Al agotar el cupo del nivel, no permite pedir más pistas
        codigo, err = s.json("/api/mision/pista", {"id": "n1_radar_del_dragon"})
        assert codigo == 400 and "disponibles para el Nivel 1" in err["error"]
    finally:
        s.cerrar()


def test_los_errores_se_explican_en_espanol(tmp_path):
    s = Servidor(tmp_path)
    try:
        codigo, error = s.json("/api/mision/no_existe")
        assert codigo == 400 and "No conozco" in error["error"]
        codigo, error = s.json("/api/nivel/entrar", {"nivel": 3})
        assert codigo == 400 and error["error"]
        codigo, _ = s.json("/api/ruta_inventada")
        assert codigo == 404
    finally:
        s.cerrar()


def test_el_servidor_rechaza_otros_anfitriones_y_origenes(tmp_path):
    s = Servidor(tmp_path)
    try:
        assert s.pedir("/api/estado", cabeceras={"Host": "malvado.example"})[0] == 403
        assert s.pedir("/api/nivel/entrar", {"nivel": 2},
                       cabeceras={"Origin": "http://malvado.example"})[0] == 403
        assert s.pedir("/api/estado", cabeceras={"Origin": "http://localhost:1234"})[0] == 200
        assert s.pedir("/api/estado", cabeceras={"Host": "192.0.2.10:8000"})[0] == 200   # tu celular
    finally:
        s.cerrar()


@pytest.mark.skipif(ruta_privada() is None, reason="falta el contenido privado")
def test_entregar_desde_la_web_aplica_las_reglas(tmp_path):
    s = Servidor(tmp_path)
    try:
        s.json("/api/mision/n1_ficha_goku")
        codigo, fallo = s.json("/api/mision/entregar", {"id": "n1_ficha_goku"})
        assert codigo == 200 and not fallo["informe"]["aprobado"]
        assert fallo["estado"]["niveles"][0]["vidas"] == s.partida.catalogo.config.vidas_por_nivel - 1

        ok = '# === TU CÓDIGO ===\nnombre = "Goku"\npoder = 9001\naltura = 1.75\nes_saiyajin = True\n'
        codigo, exito = s.json("/api/mision/entregar", {"id": "n1_ficha_goku", "codigo": ok})
        assert codigo == 200 and exito["informe"]["aprobado"]
        assert s.json("/api/mision/n1_ficha_goku")[1]["entregada"] is True
        codigo, err = s.json("/api/mision/pista", {"id": "n1_ficha_goku"})
        assert codigo == 400 and "Ya completaste" in err["error"]
        assert s.json("/api/mision/n1_radar_del_dragon")[0] == 200   # se desbloqueó la segunda
    finally:
        s.cerrar()


def test_misiones_se_desbloquean_en_orden(tmp_path):
    s = Servidor(tmp_path)
    try:
        _, est = s.json("/api/estado")
        misiones = est["niveles"][0]["misiones"]
        assert misiones[0]["desbloqueada"] is True and misiones[1]["desbloqueada"] is False
        codigo, err = s.json("/api/mision/n1_radar_del_dragon")
        assert codigo == 400 and "misión anterior" in err["error"]
    finally:
        s.cerrar()


@pytest.mark.skipif(ruta_privada() is None, reason="falta el contenido privado")
def test_evaluacion_rechaza_version_desactualizada(tmp_path):
    s = Servidor(tmp_path)
    try:
        for m in s.partida.niveles[1]["misiones"]:
            s.partida.abrir(m["id"])
            priv = s.partida._privado_de("mision", 1, m["id"])
            s.json("/api/mision/entregar", {"id": m["id"], "codigo": priv["solucion"]})
        _, ev = s.json("/api/evaluacion/1")
        assert ev["version"] == "A"
        codigo, err = s.json("/api/evaluacion/entregar", {"nivel": 1, "version": "B", "retos": [], "igual": True})
        assert codigo == 400 and "versión A" in err["error"]

        # Reprueba con 1 acierto (reto 1) y 9 fallos, luego canjea 50 puntos para corregir solo los 9 fallados
        s.partida.estado.puntos = 100
        s.partida.guardar()
        retos = [{"indice": 1, "codigo": "respuesta = 7"}] + [
            {"indice": i, "codigo": "respuesta = 0"} for i in range(2, 11)
        ]
        _, res = s.json("/api/evaluacion/entregar", {"nivel": 1, "version": "A", "retos": retos})
        assert not res["aprobada"] and res["reintento_disponible"] is True
        codigo, canje = s.json("/api/evaluacion/reintentar", {"nivel": 1})
        assert codigo == 200 and canje["estado"]["puntos"] == 50
        _, modo = s.json("/api/evaluacion/1")
        assert modo["modo_reintento"] is True and len(modo["retos"]) == 9
    finally:
        s.cerrar()

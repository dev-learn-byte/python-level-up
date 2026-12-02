"""Interfaz web local: el mismo juego de la consola, vista en el navegador.

Solo usa la biblioteca estándar. No contiene reglas del juego ni juzga
ejercicios: todo lo decide `Partida` (que usa `nucleo/` y `evaluador/`).
El servidor escucha únicamente en 127.0.0.1 (tu propia computadora).
"""
import contextlib
import importlib
import io
import ipaddress
import json
import socket
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from evaluador import ejecutar
from nucleo import AccionInvalida, EstadoNivel, jefe_disponible
import nucleo.config

from .consola import mostrar_resultado, siguiente_paso
from .partida import NoDisponible, Partida

PAGINA = Path(__file__).with_name("pagina.html")
ANFITRIONES = {"127.0.0.1", "localhost"}
ENTRADAS_EJEMPLOS = ["12", "Goku", "5", "3.5"] * 3
BLOQUEO = threading.Lock()


class Error(Exception):
    """Un error que se le explica al jugador (HTTP 400)."""


# ---------------------------------------------------------------------- serialización

def serializar_informe(informe) -> dict:
    return {
        "aprobado": informe.aprobado,
        "aciertos": informe.aciertos,
        "total": len(informe.casos),
        "casos": [{"nombre": c.nombre, "ok": c.ok, "fallos": c.fallos} for c in informe.casos],
    }


def mensajes_resultado(partida: Partida, resultado, vidas: int | None = None) -> list[str]:
    """Reutiliza los textos de la consola para no duplicarlos."""
    salida = io.StringIO()
    with contextlib.redirect_stdout(salida):
        mostrar_resultado(partida, resultado, vidas)
    return [linea.strip() for linea in salida.getvalue().splitlines() if linea.strip()]


def _publico(ejercicio: dict) -> dict:
    campos = ("id", "titulo", "anime", "formato", "dispositivo", "xp", "puntos", "enunciado", "plantilla")
    datos = {c: ejercicio.get(c) for c in campos}
    datos["preguntas"] = [{"texto": q.get("texto", ""), "codigo": q["codigo"]}
                          for q in ejercicio.get("preguntas", [])]
    return datos


def estado_completo(p: Partida) -> dict:
    p._cargar()   # refleja siempre lo que hay en disco
    _recargar_config(p)
    e = p.estado
    saga_id = p.niveles[e.nivel_actual]["saga"]
    saga = p.sagas[saga_id]
    niveles = []
    max_pistas = p.catalogo.config.pistas_por_nivel
    for numero, nivel in p.niveles.items():
        prog = e.niveles.get(numero)
        misiones = []
        anterior_ok = True
        for m in nivel["misiones"]:
            entregada = prog is not None and (
                m["id"] in prog.entregadas or prog.estado is EstadoNivel.APROBADO)
            desbloqueada = anterior_ok
            anterior_ok = entregada
            misiones.append({
                "id": m["id"], "titulo": m["titulo"], "anime": m["anime"],
                "formato": m["formato"], "dispositivo": m["dispositivo"],
                "xp": m["xp"], "puntos": m["puntos"], "entregada": entregada,
                "desbloqueada": desbloqueada,
                "tiene_archivo": p.ruta(f"{m['id']}.py").exists(),
                "pistas_vistas": p.local["pistas"].get(m["id"], 0),
                "total_pistas": len(m["pistas"]),
            })
        niveles.append({
            "numero": numero, "titulo": nivel["datos"]["titulo"],
            "subtitulo": nivel["datos"]["subtitulo"],
            "estado": e.estado_de(numero).value,
            "vidas": prog.vidas if prog else p.catalogo.config.vidas_por_nivel,
            "max_vidas": p.catalogo.config.vidas_por_nivel,
            "pistas_usadas": min(p.pistas_usadas_nivel(numero), max_pistas),
            "max_pistas": max_pistas,
            "semilla_usada": bool(prog and prog.semilla_usada),
            "repaso_usado": bool(prog and prog.repaso_usado),
            "tiene_repaso": (nivel["carpeta"] / "repaso.toml").exists(),
            "misiones": misiones,
        })
    jefe = saga["jefe"]
    progreso_jefe = e.jefes.get(saga_id)
    datos_jefe = None
    if jefe:
        datos_jefe = {
            "id": jefe["id"], "nombre": jefe["nombre"], "titulo": jefe["titulo"],
            "transformacion": jefe["transformacion"], "xp": jefe["xp"], "puntos": jefe["puntos"],
            "disponible": jefe_disponible(e, p.catalogo, saga_id),
            "vencido": bool(progreso_jefe and progreso_jefe.vencido),
            "vidas": progreso_jefe.vidas if progreso_jefe else p.catalogo.config.vidas_por_nivel,
        }
    eventos = []
    for ev in p.eventos.values():
        requisito = ev.get("requiere_nivel", 0)
        eventos.append({
            "id": ev["id"], "titulo": ev["titulo"], "anime": ev["anime"],
            "xp": ev["xp"], "puntos": ev["puntos"], "requiere_nivel": requisito,
            "completado": f"evento:{ev['id']}" in e.recompensas,
            "disponible": not requisito or e.estado_de(requisito) is EstadoNivel.APROBADO,
        })
    return {
        "saga": {"numero": saga["datos"]["numero"], "nombre": saga["datos"]["nombre"]},
        "nivel_actual": e.nivel_actual, "xp": e.xp, "puntos": e.puntos,
        "transformaciones": e.transformaciones, "logros": e.logros,
        "racha_diaria": e.racha_diaria,
        "penalizacion": e.penalizacion.faltan if e.penalizacion else None,
        "tiene_privado": p.privado is not None,
        "siguiente_paso": siguiente_paso(p),
        "niveles": niveles, "jefe": datos_jefe, "eventos": eventos,
        "diaria": {
            "disponible": bool(p._aprobados()),
            "completada_hoy": e.ultima_diaria == p.hoy().isoformat(),
        },
    }


# ---------------------------------------------------------------------- archivos

def guardar_codigo(ruta: Path, codigo) -> None:
    if not isinstance(codigo, str):
        raise Error("No llegó ningún código para guardar.")
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(codigo.replace("\r\n", "\n"), encoding="utf-8", newline="\n")


def leer_codigo(p: Partida, ruta: Path, orden: str) -> str:
    return p._leer(ruta, orden)


def _pistas_visibles(p: Partida, clave: str, pistas: list[str]) -> list[str]:
    vistas = p.local["pistas"].get(clave, 0)
    return [pistas[i % len(pistas)] for i in range(vistas)]


def _recargar_config(p: Partida) -> None:
    importlib.reload(nucleo.config)
    p.catalogo.config = nucleo.config.Config()


def _total_pistas(p: Partida, pistas: list[str], es_mision: bool = True) -> int:
    _recargar_config(p)
    return p.catalogo.config.pistas_por_nivel if es_mision else len(pistas)


def _entero(datos: dict, campo: str) -> int:
    valor = datos.get(campo)
    if not isinstance(valor, int) or isinstance(valor, bool):
        raise Error(f"Falta el número «{campo}».")
    return valor


def _texto(datos: dict, campo: str) -> str:
    valor = datos.get(campo)
    if not isinstance(valor, str) or not valor:
        raise Error(f"Falta «{campo}».")
    return valor


# ---------------------------------------------------------------------- rutas

def _dividir_ejemplos(texto: str) -> list[dict]:
    """Divide `ejemplos.py` en bloques independientes por cada `# --- Título ---`."""
    bloques, titulo, actual = [], None, []
    for linea in texto.replace("\r\n", "\n").splitlines():
        if linea.startswith("# --- ") and linea.endswith(" ---"):
            cuerpo = "\n".join(actual).strip()
            if cuerpo:
                bloques.append({"titulo": titulo or "Datos iniciales", "codigo": cuerpo})
            titulo = linea[6:-4].strip()
            actual = []
        elif titulo is None and (not linea.strip() or linea.lstrip().startswith("#")):
            continue
        else:
            actual.append(linea)
    cuerpo = "\n".join(actual).strip()
    if cuerpo:
        bloques.append({"titulo": titulo or "Ejemplos", "codigo": cuerpo})
    return bloques or [{"titulo": "Ejemplos", "codigo": texto.strip()}]


class Rutas:
    """Cada método recibe el cuerpo JSON (o {}) y devuelve un diccionario."""

    def __init__(self, partida: Partida):
        self.p = partida

    # --- estado y niveles
    def get_estado(self):
        return estado_completo(self.p)

    def get_nivel(self, numero):
        p, n = self.p, self.p._nivel(int(numero))
        ruta = p.ruta_ejemplos(n)
        ejemplos_txt = ruta.read_text(encoding="utf-8")
        return {
            "datos": p.niveles[n]["datos"], "teoria": p.teoria(n),
            "ejemplos": ejemplos_txt,
            "bloques_ejemplos": _dividir_ejemplos(ejemplos_txt),
            "ruta_ejemplos": str(ruta),
        }

    def post_ejemplos_ejecutar(self, datos):
        p, n = self.p, self.p._nivel(_entero(datos, "numero"))
        entradas = list(datos.get("entradas") or ENTRADAS_EJEMPLOS)
        codigo = datos.get("codigo")
        if codigo is None:
            resultado = ejecutar(p.ruta_ejemplos(n).read_text(encoding="utf-8"), entradas=entradas)
            return {"salida": resultado.salida,
                    "error": resultado.error.texto() if resultado.error else None}
        contexto = (datos.get("contexto") or "").strip()
        if contexto:
            res_ctx = ejecutar(contexto, entradas=entradas)
            if res_ctx.error is not None:
                return {"salida": [], "error": res_ctx.error.texto()}
            prev_len = len(res_ctx.salida)
            res = ejecutar(contexto + "\n" + codigo, entradas=entradas)
            return {"salida": res.salida[prev_len:],
                    "error": res.error.texto() if res.error else None}
        res = ejecutar(codigo, entradas=entradas)
        return {"salida": res.salida,
                "error": res.error.texto() if res.error else None}

    def post_nivel_entrar(self, datos):
        self.p.entrar(_entero(datos, "nivel"))
        return {"estado": estado_completo(self.p)}

    def post_nivel_semilla(self, datos):
        p = self.p
        resultado = p.semilla(_entero(datos, "nivel"))
        return {"mensajes": mensajes_resultado(p, resultado), "estado": estado_completo(p)}

    # --- misiones y eventos
    def _esta_entregada(self, tipo: str, numero: int | None, identificador: str) -> bool:
        e = self.p.estado
        if tipo == "mision":
            return numero in e.niveles and (
                identificador in e.niveles[numero].entregadas or e.niveles[numero].estado is EstadoNivel.APROBADO
            )
        return f"evento:{identificador}" in e.recompensas

    def _mision_desbloqueada(self, numero: int, identificador: str) -> bool:
        e = self.p.estado
        prog = e.niveles.get(numero)
        if prog is not None and prog.estado is EstadoNivel.APROBADO:
            return True
        entregadas = prog.entregadas if prog else set()
        for m in self.p.niveles[numero]["misiones"]:
            if m["id"] == identificador:
                return True
            if m["id"] not in entregadas:
                return False
        return False

    def get_mision(self, identificador):
        p = self.p
        p._cargar()
        _recargar_config(p)
        tipo, numero, _ = p.ejercicio(identificador)
        if tipo == "mision" and not self._mision_desbloqueada(numero, identificador):
            raise NoDisponible("Completa primero la misión anterior para desbloquear esta.")
        ejercicio, ruta, _ = p.abrir(identificador)
        es_mision = tipo == "mision"
        max_nivel = p.catalogo.config.pistas_por_nivel if es_mision else None
        usadas_nivel = min(p.pistas_usadas_nivel(numero), max_nivel) if es_mision else None
        return {
            "ejercicio": _publico(ejercicio), "codigo": ruta.read_text(encoding="utf-8"),
            "ruta": str(ruta),
            "total_pistas": _total_pistas(p, ejercicio["pistas"], es_mision=es_mision),
            "pistas_mision_max": len(ejercicio["pistas"]),
            "pistas_nivel_usadas": usadas_nivel,
            "pistas_nivel_max": max_nivel,
            "pistas": _pistas_visibles(p, identificador, ejercicio["pistas"]),
            "entregada": self._esta_entregada(tipo, numero, identificador),
        }

    def _guardar_mision(self, datos):
        identificador = _texto(datos, "id")
        _, _, ejercicio = self.p.ejercicio(identificador)
        ruta = self.p.ruta(f"{identificador}.py")
        if datos.get("codigo") is not None:
            guardar_codigo(ruta, datos["codigo"])
        return identificador, ejercicio, ruta

    def post_mision_guardar(self, datos):
        self._guardar_mision(datos)
        return {"ok": True}

    def post_mision_reiniciar(self, datos):
        identificador = _texto(datos, "id")
        _, _, ejercicio = self.p.ejercicio(identificador)
        ruta = self.p.ruta(f"{identificador}.py")
        plantilla = ejercicio["plantilla"].strip("\n") + "\n"
        guardar_codigo(ruta, plantilla)
        return {"codigo": plantilla}

    def _resumen_ejecucion(self, ruta: Path, ejercicio: dict) -> dict | None:
        if ejercicio.get("formato") == "predecir":
            return None
        casos = ejercicio.get("casos") or ejercicio.get("practica") or [{}]
        entradas = casos[0].get("entradas")
        res = ejecutar(ruta.read_text(encoding="utf-8-sig"), entradas=entradas)
        if res.error is not None:
            return None
        return {
            "salida": res.salida,
            "variables": [
                {"nombre": k, "valor": repr(v), "tipo": type(v).__name__}
                for k, v in res.variables.items()
                if v is not Ellipsis
            ],
        }

    def post_mision_practicar(self, datos):
        identificador, ejercicio, ruta = self._guardar_mision(datos)
        return {
            "informe": serializar_informe(self.p.practicar(identificador)),
            "ejecucion": self._resumen_ejecucion(ruta, ejercicio),
        }

    def post_mision_entregar(self, datos):
        p = self.p
        identificador, ejercicio, ruta = self._guardar_mision(datos)
        entrega = p.entregar(identificador)
        tipo, numero, _ = p.ejercicio(identificador)
        vidas = p.estado.niveles[numero].vidas if tipo == "mision" and numero in p.estado.niveles else None
        return {
            "informe": serializar_informe(entrega.informe),
            "ejecucion": self._resumen_ejecucion(ruta, ejercicio),
            "mensajes": mensajes_resultado(p, entrega.resultado, vidas),
            "estado": estado_completo(p),
        }

    def post_mision_pista(self, datos):
        p = self.p
        _recargar_config(p)
        identificador = _texto(datos, "id")
        tipo, numero, _ = p.ejercicio(identificador)
        if self._esta_entregada(tipo, numero, identificador):
            raise NoDisponible("Ya completaste este ejercicio: no necesitas más pistas.")
        pistas, pagado = p.pista(identificador)
        est = estado_completo(p)
        es_mision = tipo == "mision"
        max_nivel = p.catalogo.config.pistas_por_nivel if es_mision else None
        usadas_nivel = min(p.pistas_usadas_nivel(numero), max_nivel) if es_mision else None
        return {
            "pistas": pistas,
            "pagado": pagado,
            "pistas_nivel_usadas": usadas_nivel,
            "pistas_nivel_max": max_nivel,
            "estado": est,
        }

    # --- jefe
    def get_jefe(self):
        p = self.p
        p._cargar()
        saga, _ = p.jefe()
        jefe, ruta, _ = p.jefe_abrir()
        return {
            "ejercicio": {
                "id": jefe["id"], "titulo": f"{jefe['nombre']}: {jefe['titulo']}", "anime": "Dragon Ball",
                "xp": jefe["xp"], "puntos": jefe["puntos"], "enunciado": jefe["enunciado"],
                "transformacion": jefe["transformacion"], "preguntas": [], "formato": "jefe",
            },
            "codigo": ruta.read_text(encoding="utf-8"), "ruta": str(ruta),
            "total_pistas": len(jefe["pistas"]),
            "pistas": _pistas_visibles(p, f"jefe:{jefe['id']}", jefe["pistas"]),
            "entregada": bool(saga in p.estado.jefes and p.estado.jefes[saga].vencido),
        }

    def _guardar_jefe(self, datos):
        _, ruta, _ = self.p.jefe_abrir()
        if datos.get("codigo") is not None:
            guardar_codigo(ruta, datos["codigo"])

    def post_jefe_guardar(self, datos):
        self._guardar_jefe(datos)
        return {"ok": True}

    def post_jefe_reiniciar(self, datos):
        jefe, ruta, _ = self.p.jefe_abrir()
        plantilla = jefe["plantilla"].strip("\n") + "\n"
        guardar_codigo(ruta, plantilla)
        return {"codigo": plantilla}

    def post_jefe_practicar(self, datos):
        self._guardar_jefe(datos)
        _, jefe = self.p.jefe()
        _, ruta, _ = self.p.jefe_abrir()
        return {
            "informe": serializar_informe(self.p.jefe_practicar()),
            "ejecucion": self._resumen_ejecucion(ruta, jefe),
        }

    def post_jefe_entregar(self, datos):
        p = self.p
        self._guardar_jefe(datos)
        saga, jefe = p.jefe()
        _, ruta, _ = p.jefe_abrir()
        entrega = p.jefe_entregar()
        return {
            "informe": serializar_informe(entrega.informe),
            "ejecucion": self._resumen_ejecucion(ruta, jefe),
            "mensajes": mensajes_resultado(p, entrega.resultado, p.estado.jefes[saga].vidas),
            "estado": estado_completo(p),
        }

    def post_jefe_pista(self, datos):
        p = self.p
        saga, _ = p.jefe()
        if saga in p.estado.jefes and p.estado.jefes[saga].vencido:
            raise NoDisponible("Ya venciste al jefe: no necesitas más pistas.")
        return {"pistas": p.jefe_pista(), "pagado": 0, "estado": estado_completo(p)}

    # --- diaria
    def get_diaria(self):
        pregunta, ruta = self.p.diaria_abrir()
        return {
            "ejercicio": {
                "id": "diaria", "titulo": "Misión diaria", "anime": "Dragon Ball", "xp": 5,
                "puntos": 15, "enunciado": pregunta.get("texto", ""), "formato": "predecir",
                "preguntas": [{"texto": pregunta.get("texto", ""), "codigo": pregunta["codigo"]}],
            },
            "codigo": ruta.read_text(encoding="utf-8"), "ruta": str(ruta),
            "total_pistas": 0, "pistas": [],
            "entregada": self.p.estado.ultima_diaria == self.p.hoy().isoformat(),
        }

    def post_diaria_guardar(self, datos):
        _, ruta = self.p.diaria_abrir()
        guardar_codigo(ruta, datos.get("codigo"))
        return {"ok": True}

    def post_diaria_entregar(self, datos):
        p = self.p
        _, ruta = p.diaria_abrir()
        if datos.get("codigo") is not None:
            guardar_codigo(ruta, datos["codigo"])
        entrega = p.diaria_entregar()
        return {
            "informe": serializar_informe(entrega.informe),
            "mensajes": mensajes_resultado(p, entrega.resultado),
            "estado": estado_completo(p),
        }

    # --- repaso
    def get_repaso(self, numero):
        preguntas, ruta = self.p.repaso_abrir(int(numero))
        return {
            "ejercicio": {
                "id": f"repaso_{numero}", "titulo": f"Repaso del nivel {numero}", "anime": "Dragon Ball",
                "xp": 0, "puntos": 0, "formato": "predecir",
                "preguntas": [
                    {"texto": q.get("texto", q.get("enunciado", "")), "codigo": q["codigo"]}
                    for q in preguntas
                ],
                "enunciado": "Tres preguntas y **un solo intento**. Si aciertas las tres, recuperas una vida.",
            },
            "codigo": ruta.read_text(encoding="utf-8"), "ruta": str(ruta),
            "total_pistas": 0, "pistas": [],
        }

    def post_repaso_guardar(self, datos):
        _, ruta = self.p.repaso_abrir(_entero(datos, "nivel"))
        guardar_codigo(ruta, datos.get("codigo"))
        return {"ok": True}

    def post_repaso_entregar(self, datos):
        p = self.p
        numero = _entero(datos, "nivel")
        _, ruta = p.repaso_abrir(numero)
        if datos.get("codigo") is not None:
            guardar_codigo(ruta, datos["codigo"])
        entrega = p.repaso_entregar(numero)
        return {
            "informe": serializar_informe(entrega.informe),
            "mensajes": mensajes_resultado(p, entrega.resultado),
            "estado": estado_completo(p),
        }

    # --- evaluación
    def _serializar_reto_eval(self, indice: int, total: int, nivel: int, reto: dict, codigo_archivo: str) -> dict:
        from .partida import _archivo_de_reto
        original = _archivo_de_reto(indice, total, nivel, reto).strip()
        if reto["tipo"] == "predecir":
            codigo_limpio = "respuesta = ..." if codigo_archivo.strip() == original else codigo_archivo
        else:
            if codigo_archivo.strip() == original:
                codigo_limpio = reto["plantilla"].strip("\n") + "\n"
            else:
                codigo_limpio = codigo_archivo
        return {
            "indice": indice,
            "tipo": reto["tipo"],
            "enunciado": reto.get("texto", reto.get("enunciado", "")).strip(),
            "codigo_pregunta": reto.get("codigo", "") if reto["tipo"] == "predecir" else "",
            "codigo": codigo_limpio,
        }

    def get_evaluacion(self, numero):
        p = self.p
        p._cargar()
        n = int(numero)
        definiciones = p._retos(n)
        info = p.local.get("reintento_eval", {}).get(str(n))
        if info and info.get("activo"):
            carpeta = p.carpeta_evaluacion(n)
            retos = [
                self._serializar_reto_eval(
                    i, len(definiciones), n, definiciones[i - 1],
                    (carpeta / f"reto_{i:02d}.py").read_text(encoding="utf-8"),
                )
                for i in info["fallados"]
            ]
            return {
                "retos": retos, "carpeta": str(carpeta),
                "vidas": p.estado.niveles[n].vidas,
                "version": info["version"],
                "modo_reintento": True,
                "aprobados": info["aprobados"],
            }
        carpeta, cantidad, _ = p.evaluacion_abrir(n)
        retos = [
            self._serializar_reto_eval(
                i, cantidad, n, definiciones[i - 1],
                (carpeta / f"reto_{i:02d}.py").read_text(encoding="utf-8"),
            )
            for i in range(1, cantidad + 1)
        ]
        return {
            "retos": retos, "carpeta": str(carpeta),
            "vidas": p.estado.niveles[n].vidas,
            "version": p.estado.niveles[n].version_evaluacion,
            "modo_reintento": False,
            "aprobados": [],
        }

    def post_evaluacion_reintentar(self, datos):
        p, numero = self.p, _entero(datos, "nivel")
        p._cargar()
        _, resultado = p.evaluacion_canjear_reintento(numero)
        return {
            "mensajes": mensajes_resultado(p, resultado, p.estado.niveles[numero].vidas),
            "estado": estado_completo(p),
        }

    def post_evaluacion_guardar(self, datos):
        p, numero = self.p, _entero(datos, "nivel")
        indice = _entero(datos, "indice")
        carpeta, cantidad, _ = p.evaluacion_abrir(numero)
        if not 1 <= indice <= cantidad:
            raise Error("Ese reto no existe.")
        guardar_codigo(carpeta / f"reto_{indice:02d}.py", datos.get("codigo"))
        return {"ok": True}

    def post_evaluacion_entregar(self, datos):
        p, numero = self.p, _entero(datos, "nivel")
        p._cargar()
        info = p.local.get("reintento_eval", {}).get(str(numero))
        if info and info.get("activo"):
            carpeta = p.carpeta_evaluacion(numero)
            for reto in datos.get("retos") or []:
                if reto.get("indice") in info["fallados"]:
                    guardar_codigo(carpeta / f"reto_{reto['indice']:02d}.py", reto.get("codigo"))
            informes, resultado = p.evaluacion_reintento_entregar(numero)
            return {
                "informes": [serializar_informe(i) for i in informes],
                "aciertos": sum(i.aprobado for i in informes), "total": len(informes),
                "aprobada": resultado.ocurrio("evaluacion_aprobada"),
                "reiniciado": resultado.ocurrio("nivel_reiniciado"),
                "nueva_version": p.estado.niveles[numero].version_evaluacion,
                "reintento_disponible": False,
                "mensajes": mensajes_resultado(p, resultado, p.estado.niveles[numero].vidas),
                "estado": estado_completo(p),
            }

        carpeta, cantidad, _ = p.evaluacion_abrir(numero)
        actual = p.estado.niveles[numero].version_evaluacion
        if datos.get("version") and datos["version"] != actual:
            raise NoDisponible(
                f"Esta evaluación ya cambió a la versión {actual}. "
                "Pulsa 'Cargar nuevos retos' para ver la nueva versión."
            )
        for reto in datos.get("retos") or []:
            if 1 <= reto.get("indice", 0) <= cantidad:
                guardar_codigo(carpeta / f"reto_{reto['indice']:02d}.py", reto.get("codigo"))
        sin_resolver = p.evaluacion_sin_resolver(numero)
        if sin_resolver and not datos.get("igual"):
            return {"sin_resolver": sin_resolver}
        informes, resultado = p.evaluacion_entregar(numero)
        aprobada = resultado.ocurrio("evaluacion_aprobada")
        return {
            "informes": [serializar_informe(i) for i in informes],
            "aciertos": sum(i.aprobado for i in informes), "total": len(informes),
            "aprobada": aprobada,
            "reiniciado": resultado.ocurrio("nivel_reiniciado"),
            "nueva_version": p.estado.niveles[numero].version_evaluacion,
            "reintento_disponible": not aprobada,
            "rescate": resultado.ocurrio("nivel_reiniciado"),
            "costo_reintento": p.catalogo.config.costo_reintento_evaluacion,
            "vidas_restantes": p.estado.niveles[numero].vidas,
            "mensajes": mensajes_resultado(p, resultado, p.estado.niveles[numero].vidas),
            "estado": estado_completo(p),
        }


def buscar(rutas: Rutas, metodo: str, ruta: str):
    """Devuelve (función, argumentos de la ruta) o None."""
    partes = [unquote(x) for x in ruta.strip("/").split("/")]
    if partes[0] != "api" or len(partes) < 2:
        return None
    nombre = f"{metodo.lower()}_{partes[1]}"
    resto = partes[2:]
    if metodo == "GET" and len(resto) == 1 and hasattr(rutas, nombre):
        return getattr(rutas, nombre), resto
    if len(resto) == 0 and hasattr(rutas, nombre):
        return getattr(rutas, nombre), []
    if len(resto) == 1 and hasattr(rutas, f"{nombre}_{resto[0]}"):
        return getattr(rutas, f"{nombre}_{resto[0]}"), []
    return None


# ---------------------------------------------------------------------- servidor

def _es_anfitrion_local(host: str) -> bool:
    """localhost o una IP de red privada (la de tu Wi-Fi); nunca un dominio de internet."""
    if host in ANFITRIONES:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback


def _ip_local() -> str | None:
    """La IP de esta computadora en la red local (no envía ningún dato)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
        except OSError:
            return None


def crear_manejador(partida: Partida):
    rutas = Rutas(partida)

    class Manejador(BaseHTTPRequestHandler):
        server_version = "PythonLevelUp"

        def log_message(self, *args):  # silencioso
            pass

        def _anfitrion_valido(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]") \
                if not (self.headers.get("Host") or "").endswith("]") else self.headers["Host"].strip("[]")
            if not _es_anfitrion_local(host):
                return False
            origen = self.headers.get("Origin")
            return not origen or _es_anfitrion_local(urlparse(origen).hostname or "")

        def _enviar(self, codigo: int, cuerpo: bytes, tipo: str) -> None:
            self.send_response(codigo)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(cuerpo)

        def _json(self, codigo: int, datos: dict) -> None:
            self._enviar(codigo, json.dumps(datos, ensure_ascii=False).encode("utf-8"),
                         "application/json; charset=utf-8")

        def _atender(self, metodo: str) -> None:
            if not self._anfitrion_valido():
                return self._json(403, {"error": "Acceso no permitido."})
            camino = urlparse(self.path).path
            if metodo == "GET" and camino == "/":
                return self._enviar(200, PAGINA.read_bytes(), "text/html; charset=utf-8")
            destino = buscar(rutas, metodo, camino)
            if destino is None:
                return self._json(404, {"error": "Ruta desconocida."})
            funcion, argumentos = destino
            try:
                if metodo == "POST":
                    largo = int(self.headers.get("Content-Length") or 0)
                    datos = json.loads(self.rfile.read(largo).decode("utf-8") or "{}")
                    if not isinstance(datos, dict):
                        raise Error("Datos mal formados.")
                    argumentos = [datos]
                with BLOQUEO:
                    respuesta = funcion(*argumentos)
            except NoDisponible as aviso:
                return self._json(400, {"error": str(aviso)})
            except AccionInvalida as aviso:
                return self._json(400, {"error": f"No se puede: {aviso.mensaje}"})
            except (Error, ValueError, KeyError) as aviso:
                return self._json(400, {"error": str(aviso)})
            self._json(200, respuesta)

        def do_GET(self):
            self._atender("GET")

        def do_POST(self):
            self._atender("POST")

    return Manejador


def iniciar_servidor(partida: Partida | None = None, puerto: int = 8000, abrir: bool = True,
                     celular: bool = False) -> None:
    """Con `celular=True` también acepta conexiones de tu red Wi-Fi (tu teléfono)."""
    partida = partida or Partida()
    direccion = "0.0.0.0" if celular else "127.0.0.1"
    servidor = None
    for intento in range(puerto, puerto + 20):
        try:
            servidor = ThreadingHTTPServer((direccion, intento), crear_manejador(partida))
            break
        except OSError:
            continue
    if servidor is None:
        print(f"  No encontré un puerto libre entre {puerto} y {puerto + 19}.")
        return
    numero = servidor.server_address[1]
    url = f"http://127.0.0.1:{numero}"
    print(f"  Python Level Up está abierto en {url}")
    if celular:
        ip = _ip_local()
        if ip:
            print(f"  En tu celular (misma red Wi-Fi), abre: http://{ip}:{numero}")
        print("  Ojo: cualquier dispositivo de tu red podría ejecutar código en esta computadora.")
        print("  Úsalo solo en una red de confianza (tu casa) y ciérralo al terminar.")
    print("  Para cerrarlo, pulsa Ctrl+C en esta ventana.")
    if abrir:
        threading.Timer(0.8, webbrowser.open, args=(url,)).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\n  Hasta pronto.")
    finally:
        servidor.server_close()

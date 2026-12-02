"""Traduce los errores de Python a una explicación sencilla.

Cada explicación dice qué pasó, por qué suele ocurrir y hacia dónde mirar,
sin dar la solución.
"""
import re
import traceback
from dataclasses import dataclass

ARCHIVO = "<tu código>"


class SinEntradas(Exception):
    """El programa pidió con input() más datos de los disponibles."""


class FaltaMarca(Exception):
    """El código ya no tiene la línea que separa los datos de la respuesta."""


@dataclass
class ErrorAlumno:
    tipo: str            # nombre del error de Python, p. ej. "NameError"
    detalle: str         # mensaje original de Python
    linea: int | None
    explicacion: str     # explicación sencilla
    diagnostico: str = ""     # qué falló exactamente (nombre, valor, posición...)
    codigo_linea: str = ""    # el texto de la línea que falló
    columna: int | None = None

    def texto(self) -> str:
        donde = f" en la línea {self.linea}" if self.linea else ""
        partes = [f"{self.tipo}{donde}: {self.diagnostico + ' ' if self.diagnostico else ''}{self.explicacion}"]
        if self.codigo_linea:
            prefijo = f"  Tu línea {self.linea}: "
            partes.append(f"{prefijo}{self.codigo_linea}")
            if self.columna and self.columna >= 1:
                partes.append(" " * (len(prefijo) + self.columna - 1) + "^")
        if self.detalle:
            partes.append(f"  Mensaje de Python: {self.detalle}")
        return "\n".join(partes)


EXPLICACIONES = {
    "SyntaxError": (
        "Python no pudo leer esa línea porque no está escrita con sus reglas. "
        "Suele pasar por un nombre de variable no permitido (con espacios, guiones "
        "o que empieza por un número), comillas o paréntesis sin cerrar. "
        "Mira esa línea símbolo por símbolo."
    ),
    "NameError": (
        "Usaste un nombre que Python todavía no conoce. Pasa cuando la variable "
        "no se ha creado antes, cuando su nombre está escrito distinto, o cuando "
        "a un texto le faltan las comillas. Compara el nombre letra por letra."
    ),
    "TypeError": (
        "Mezclaste dos tipos de datos que no se pueden combinar así, por ejemplo "
        "un texto con un número. Recuerda que input() siempre entrega texto. "
        "Revisa de qué tipo es cada dato de esa línea."
    ),
    "ValueError": (
        "Intentaste convertir un dato que no tiene la forma correcta, por ejemplo "
        "pasar a número entero un texto con letras o con decimales. "
        "Mira qué texto exacto está recibiendo la conversión."
    ),
    "ZeroDivisionError": (
        "Dividiste entre cero, y eso no existe en matemáticas. "
        "Revisa qué valor tiene el número por el que divides."
    ),
    "IndexError": (
        "Pediste una posición que no existe en el texto. Las posiciones empiezan "
        "en 0, así que la última es la longitud menos 1. Cuenta las letras."
    ),
    "AttributeError": (
        "Le pediste a un dato algo que ese tipo no sabe hacer, por ejemplo "
        ".upper() a un número. Revisa el tipo del dato y cómo se escribe el método."
    ),
    "SinEntradas": (
        "Tu programa pidió con input() más datos de los que debía. "
        "Cuenta cuántas veces llamas a input()."
    ),
    "FaltaMarca": (
        "Falta la línea '# === TU CÓDIGO ===' que separa los datos de tu respuesta. "
        "No la borres: escribe tu código debajo de ella."
    ),
}
GENERICA = (
    "Tu código se detuvo por un error. Lee el mensaje de Python con calma: "
    "casi siempre señala la línea y la causa."
)


def _diagnostico(error: BaseException, detalle: str) -> str:
    """Qué falló exactamente, con los datos concretos del error."""
    tipo = type(error).__name__
    if tipo == "NameError":
        nombre = getattr(error, "name", None) or (re.search(r"name '(.+?)'", detalle) or [None, None])[1]
        if not nombre:
            return ""
        texto = f"Python no conoce el nombre «{nombre}»."
        if nombre.lower() in ("true", "false", "none") and nombre not in ("True", "False", "None"):
            texto += f" Ojo: en Python se escribe {nombre.capitalize()}, con la primera letra en mayúscula."
        return texto
    if tipo == "AttributeError":
        nombre = getattr(error, "name", None)
        obj = getattr(error, "obj", None)
        if nombre and obj is not None:
            return f"Un dato de tipo {type(obj).__name__} no tiene «{nombre}»."
        return ""
    if tipo == "ValueError":
        m = re.search(r"invalid literal for \w+\(\) with base \d+: (.+)$|could not convert string to float: (.+)$", detalle)
        return f"No se pudo convertir {m.group(1) or m.group(2)} a número." if m else ""
    if tipo == "SyntaxError":
        return ""
    if tipo == "TypeError" and detalle:
        return "Python dice que no puede hacer esa operación con esos tipos."
    return ""


def explicar(error: BaseException, codigo: str = "") -> ErrorAlumno:
    tipo = type(error).__name__
    columna = None
    if isinstance(error, SyntaxError):
        linea = error.lineno
        detalle = error.msg or ""
        columna = getattr(error, "offset", None)
    else:
        pasos = [p for p in traceback.extract_tb(error.__traceback__) if p.filename == ARCHIVO]
        linea = pasos[-1].lineno if pasos else None
        detalle = str(error)
    lineas = codigo.splitlines()
    texto_linea = lineas[linea - 1].rstrip() if linea and 0 < linea <= len(lineas) else ""
    return ErrorAlumno(tipo, detalle, linea, EXPLICACIONES.get(tipo, GENERICA),
                       _diagnostico(error, detalle), texto_linea, columna)

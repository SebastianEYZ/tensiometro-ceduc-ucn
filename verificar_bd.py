"""Comprueba la base de datos del tensiómetro (rutas del proyecto y del .exe).

Uso:  py verificar_bd.py
"""
import sqlite3
from pathlib import Path

BASE = Path(__file__).resolve().parent
RUTAS = [BASE / "tensiometro.db", BASE / "dist" / "tensiometro.db"]


def comprobar(ruta):
    print("=" * 72)
    print("BD:", ruta)
    if not ruta.exists():
        print("  No existe todavía: se crea automáticamente al iniciar el programa.")
        return
    print(f"  Tamaño: {ruta.stat().st_size:,} bytes")
    con = sqlite3.connect(ruta)
    con.row_factory = sqlite3.Row
    try:
        print("  Versión de esquema:", con.execute("PRAGMA user_version").fetchone()[0])
        tablas = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        indices = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        print("  Tablas:", ", ".join(tablas) or "(ninguna)")
        print("  Índices:", ", ".join(indices) or "(ninguno)")
        print("  Integridad:", con.execute("PRAGMA integrity_check").fetchone()[0])

        for tabla in ("pacientes", "mediciones"):
            n = con.execute(f"SELECT COUNT(*) FROM {tabla}").fetchone()[0]
            print(f"  {tabla}: {n} fila(s)")

        if "mediciones" in tablas:
            antiguas = con.execute(
                "SELECT COUNT(*) FROM mediciones WHERE fecha NOT LIKE '____-__-__ __:__:__'").fetchone()[0]
            print("  Fechas en formato antiguo:", antiguas)
            print("  Últimas mediciones:")
            for r in con.execute("""SELECT m.fecha, p.n_ficha, m.sistolica, m.diastolica, m.pulso, m.categoria
                                    FROM mediciones m LEFT JOIN pacientes p ON p.id = m.paciente_id
                                    ORDER BY m.fecha DESC, m.id DESC LIMIT 5"""):
                print(f"    {r['fecha']} | {r['n_ficha'] or '?'} | {r['sistolica']}/{r['diastolica']} "
                      f"| pulso {r['pulso'] if r['pulso'] is not None else '--'} | {r['categoria']}")
    except sqlite3.Error as e:
        print("  Error al consultar:", e)
    finally:
        con.close()


for ruta in RUTAS:
    comprobar(ruta)

import queue
import sys
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import tensiometro_app as app
from tensiometro_app import (
    a_numero,
    argumentos_registrar,
    calcular_edad,
    clasificar,
    decodificar_registro_hid,
    extraer_lecturas,
    insertar_medicion,
    medicion_existente,
    formatear_fecha_db,
    normalizar_fecha_db,
    parsear,
    parsear_fecha,
    sin_tildes,
    validar_rut,
    valor_autoconectar,
)


class TestValidacion(unittest.TestCase):
    def test_rut_valido(self):
        self.assertEqual(validar_rut("12.345.678-5"), "12.345.678-5")
        self.assertEqual(validar_rut("123456785"), "12.345.678-5")

    def test_rut_invalido(self):
        self.assertIsNone(validar_rut("12.345.678-0"))
        self.assertIsNone(validar_rut("abc"))
        self.assertIsNone(validar_rut("1"))

    def test_fechas(self):
        self.assertEqual(parsear_fecha("19-11-2026"), date(2026, 11, 19))
        self.assertEqual(parsear_fecha("19/11/2026"), date(2026, 11, 19))
        self.assertIsNone(parsear_fecha("2026-11-19"))

    def test_edad(self):
        hoy = date(2026, 11, 19)
        self.assertEqual(calcular_edad(date(2000, 11, 19), hoy), 26)
        self.assertEqual(calcular_edad(date(2000, 11, 20), hoy), 25)

    def test_numero_y_tildes(self):
        self.assertEqual(a_numero("70,5"), 70.5)
        self.assertIsNone(a_numero("abc"))
        self.assertEqual(sin_tildes("Pérez"), "perez")


class TestMediciones(unittest.TestCase):
    def test_parsear(self):
        self.assertEqual(parsear("SYS:120 DIA:80 PUL:70"), (120, 80, 70))
        self.assertEqual(parsear("SYS 130 / DIA 85"), (130, 85, None))
        self.assertIsNone(parsear("nada"))
        self.assertIsNone(parsear("SYS:100 DIA:120"))
        self.assertIsNone(parsear("SYS:400 DIA:80"))
        self.assertEqual(parsear("SYS:120 DIA:80 PUL:999"), (120, 80, None))

    def test_varias_lecturas_en_un_bloque(self):
        texto = "SYS:120 DIA:80 PUL:70\r\nSYS:135 DIA:85 PUL:75\r\n"
        lecturas, sobrante = extraer_lecturas(texto)
        self.assertEqual(lecturas, [(120, 80, 70), (135, 85, 75)])
        self.assertEqual(sobrante, "")

    def test_lectura_partial_se_conserva(self):
        lecturas, sobrante = extraer_lecturas("SYS:12")
        self.assertEqual(lecturas, [])
        self.assertEqual(sobrante, "SYS:12")
        lecturas, sobrante = extraer_lecturas("SYS:120 DIA:80 PUL:70\r\nSYS:13")
        self.assertEqual(lecturas, [(120, 80, 70)])
        self.assertEqual(sobrante, "SYS:13")

    def test_clasificar(self):
        self.assertEqual(clasificar(190, 125)[0], "Crisis hipertensiva")
        self.assertEqual(clasificar(150, 95)[0], "Hipertensión nivel 2")
        self.assertEqual(clasificar(135, 85)[0], "Hipertensión nivel 1")
        self.assertEqual(clasificar(125, 75)[0], "Elevada")
        self.assertEqual(clasificar(110, 70)[0], "Normal")
        self.assertEqual(clasificar(85, 55)[0], "Baja")


class TestHidConteC08A(unittest.TestCase):
    def test_decodifica_registro_valido(self):
        crudo = bytes.fromhex("00 82 80 86 d8 dd f1 9a 8b 80 9a 89 96 80 91")
        crudo += bytes(65 - len(crudo))
        registro = decodificar_registro_hid(crudo)
        self.assertEqual(registro["sistolica"], 134)
        self.assertEqual(registro["diastolica"], 88)
        self.assertEqual(registro["pulso"], 93)
        self.assertEqual(registro["mapa"], 113)
        self.assertEqual(registro["fecha"], "2026-11-26 09:22:00")
        self.assertEqual(registro["hid_key"], "00828086d8ddf19a8b809a89968091")

    def test_decodifica_registro_con_byte_80(self):
        crudo = bytes.fromhex("00 80 80 f0 c7 dc d7 9a 8b 80 91 91 94 80 91")
        crudo += bytes(65 - len(crudo))
        registro = decodificar_registro_hid(crudo)
        self.assertEqual(registro["sistolica"], 240)
        self.assertEqual(registro["diastolica"], 71)
        self.assertEqual(registro["pulso"], 92)
        self.assertEqual(registro["fecha"], "2026-11-17 17:20:00")

    def test_descarta_registro_invalido(self):
        crudo = bytes.fromhex("00 96 80 a2 8a c0 94 9a 8b 80 9a 8a 85 80 91")
        crudo += bytes(65 - len(crudo))
        self.assertIsNone(decodificar_registro_hid(crudo))

    def test_descarta_buffer_corto(self):
        self.assertIsNone(decodificar_registro_hid(bytes(10)))


    def test_eventos_hid_separan_visual_y_persistencia(self):
        class DispositivoFalso:
            def __init__(self):
                self.handler = None

            def open(self):
                pass

            def close(self):
                pass

            def set_raw_data_handler(self, handler):
                self.handler = handler

            def send_output_report(self, datos):
                cmd = tuple(datos[1:7])

                def reporte(hexa):
                    crudo = bytes.fromhex(hexa)
                    return crudo + bytes(65 - len(crudo))

                if cmd == app.CMD_PING_HID:
                    self.handler(reporte("00 41 02 41 13 80"))
                elif cmd == app.CMD_CONSULTAR_HID:
                    self.handler(reporte("00 48 41 02 13 01"))
                elif cmd[:1] == (0x43,):
                    self.handler(reporte("00 4a 43 01 00"))
                    self.handler(reporte("00 46 41 80 80 81 80 80 80 80 80 80 80 80 81"))
                    self.handler(reporte("00 82 80 86 d8 dd f1 9a 8b 80 9a 89 96 80 91"))

        with patch.object(app, "hid_win", object(), create=True), \
                patch.object(app, "dispositivos_hid", return_value=[DispositivoFalso()]):
            q = queue.Queue()
            def drenar():
                salida = []
                while not q.empty():
                    salida.append(q.get())
                return salida

            lector = app.Lector(q, "", 9600, False, "hid")
            lector.start()
            eventos = []
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                eventos.extend(drenar())
                if any(tipo == "medicion" for tipo, _ in eventos):
                    break
                time.sleep(0.1)
            lector.parar.set()
            lector.join(5)

        eventos.extend(drenar())
        tipos = [evento[0] for evento in eventos]
        self.assertIn("raw", tipos)
        self.assertIn("medicion", tipos)
        self.assertNotIn("datos", tipos)
        medicion = next(evento[1] for evento in eventos if evento[0] == "medicion")
        self.assertEqual(medicion["fecha"], "2026-11-26 09:22:00")
        self.assertEqual(medicion["hid_key"], "00828086d8ddf19a8b809a89968091")


class TestEventoMedicion(unittest.TestCase):
    def test_argumentos_coinciden_con_registrar(self):
        evento = {"sistolica": 134, "diastolica": 88, "pulso": 93,
                  "fecha": "2026-11-26 09:22:00", "hid_key": "abc123"}
        self.assertEqual(argumentos_registrar(evento), {
            "sis": 134, "dia": 88, "pul": 93,
            "fecha": "2026-11-26 09:22:00", "hid_key": "abc123",
        })


class TestPersistenciaHid(unittest.TestCase):
    def test_guarda_fecha_del_dispositivo_y_detecta_duplicados(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = app.ARCHIVO_DB
            app.ARCHIVO_DB = Path(tmp) / "tensiometro.db"
            try:
                app.iniciar_db()
                with app.transaccion() as con:
                    con.execute("""INSERT INTO pacientes
                        (n_ficha, fecha_ingreso, doc_tipo, doc_numero, nombres,
                         apellido_paterno, fecha_nacimiento)
                        VALUES (?, ?, ?, ?, ?, ?, ?)""",
                                ("F-1", "2026-11-26 09:00:00", "RUT", "11111111-1",
                                 "Ana", "Pérez", "1980-01-01"))
                fecha = "2026-11-26 09:22:00"
                clave = "00828086d8ddf19a8b809a89968091"
                insertar_medicion(1, 134, 88, 93, "Hipertensión nivel 1", "Izquierdo", "Sentado",
                                  fecha, clave)
                self.assertTrue(medicion_existente(1, 134, 88, 93, fecha, clave))
                self.assertFalse(medicion_existente(1, 134, 88, 93, fecha, "otra-clave"))
                self.assertFalse(medicion_existente(1, 135, 88, 93, fecha))
                self.assertEqual(app.listar_mediciones(1)[0]["fecha"], fecha)
            finally:
                app.ARCHIVO_DB = original


class TestFechasDB(unittest.TestCase):
    def test_normalizar_antigua(self):
        self.assertEqual(normalizar_fecha_db("19-11-2026 10:30:00"), "2026-11-19 10:30:00")
        self.assertEqual(normalizar_fecha_db("2026-11-19 10:30:00"), "2026-11-19 10:30:00")
        self.assertIsNone(normalizar_fecha_db("fecha rara"))

    def test_formatear_para_mostrar(self):
        self.assertEqual(formatear_fecha_db("2026-11-19 10:30:00"), "19-11-2026 10:30:00")
        self.assertEqual(formatear_fecha_db("19-11-2026 10:30:00", con_hora=False), "19-11-2026")
        self.assertEqual(formatear_fecha_db(None), "")

    def test_orden_iso(self):
        fechas = ["2027-01-05 08:00:00", "2026-12-10 08:00:00", "2026-12-25 08:00:00"]
        self.assertEqual(sorted(fechas), ["2026-12-10 08:00:00", "2026-12-25 08:00:00",
                                          "2027-01-05 08:00:00"])


class TestConfigAutoConectar(unittest.TestCase):
    def test_valor_por_defecto(self):
        self.assertTrue(valor_autoconectar({}))

    def test_texto_booleano(self):
        self.assertTrue(valor_autoconectar({"autoconectar": "true"}))
        self.assertFalse(valor_autoconectar({"autoconectar": "false"}))
        self.assertFalse(valor_autoconectar({"autoconectar": "no"}))


if __name__ == "__main__":
    sys.exit(0 if unittest.main(exit=False).result.wasSuccessful() else 1)

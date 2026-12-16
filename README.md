# Tensiometro CEDUC UCN

Aplicacion de escritorio (Tkinter) para registrar pacientes y mediciones de presion arterial desde un tensiometro CONTEC08A (USB/HID) o en modo simulacion. Datos locales en SQLite.

## Estructura

- `tensiometro_app.py` - app principal (UI + BD + lectura HID/serial)
- `test_tensiometro.py` - pruebas unitarias
- `verificar_bd.py` - utilitario de verificacion de BD
- `assets/` - recursos (logo)
- `Tensiometro_CEDUC_UCN.spec` - build PyInstaller

## Uso

```bash
py -m pip install -r requirements.txt
py tensiometro_app.py
```

## Datos locales (no versionados)

- `tensiometro.db`, `tensiometro_config.json`, `datos_tensiometro.txt`, `estado_ui.txt`

La clasificacion de presion es referencial y no reemplaza criterio medico.

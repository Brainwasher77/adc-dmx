# ADC-DMX

App de Mac para controlar un **grandMA2 onPC** por la red: looks, efectos con tempo, zonas, ejecutores, presets, macros, Grand Master y apagón.

## Instalar

Pega esto en la Terminal:

```
curl -fsSL https://raw.githubusercontent.com/Brainwasher77/adc-dmx/main/instalar.sh | bash
```

Necesita macOS 11 o posterior y Python 3 (`xcode-select --install`).

## Preparar grandMA2

1. `Setup → Console → Global Settings → Telnet`: **Login Enabled**.
2. Crea un usuario solo para la app.
3. Permite el puerto TCP 30000 en el Firewall de Windows, solo en la red privada.

Telnet no cifra la contraseña: usa una que no tengas en otro lado y no abras el puerto a internet.

## Cómo se usa

- **En vivo:** looks, botones y ejecutores para la noche.
- **Crear:** eliges luces, les das color o un efecto, y lo guardas como look.
- **Luces:** lee el patch de la consola (universo, dirección, tipo) y guarda un informe en Word en `~/ADC-DMX`.
- **Soltar todo:** quita lo que puso la app y vuelve a mandar el show de la consola.

Los efectos de la app se mueven entre grupos y los calcula el Mac. Los efectos guardados en el show los mueve la consola.

## Actualizaciones

La app busca versiones nuevas en GitHub al abrir y cada 6 horas. Las baja sin interrumpir y las aplica al volver a abrirla, o cuando pulses **Reiniciar**. Si una versión nueva falla al abrir, vuelve sola a la que vino con la app.

Se actualiza `luces.py` (interfaz y conexión). Los cambios en la ventana nativa (`app/`) requieren repetir la instalación.

## Publicar una versión

1. Cambia `VERSION` en `luces.py` y súbelo a `main`.
2. En GitHub, **Releases → Draft a new release**, crea la etiqueta `v4.0.1` (igual a `VERSION`) y publica.

GitHub prueba, compila y adjunta los archivos en unos minutos.

## Desarrollo

```
python3 luces.py                        # abre en el navegador
python3 -m unittest discover pruebas    # grandMA2 simulado
./app/construir.sh                      # compila la app (Mac)
```

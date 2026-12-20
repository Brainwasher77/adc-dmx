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

- **En vivo:** looks por momento de la noche, modo automático, botones y ejecutores.
- **Crear:** eliges luces en el mapa, les das color o un efecto, y lo guardas como look.
- **Luces:** lee el patch de la consola y guarda un informe en Word en `~/ADC-DMX`.
- **Soltar todo:** quita lo que puso la app y vuelve a mandar el show de la consola.

### Zonas del lugar

En **Ajustes → Zonas y luces del lugar**, una línea por zona con los ID de fixture:

```
Piso 1 / Pista: wash 201-206; beam 1-4; laser 401
Piso 1 / Barra: par 10, 11, 12=Neón
Video / Resolume: video 7010=Visuales
```

Los tipos que digan láser piden confirmar antes de prender y nunca entran al modo automático.

### Planos

**Ajustes → Planos → Ver la carpeta en Finder** abre `~/ADC-DMX/planos`. Pon una imagen PNG o JPG por zona o piso, con el mismo nombre. Un `zonas.json` opcional indica en qué parte del plano va cada zona: `{"Plano": {"Zona": [x, y, ancho, alto]}}`, en fracciones de 0 a 1.

### iPad y celular

**Ajustes → iPad y celular** abre un servidor en la red local (puerto 8766) protegido con PIN. Solo permite operar: no puede cambiar la conexión, los ajustes ni mandar comandos libres. La conexión no va cifrada; no la uses en redes de invitados.

### Controlador MIDI

Conecta el controlador en modo MIDI y asígnalo en **Ajustes → Controlador MIDI**.

## Actualizaciones

La app busca versiones nuevas en GitHub al abrir y cada 6 horas. Las baja sin interrumpir y las aplica al volver a abrirla, o cuando pulses **Reiniciar**. Si una versión nueva falla al abrir, vuelve sola a la que vino con la app.

Se actualiza `luces.py` (interfaz y conexión). Los cambios en la ventana nativa (`app/`) requieren repetir la instalación.

## Publicar una versión

1. Cambia `VERSION` en `luces.py` y súbelo a `main`.
2. En GitHub, **Releases → Draft a new release**, crea la etiqueta `v5.1.1` (igual a `VERSION`) y publica.

GitHub prueba, compila y adjunta los archivos en unos minutos.

## Desarrollo

```
python3 luces.py                        # abre en el navegador
python3 -m unittest discover pruebas    # grandMA2 simulado
./app/construir.sh                      # compila la app (Mac)
```

## Novedades de la 5.2

- Crear → **Acomodar**: se arrastran sobre el plano, también sin conexión con la consola. Se guardan solas.
- El plano muestra el brillo y el color de lo que la app tiene al aire.
- iPad y celular: código QR para entrar sin escribir el PIN.

## Novedades de la 6.0

- **Show**: qué está al aire, Siguiente y Anterior (también con las flechas), lista del show, vista previa en el plano sin lanzar, Deshacer y Luz segura.
- **Rápido**: zona, color, movimiento, intensidad y visuales de Resolume con un toque.
- **Efectos** que recorren las luces según su lugar en el plano, y movimiento entre posiciones guardadas en el show.
- **Revisar show** (en Luces): encuentra luces sin dirección, cruces, nombres que faltan y grupos por rehacer. Guarda una copia antes de corregir.
- **Oír música**: sigue el tempo con el micrófono del Mac. No graba nada. Pide instalar la ventana nueva una vez.
- Aviso cuando la consola recibe las órdenes pero no las saca, por ejemplo en Blind.
- 6.1: los efectos se aplican escogiendo el piso por su plano, con sus zonas y tipos de luz.

## Novedades de la 6.2

- **Ritmo**: patrones de 16 pasos (house, reggaetón, salsa, cumbia…) sobre el pulso de rekordbox, con editor propio.
- **Seguir a rekordbox**: toma el tempo y el pulso por Ableton Link. En rekordbox, modo Performance, prende LINK. Solo escucha; no cambia tu mezcla.
- **Seguir la energía**: con el micrófono, cambia entre un patrón suave y uno fuerte cuando se va o vuelve el bombo.
- Ninguna luz destella más de 3 veces por segundo en un patrón: si hay más golpes, se turnan.

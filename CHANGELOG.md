# Cambios

Aquí se anotan los cambios de cada versión.

## [1.7.2] - 2026-12-28

### Corregido

- **Capítulos con guiones bajos:** `Serie_S02E09_Título.mkv` ya se reconoce solo. Antes el bot preguntaba qué era y se quedaba sin colocar.
- **Sugerencia de la IA:** si el nombre lleva el título completo de una serie de tu biblioteca, propone esa y no otra de nombre más corto («Dexter Resurrección», no «Dexter»).

### Actualizado

- pymediainfo 8.0.0.

### Para actualizar

- Desde el bot: botón **Actualizar** (instala la librería nueva solo).

## [1.7.1] - 2026-12-27

### Corregido

- **Solo el propietario:** cualquiera que escribiera al bot por privado podía descargar y usar los comandos. Ahora se ignoran los mensajes y los botones de quien no sea `TELEGRAM_DAEMON_OWNER_ID`, también dentro de un grupo. Sin ese ID, el bot no atiende chats privados.
- **Reenvíos de canales privados:** si el bot no está en el canal de origen, usa el archivo reenviado en vez de fallar tras 3 intentos. Afectaba también a los `.torrent`. Vale también en modo híbrido, si tu cuenta no está en ese canal, y tras un reinicio con el archivo en cola.
- **Limpiar chat** ya no borra los archivos reenviados que esperan en la cola.
- **Archivos perdidos al enviar muchos:** si Telegram frenaba al bot al confirmar un archivo, no se encolaba y volver a enviarlo no servía de nada.
- **Lentitud con varios archivos:** con el progreso individual apagado, cada archivo creaba igualmente un mensaje de progreso y lo editaba sin parar. Eso agotaba el límite de Telegram y los botones se quedaban esperando. Ahora el progreso se ve en el panel.
- **Menú repetido:** se mueve una vez por tanda de archivos, no dos por archivo, y sin sonido. Los menús que no se pudieron borrar se reintentan.
- **Errores invisibles:** sin progreso individual, los fallos de una descarga se escribían en un mensaje ya borrado. Ahora llegan como mensaje nuevo.
- **Atajo «como el anterior»:** un botón antiguo podía asignar el archivo a una serie distinta de la que mostraba.

### Para actualizar

- Desde el bot: botón **Actualizar**.
- Si usas el bot por privado, `TELEGRAM_DAEMON_OWNER_ID` tiene que llevar tu ID de usuario. Sin él, el bot solo atiende en el canal.

## [1.7.0] - 2026-12-24

### Corregido

- **Partes con otros nombres:** `X_part1.rar`, `X-part01.rar`, `X part1.rar` o `X.parte1.rar` se reconocen como un solo conjunto. También los nombres con corchetes, como `Peli [1080p].part1.rar`.
- **Extracciones a medias:** lo extraído tiene que medir lo que anunció 7z. Si no, se repite con 7z, y hasta entonces no se borra ninguna parte.
- **Reintentos desde cero:** tras un corte, una pausa o un reinicio, la descarga sigue donde estaba. Antes cada reintento volvía a empezar y dejaba parciales de varios GB sin borrar.
- **Parciales mezclados:** dos archivos con el mismo nombre (o `X.7z.001` y `X.7z.002`) ya no pueden continuar uno sobre el parcial del otro.
- Una descarga solo se da por buena si su tamaño es exacto.
- Con partes en cola o bajando, no se prueba el conjunto hasta que llega la última.
- **Cancelar todas** fallaba si había algo en cola.
- Tras un corte de luz se volvía a bajar la última descarga ya terminada.

### Añadido

- **Descargas aplazadas:** si Telegram falla, la descarga se aparta y se reintenta sola (10 min, 30 min, 1 h, 3 h, 6 h y 12 h) en vez de darse por perdida.
- **Preguntas perdidas:** si el mensaje de una pregunta sin contestar ya no está en el chat, se vuelve a enviar. Si su archivo ya no existe, se retira. El resumen diario recuerda las que esperan respuesta.
- **Duplicados idénticos:** si lo descargado es igual byte a byte a lo que ya hay en la biblioteca, se descarta sin preguntar.
- Los parciales abandonados se borran a los 7 días.

## [1.6.3] - 2026-11-30

### Actualizado

- Python 3.15 en la imagen: cryptg 0.6.1 ya tiene versión para ella.

### Para actualizar

- El código se actualiza desde el bot con el botón **Actualizar**. Para pasar a Python 3.15 hay que reconstruir la imagen: `git pull` y `docker compose up -d --build`.

## [1.6.2] - 2026-11-30

### Actualizado

- Telethon 1.46.0, humanize 4.17.0 y cryptg 0.6.1.

### Para actualizar

- Desde el bot: botón **Actualizar** (instala las librerías nuevas solo).

## [1.6.1] - 2026-11-30

### Corregido

- **Partes que llegan mientras se comprueba:** si la última parte de un archivo terminaba durante la comprobación de las anteriores, el conjunto se quedaba sin extraer para siempre. Ahora se vuelve a mirar en cuanto acaba la comprobación.
- **Vigilante de extracción:** cada 10 minutos (y al arrancar) busca conjuntos por partes completos que se quedaron sin extraer y los extrae. No repite la prueba de uno incompleto hasta que cambie alguna de sus partes.
- **Temporada equivocada:** «The Paper 02x07» acababa como 01x07 de otra serie con el mismo nombre. Ahora solo se acepta el capítulo exacto que dice el nombre; si no, pregunta.

### Añadido

- **Ajustes → 📌 Menú al final:** apagado, el menú se queda donde está y no salta al final tras cada envío.

## [1.6.0] - 2026-11-21

### Añadido

- **Días de compartir en Download Station:** en Ajustes → Download Station eliges cuánto se comparte lo terminado (1, 3, 5, 7, 10, 15, 20 o 30 días, o indefinido). Al cumplirse lo quita de Download Station y borra el archivo, solo si ya está en tu biblioteca; si no, deja el archivo y avisa.
- **Terminados:** lista de lo terminado en Download Station con los días que le quedan y botones para quitarlo a mano (con o sin borrar el archivo).

### Corregido

- **Enviar un .torrent a Download Station** fallaba siempre con el error 101: ahora usa la API DownloadStation2, la que acepta archivos.
- Si la sesión con Download Station caducaba, el bot no volvía a entrar hasta reiniciarse.

### Actualizado

- Python 3.14 en la imagen (la 3.15 aún no sirve: cryptg, que acelera las descargas de Telegram, no tiene versión para ella), y cffi 2.1.1, cryptg 0.6.0, humanize 4.16.0, pyasn1 0.6.5 y pycparser 3.12.
- Acciones de GitHub: checkout v7 y CodeQL v4.

### Para actualizar

- Esta vez hay que reconstruir la imagen, porque cambia la versión de Python: `git pull` y `docker compose up -d --build`.

## [1.5.1] - 2026-11-21

### Corregido

- **Partes incompletas:** un archivo por partes (RAR, 7z, ZIP) ya no se descomprime hasta que el bot comprueba con 7z que están todas y sin errores. Antes, con solo la primera parte, podía extraer una película cortada y colocarla en la biblioteca. Si faltan partes, avisa una vez.
- **Download Station:** antes de colocar lo terminado, espera a que los archivos lleven 2 minutos sin cambiar de tamaño ni de fecha.

## [1.5.0] - 2026-11-08

### Añadido

- **Download Station:** se conecta desde Ajustes. El bot pide por el chat la dirección, el puerto, el usuario y la contraseña, que se borra del chat y se guarda cifrada. Si la cuenta tiene verificación en dos pasos, pide el código una sola vez y el NAS recuerda el bot como dispositivo de confianza. Muestra el progreso en Descargas, manda allí los `.torrent`, los enlaces `magnet:` y los enlaces web a un `.torrent`, y avisa y coloca en la biblioteca lo que termina, sin cortar la compartición.
- **Nombres y MKV:** en Ajustes se puede quitar la calidad y el códec del nombre de las películas, y pasar los MP4 a MKV sin recomprimir. Se guarda y sigue activo tras reiniciar.
- **Actualizar desde el bot:** el aviso de versión nueva trae un botón **Actualizar**. El bot descarga la versión de GitHub, instala las librerías de Python que falten, comprueba que carga y se reinicia con ella, sin reconstruir la imagen. Si no arranca tres veces seguidas, vuelve solo a la anterior. En Sistema también se puede volver a la versión anterior.
- Si una versión cambia los programas del sistema, el bot no se actualiza solo y explica cómo reconstruir.

### Para actualizar

- Esta vez todavía a mano, porque cambia la imagen (la conversión a MKV necesita `mkvmerge`): `git pull` y `docker compose up -d --build`. Las siguientes versiones se actualizan desde el bot.

## [1.3.0] - 2026-11-06

### Añadido

- **Archivos `.torrent`:** con `TORRENTS_DIR` definida, los `.torrent` enviados al canal van a esa carpeta para que los recoja tu cliente de torrents. Después hay que aplicar el cambio con `docker compose up -d`.

## [1.2.1] - 2026-11-06

### Añadido

- **Aviso de versiones nuevas:** el bot mira GitHub cada 12 horas y avisa en el canal con las novedades y cómo actualizar. También hay un botón en Sistema. Se desactiva con `UPDATE_CHECK=0`.

### Corregido

- El panel mostraba la versión 1.1.0 en vez de la instalada.

## [1.2.0] - 2026-11-06

### Añadido

- **Enlaces de TMDB y TheTVDB:** si no identifica una peli o serie, envía su enlace al chat y la coloca por su ID.
- **Botón «Dar enlace»** en las preguntas y en Biblioteca → Pendientes.
- **Pide el enlace solo** si corriges el nombre y sigue sin encontrarlo.
- **Varios archivos esperando:** pregunta para cuál es el enlace en vez de adivinar.

### Corregido

- Los enlaces con vista previa de Telegram ya no se tratan como comandos.

[1.7.2]: https://github.com/rubenzori86/telegram-download-daemon-plus/releases/tag/v1.7.2
[1.7.1]: https://github.com/rubenzori86/telegram-download-daemon-plus/releases/tag/v1.7.1
[1.7.0]: https://github.com/rubenzori86/telegram-download-daemon-plus/releases/tag/v1.7.0
[1.6.3]: https://github.com/rubenzori86/telegram-download-daemon-plus/releases/tag/v1.6.3
[1.6.2]: https://github.com/rubenzori86/telegram-download-daemon-plus/releases/tag/v1.6.2
[1.6.1]: https://github.com/rubenzori86/telegram-download-daemon-plus/releases/tag/v1.6.1
[1.6.0]: https://github.com/rubenzori86/telegram-download-daemon-plus/releases/tag/v1.6.0
[1.5.1]: https://github.com/rubenzori86/telegram-download-daemon-plus/releases/tag/v1.5.1
[1.5.0]: https://github.com/rubenzori86/telegram-download-daemon-plus/releases/tag/v1.5.0
[1.3.0]: https://github.com/rubenzori86/telegram-download-daemon-plus/releases/tag/v1.3.0
[1.2.1]: https://github.com/rubenzori86/telegram-download-daemon-plus/releases/tag/v1.2.1
[1.2.0]: https://github.com/rubenzori86/telegram-download-daemon-plus/releases/tag/v1.2.0

import asyncio
import os
import re
import shutil
import subprocess

from humanize import naturalsize
from telethon.tl.types import DocumentAttributeFilename


import logging
# Robustez 8: logger de módulo para errores de extracción en producción
logger = logging.getLogger(__name__)

# Factor de seguridad para estimar el espacio en disco necesario antes de extraer.
# El contenido descomprimido suele pesar bastante más que los archivos comprimidos;
# un factor de 3 es conservador y deja margen para archivos de texto muy comprimidos.
EXTRACTION_DISK_SAFETY_FACTOR = 3
RAR_PART_RE = re.compile(r'^(?P<base>.+?)(?P<sep>[._ -]+)(?P<word>parte?)(?P<num>\d{1,3})\.rar$', re.IGNORECASE)
# Vigilante: busca conjuntos por partes completos que se quedaron sin extraer
WATCH_FIRST_DELAY = 90          # tras arrancar
WATCH_INTERVAL = 600            # cada 10 minutos
WATCH_SETTLE_SECONDS = 120      # las partes tienen que llevar este tiempo sin cambiar
WATCH_SKIP_DIRS = {'renombrados', 'downloadstation'}


class ExtractionManagerMixin:
    """Lógica de detección y autodescompresión."""

    def detect_multipart_set(self, file_path):
        """Detecta conjuntos multipart. Devuelve tipo, nombre base, primera parte y
        name_re, que reconoce por su nombre todas las partes del mismo conjunto."""
        folder = os.path.dirname(file_path)
        filename = os.path.basename(file_path)

        def info(kind, base, start, tail):
            return {'type': kind, 'base': base, 'folder': folder, 'start': os.path.join(folder, start),
                    'name_re': re.compile(re.escape(base) + tail, re.IGNORECASE)}

        # X.part1.rar, y también X_part1.rar, X-part01.rar, X part1.rar, X.parte1.rar
        m = RAR_PART_RE.match(filename)
        if m:
            base, sep, word = m.group('base'), m.group('sep'), m.group('word')
            tail = re.escape(sep + word) + r'(?P<num>\d{1,3})\.rar$'
            data = info('rar_part', base, f"{base}{sep}{word}1.rar", tail)
            for f in self._folder_names(folder):
                n = data['name_re'].match(f)
                if n and int(n.group('num')) == 1:
                    data['start'] = os.path.join(folder, f)
                    break
            return data

        m = re.match(r"^(?P<base>.+?)\.(?:rar|r\d{2})$", filename, re.IGNORECASE)
        if m:
            return info('rar_rNN', m.group('base'), f"{m.group('base')}.rar", r'\.(?:rar|r\d{2})$')

        m = re.match(r"^(?P<base>.+?)\.7z\.\d{3}$", filename, re.IGNORECASE)
        if m:
            return info('7z_001', m.group('base'), f"{m.group('base')}.7z.001", r'\.7z\.\d{3}$')

        m = re.match(r"^(?P<base>.+?)\.(?:zip|z\d{2})$", filename, re.IGNORECASE)
        if m:
            return info('zip_z01', m.group('base'), f"{m.group('base')}.zip", r'\.(?:zip|z\d{2})$')

        m = re.match(r"^(?P<base>.+?)\.zip\.\d{3}$", filename, re.IGNORECASE)
        if m:
            return info('zip_001', m.group('base'), f"{m.group('base')}.zip.001", r'\.zip\.\d{3}$')

        # Genérico: X.001, X.iso.001, X.mkv.001... Solo si hay al menos una segunda parte: un
        # único .001 puede ser parte del nombre y no un conjunto.
        m = re.match(r"^(?P<base>.+)\.\d{3}$", filename, re.IGNORECASE)
        if m and os.path.exists(os.path.join(folder, f"{m.group('base')}.002")):
            return info('generic_001', m.group('base'), f"{m.group('base')}.001", r'\.\d{3}$')
        return None

    @staticmethod
    def _folder_names(folder):
        try:
            return sorted(os.listdir(folder or '.'))
        except OSError:
            return []

    def _set_files(self, info):
        """Partes del conjunto que hay en su carpeta. Por nombre y no con glob: los corchetes
        de «Peli [1080p].part1.rar» son comodines para glob y no encontraba nada."""
        return [os.path.join(info['folder'], f) for f in self._folder_names(info['folder'])
                if info['name_re'].match(f)]

    def _all_needed_parts_present(self, info):
        return os.path.exists(info['start'])

    async def _verify_archive_set(self, start_file, info, run):
        """¿Está el archivo completo? Se prueba entero con 7z, que recorre todos los volúmenes
        y falla si falta alguno. Sin esta prueba no se extrae: unar extrae lo que puede de un
        archivo incompleto y dice que ha ido bien, y eso dejaba películas cortadas.
        Devuelve (completo, explicación)."""
        if not os.path.exists(start_file):
            return False, f"falta la primera parte ({os.path.basename(start_file)})"
        try:
            res = await run(["7z", "t", "-y", start_file])
        except FileNotFoundError:
            res = None
        out = (res.stdout or '') if res else ''
        if res is not None and res.returncode == 0 and 'Everything is Ok' in out:
            vols = re.search(r'^Volumes = (\d+)', out, re.M)
            sizes = re.findall(r'^Size:\s+(\d+)\s*$', out, re.M)
            self._archive_meta[start_file] = {'volumes': int(vols.group(1)) if vols else None,
                                              'size': int(sizes[-1]) if sizes else None}
            return True, f"{vols.group(1)} volúmenes" if vols else "prueba correcta"
        missing = re.findall(r'Missing volume\s*:\s*(\S.*)', out)
        if missing:
            return False, "falta " + ", ".join(sorted({m.strip() for m in missing}))
        if re.search(r'Unexpected end of archive|Unexpected end of data', out):
            return False, "el archivo está incompleto (faltan partes o una parte está a medias)"
        if re.search(r'CRC Failed|Data Error|Headers Error', out):
            return False, "el archivo está dañado (error de datos)"
        # 7z no entiende el formato (p.ej. zip por partes .z01): se prueba con lsar
        if res is None or re.search(r'Can not open the file as|Cannot open the file as|Unsupported', out):
            try:
                alt = await run(["lsar", "-t", start_file])
                if alt.returncode == 0:
                    return True, "prueba correcta (lsar)"
                return False, "la prueba del archivo ha fallado (puede que falten partes)"
            except FileNotFoundError:
                pass
        return False, "la prueba del archivo ha fallado (puede que falten partes)"

    @property
    def _archive_meta(self):
        """Lo que dijo 7z al probar cada archivo: cuántos volúmenes y qué tamaño tiene dentro."""
        if not hasattr(self, '_archive_meta_map'):
            self._archive_meta_map = {}
        return self._archive_meta_map

    @staticmethod
    def _tree_size(folder):
        return sum(os.path.getsize(os.path.join(r, f)) for r, _d, fs in os.walk(folder) for f in fs)

    def _parts_to_delete(self, info, matched_files):
        """Partes que se pueden borrar tras extraer: solo si 7z ha leído tantos volúmenes como
        archivos hay. Si no, son archivos distintos con nombres parecidos."""
        volumes = self._archive_meta.get(info['start'], {}).get('volumes')
        if volumes == len(matched_files) or (volumes is None and info['type'] != 'rar_part'):
            return matched_files
        return [info['start']] if volumes in (None, 1) else []

    async def _warn_incomplete_set(self, set_key, label, detail, parts, client, peer_channel):
        """Avisa una sola vez por conjunto de que no se descomprime."""
        if not hasattr(self, '_incomplete_warned'):
            self._incomplete_warned = set()
        if set_key in self._incomplete_warned:
            return
        self._incomplete_warned.add(set_key)
        try:
            await client.send_message(
                peer_channel,
                f"🧩 **No descomprimo** `{label}`\n"
                f"Tengo {parts} parte{'s' if parts != 1 else ''}, pero {detail}.\n"
                "_Cuando lleguen todas las partes lo descomprimo solo. Así no se queda una peli cortada._")
        except Exception as e:
            logger.debug("No se pudo avisar de partes que faltan: %s", e)

    async def _find_message_ids_by_content(self, client, peer_channel, matched_names, limit=200):
        """Busca IDs de mensajes que contengan nombres de archivo de un set multipart.

        Robustez 6: este método es un FALLBACK de último recurso; únicamente debe llamarse cuando
        no existen IDs registrados explícitamente en self.part_message_ids. El escaneo por texto
        es más frágil porque depende de literales de mensaje que pueden cambiar entre versiones.
        """
        ids = []
        try:
            async for msg in client.iter_messages(peer_channel, limit=limit):
                # Mensajes de texto: buscar el patrón de completado que usa el worker
                if getattr(msg, 'message', None):
                    text = msg.message or ''
                    if '\u2705' in text and 'listo' in text:
                        for part_name in matched_names:
                            if part_name in text:
                                ids.append(msg.id)
                                break
                # Mensajes con documento adjunto: verificar nombre del archivo
                if hasattr(msg, 'media') and msg.media and hasattr(msg.media, 'document'):
                    from telethon.tl.types import DocumentAttributeFilename as _DAF
                    for attr in msg.media.document.attributes:
                        if isinstance(attr, _DAF) and attr.file_name in matched_names:
                            ids.append(msg.id)
                            break
        except Exception as e:
            logger.warning("Error en _find_message_ids_by_content: %s", e)
        return ids

    async def try_auto_extract(self, file_path, queue, client, peer_channel):
        """Ejecuta la extracción automática si corresponde."""
        if not self.auto_extract:
            return
        try:
            await asyncio.sleep(2)
        except Exception:
            pass

        info = self.detect_multipart_set(file_path)
        if not info:
            return

        folder = os.path.dirname(file_path)

        # Helper de log: consola + archivo en la carpeta del set
        log_file_path = os.path.join(folder, f"{os.path.basename(folder)}_extraccion.log")

        def xlog(msg, level='debug'):
            """Log a consola (via logger) y a archivo en la carpeta del set."""
            if level == 'info':
                logger.info(msg)
            elif level == 'warning':
                logger.warning(msg)
            elif level == 'error':
                logger.error(msg)
            else:
                logger.debug(msg)
            try:
                with open(log_file_path, 'a', encoding='utf-8') as lf:
                    import datetime
                    lf.write(f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
            except Exception:
                pass

        base_name = info['base']
        matched_files = []
        total_bytes = 0

        def same_set(item):
            return bool(info['name_re'].match(item.get('filename') or ''))

        # Si quedan partes por bajar no se prueba todavía: la última lo dispara.
        temp_list = []
        while not queue.empty():
            temp_list.append(queue.get_nowait())
        for item in temp_list:
            queue.put_nowait(item)
        if any(same_set(item) for item in temp_list):
            xlog(f"⏳ multipart: Hay partes de '{base_name}' en la cola. Esperando...", 'debug')
            return
        busy = list(self.active_downloads.values()) + list(getattr(self, 'deferred_items', {}).values())
        if any(same_set(item) and item.get('filename') != os.path.basename(file_path) for item in busy):
            xlog(f"⏳ multipart: Aún se está bajando otra parte de '{base_name}'. Esperando...", 'debug')
            return

        if info['type'] == 'rar_part' and not os.path.exists(info['start']):
            # No está la parte 1 ni viene de camino. Puede ser un RAR suelto que solo se llame
            # así («Boda Parte 2.rar»): se prueba solo.
            name = os.path.basename(file_path)
            info = {'type': 'rar_single', 'base': name[:-4], 'folder': folder, 'start': file_path,
                    'name_re': re.compile(re.escape(name) + '$', re.IGNORECASE)}

        if not self._all_needed_parts_present(info):
            xlog(f"⚠️ Aún no están todas las partes físicas para: {file_path}", 'debug')
            return

        start_file = info['start']
        extracted_label = info.get('base') or os.path.basename(start_file)

        set_key = extracted_label
        if set_key in self.extracted_sets:
            # ... (clean residual parts logic) ...
            if self.clean_parts_after_extract and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                    xlog(f"🧹 Parte residual eliminada: {os.path.basename(file_path)}", 'debug')
                except Exception as e:
                    xlog(f"Error eliminando parte residual: {e}", 'warning')

            try:
                ids_to_delete = self.part_message_ids.get(set_key, [])
                if not ids_to_delete:
                    filename_only = os.path.basename(file_path)
                    async for msg in client.iter_messages(peer_channel, limit=100):
                        if getattr(msg, 'message', None) and filename_only in msg.message and 'listo' in msg.message:
                            ids_to_delete.append(msg.id)

                if ids_to_delete:
                    await client.delete_messages(peer_channel, ids_to_delete, revoke=True)
                    if set_key in self.part_message_ids:
                        del self.part_message_ids[set_key]
            except Exception as e:
                xlog(f"Error borrando mensajes residuales: {e}", 'warning')
            return

        matched_files = self._set_files(info)

        if not hasattr(self, 'extracting_sets'):
            self.extracting_sets = {}
        if set_key in self.extracting_sets:
            # Ya se está comprobando: puede que con menos partes de las que hay ahora.
            # Se apunta para volver a mirar en cuanto acabe (caso Street Fighter: la
            # última parte llegó durante la comprobación y nadie volvió a mirar).
            self._extract_recheck.add(set_key)
            xlog(f"⏳ '{extracted_label}' ya se está comprobando: lo vuelvo a mirar al acabar", 'info')
            return

        xlog(f"🔎 Comprobando '{extracted_label}' antes de extraer ({len(matched_files)} partes)", 'info')
        self.extracting_sets[set_key] = f"🔄 Descomprimiendo {extracted_label} ({len(matched_files)} partes)..."

        matched_names = {os.path.basename(p) for p in matched_files}
        total_bytes = 0
        for p in matched_files:
            try:
                total_bytes += os.path.getsize(p)
            except Exception:
                pass

        # Bug 5: ejecutar subprocesos (7z, unrar, unar) en un hilo aparte con
        # asyncio.to_thread() para NO bloquear el event loop principal. Antes se
        # usaba subprocess.run() síncrono dentro de una corrutina async, lo que
        # congelaba descargas, keepalives de Telethon y la respuesta a botones
        # mientras duraba la extracción (minutos en archivos grandes).
        def _run_sync(cmd, cwd=None):
            return subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors='ignore',
                cwd=cwd,
            )

        async def _run_subprocess(cmd, cwd=None):
            return await asyncio.to_thread(_run_sync, cmd, cwd)

        async def _probe_archive_info(start_path):
            try:
                res = await _run_subprocess(["7z", "l", "-slt", start_path])
                vols = None
                tps = None
                for line in (res.stdout or '').splitlines():
                    line = line.strip()
                    if line.startswith("Volumes ="):
                        try:
                            vols = int(line.split('=', 1)[1].strip())
                        except Exception:
                            pass
                    if line.startswith("Total Physical Size ="):
                        try:
                            tps = int(line.split('=', 1)[1].strip())
                        except Exception:
                            pass
                return {"volumes": vols, "total_physical_size": tps}
            except Exception:
                return {"volumes": None, "total_physical_size": None}

        def _ensure_unique_output_dir(base_folder, base_label):
            safe = os.path.join(base_folder, f"{base_label}_EXTRAIDO")
            if not os.path.exists(safe):
                try:
                    os.makedirs(safe, exist_ok=True)
                except Exception:
                    pass
                return safe
            suffix = 2
            while True:
                cand = os.path.join(base_folder, f"{base_label}_EXTRAIDO_{suffix}")
                if not os.path.exists(cand):
                    try:
                        os.makedirs(cand, exist_ok=True)
                    except Exception:
                        pass
                    return cand
                suffix += 1

        start_extract_msg = None
        try:
            ok, detail = await self._verify_archive_set(start_file, info, _run_subprocess)
            if not ok and info['type'] == 'rar_single':
                detail = "falta la primera parte"
            if not ok:
                xlog(f"🧩 No se extrae '{extracted_label}': {detail}", 'warning')
                # el vigilante no repite la prueba hasta que cambie alguna parte
                self._extract_failed_sig[(folder, set_key)] = self._set_signature(matched_files)
                if set_key not in self._extract_recheck:
                    await self._warn_incomplete_set(set_key, extracted_label, detail, len(matched_files),
                                                    client, peer_channel)
                if set_key in self.extracting_sets:
                    del self.extracting_sets[set_key]
                return
            xlog(f"✅ '{extracted_label}' comprobado y completo ({detail})", 'info')
            # la última parte puede haber llegado mientras se probaba: 7z ya la ha leído
            matched_files = self._set_files(info)
            matched_names = {os.path.basename(p) for p in matched_files}
            total_bytes = sum(os.path.getsize(p) for p in matched_files)
            self._extract_recheck.discard(set_key)
            if hasattr(self, '_incomplete_warned'):
                self._incomplete_warned.discard(set_key)

            base_target = os.path.join(folder, f"{extracted_label}_EXTRAIDO")
            tmp_target = base_target + ".tmp"
            if os.path.isdir(base_target) and any(os.scandir(base_target)):
                xlog(f"⚠️ Ya existe extracción previa para '{extracted_label}' en {base_target}. Se omite nueva extracción.", 'info')
                self.extracted_sets.add(set_key)
                if self.clean_parts_after_extract:
                    removed = 0
                    for p in self._parts_to_delete(info, matched_files):
                        try:
                            os.remove(p)
                            removed += 1
                        except Exception:
                            pass
                    xlog(f"🧹 Partes locales eliminadas (preexistente): {removed}", 'debug')
                try:
                    ids = []
                    async for msg in client.iter_messages(peer_channel, limit=1000):
                        if hasattr(msg, 'media') and msg.media and hasattr(msg.media, 'document'):
                            for attr in msg.media.document.attributes:
                                if isinstance(attr, DocumentAttributeFilename) and attr.file_name in matched_names:
                                    ids.append(msg.id)
                                    break
                        if getattr(msg, 'message', None):
                            text = msg.message or ''
                            if '✅' in text and 'listo' in text:
                                for part_name in matched_names:
                                    if part_name in text:
                                        ids.append(msg.id)
                                        break
                    if ids:
                        try:
                            await client.delete_messages(peer_channel, ids, revoke=True)
                            xlog(f"🗑️ Mensajes de partes eliminados: {len(ids)}", 'debug')
                            if set_key in self.part_message_ids:
                                del self.part_message_ids[set_key]
                        except Exception as e:
                            xlog(f"No se pudieron borrar mensajes: {e}", 'warning')
                except Exception as e:
                    xlog(f"Error buscando mensajes para borrar: {e}", 'warning')
                return

            try:
                if os.path.isdir(tmp_target):
                    for e in os.scandir(tmp_target):
                        try:
                            if e.is_file():
                                os.remove(e.path)
                        except Exception:
                            pass
                else:
                    os.makedirs(tmp_target, exist_ok=True)
            except Exception:
                pass

            xlog(f"🗜️ Intentando extraer set multipart desde: {start_file}", 'info')
            start_extract_msg = None
            try:
                start_extract_msg = await client.send_message(
                    peer_channel,
                    f"🗜️ **Descomprimiendo set multipart:**\n📦 `{extracted_label}` ({len(matched_files)} partes, {naturalsize(total_bytes)})\n⏳ _Procesando en segundo plano en el NAS..._"
                )
            except Exception as e:
                logger.debug("No se pudo enviar aviso de inicio de extracción: %s", e)

            async with self.extraction_lock:
                xlog(f"🔒 Lock de extracción adquirido para '{extracted_label}'", 'debug')

                # Verificar espacio libre en disco DENTRO del lock para evitar la carrera:
                # si dos sets terminan casi a la vez, ambos podrían pasar el chequeo antes
                # de que el primero libere espacio al borrar sus partes. Con el lock adquirido
                # el chequeo siempre refleja el espacio real disponible en ese instante.
                try:
                    safety_factor = getattr(self, 'extraction_disk_safety_factor', EXTRACTION_DISK_SAFETY_FACTOR)
                    free_bytes = shutil.disk_usage(folder).free
                    needed_bytes = total_bytes * safety_factor
                    if free_bytes < needed_bytes:
                        xlog(
                            f"⚠️ Espacio insuficiente para extraer '{extracted_label}': "
                            f"libre={naturalsize(free_bytes)}, "
                            f"estimado necesario={naturalsize(needed_bytes)} "
                            f"({safety_factor}× {naturalsize(total_bytes)} comprimido). "
                            f"Se reintentará cuando haya más espacio.",
                            'warning'
                        )
                        if set_key in self.extracting_sets:
                            del self.extracting_sets[set_key]
                        return
                except Exception as e:
                    xlog(f"⚠️ No se pudo verificar el espacio en disco: {e}. Continuando de todas formas.", 'warning')
                if info['type'].startswith('rar'):
                    try:
                        xlog("Intentando con unrar (prioritario para RAR)...", 'debug')
                        result = await _run_subprocess(["unrar", "x", "-o-", "-y", start_file, tmp_target])
                        xlog(result.stdout, 'debug')
                    except FileNotFoundError:
                        result = subprocess.CompletedProcess(args=[], returncode=1, stdout="unrar no disponible")

                    if result.returncode != 0:
                        xlog("unrar falló o no disponible, intentando con 7z...", 'debug')
                        result = await _run_subprocess(["7z", "x", "-aos", "-y", f"-o{tmp_target}", start_file])
                        xlog(result.stdout, 'debug')
                        if result.returncode != 0:
                            try:
                                xlog("7z falló, intentando con 'unar'...", 'debug')
                                result = await _run_subprocess(["unar", "-quiet", "-o", tmp_target, start_file])
                                xlog(result.stdout, 'debug')
                            except FileNotFoundError:
                                xlog("❌ 'unar' no está disponible", 'error')
                else:
                    result = await _run_subprocess(["7z", "x", "-aos", "-y", f"-o{tmp_target}", start_file])
                    xlog(result.stdout, 'debug')
                    if result.returncode != 0:
                        try:
                            xlog("7z falló, intentando con 'unar'...", 'debug')
                            result = await _run_subprocess(["unar", "-quiet", "-o", tmp_target, start_file])
                            xlog(result.stdout, 'debug')
                        except FileNotFoundError:
                            xlog("❌ 'unar' no está disponible", 'error')

                # unrar-free y unar dicen «OK» aunque se queden a medias: manda el tamaño que
                # vio 7z al probar el archivo.
                expected = self._archive_meta.get(start_file, {}).get('size')
                if result.returncode == 0 and expected:
                    got = await asyncio.to_thread(self._tree_size, tmp_target)
                    if got != expected:
                        xlog(f"⚠️ Extraídos {got} bytes y deberían ser {expected}: repito con 7z", 'warning')
                        await asyncio.to_thread(shutil.rmtree, tmp_target, True)
                        os.makedirs(tmp_target, exist_ok=True)
                        result = await _run_subprocess(["7z", "x", "-aoa", "-y", f"-o{tmp_target}", start_file])
                        got = await asyncio.to_thread(self._tree_size, tmp_target)
                        if result.returncode == 0 and got != expected:
                            result = subprocess.CompletedProcess(args=[], returncode=2, stdout="tamaño incorrecto")

                if result.returncode == 0:
                    xlog("✅ Extracción completada exitosamente", 'info')
                    try:
                        parts_count = len(matched_files)
                        size_str = naturalsize(total_bytes)
                        origin_link = self.origin_links.get(set_key, "N/A")
                        success_msg = f"✅ El archivo **'{extracted_label}'** se ha extraído correctamente ({parts_count} partes, {size_str})."
                        if origin_link != "N/A":
                            success_msg += f"\n🔗 **Origen:** {origin_link}"

                        from telethon import Button
                        buttons = None
                        if origin_link != "N/A":
                            try:
                                link_parts = origin_link.replace('https://t.me/c/', '').split('/')
                                if len(link_parts) >= 2:
                                    channel = link_parts[0]
                                    msg_id = link_parts[1]
                                    button_data = f"delete_extraction_{channel}_{msg_id}"
                                    buttons = [
                                        [Button.inline("🗑️ Borrar este mensaje y el original", data=button_data)]
                                    ]
                            except Exception as e:
                                xlog(f"Error creando botón de borrado: {e}", 'debug')

                        extraction_msg = await client.send_message(peer_channel, success_msg, buttons=buttons)
                        xlog("✅ Mensaje informativo enviado", 'info')

                        if origin_link != "N/A" and hasattr(self, 'register_extraction_message'):
                            self.register_extraction_message(origin_link, extraction_msg.id)
                    except Exception as e:
                        xlog(f"No se pudo enviar mensaje informativo: {e}", 'warning')

                    try:
                        if not (os.path.isdir(base_target) and any(os.scandir(base_target))):
                            os.replace(tmp_target, base_target)
                        else:
                            for e in os.scandir(tmp_target):
                                try:
                                    if e.is_file():
                                        os.remove(e.path)
                                except Exception:
                                    pass
                            try:
                                os.rmdir(tmp_target)
                            except Exception:
                                pass
                    except Exception:
                        pass
                    self.extracted_sets.add(set_key)

                    if hasattr(self, 'rename_media_in_folder'):
                        asyncio.create_task(self.rename_media_in_folder(base_target, client, peer_channel))

                    if self.clean_parts_after_extract:
                        removed = 0
                        deletable = self._parts_to_delete(info, matched_files)
                        if len(deletable) != len(matched_files):
                            xlog(f"⚠️ Hay {len(matched_files)} archivos y 7z solo usó otros: no borro los que sobran", 'warning')
                        for p in deletable:
                            try:
                                os.remove(p)
                                removed += 1
                            except Exception as e:
                                xlog(f"No se pudo eliminar parte {p}: {e}", 'warning')
                        # Sin partes ya no hay nada que saltarse. Si se vuelve a bajar el mismo
                        # conjunto es a propósito: antes se borraba por «residual».
                        self.extracted_sets.discard(set_key)
                        xlog(f"🧹 Partes locales eliminadas: {removed}", 'debug')

                    try:
                        ids = []
                        if set_key in self.part_message_ids:
                            ids.extend(self.part_message_ids[set_key])
                            xlog(f"Agregados {len(self.part_message_ids[set_key])} IDs desde cache para borrado", 'debug')

                        if not ids or len(ids) < len(matched_names):
                            xlog("Buscando mensajes de partes en el chat (fallback por texto)...", 'debug')
                            content_ids = await self._find_message_ids_by_content(
                                client, peer_channel, matched_names, limit=200
                            )
                            for mid in content_ids:
                                if mid not in ids:
                                    ids.append(mid)

                        if ids:
                            ids = list(set(ids))
                            try:
                                await client.delete_messages(peer_channel, ids, revoke=True)
                                xlog(f"🗑️ Mensajes de partes eliminados: {len(ids)}", 'debug')
                            except Exception as e:
                                xlog(f"No se pudieron borrar mensajes de partes: {e}", 'warning')
                        else:
                            xlog("No se encontraron mensajes de partes para borrar.", 'debug')
                    except Exception as e:
                        xlog(f"Error general buscando/borrando mensajes de partes: {e}", 'warning')

                    if set_key in self.part_message_ids:
                        del self.part_message_ids[set_key]
                    if set_key in self.origin_links:
                        del self.origin_links[set_key]
                    if set_key in self.extracting_sets:
                        del self.extracting_sets[set_key]
                else:
                    xlog(f"❌ La extracción falló con código {result.returncode}. Se reintentará más tarde.", 'error')
                    if set_key in self.extracting_sets:
                        del self.extracting_sets[set_key]
        except FileNotFoundError:
            xlog("❌ Herramientas de extracción no disponibles en el contenedor", 'error')
            if set_key in self.extracting_sets:
                del self.extracting_sets[set_key]
        except Exception as e:
            xlog(f"❌ Error durante la extracción: {e}", 'error')
            if set_key in self.extracting_sets:
                del self.extracting_sets[set_key]
        finally:
            if start_extract_msg:
                try:
                    await client.delete_messages(peer_channel, [start_extract_msg.id], revoke=True)
                except Exception:
                    pass
            if set_key in self.extracting_sets:
                del self.extracting_sets[set_key]
            if set_key in self._extract_recheck:
                # llegó otra parte mientras se comprobaba: se mira otra vez con lo que hay ahora
                self._extract_recheck.discard(set_key)
                if set_key not in self.extracted_sets and os.path.exists(start_file):
                    xlog(f"🔁 Vuelvo a mirar '{extracted_label}' con las partes que hay ahora", 'info')
                    asyncio.create_task(self.try_auto_extract(start_file, queue, client, peer_channel))

    # ---------- vigilante: conjuntos completos que se quedaron sin extraer ----------
    @property
    def _extract_recheck(self):
        if not hasattr(self, '_extract_recheck_set'):
            self._extract_recheck_set = set()
        return self._extract_recheck_set

    @property
    def _extract_failed_sig(self):
        if not hasattr(self, '_extract_failed_sig_map'):
            self._extract_failed_sig_map = {}
        return self._extract_failed_sig_map

    @staticmethod
    def _set_signature(files):
        sig = []
        for f in sorted(files):
            try:
                st = os.stat(f)
                sig.append((os.path.basename(f), st.st_size, st.st_mtime_ns))
            except OSError:
                sig.append((os.path.basename(f), None, None))
        return tuple(sig)

    def _scan_pending_sets(self, settle_seconds=WATCH_SETTLE_SECONDS):
        """Conjuntos por partes que hay en la carpeta de descargas, con sus partes quietas.
        Solo conjuntos de varias partes de verdad (no un .rar o .zip suelto)."""
        import time
        found = {}
        now = time.time()
        for root, dirs, files in os.walk(self.download_folder):
            dirs[:] = [d for d in dirs if not d.startswith('.') and d not in WATCH_SKIP_DIRS
                       and '_EXTRAIDO' not in d]
            for f in files:
                info = self.detect_multipart_set(os.path.join(root, f))
                if not info:
                    continue
                key = (root, info['base'])
                if key not in found:
                    found[key] = info
        sets = []
        for (root, base), info in found.items():
            parts = self._set_files(info)
            if len(parts) < 2 or not os.path.exists(info['start']):
                continue
            try:
                if any(now - os.path.getmtime(p) < settle_seconds for p in parts):
                    continue   # todavía se está escribiendo o moviendo alguna parte
            except OSError:
                continue
            sets.append((root, base, info['start'], self._set_signature(parts)))
        return sets

    async def scan_and_extract(self, queue, client, peer_channel):
        """Una pasada del vigilante. Devuelve cuántos conjuntos ha intentado."""
        if not self.auto_extract:
            return 0
        tried = 0
        for root, base, start, sig in await asyncio.to_thread(self._scan_pending_sets):
            if base in self.extracted_sets or base in getattr(self, 'extracting_sets', {}):
                continue
            if self._extract_failed_sig.get((root, base)) == sig:
                continue   # ya se probó así y estaba incompleto: hasta que cambie algo, no
            logger.info("🔎 Vigilante: conjunto sin extraer, lo compruebo: %s", base)
            tried += 1
            await self.try_auto_extract(start, queue, client, peer_channel)
        return tried

    async def extraction_watch_loop(self, queue, client, peer_channel):
        await asyncio.sleep(WATCH_FIRST_DELAY)
        while True:
            try:
                await self.scan_and_extract(queue, client, peer_channel)
            except Exception as e:
                logger.warning("Vigilante de extracción: %s", e)
            await asyncio.sleep(WATCH_INTERVAL)

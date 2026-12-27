# -*- coding: utf-8 -*-
import asyncio
import glob
import hashlib
import json
import logging
import os
import random
import re
import subprocess
import time
from shutil import move
from humanize import naturalsize
from telethon.errors import ChannelInvalidError, ChannelPrivateError, FloodWaitError
from .download_media import DownloadMedia
from .utils import TELEGRAM_DAEMON_TEMP_SUFFIX, get_file_emoji

logger = logging.getLogger(__name__)

CHUNK_SIZE = 512 * 1024
MAX_STALLS = 5                      # cortes seguidos sin avanzar antes de soltar la descarga
MIN_PROGRESS = 4 * 1024 * 1024      # avanzar esto entre cortes cuenta como que funciona
# Si Telegram falla de verdad, la descarga se aparta y se reintenta sola (min)
DEFER_MINUTES = (10, 30, 60, 180, 360, 720)
STALE_PARTIAL_DAYS = 7


def is_transient_error(e):
    """¿Es un fallo pasajero de Telegram o de la red (y no de este archivo)?"""
    if isinstance(e, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return True
    if type(e).__name__ in ('ServerError', 'RpcCallFailError', 'TimedOutError', 'InterdcCallErrorError',
                            'InterdcCallRichErrorError', 'RpcMcgetFailError'):
        return True
    return bool(re.search(r'Request was unsuccessful|while disconnected|Timeout while fetching', str(e)))


class DownloadEngineMixin:
    """Mixin para el motor de descarga, workers asíncronos, reanudación y gestión de archivos."""

    async def list_download_folder(self):
        """Lista el contenido de la carpeta de descargas de forma asíncrona."""
        result = await asyncio.to_thread(
            subprocess.run, ["ls -l " + self.download_folder],
            shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        return result.stdout.decode('utf-8')

    def clean_downloads_folder(self):
        """Limpia archivos temporales .tdd de la carpeta de descargas."""
        pattern = os.path.join(self.temp_folder, f"*.{TELEGRAM_DAEMON_TEMP_SUFFIX}")
        files = glob.glob(pattern)
        if not files:
            return f"🧹 No hay archivos temporales (.{TELEGRAM_DAEMON_TEMP_SUFFIX}) en {self.temp_folder}"
        removed = 0
        for f in files:
            try:
                os.remove(f)
                removed += 1
            except Exception as e:
                logger.warning("Error eliminando %s: %s", f, e)
        return f"🧹 Archivos temporales limpiados: {removed} en {self.temp_folder}"

    async def resolve_message(self, item):
        """Mensaje original o, si no hay acceso a ese canal, la copia reenviada al chat. La copia
        se vuelve a pedir con el cliente que descarga: vale en modo híbrido y tras un reinicio."""
        error = None
        try:
            message = await self.get_media_message(item['download_media'])
            if message:
                return message
        except (ChannelPrivateError, ChannelInvalidError, ValueError) as e:
            # ValueError: Telethon no conoce el canal
            if is_transient_error(e):
                raise
            error = e
        if item.get('copy'):
            try:
                message = await self.get_media_message(DownloadMedia(*item['copy']))
                if message:
                    logger.info("Sin acceso al mensaje original (%s): uso el reenviado",
                                type(error).__name__ if error else "no existe")
                    return message
            except (ChannelPrivateError, ChannelInvalidError, ValueError) as e:
                if is_transient_error(e):
                    raise
                error = error or e
        direct = item.get('direct_message')
        if self.download_client is self.client and getattr(direct, 'media', None):
            return await self.get_media_message(direct)
        if error:
            raise error
        return None

    async def get_media_message(self, message_media):
        """Obtiene el mensaje con media verificando duplicados."""
        if isinstance(message_media, DownloadMedia):
            message = await message_media.get_message(self.download_client)
        else:
            message = message_media

        if message and hasattr(message, 'media') and message.media:
            if hasattr(message.media, 'document') or hasattr(message.media, 'photo'):
                filename = self.get_filename(message)

                temp_exists = os.path.exists(
                    os.path.join(self.temp_folder, "{0}.{1}".format(filename, TELEGRAM_DAEMON_TEMP_SUFFIX))
                )
                final_exists = os.path.exists(os.path.join(self.download_folder, filename))

                if (temp_exists or final_exists) and self.duplicates == "ignore":
                    raise Exception("DUPLICATE_IGNORED:{0}".format(filename))

                return message
            else:
                raise Exception("NOT_DOWNLOADABLE")

    async def queue_download(self, event, channel, message_id,
                             destination='.', direct_message=None,
                             *, client=None, queue=None, save_fn=None, copy=None):
        """Encola una descarga nueva, pre-resuelve el nombre y persiste la cola."""
        client_ref = client or self.client
        queue_ref = queue or getattr(self, 'current_queue', None)

        new_download_media = DownloadMedia(
            channel=channel, message_id=message_id, destination=destination
        )
        link = new_download_media.get_link()

        if link in self.active_and_queued_links:
            return

        resolved_filename = "unknown"
        caption = None
        try:
            if direct_message and direct_message.media:
                resolved_filename = self.get_filename(direct_message)
                caption = direct_message.message
            else:
                message = await client_ref.get_messages(channel, ids=message_id)
                if message and message.media:
                    resolved_filename = self.get_filename(message)
                    caption = message.message
        except Exception as e:
            logger.debug("No se pudo pre-resolver el nombre del archivo: %s", e)

        self.active_and_queued_links.add(link)

        # Sin progreso individual no hay mensaje por archivo: la confirmación es el panel, una
        # vez por tanda. Si Telegram no deja confirmar, el archivo se encola igualmente.
        reply_msg = None
        if self.individual_progress_messages:
            try:
                reply_msg = await event.reply(f"{link} agregado a la cola")
            except Exception as e:
                logger.warning("No se pudo confirmar %s: %s", link, e)

        if queue_ref:
            await queue_ref.put(dict(
                event=event,
                download_media=new_download_media,
                reply_msg=reply_msg,
                retries=0,
                filename=resolved_filename,
                direct_message=direct_message,
                copy=copy,
            ))
            logger.debug("Descarga agregada a la cola. Tamaño de cola: %s", queue_ref.qsize())

        async def _safe_save():
            try:
                if save_fn:
                    await save_fn()
                elif hasattr(self, 'save_queue_to_disk') and queue_ref:
                    await self.save_queue_to_disk(queue_ref)
            except Exception as e:
                logger.warning("No se pudo guardar la cola en disco: %s", e)

        asyncio.create_task(_safe_save())

        if hasattr(self, 'ensure_question'):
            try:
                await self.ensure_question(link, resolved_filename, caption)
            except Exception as e:
                logger.debug("No se pudo preguntar por %s: %s", resolved_filename, e)

        self.schedule_panel_refresh(event.chat_id)

    async def cancel_all_downloads(self, queue, client):
        """Cancela todas las descargas, vacía la cola, limpia temp y mensajes."""
        try:
            cancelled_count = 0
            message_ids_to_delete = []

            active_links = []
            for worker_item in list(self.active_downloads.values()):
                link = worker_item['download_media'].get_link()
                active_links.append(link)
                self.cancelled_links.add(link)
                cancelled_count += 1
                if worker_item.get('reply_msg') and hasattr(worker_item['reply_msg'], 'id'):
                    message_ids_to_delete.append(worker_item['reply_msg'].id)

            queued_count = 0
            queued_links = []
            while not queue.empty():
                try:
                    item = queue.get_nowait()
                    link = item['download_media'].get_link()
                    queued_links.append(link)
                    self.cancelled_links.add(link)
                    if link in self.active_and_queued_links:
                        self.active_and_queued_links.remove(link)
                    queued_count += 1
                    if item.get('reply_msg') and hasattr(item['reply_msg'], 'id'):
                        message_ids_to_delete.append(item['reply_msg'].id)
                except asyncio.QueueEmpty:
                    break

            for link in list(self.deferred_items):
                self.deferred_items.pop(link, None)
                self.active_and_queued_links.discard(link)
                queued_count += 1

            await asyncio.sleep(0.5)

            pattern = os.path.join(self.temp_folder, f"*.{TELEGRAM_DAEMON_TEMP_SUFFIX}")
            temp_files = glob.glob(pattern)
            temp_removed = 0
            for temp_file in temp_files:
                try:
                    os.remove(temp_file)
                    temp_removed += 1
                except Exception as e:
                    logger.warning("Error eliminando %s: %s", temp_file, e)

            try:
                with open(self.pending_downloads_file, 'w', encoding='utf-8') as f:
                    json.dump([], f, indent=2)
            except Exception as e:
                logger.warning("Error vaciando pending_downloads.json: %s", e)

            deleted_messages = 0
            chat_id = self.raw_channel_id

            if message_ids_to_delete:
                try:
                    for i in range(0, len(message_ids_to_delete), 100):
                        batch = message_ids_to_delete[i:i+100]
                        try:
                            await client.delete_messages(chat_id, batch, revoke=True)
                            deleted_messages += len(batch)
                        except Exception as e:
                            logger.warning("Error eliminando mensajes batch %s: %s", i, e)
                except Exception as e:
                    logger.warning("Error eliminando mensajes de descarga: %s", e)

            try:
                progress_message_ids = []
                filenames_in_progress = list(self.in_progress.keys())

                async for msg in client.iter_messages(chat_id, limit=200):
                    if hasattr(msg, 'message') and msg.message:
                        msg_text = msg.message
                        if '▰' in msg_text or '▱' in msg_text or '%' in msg_text:
                            for filename in filenames_in_progress:
                                if filename in msg_text:
                                    progress_message_ids.append(msg.id)
                                    break
                        elif 'Descargando archivo' in msg_text or ('✅' in msg_text and 'listo' in msg_text):
                            progress_message_ids.append(msg.id)

                if progress_message_ids:
                    progress_message_ids = list(set(progress_message_ids))
                    for i in range(0, len(progress_message_ids), 100):
                        batch = progress_message_ids[i:i+100]
                        try:
                            await client.delete_messages(chat_id, batch, revoke=True)
                            deleted_messages += len(batch)
                        except Exception as e:
                            logger.warning("Error eliminando mensajes de progreso batch %s: %s", i, e)
            except Exception as e:
                logger.warning("Error buscando mensajes de progreso: %s", e)

            self.in_progress.clear()
            self.partial_files_cache = {}
            self.resume_offsets.clear()
            self.paused_links.clear()
            self.active_status_message_id = None
            self.active_status_chat_id = None
            self.last_status_content = None

            async def delayed_cleanup():
                await asyncio.sleep(2)
                links_to_remove = set(active_links + queued_links)
                workers_to_remove = []
                for worker_id, worker_item in list(self.active_downloads.items()):
                    link = worker_item['download_media'].get_link()
                    if link in links_to_remove:
                        workers_to_remove.append(worker_id)
                for worker_id in workers_to_remove:
                    if worker_id in self.active_downloads:
                        del self.active_downloads[worker_id]

            asyncio.create_task(delayed_cleanup())

            return f"🛑 **Todas las descargas canceladas:**\n\n" \
                   f"• Descargas activas canceladas: {cancelled_count}\n" \
                   f"• Items en cola eliminados: {queued_count}\n" \
                   f"• Archivos temporales eliminados: {temp_removed}\n" \
                   f"• Mensajes eliminados del chat: {deleted_messages}\n" \
                   f"• JSON de pendientes vaciado\n\n" \
                   f"✅ Sistema limpiado completamente"
        except Exception as e:
            import traceback
            traceback.print_exc()
            return f"❌ Error cancelando todas las descargas: {str(e)}"

    # ---------- descarga que sigue donde se quedó ----------
    @property
    def deferred_items(self):
        """Descargas apartadas porque Telegram fallaba: link -> item."""
        if not hasattr(self, '_deferred_items'):
            self._deferred_items = {}
        return self._deferred_items

    @staticmethod
    def temp_name_for(message, filename):
        """Nombre temporal fijo para cada archivo de Telegram (por su ID): al reintentar o tras
        un reinicio se continúa ese mismo, y nunca otro que solo se llame igual (varios
        «7.mp4», o X.7z.001 y X.7z.002)."""
        media = message.media
        doc = getattr(media, 'document', None) or getattr(media, 'photo', None)
        key = f"{getattr(doc, 'id', 0)}-{getattr(doc, 'size', 0) or 0}"
        tag = hashlib.sha1(key.encode()).hexdigest()[:8]
        name, ext = os.path.splitext(filename)
        return f"{name}-{tag}{ext}"

    @staticmethod
    def resume_point(path, size):
        """Desde qué byte seguir: lo que haya en disco, en trozos completos."""
        try:
            have = os.path.getsize(path)
        except OSError:
            return 0
        if not size or have > size:
            return 0
        return have if have == size else have - have % CHUNK_SIZE

    async def download_resumable(self, message, path, size, link, callback):
        """Descarga a path continuando lo que haya. Un corte de Telegram no tira lo bajado: se
        espera un poco y se sigue. Termina solo si el tamaño es exacto."""
        stalls = 0
        while True:
            start = self.resume_point(path, size)
            if size and start == size:
                return
            error = None
            try:
                with open(path, 'r+b' if os.path.exists(path) else 'wb') as f:
                    f.truncate(start)
                    f.seek(start)
                    async for chunk in self.download_client.iter_download(
                            message.media, offset=start, request_size=CHUNK_SIZE):
                        if link in self.cancelled_links:
                            raise Exception("CANCELLED")
                        f.write(chunk)
                        await callback(f.tell(), size)
            except Exception as e:
                if not is_transient_error(e):
                    raise
                error = e
            have = os.path.getsize(path)
            if error is None and (not size or have == size):
                return
            stalls = 0 if have - start >= MIN_PROGRESS else stalls + 1
            if stalls >= MAX_STALLS:
                raise error or Exception(f"descarga incompleta: {have} de {size} bytes")
            wait = min(5 * 2 ** stalls, 60)
            logger.warning("Corte bajando %s en %s (%s). Sigo en %ss", os.path.basename(path),
                           naturalsize(have), error or "terminó antes de tiempo", wait)
            for _ in range(wait):
                if link in self.cancelled_links:
                    raise Exception("CANCELLED")
                if link in self.paused_links:
                    raise Exception("PAUSED")
                await asyncio.sleep(1)

    async def defer_download(self, item, queue, reply_msg, error):
        """Telegram no responde: se aparta la descarga y se vuelve a poner en cola más tarde."""
        n = item.get('deferrals', 0)
        minutes = DEFER_MINUTES[n]
        item['deferrals'] = n + 1
        item['retries'] = 0
        item.pop('started_at', None)
        link = item['download_media'].get_link()
        self.deferred_items[link] = item
        when = time.strftime('%H:%M', time.localtime(time.time() + minutes * 60))
        try:
            done = os.path.getsize(item.get('temp_path') or '')
        except OSError:
            done = 0
        logger.warning("Aplazo %s hasta las %s: %s", item.get('filename'), when, error)
        try:
            await self.notice(reply_msg, f"⏳ **Telegram está fallando.** Lo reintento solo a las {when}\n"
                                         f"📄 `{item.get('filename')}`\n"
                                         f"_Llevo {naturalsize(done)} y sigo desde ahí._")
        except Exception:
            pass

        async def later():
            await asyncio.sleep(minutes * 60)
            if self.deferred_items.pop(link, None) is not None:
                await queue.put(item)
        asyncio.create_task(later())

    def purge_stale_partials(self, days=STALE_PARTIAL_DAYS):
        """Borra parciales abandonados. Solo si no hay nada bajando, en pausa ni aplazado."""
        if self.active_and_queued_links or self.active_downloads or self.paused_items or self.deferred_items:
            return 0, 0
        n = freed = 0
        for path in glob.glob(os.path.join(glob.escape(self.temp_folder), f"*.{TELEGRAM_DAEMON_TEMP_SUFFIX}")):
            try:
                if time.time() - os.path.getmtime(path) > days * 86400:
                    size = os.path.getsize(path)
                    os.remove(path)
                    n, freed = n + 1, freed + size
            except OSError as e:
                logger.debug("No se pudo borrar %s: %s", path, e)
        return n, freed

    async def run_worker_loop(self, queue, client, peer_channel):
        """Ejecuta el ciclo de vida de un worker de descarga."""
        worker_id = id(asyncio.current_task())
        logger.debug("Worker %s iniciado", worker_id)

        while True:
            logger.debug("Worker %s esperando trabajo...", worker_id)
            item = await queue.get()
            download_item = None
            reply_msg = None
            success = False
            filename = "unknown"

            # Pausado mientras esperaba en cola: se aparta hasta que se reanude
            paused_link = item['download_media'].get_link()
            if paused_link in self.paused_links:
                self.paused_items[paused_link] = item
                queue.task_done()
                continue

            try:
                self.active_downloads[worker_id] = item
                logger.debug("Worker %s recibió trabajo: %s", worker_id, item['download_media'].get_link())
                download_item = item['download_media']
                reply_msg = item['reply_msg']
                item.setdefault('started_at', time.time())

                message = await self.resolve_message(item)

                if not message or not hasattr(message, 'media') or not message.media:
                    raise Exception(f"No se pudo obtener el mensaje con media para {download_item.get_link()}")

                filename = self.get_filename(message)
                item['filename'] = filename
                if hasattr(self, 'ensure_question'):
                    asyncio.create_task(self.ensure_question(download_item.get_link(), filename,
                                                             getattr(message, 'message', None)))

                size = 0 if hasattr(message.media, 'photo') else message.media.document.size
                temp_filename = self.temp_name_for(message, filename)
                temp_filepath = os.path.join(self.temp_folder, f"{temp_filename}.{TELEGRAM_DAEMON_TEMP_SUFFIX}")
                if any(o is not item and o.get('temp_path') == temp_filepath for o in self.active_downloads.values()):
                    # el mismo archivo ya lo está bajando otro worker
                    name, ext = os.path.splitext(temp_filename)
                    temp_filename = f"{name}-{self.get_random_id(8)}{ext}"
                    temp_filepath = os.path.join(self.temp_folder, f"{temp_filename}.{TELEGRAM_DAEMON_TEMP_SUFFIX}")
                item['temp_path'] = temp_filepath
                initial_progress = self.resume_point(temp_filepath, size)
                if initial_progress:
                    logger.info("✅ Reanudando %s desde %s", filename, naturalsize(initial_progress))

                final_filepath_folder = os.path.join(self.download_folder, download_item.destination)
                final_filepath = os.path.join(final_filepath_folder, filename)

                if self.duplicates == "rename" and os.path.exists(final_filepath):
                    filename = temp_filename
                    logger.debug("Archivo duplicado detectado, renombrando a: %s", filename)
                elif self.duplicates == "overwrite" and os.path.exists(final_filepath):
                    logger.debug("Archivo existente detectado, sobrescribiendo: %s", filename)
                    try:
                        os.remove(final_filepath)
                    except Exception as e:
                        logger.warning("No se pudo eliminar archivo existente: %s", e)

                if reply_msg and self.individual_progress_messages:
                    await self.log_reply(
                        reply_msg,
                        "Descargando archivo {0} ({1} bytes)".format(item['filename'], size)
                    )
                else:
                    if not self.individual_progress_messages:
                        reply_msg = None

                real_filename = item['filename']
                self.resume_offsets[real_filename] = initial_progress
                getattr(self, 'download_start_time', {}).pop(real_filename, None)

                def download_callback(received, total):
                    return self.set_progress(real_filename, reply_msg, received, total)

                link = download_item.get_link()
                if link in self.cancelled_links:
                    raise Exception("CANCELLED")

                if reply_msg is None and self.individual_progress_messages:
                    try:
                        reply_msg = await client.send_message(
                            peer_channel,
                            f"⏳ Reanudando descarga pendiente...\n📄 {filename}"
                        )
                    except Exception as e:
                        logger.debug("No se pudo crear mensaje de progreso para reanudación: %s", e)

                await self.download_resumable(message, temp_filepath, size, link, download_callback)

                await self.set_progress(item['filename'], reply_msg, size, size)

                if self.wants_torrent_folder(item['filename']):
                    await self.deliver_torrent(temp_filepath, item['filename'], size, link,
                                               getattr(download_item, 'message_id', None), reply_msg)
                    success = True
                    queue.task_done()
                    continue

                if not os.path.exists(final_filepath_folder):
                    os.makedirs(final_filepath_folder)
                move(temp_filepath, final_filepath)
                final_filename = item['filename'] if 'filename' in item else filename
                link = item['download_media'].get_link()
                remuxed = await self.maybe_remux(final_filepath)
                if remuxed != final_filepath:
                    final_filepath = remuxed
                    final_filename = os.path.basename(remuxed)

                download_msg_id = None
                COMPRESSED_EXTENSIONS = {'.rar', '.zip', '.7z', '.r00', '.r01'}
                file_ext = os.path.splitext(final_filename)[1].lower()
                is_compressed = file_ext in COMPRESSED_EXTENSIONS
                is_part_rar = bool(re.search(r'\.part\d+\.rar$', final_filename, re.IGNORECASE))

                # Resumen de la descarga: tamaño, duración y velocidad media de esta sesión
                elapsed = max(1.0, time.time() - item['started_at'])
                session_bytes = max(0, size - initial_progress)
                stats_line = (f"📦 {naturalsize(size)} · ⏱️ {self.fmt_duration(elapsed)} · "
                              f"⚡ {naturalsize(session_bytes / elapsed)}/s")
                is_video = self.is_video_file(final_filename) if hasattr(self, 'is_video_file') else False
                will_rename = is_video and getattr(self, 'auto_rename', False)
                notif_msg = None
                notif_text = None

                if reply_msg and self.individual_progress_messages:
                    notif_text = (f"✅ **{get_file_emoji(final_filename)} {final_filename}**\n{stats_line}\n🔗 {link}")
                    await self.log_reply(reply_msg, notif_text)
                    notif_msg = reply_msg
                    download_msg_id = reply_msg.id

                    temp_path = os.path.join(self.download_folder, final_filename)
                    info = self.detect_multipart_set(temp_path)
                    if info:
                        base = info['base']
                        if base not in self.part_message_ids:
                            self.part_message_ids[base] = []
                        self.part_message_ids[base].append(reply_msg.id)
                        if base not in self.origin_links:
                            self.origin_links[base] = link
                elif not is_compressed and not is_part_rar:
                    logger.info("✅ %s listo - notificando", final_filename)
                    try:
                        emoji = get_file_emoji(final_filename)
                        notif_text = (
                            f"{emoji} **Descarga completada**\n"
                            f"📄 `{final_filename}`\n"
                            f"{stats_line}"
                        )
                        if will_rename:
                            notif_text += "\n🏷️ _Identificando…_"
                        notif_msg = await client.send_message(peer_channel, notif_text)
                        download_msg_id = notif_msg.id

                        temp_path = os.path.join(self.download_folder, final_filename)
                        info = self.detect_multipart_set(temp_path)
                        if info:
                            base = info['base']
                            if base not in self.part_message_ids:
                                self.part_message_ids[base] = []
                            self.part_message_ids[base].append(notif_msg.id)
                            if base not in self.origin_links:
                                self.origin_links[base] = link
                    except Exception as e:
                        logger.error("Error enviando notificación de completado: %s", e)
                else:
                    logger.debug("✅ %s listo - notificación delegada al extractor", final_filename)

                origin_msg_id = getattr(download_item, 'message_id', None)
                self.register_completed_download(link, final_filename, download_msg_id, origin_msg_id)

                try:
                    asyncio.create_task(self.try_auto_extract(final_filepath, queue, client, peer_channel))
                except Exception as e:
                    logger.error("Error lanzando auto-extracción en background: %s", e, exc_info=True)

                if will_rename and not is_compressed and not is_part_rar:
                    base_text = (notif_text or "").replace("\n🏷️ _Identificando…_", "")
                    async def _after_download(path=final_filepath, nmsg=notif_msg, btext=base_text, fsize=size, lk=link):
                        # si hay una pregunta pendiente para este archivo, se encarga ella
                        if hasattr(self, 'on_download_finished') and await self.on_download_finished(lk, path, nmsg, btext, fsize):
                            return
                        await self.rename_media_file(path, client, peer_channel,
                                                     notify_msg=nmsg, base_text=btext, size=fsize)
                    try:
                        asyncio.create_task(_after_download())
                    except Exception as e:
                        logger.error("Error lanzando renombrado en background: %s", e, exc_info=True)
                elif not is_compressed and not is_part_rar and hasattr(self, 'add_history'):
                    self.add_history('downloaded', final_filename, size=size, path=final_filepath)

                real_filename = item['filename'] if 'filename' in item else filename
                if hasattr(self, 'resume_offsets') and real_filename in self.resume_offsets:
                    del self.resume_offsets[real_filename]

                success = True
                queue.task_done()
                logger.debug("Worker %s completó trabajo", worker_id)

            except Exception as e:
                if isinstance(e, FloodWaitError):
                    wait_seconds = e.seconds + 5
                    logger.warning("⏳ FloodWait detectado: esperando %ss antes de reintentar...", wait_seconds)
                    try:
                        await self.log_reply(reply_msg, f"⏳ Límite de Telegram alcanzado. Esperando {wait_seconds}s...")
                    except Exception:
                        pass
                    await asyncio.sleep(wait_seconds)
                    await queue.put(item)
                    queue.task_done()
                    continue

                if str(e) == "PAUSED":
                    # Se aparta (no vuelve a la cola) hasta que se reanude; el parcial se conserva
                    logger.debug("Worker %s - Descarga pausada: %s", worker_id, filename)
                    item.pop('started_at', None)
                    self.paused_items[item['download_media'].get_link()] = item
                    queue.task_done()
                    continue

                if str(e) == "CANCELLED":
                    logger.debug("Worker %s - Descarga cancelada: %s", worker_id, filename)
                    link = item['download_media'].get_link()
                    if link in self.active_and_queued_links:
                        self.active_and_queued_links.remove(link)
                    if link in self.cancelled_links:
                        self.cancelled_links.remove(link)
                    queue.task_done()
                    continue

                if str(e).startswith("DUPLICATE_IGNORED:"):
                    ignored_filename = str(e).split(":", 1)[1]
                    msg = f"⏭️ {ignored_filename} ya existe. Ignorándolo (política: ignore)."
                    await self.notice(reply_msg, msg)
                    logger.debug("Worker %s - %s", worker_id, msg)
                    link = item['download_media'].get_link()
                    if link in self.active_and_queued_links:
                        self.active_and_queued_links.remove(link)
                    queue.task_done()
                    continue

                if str(e) == "NOT_DOWNLOADABLE":
                    msg = "❌ Ese archivo no es descargable. Intenta enviarlo como archivo adjunto."
                    await self.notice(reply_msg, msg)
                    logger.debug("Worker %s - %s", worker_id, msg)
                    link = item['download_media'].get_link()
                    if link in self.active_and_queued_links:
                        self.active_and_queued_links.remove(link)
                    queue.task_done()
                    continue

                if str(e).startswith("PERMANENT:"):
                    perm_reason = str(e).split(":", 1)[1].strip()
                    msg = f"❌ Error permanente: {perm_reason}"
                    await self.notice(reply_msg, msg)
                    logger.error("Worker %s - %s", worker_id, msg)
                    link = item['download_media'].get_link()
                    if link in self.active_and_queued_links:
                        self.active_and_queued_links.remove(link)
                    queue.task_done()
                    continue

                if is_transient_error(e) and item.get('deferrals', 0) < len(DEFER_MINUTES):
                    await self.defer_download(item, queue, reply_msg, e)
                    queue.task_done()
                    continue

                try:
                    item['retries'] = item.get('retries', 0) + 1
                    error_msg = f"Error: {e}. Reintento {item['retries']}/{self.max_retries}."
                    await self.log_reply(reply_msg, error_msg)
                    logger.error("Worker %s - %s", worker_id, error_msg, exc_info=True)

                    if item['retries'] < self.max_retries:
                        base_delay = 15
                        max_delay = 180
                        delay = min(base_delay * (2 ** (item['retries'] - 1)), max_delay)
                        jitter = delay * 0.2 * (2 * random.random() - 1)
                        wait = max(1.0, delay + jitter)
                        logger.debug("Worker %s - backoff reintento %s/%s: esperando %.1fs",
                                     worker_id, item['retries'], self.max_retries, wait)
                        await asyncio.sleep(wait)
                        await queue.put(item)
                    else:
                        final_error_msg = (f"❌ La descarga de {download_item.get_link()} ha fallado tras "
                                           f"{self.max_retries} intentos: {str(e)[:200]}")
                        await self.notice(reply_msg, final_error_msg)
                        logger.error("Worker %s - %s", worker_id, final_error_msg)
                        if hasattr(self, 'add_history'):
                            self.add_history('failed', item.get('filename') or download_item.get_link(),
                                             link=download_item.get_link(), reason=str(e)[:200])
                except Exception:
                    pass

                queue.task_done()

            finally:
                if worker_id in self.active_downloads:
                    del self.active_downloads[worker_id]

                if item and isinstance(item, dict) and 'filename' in item:
                    filename_key = item['filename']
                    if filename_key in self.in_progress:
                        self.in_progress.pop(filename_key, None)
                        if hasattr(self, 'print_status') and self.active_status_message_id:
                            asyncio.create_task(self.print_status())

                if download_item:
                    link_to_remove = download_item.get_link()
                    should_remove = success or (item.get('retries', 0) >= self.max_retries)
                    if should_remove and link_to_remove in self.active_and_queued_links:
                        self.active_and_queued_links.remove(link_to_remove)
                        logger.debug("Link %s eliminado del set de seguimiento.", link_to_remove)
                    if should_remove and hasattr(self, 'save_queue_to_disk'):
                        # si no, tras un corte de luz se volvía a bajar lo ya terminado
                        asyncio.create_task(self.save_queue_to_disk(queue))

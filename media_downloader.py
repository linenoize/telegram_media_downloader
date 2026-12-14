"""Downloads media from telegram."""
import asyncio
import logging
import os
import re
import shutil
import time
from typing import Iterable, List, Optional, Tuple, Union

import pyrogram
from loguru import logger
from pyrogram.types import Audio, Document, Photo, Video, VideoNote, Voice
from rich.logging import RichHandler

from module.app import Application, ChatDownloadConfig, DownloadStatus, TaskNode
from module.bot import notify_admin_retry_started, start_download_bot, stop_download_bot
from module.cleanup import CleanupManager
from module.download_stat import update_download_status
from module.file_naming import FileNamer, without_volume
from module.get_chat_history_v2 import get_chat_history_v2
from module.language import _t
from module.pyrogram_extension import (
    HookClient,
    fetch_message,
    get_extension,
    record_download_status,
    report_bot_download_status,
    set_max_concurrent_transmissions,
    set_meta_data,
    upload_telegram_chat,
)
from module.web import init_web, open_browser
from utils.format import truncate_filename, validate_title
from utils.log import LogFilter
from utils.meta import print_meta
from utils.meta_data import MetaData
from utils.updates import check_for_updates

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    datefmt="[%X]",
    handlers=[RichHandler()],
)

CONFIG_NAME = "config.yaml"
DATA_FILE_NAME = "data.yaml"
APPLICATION_NAME = "media_downloader"
app = Application(CONFIG_NAME, DATA_FILE_NAME, APPLICATION_NAME)

queue: asyncio.Queue = asyncio.Queue()
RETRY_TIME_OUT = 3
cleanup_manager: Optional[CleanupManager] = None
file_namer: Optional[FileNamer] = None

logging.getLogger("pyrogram.session.session").addFilter(LogFilter())
logging.getLogger("pyrogram.client").addFilter(LogFilter())

logging.getLogger("pyrogram").setLevel(logging.WARNING)


def _check_download_finish(media_size: int, download_path: str, ui_file_name: str):
    """Check download task if finish

    Parameters
    ----------
    media_size: int
        The size of the downloaded resource
    download_path: str
        Resource download hold path
    ui_file_name: str
        Really show file name

    """
    download_size = os.path.getsize(download_path)
    if media_size == download_size:
        logger.success(f"{_t('Successfully downloaded')} - {ui_file_name}")
    else:
        logger.warning(
            f"{_t('Media downloaded with wrong size')}: "
            f"{download_size}, {_t('actual')}: "
            f"{media_size}, {_t('file name')}: {ui_file_name}"
        )
        os.remove(download_path)
        raise pyrogram.errors.exceptions.bad_request_400.BadRequest()


def _move_to_download_path(temp_download_path: str, download_path: str):
    """Move file to download path

    Parameters
    ----------
    temp_download_path: str
        Temporary download path

    download_path: str
        Download path

    """

    directory, _ = os.path.split(download_path)
    os.makedirs(directory, exist_ok=True)
    try:
        os.replace(temp_download_path, download_path)
        return
    except OSError:
        # Usually a different drive: copy, then rename, so an interrupted copy
        # never looks like a finished download
        pass
    part_path = f"{download_path}.part"
    try:
        shutil.copyfile(temp_download_path, part_path)
        if os.path.getsize(part_path) != os.path.getsize(temp_download_path):
            raise OSError(f"incomplete copy: {part_path}")
        os.replace(part_path, download_path)
    except OSError:
        if os.path.exists(part_path):
            os.remove(part_path)
        raise
    os.remove(temp_download_path)


class SaveFileError(Exception):
    """The finished download could not be written to the download folder"""


async def _finish_download(
    media_size: int, temp_download_path: str, download_path: str, ui_file_name: str
):
    """Check a finished download and move it to the download folder"""
    _check_download_finish(media_size, temp_download_path, ui_file_name)
    await asyncio.sleep(0.5)
    try:
        await asyncio.to_thread(
            _move_to_download_path, temp_download_path, download_path
        )
    except OSError as e:
        raise SaveFileError(str(e)) from e


def _find_free_path(download_path: str, media_size: int) -> Tuple[str, bool]:
    """Find where to save a file, and whether it has already been downloaded

    A file of another size is an incomplete download and gets replaced. If names have
    no message id it may just as well be a different file, so it is kept.
    """
    candidate = download_path
    number = 2
    while _is_exist(candidate):
        file_size = os.path.getsize(candidate)
        if file_size and (not media_size or file_size == media_size):
            return candidate, True
        if not file_size or "message_id" in app.file_name_prefix:
            return candidate, False
        stem, suffix = os.path.splitext(download_path)
        candidate = f"{stem} ({number}){suffix}"
        number += 1
    return candidate, False


async def _choose_file_name(
    client: pyrogram.Client,
    node: TaskNode,
    message: pyrogram.types.Message,
    media_obj,
    file_name: str,
) -> str:
    """Name a file in English, and an image after the file it was posted with"""
    original = os.path.basename(file_name)
    if not file_namer or message.voice or message.video_note:
        return original

    # Message ids in a private chat differ between the bot and the user account
    account = "bot" if node.client else "user"
    saved = file_namer.saved_name(account, node.chat_id, message.id)
    if saved:
        return saved

    suffix = os.path.splitext(original)[1]
    caption = message.caption or app.get_caption_name(
        node.chat_id, message.media_group_id
    )
    if caption and "caption" in app.file_name_prefix:
        caption = await file_namer.english_name(validate_title(caption))

    name = original
    if message.photo:
        companion = await file_namer.find_companion(
            client, account, node.chat_id, message
        )
        if companion:
            stem = await file_namer.english_name(without_volume(companion.stem))
            base = app.get_file_name(companion.message_id, stem, caption)
            name = f"{base} - img {message.id}{suffix}"
    else:
        file_namer.remember(account, node.chat_id, message)
        media_name = getattr(media_obj, "file_name", None)
        if media_name:
            stem = os.path.splitext(os.path.basename(os.path.normpath(media_name)))[0]
            stem = await file_namer.english_name(stem)
            name = app.get_file_name(message.id, stem, caption) + suffix
    name = truncate_filename(name)
    file_namer.save_name(account, node.chat_id, message.id, name)
    return name


# Chats where this account may not delete messages
_undeletable_chats: set = set()


async def delete_downloaded_messages(
    client: pyrogram.Client, node: TaskNode, message_ids: Iterable[int]
):
    """Delete messages whose files are saved. client must be the one that received them."""
    message_ids = list(message_ids)
    if (
        not app.delete_after_download
        or not message_ids
        or node.chat_id in _undeletable_chats
    ):
        return
    for _ in range(2):
        try:
            await client.delete_messages(chat_id=node.chat_id, message_ids=message_ids)
            return
        except pyrogram.errors.FloodWait as e:
            await asyncio.sleep(e.value)
        except (
            pyrogram.errors.ChatAdminRequired,
            pyrogram.errors.MessageDeleteForbidden,
        ):
            _undeletable_chats.add(node.chat_id)
            logger.info(f"No permission to delete messages in chat {node.chat_id}")
            return
        except Exception as e:
            logger.warning(f"Could not delete messages in chat {node.chat_id}: {e}")
            return


def _check_timeout(retry: int, _: int):
    """Check if message download timeout, then add message id into failed_ids

    Parameters
    ----------
    retry: int
        Retry download message times

    message_id: int
        Try to download message 's id

    """
    if retry == 2:
        return True
    return False


def _can_download(_type: str, file_formats: dict, file_format: Optional[str]) -> bool:
    """
    Check if the given file format can be downloaded.

    Parameters
    ----------
    _type: str
        Type of media object.
    file_formats: dict
        Dictionary containing the list of file_formats
        to be downloaded for `audio`, `document` & `video`
        media types
    file_format: str
        Format of the current file to be downloaded.

    Returns
    -------
    bool
        True if the file format can be downloaded else False.
    """
    if _type in ["audio", "document", "video"]:
        allowed_formats: list = file_formats[_type]
        if not file_format in allowed_formats and allowed_formats[0] != "all":
            return False
    return True


def _is_exist(file_path: str) -> bool:
    """
    Check if a file exists and it is not a directory.

    Parameters
    ----------
    file_path: str
        Absolute path of the file to be checked.

    Returns
    -------
    bool
        True if the file exists else False.
    """
    return not os.path.isdir(file_path) and os.path.exists(file_path)


_URL_REGEX = re.compile(r"https?://[^\s)]+")


def _normalize_text_line(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _matches_text_filter(value: str, text_filter: str) -> bool:
    if not text_filter:
        return True
    return text_filter.lower() in value.lower()


def _extract_urls_from_entities(text: Optional[str], entities) -> List[str]:
    if not text or not entities:
        return []
    urls: List[str] = []
    for entity in entities:
        if entity.type == pyrogram.enums.MessageEntityType.TEXT_LINK and entity.url:
            urls.append(entity.url)
        elif entity.type == pyrogram.enums.MessageEntityType.URL:
            start = entity.offset
            end = start + entity.length
            urls.append(text[start:end])
    return urls


def _extract_urls_from_text(text: Optional[str]) -> List[str]:
    if not text:
        return []
    return _URL_REGEX.findall(text)


def _collect_text_outputs(
    message: pyrogram.types.Message, text_filter: str, mode: str
) -> List[str]:
    outputs: List[str] = []
    seen = set()

    if mode in ["text", "both"]:
        for text_part in [message.text, message.caption]:
            if not text_part:
                continue
            if _matches_text_filter(text_part, text_filter):
                normalized = _normalize_text_line(text_part)
                if normalized and normalized not in seen:
                    outputs.append(normalized)
                    seen.add(normalized)

    if mode in ["urls", "both"]:
        urls = []
        urls.extend(_extract_urls_from_text(message.text))
        urls.extend(_extract_urls_from_text(message.caption))
        urls.extend(_extract_urls_from_entities(message.text, message.entities))
        urls.extend(_extract_urls_from_entities(message.caption, message.caption_entities))
        for url in urls:
            if _matches_text_filter(url, text_filter) and url not in seen:
                outputs.append(url)
                seen.add(url)

    return outputs


def _get_text_log_path(
    app: Application, node: TaskNode, message: pyrogram.types.Message
) -> str:
    dirname = validate_title(
        message.chat.title if message.chat and message.chat.title else str(node.chat_id)
    )
    datetime_dir_name = message.date.strftime(app.date_format) if message.date else "0"
    file_save_path = app.get_file_save_path("text", dirname, datetime_dir_name)
    if node.text_output_mode == "urls":
        file_name = "text-dl-urls.txt"
    elif node.text_output_mode == "both":
        file_name = "text-dl-both.txt"
    else:
        file_name = "text-dl.txt"
    os.makedirs(file_save_path, exist_ok=True)
    return os.path.join(file_save_path, file_name)


def _append_text_lines(file_path: str, lines: List[str]) -> None:
    if not lines:
        return
    with open(file_path, "a", encoding="utf-8") as file_handle:
        for line in lines:
            file_handle.write(f"{line}\n")


# pylint: disable = R0912


async def _get_media_meta(
    chat_id: Union[int, str],
    message: pyrogram.types.Message,
    media_obj: Union[Audio, Document, Photo, Video, VideoNote, Voice],
    _type: str,
) -> Tuple[str, str, Optional[str]]:
    """Extract file name and file id from media object.

    Parameters
    ----------
    media_obj: Union[Audio, Document, Photo, Video, VideoNote, Voice]
        Media object to be extracted.
    _type: str
        Type of media object.

    Returns
    -------
    Tuple[str, str, Optional[str]]
        file_name, file_format
    """
    if _type in ["audio", "document", "video"]:
        # pylint: disable = C0301
        file_format: Optional[str] = media_obj.mime_type.split("/")[-1]  # type: ignore
    else:
        file_format = None

    file_name = None
    temp_file_name = None
    dirname = validate_title(f"{chat_id}")
    if message.chat and message.chat.title:
        dirname = validate_title(f"{message.chat.title}")

    if message.date:
        datetime_dir_name = message.date.strftime(app.date_format)
    else:
        datetime_dir_name = "0"

    if _type in ["voice", "video_note"]:
        # pylint: disable = C0209
        file_format = media_obj.mime_type.split("/")[-1]  # type: ignore
        file_save_path = app.get_file_save_path(_type, dirname, datetime_dir_name)
        file_name = "{} - {}_{}.{}".format(
            message.id,
            _type,
            media_obj.date.isoformat(),  # type: ignore
            file_format,
        )
        file_name = validate_title(file_name)
        temp_file_name = os.path.join(app.temp_save_path, dirname, file_name)

        file_name = os.path.join(file_save_path, file_name)
    else:
        file_name = getattr(media_obj, "file_name", None)
        caption = getattr(message, "caption", None)

        file_name_suffix = ".unknown"
        if not file_name:
            file_name_suffix = get_extension(
                media_obj.file_id, getattr(media_obj, "mime_type", "")
            )
        else:
            # file_name = file_name.split(".")[0]
            _, file_name_without_suffix = os.path.split(os.path.normpath(file_name))
            file_name, file_name_suffix = os.path.splitext(file_name_without_suffix)
            if not file_name_suffix:
                file_name_suffix = get_extension(
                    media_obj.file_id, getattr(media_obj, "mime_type", "")
                )

        if caption:
            caption = validate_title(caption)
            app.set_caption_name(chat_id, message.media_group_id, caption)
        else:
            caption = app.get_caption_name(chat_id, message.media_group_id)

        if not file_name and message.photo:
            file_name = f"{message.photo.file_unique_id}"

        gen_file_name = (
            app.get_file_name(message.id, file_name, caption) + file_name_suffix
        )

        file_save_path = app.get_file_save_path(_type, dirname, datetime_dir_name)

        temp_file_name = os.path.join(app.temp_save_path, dirname, gen_file_name)

        file_name = os.path.join(file_save_path, gen_file_name)
    return truncate_filename(file_name), truncate_filename(temp_file_name), file_format


async def add_download_task(
    message: pyrogram.types.Message,
    node: TaskNode,
):
    """Add Download task"""
    if message.empty:
        return False
    node.download_status[message.id] = DownloadStatus.Downloading
    await queue.put((message, node))
    node.total_task += 1
    return True


async def download_task(
    client: pyrogram.Client, message: pyrogram.types.Message, node: TaskNode
):
    """Download and Forward media"""
    media_types = node.media_types_override or app.media_types
    file_formats = node.file_formats_override or app.file_formats
    download_status, file_name = await download_media(
        client, message, media_types, file_formats, node
    )

    if not node.bot:
        app.set_download_id(node, message.id, download_status)

    node.download_status[message.id] = download_status

    # Update cleanup manager activity on successful downloads
    global cleanup_manager
    if cleanup_manager and download_status == DownloadStatus.SuccessDownload:
        cleanup_manager.update_activity()

    file_size = os.path.getsize(file_name) if file_name else 0

    # Messages whose content is safe, either on disk or at the forward target
    saved_ids = await upload_telegram_chat(
        client,
        node.upload_user if node.upload_user else client,
        app,
        node,
        message,
        download_status,
        file_name,
    )

    # rclone upload
    if (
        not node.upload_telegram_chat_id
        and download_status is DownloadStatus.SuccessDownload
    ):
        saved_ids = [message.id]
        if await app.upload_file(file_name):
            node.upload_success_count += 1

    await report_bot_download_status(
        node.bot,
        node,
        download_status,
        file_size,
    )

    await delete_downloaded_messages(client, node, saved_ids)

# pylint: disable = R0915,R0914


@record_download_status
async def download_media(
    client: pyrogram.client.Client,
    message: pyrogram.types.Message,
    media_types: List[str],
    file_formats: dict,
    node: TaskNode,
):
    """
    Download media from Telegram.

    Each of the files to download are retried 3 times with a
    delay of 5 seconds each.

    Parameters
    ----------
    client: pyrogram.client.Client
        Client to interact with Telegram APIs.
    message: pyrogram.types.Message
        Message object retrieved from telegram.
    media_types: list
        List of strings of media types to be downloaded.
        Ex : `["audio", "photo"]`
        Supported formats:
            * audio
            * document
            * photo
            * video
            * voice
    file_formats: dict
        Dictionary containing the list of file_formats
        to be downloaded for `audio`, `document` & `video`
        media types.

    Returns
    -------
    int
        Current message id.
    """

    # pylint: disable = R0912

    file_name: str = ""
    ui_file_name: str = ""
    task_start_time: float = time.time()
    media_size = 0
    _media = None
    message = await fetch_message(client, message)
    try:
        for _type in media_types:
            _media = getattr(message, _type, None)
            if _media is None:
                continue
            file_name, temp_file_name, file_format = await _get_media_meta(
                node.chat_id, message, _media, _type
            )
            original_file_name = file_name
            media_size = getattr(_media, "file_size", 0)

            if _can_download(_type, file_formats, file_format):
                # Files from before English names keep the name they have
                file_name, already_saved = _find_free_path(file_name, media_size)
                if not already_saved:
                    chosen = await _choose_file_name(
                        client, node, message, _media, original_file_name
                    )
                    file_name, already_saved = _find_free_path(
                        os.path.join(os.path.dirname(file_name), chosen), media_size
                    )
                    temp_file_name = os.path.join(
                        os.path.dirname(temp_file_name), chosen
                    )

                ui_file_name = file_name
                if app.hide_file_name:
                    ui_file_name = f"****{os.path.splitext(file_name)[-1]}"

                if already_saved:
                    logger.info(
                        f"id={message.id} {ui_file_name} "
                        f"{_t('already download,download skipped')}.\n"
                    )

                    # Track this message for cleanup (already downloaded)
                    global cleanup_manager
                    if (
                        cleanup_manager
                        and app.cleanup_delete_skipped
                        # Without a size the saved file cannot be checked
                        and media_size
                        and not node.upload_telegram_chat_id
                    ):
                        cleanup_manager.add_skipped_message(
                            client,
                            node.chat_id,
                            message.id,
                            reason="already_downloaded",
                        )

                    return DownloadStatus.SkipDownload, None
            else:
                return DownloadStatus.SkipDownload, None

            break
    except Exception as e:
        logger.error(
            f"Message[{message.id}]: "
            f"{_t('could not be downloaded due to following exception')}:\n[{e}].",
            exc_info=True,
        )
        return DownloadStatus.FailedDownload, None
    if _media is None:
        return DownloadStatus.SkipDownload, None

    message_id = message.id

    for retry in range(3):
        try:
            # Note: asyncio.wait_for() can cause TypeError with progress callbacks
            # Using simple download without timeout for now
            # TODO: Implement timeout using a different mechanism
            temp_download_path = await client.download_media(
                message,
                file_name=temp_file_name,
                progress=update_download_status,
                progress_args=(
                    message_id,
                    ui_file_name,
                    task_start_time,
                    node,
                    client,
                ),
            )

            if temp_download_path and isinstance(temp_download_path, str):
                await _finish_download(
                    media_size, temp_download_path, file_name, ui_file_name
                )
                # TODO: if not exist file size or media
                return DownloadStatus.SuccessDownload, file_name
        except pyrogram.errors.exceptions.bad_request_400.BadRequest:
            logger.warning(
                f"Message[{message.id}]: {_t('file reference expired, refetching')}..."
            )
            await asyncio.sleep(RETRY_TIME_OUT)
            message = await fetch_message(client, message)
            if _check_timeout(retry, message.id):
                # pylint: disable = C0301
                logger.error(
                    f"Message[{message.id}]: "
                    f"{_t('file reference expired for 3 retries, download skipped.')}"
                )
        except pyrogram.errors.exceptions.flood_420.FloodWait as wait_err:
            await asyncio.sleep(wait_err.value)
            logger.warning("Message[{}]: FlowWait {}", message.id, wait_err.value)
            _check_timeout(retry, message.id)
        except asyncio.TimeoutError:
            # Proper timeout exception
            timeout_val = app.download_timeout if app.download_timeout > 0 else "unknown"
            logger.warning(
                f"Message[{message.id}]: {_t('Download timed out after')} {timeout_val} {_t('seconds')}, "
                f"{_t('retrying after')} {RETRY_TIME_OUT} {_t('seconds')} (retry {retry + 1}/3)"
            )
            await asyncio.sleep(RETRY_TIME_OUT)
            if _check_timeout(retry, message.id):
                logger.error(
                    f"Message[{message.id}]: {_t('Timing out after 3 reties, download skipped.')} "
                    f"Consider increasing download_timeout in config (current: {timeout_val}s)"
                )
        except TypeError as e:
            # Pyrogram bug: progress callbacks fail with certain media types (PDFs, documents)
            # Automatic fallback: retry download WITHOUT progress callback
            try:
                progress_args = (
                    message_id,
                    ui_file_name,
                    task_start_time,
                    node,
                    client,
                )
                progress_args_types = [type(arg).__name__ for arg in progress_args]
            except Exception:
                progress_args = None
                progress_args_types = None
            logger.warning(
                f"Message[{message.id}]: Pyrogram progress callback bug detected (TypeError: {e}). "
                f"Retrying without progress tracking..."
            )
            logger.debug(
                "Progress callback details for Message[%s]: progress=%s, progress_args_types=%s",
                message.id,
                getattr(update_download_status, "__name__", str(update_download_status)),
                progress_args_types,
            )

            try:
                # Retry download WITHOUT progress callback to bypass Pyrogram bug
                temp_download_path = await client.download_media(
                    message,
                    file_name=temp_file_name,
                    # NO progress parameter - this avoids the Pyrogram bug
                    # NO progress_args parameter
                )

                if temp_download_path and isinstance(temp_download_path, str):
                    await _finish_download(
                        media_size, temp_download_path, file_name, ui_file_name
                    )
                    logger.info(
                        f"Message[{message.id}]: Download succeeded without progress tracking"
                    )
                    return DownloadStatus.SuccessDownload, file_name
                else:
                    logger.error(
                        f"Message[{message.id}]: Download failed even without progress callback"
                    )
                    break

            except SaveFileError as e:
                logger.error(f"Message[{message.id}]: could not save {file_name}: {e}")
                break
            except Exception as fallback_error:
                # Fallback also failed - log and retry if attempts remaining
                logger.error(
                    f"Message[{message.id}]: Fallback download failed: {fallback_error}"
                )
                if retry < 2:
                    logger.info(
                        f"Message[{message.id}]: Retrying... (attempt {retry + 2}/3)"
                    )
                    await asyncio.sleep(RETRY_TIME_OUT)
                else:
                    logger.error(
                        f"Message[{message.id}]: Download failed after 3 retries and fallback attempt. "
                        f"This message may have corrupted media or an unsupported format."
                    )
                    break
        except SaveFileError as e:
            # A full or missing drive; downloading again would not help
            logger.error(f"Message[{message.id}]: could not save {file_name}: {e}")
            break
        except (OSError, ConnectionError) as e:
            # Handle connection loss errors - HookClient handles disconnect logging
            # Only log debug info here to avoid duplicate warnings
            logger.debug(
                f"Message[{message.id}]: Connection error: {e}, "
                f"retry {retry + 1}/3"
            )
            await asyncio.sleep(RETRY_TIME_OUT)
            if _check_timeout(retry, message.id):
                logger.error(
                    f"Message[{message.id}]: {_t('Connection failed after 3 retries, download skipped.')}"
                )
        except Exception as e:
            # pylint: disable = C0301
            logger.error(
                f"Message[{message.id}]: "
                f"{_t('could not be downloaded due to following exception')}:\n[{e}].",
                exc_info=True,
            )
            break

    return DownloadStatus.FailedDownload, None


def _remove_stale_temp_files(max_age: float = 24 * 3600):
    """Delete parts of downloads that were cut off; they are never resumed"""
    for directory, _, files in os.walk(app.temp_save_path):
        for name in files:
            path = os.path.join(directory, name)
            try:
                if (
                    name.endswith(".temp")
                    and time.time() - os.path.getmtime(path) > max_age
                ):
                    os.remove(path)
                    logger.info(f"Removed unfinished download {path}")
            except OSError as e:
                logger.warning(f"Could not remove {path}: {e}")


def _load_config():
    """Load config"""
    app.load_config()


def _check_config() -> bool:
    """Check config"""
    print_meta(logger)
    try:
        _load_config()
        logger.add(
            os.path.join(app.log_file_path, "tdl.log"),
            rotation="10 MB",
            retention="10 days",
            level=app.log_level,
        )
    except Exception as e:
        logger.exception(f"load config error: {e}")
        return False

    return True


# Connection retry for transient network errors (e.g. after indexer or flaky network)
_CONN_RETRY_ATTEMPTS = 5
_CONN_RETRY_BASE_DELAY = 10
_CONN_RETRY_MAX_DELAY = 120


async def _retry_on_connection_error(coro_factory, description="operation"):
    """Run coroutine from factory with exponential backoff on connection/timeout errors."""
    last_error = None
    for attempt in range(_CONN_RETRY_ATTEMPTS):
        try:
            return await coro_factory()
        except (OSError, ConnectionError, asyncio.TimeoutError) as e:
            last_error = e
            if attempt < _CONN_RETRY_ATTEMPTS - 1:
                delay = min(
                    _CONN_RETRY_BASE_DELAY * (2 ** attempt),
                    _CONN_RETRY_MAX_DELAY,
                )
                logger.warning(
                    f"{description}: connection error (attempt {attempt + 1}/{_CONN_RETRY_ATTEMPTS}): {e}. "
                    f"Retrying in {delay}s..."
                )
                await asyncio.sleep(delay)
            else:
                logger.error(
                    f"{description}: failed after {_CONN_RETRY_ATTEMPTS} attempts: {e}"
                )
    raise last_error


async def worker(client: pyrogram.client.Client):
    """Work for download task"""
    while app.is_running:
        try:
            item = await queue.get()
            message = item[0]
            node: TaskNode = item[1]

            if node.is_stop_transmission:
                continue

            if node.client:
                await download_task(node.client, message, node)
            else:
                await download_task(client, message, node)
        except Exception as e:
            logger.exception(f"{e}")


async def download_chat_task(
    client: pyrogram.Client,
    chat_download_config: ChatDownloadConfig,
    node: TaskNode,
):
    """Download all task"""
    offset_id = chat_download_config.last_read_message_id
    reverse = True
    if node.download_newest_first:
        reverse = False
        offset_id = node.end_offset_id if node.end_offset_id else 0
    messages_iter = get_chat_history_v2(
        client,
        node.chat_id,
        limit=node.limit,
        max_id=node.end_offset_id,
        offset_id=offset_id,
        reverse=reverse,
    )

    chat_download_config.node = node

    if chat_download_config.ids_to_retry and not node.text_download:
        retry_ids = chat_download_config.ids_to_retry
        total = len(retry_ids)
        batch_size = 200
        total_batches = (total + batch_size - 1) // batch_size
        try:
            entity = await _retry_on_connection_error(
                lambda: client.get_chat(node.chat_id),
                description=f"get_chat({node.chat_id})",
            )
            chat_title = getattr(entity, "title", None) or str(node.chat_id)
        except Exception:
            chat_title = str(node.chat_id)
        app.retry_sessions[node.chat_id] = {
            "message_ids": list(retry_ids),
            "chat_title": chat_title,
        }
        if app.bot_token:
            try:
                await notify_admin_retry_started(
                    app, client, node.chat_id, total, total_batches
                )
            except Exception as e:
                logger.warning(
                    f"{_t('Failed to send retry notification to admin')}: {e}"
                )
        logger.info(
            f"{_t('Downloading files failed during last run')}"
            f" ({total} files, {total_batches} batches)..."
        )
        for batch_num, i in enumerate(range(0, total, batch_size), 1):
            batch_ids = retry_ids[i : i + batch_size]
            try:
                skipped_messages = await _retry_on_connection_error(
                    lambda bid=batch_ids: client.get_messages(
                        chat_id=node.chat_id, message_ids=bid
                    ),
                    description=f"Retry batch {batch_num}/{total_batches}",
                )
                for message in skipped_messages:
                    await add_download_task(message, node)
                logger.info(
                    f"Retry batch {batch_num}/{total_batches} queued"
                    f" ({len(batch_ids)} messages)"
                )
            except pyrogram.errors.exceptions.flood_420.FloodWait as e:
                logger.warning(
                    f"Rate limited during retry batch {batch_num},"
                    f" waiting {e.value}s..."
                )
                await asyncio.sleep(e.value)
                try:
                    skipped_messages = await _retry_on_connection_error(
                        lambda: client.get_messages(
                            chat_id=node.chat_id, message_ids=batch_ids
                        ),
                        description=f"Retry batch {batch_num} after FloodWait",
                    )
                    for message in skipped_messages:
                        await add_download_task(message, node)
                except Exception as retry_err:
                    logger.warning(
                        f"Retry batch {batch_num} failed after FloodWait:"
                        f" {retry_err}"
                    )
            except Exception as e:
                logger.warning(
                    f"Retry batch {batch_num}/{total_batches} failed: {e}"
                )
            if i + batch_size < total:
                await asyncio.sleep(0.5)

    async for message in messages_iter:  # type: ignore
        if node.download_newest_first and node.start_offset_id:
            if message.id < node.start_offset_id:
                break
        meta_data = MetaData()

        caption = message.caption
        if caption:
            caption = validate_title(caption)
            app.set_caption_name(node.chat_id, message.media_group_id, caption)
        else:
            caption = app.get_caption_name(node.chat_id, message.media_group_id)
        set_meta_data(meta_data, message, caption)

        if app.need_skip_message(chat_download_config, message.id):
            continue

        if node.is_stop_transmission:
            break

        if node.text_download:
            node.total_task += 1
            if app.exec_filter(chat_download_config, meta_data):
                outputs = _collect_text_outputs(
                    message, node.text_filter or "", node.text_output_mode
                )
                if outputs:
                    file_path = _get_text_log_path(app, node, message)
                    _append_text_lines(file_path, outputs)
                    node.stat(DownloadStatus.SuccessDownload)
                else:
                    node.stat(DownloadStatus.SkipDownload)
            else:
                node.stat(DownloadStatus.SkipDownload)
            continue

        if app.exec_filter(chat_download_config, meta_data):
            await add_download_task(message, node)
        else:
            node.download_status[message.id] = DownloadStatus.SkipDownload
            saved_ids = await upload_telegram_chat(
                client,
                node.upload_user,
                app,
                node,
                message,
                DownloadStatus.SkipDownload,
            )
            await delete_downloaded_messages(client, node, saved_ids)

    chat_download_config.need_check = True
    chat_download_config.total_task = node.total_task
    node.is_running = True


async def download_all_chat(client: pyrogram.Client):
    """Download All chat"""
    for key, value in app.chat_download_config.items():
        value.node = TaskNode(chat_id=key)
        try:
            await download_chat_task(client, value, value.node)
        except Exception as e:
            logger.warning(f"Download {key} error: {e}")
        finally:
            value.need_check = True


# Persist progress so resume works after crash/kill (every 5 min)
_CONFIG_SAVE_INTERVAL = 300


async def run_until_all_task_finish():
    """Normal download"""
    last_save = time.monotonic()
    while True:
        finish: bool = True
        for _, value in app.chat_download_config.items():
            if not value.need_check or value.total_task != value.finish_task:
                finish = False

        if (not app.bot_token and not app.search_enabled and finish) or app.restart_program:
            break

        # Periodic state save so ids_to_retry and last_read progress survive crash/kill
        now = time.monotonic()
        if now - last_save >= _CONFIG_SAVE_INTERVAL:
            try:
                app.update_config()
                last_save = now
            except Exception as e:
                logger.warning("Periodic config save failed: {}", e)

        await asyncio.sleep(1)


def _exec_loop():
    """Exec loop"""

    app.loop.run_until_complete(run_until_all_task_finish())


async def start_server(client: pyrogram.Client):
    """
    Start the server using the provided client.
    """
    await client.start()
    # Capture the loop the client's session is actually bound to so the web
    # thread can schedule client coroutines (leave/archive/mute/audit) onto the
    # exact same loop. Reading app.loop is not enough: this is the authoritative
    # running loop, which avoids "attached to a different loop" errors.
    app._client_loop = asyncio.get_running_loop()


async def stop_server(client: pyrogram.Client):
    """
    Stop the server using the provided client.
    """
    await client.stop()


def main():
    """Main function of the downloader."""
    tasks = []
    search_db = None
    client = HookClient(
        "media_downloader",
        api_id=app.api_id,
        api_hash=app.api_hash,
        proxy=app.proxy,
        workdir=app.session_file_path,
        start_timeout=app.start_timeout,
        # Search indexes new messages in real time, which needs updates
        no_updates=not app.search_enabled,
    )
    # Set app reference for admin notifications on reconnection
    client.set_app(app)
    # Expose the user client to the web layer (cleanup dashboard schedules
    # leave/archive/mute coroutines onto app.loop via run_coroutine_threadsafe).
    app._user_client = client
    try:
        app.pre_run()
        _remove_stale_temp_files()
        global file_namer
        if app.english_file_names or app.name_images_after_file:
            file_namer = FileNamer(
                os.path.join(app.session_file_path, "file_names.db"),
                english=app.english_file_names,
                match_images=app.name_images_after_file,
            )
            app.file_namer = file_namer
        init_web(app)
        open_browser(app)

        set_max_concurrent_transmissions(client, app.max_concurrent_transmissions)

        app.loop.run_until_complete(start_server(client))
        logger.success(_t("Successfully started (Press Ctrl+C to stop)"))

        # Initialize cleanup manager
        global cleanup_manager
        if app.cleanup_enabled:
            cleanup_manager = CleanupManager(
                app=app,
                client=client,
                idle_timeout=app.cleanup_idle_hours * 3600,  # Convert hours to seconds
                enabled=app.cleanup_enabled,
            )
            app.cleanup_manager = cleanup_manager
            # Start cleanup background task
            cleanup_task = app.loop.create_task(cleanup_manager.check_and_cleanup())
            tasks.append(cleanup_task)
            logger.info(
                f"{_t('Cleanup manager enabled')} - "
                f"{_t('will run after')} {app.cleanup_idle_hours} {_t('hours of inactivity')}"
            )

        # Initialize fuzzy search module
        if app.search_enabled:
            from search.database import SearchDatabase
            from search.indexer import run_full_sync

            search_config = app.config.get("search", {})
            db_path = os.environ.get("TMD_SEARCH_DB") or search_config.get(
                "db_path", "search_index.db"
            )
            search_db = SearchDatabase(db_path)
            search_db.initialize()
            app._search_db = search_db

            # Initialize cross-language translator if configured
            translator = None
            translate_config = search_config.get("translate", {})
            if translate_config.get("enabled", False):
                try:
                    from search.translator import TranslationManager
                    translator = TranslationManager(
                        search_db.conn, True, translate_config
                    )
                    translator.initialize()
                    app._translator = translator
                    logger.info("Cross-language search translation enabled")
                except ImportError:
                    logger.warning(
                        "Install langdetect and deep-translator for "
                        "cross-language search"
                    )

            # Register real-time indexing on user client (even without bot)
            if not app.bot_token:
                from search.commands import register_search_handlers
                register_search_handlers(
                    bot_client=None,
                    user_client=client,
                    db=search_db,
                    search_config=search_config,
                    allowed_user_ids=[],
                    download_directory=app.save_path,
                    translator=translator,
                )

            # Run background sync if configured
            if search_config.get("index_on_startup", True):
                logger.info("Starting background search index sync...")
                app.loop.create_task(run_full_sync(client, search_db, search_config))

            logger.info("Fuzzy search module initialized.")

        app.loop.create_task(download_all_chat(client))
        for _ in range(app.max_download_task):
            task = app.loop.create_task(worker(client))
            tasks.append(task)

        if app.bot_token:
            app.loop.run_until_complete(
                start_download_bot(app, client, add_download_task, download_chat_task)
            )
        _exec_loop()
    except KeyboardInterrupt:
        logger.info(_t("KeyboardInterrupt"))
    except Exception as e:
        logger.exception("{}", e)
    finally:
        app.is_running = False

        # Stop cleanup manager
        if cleanup_manager:
            cleanup_manager.stop()

        # Close search database
        if search_db:
            search_db.close()

        if app.bot_token:
            app.loop.run_until_complete(stop_download_bot())
        app.loop.run_until_complete(stop_server(client))
        for task in tasks:
            task.cancel()
        if file_namer:
            file_namer.close()
        logger.info(_t("Stopped!"))
        check_for_updates(app.proxy)
        logger.info(f"{_t('update config')}......")
        app.update_config()
        logger.success(
            f"{_t('Updated last read message_id to config file')},"
            f"{_t('total download')} {app.total_download_task}, "
            f"{_t('total upload file')} "
            f"{app.cloud_drive_config.total_upload_success_file_count}"
        )


if __name__ == "__main__":
    if _check_config():
        main()

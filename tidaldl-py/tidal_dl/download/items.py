"""Download items helpers."""

from tidal_dl.download._common import *
from tidal_dl.download.files import safe_copy_file, safe_move_file
from tidal_dl.download.registry import register_downloaded_track
from tidal_dl.helper.path import resolve_library_relative
from tidal_dl.helper.recording_identity import (
    adopt_original_name,
    collapse_folder_identity,
    live_identity_paths,
)

_FAILURE_INIT_LOCK = Lock()

UNAVAILABLE_ON_TIDAL_REASON = "This item is not available for listening anymore on TIDAL."


def _is_verified_readable_audio(path: pathlib.Path | str | None) -> bool:
    """Return True only when *path* exists, is non-empty, and parses as valid audio."""
    if not path:
        return False
    target = pathlib.Path(path)
    try:
        if not target.is_file() or target.stat().st_size <= 0:
            return False
        from mutagen import File as MutagenFile

        audio = MutagenFile(str(target))
    except Exception:  # noqa: BLE001
        return False
    info = getattr(audio, "info", None) if audio is not None else None
    length = getattr(info, "length", None)
    return bool(audio is not None and info is not None and length is not None and length > 0)


def _ensure_live_isrc_preserved(
    library_db: LibraryDB,
    isrc: str,
    path_media_dst: pathlib.Path | str,
) -> None:
    """Restore a known track ISRC if tag registration wrote an untagged row."""
    row = library_db.get(str(path_media_dst))
    if row is not None and row.get("isrc"):
        return
    if row is None:
        library_db.register_isrc_path(isrc, path_media_dst, commit=True)
        return
    status = row.get("status")
    library_db.record(
        row["path"],
        status="downloaded" if not status or status == "needs_isrc" else status,
        isrc=isrc,
        artist=row.get("artist"),
        title=row.get("title"),
        album=row.get("album"),
        album_artist=row.get("album_artist"),
        release_date=row.get("release_date"),
        track_number=row.get("track_number"),
        track_total=row.get("track_total"),
        disc_number=row.get("disc_number"),
        disc_total=row.get("disc_total"),
        musicbrainz_release_id=row.get("musicbrainz_release_id"),
        musicbrainz_release_group_id=row.get("musicbrainz_release_group_id"),
        provider_namespace=row.get("provider_namespace"),
        provider_album_id=row.get("provider_album_id"),
        barcode=row.get("barcode"),
        duration=row.get("duration"),
        quality=row.get("quality"),
        fmt=row.get("format"),
        genre=row.get("genre"),
        waveform=row.get("waveform"),
        waveform_hires=row.get("waveform_hires"),
        art_available=bool(row["art_available"]) if row.get("art_available") is not None else None,
        codec=row.get("codec"),
        metadata_complete=(
            bool(row["metadata_complete"]) if row.get("metadata_complete") is not None else None
        ),
        audio_digest=row.get("audio_digest"),
        audio_digest_kind=row.get("audio_digest_kind"),
        file_size=row.get("file_size"),
        file_mtime=row.get("file_mtime"),
        file_inode=row.get("file_inode"),
        file_device=row.get("file_device"),
    )
    library_db.commit()


class ItemMixin:
    def item(
        self,
        file_template: str,
        media_id: str | None = None,
        media_type: MediaType | None = None,
        media: Track | Video | None = None,
        video_download: bool = True,
        download_delay: bool = False,
        quality_audio: Quality | None = None,
        quality_video: QualityVideo | None = None,
        is_parent_album: bool = False,
        list_position: int = 0,
        list_total: int = 0,
        event_stop: Event | None = None,
        duplicate_action_override: str | None = None,
        defer_identity_collapse: bool = False,
    ) -> tuple[DownloadOutcome, pathlib.Path | str]:
        """Download a single media item, handling file naming, skipping, and post-processing.

        Args:
            file_template (str): Template for file naming.
            media_id (str | None, optional): Media ID. Defaults to None.
            media_type (MediaType | None, optional): Media type. Defaults to None.
            media (Track | Video | None, optional): Media item. Defaults to None.
            video_download (bool, optional): Whether to allow video downloads. Defaults to True.
            download_delay (bool, optional): Whether to pace Tidal API/auth calls
                before stream-info. Never applied to media byte transfer. Defaults to False.
            quality_audio (Quality | None, optional): Audio quality. Defaults to None.
            quality_video (QualityVideo | None, optional): Video quality. Defaults to None.
            is_parent_album (bool, optional): Whether this is a parent album. Defaults to False.
            list_position (int, optional): Position in list. Defaults to 0.
            list_total (int, optional): Total items in list. Defaults to 0.
            event_stop (Event | None, optional): Event to stop the download. Defaults to None.

        Returns:
            tuple[DownloadOutcome, pathlib.Path | str]: (Outcome, path to file)
        """
        # Check for stop signal before doing anything
        if self.event_abort.is_set() or (event_stop and event_stop.is_set()):
            return DownloadOutcome.FAILED, ""

        # Step 1: Validate and prepare media
        validated_media = self._validate_and_prepare_media(media, media_id, media_type, video_download)
        if validated_media is None or not isinstance(validated_media, Track | Video):
            if self._peek_item_unavailable(media):
                return DownloadOutcome.UNAVAILABLE, ""
            return DownloadOutcome.FAILED, ""

        media = validated_media

        # Check for stop signal
        if self.event_abort.is_set() or (event_stop and event_stop.is_set()):
            return DownloadOutcome.FAILED, ""

        # Step 2: Create file paths and determine skip logic
        bypass_isrc = duplicate_action_override == "redownload"
        path_media_dst, file_extension_dummy, skip_file, skip_download = self._prepare_file_paths_and_skip_logic(
            media, file_template, quality_audio, list_position, list_total, bypass_isrc=bypass_isrc
        )

        # Handle copy override: copy source file directly to destination.
        if duplicate_action_override == "copy" and isinstance(media, Track):
            isrc = getattr(media, "isrc", None)
            folder_identity = live_identity_paths(
                isrc=isrc,
                directory=path_media_dst.parent,
                db=self._library_db_for_current_thread(),
                dest_path=path_media_dst,
            )
            if folder_identity:
                return DownloadOutcome.SKIPPED, folder_identity[0]
            src_path_str = self._library_db_for_current_thread().primary_path_for_isrc(isrc) if isrc else None
            if src_path_str and pathlib.Path(src_path_str).is_file():
                src_ext = pathlib.Path(src_path_str).suffix
                path_copy_dst = path_media_dst.with_suffix(src_ext)
                # Check the canonical path (without uniquify suffix like _01)
                # since uniquify may have renamed the destination to avoid an
                # existing file — which is exactly the file we want to detect.
                canonical = re.sub(r"_\d{2}$", "", path_copy_dst.stem)
                path_canonical = path_copy_dst.parent / (canonical + path_copy_dst.suffix)
                if win_long_path(path_canonical).is_file() or win_long_path(path_copy_dst).is_file():
                    return DownloadOutcome.SKIPPED, path_canonical
                win_long_path(path_copy_dst).parent.mkdir(parents=True, exist_ok=True)
                # Copy is intentional when this playlist/mix dest does not already
                # have the file. SMB shares reject macOS `arch` flags in copystat;
                # the audio bytes still have to land, and one track must not abort the run.
                dest_copy = win_long_path(path_copy_dst)
                try:
                    safe_copy_file(src_path_str, dest_copy, verify=True)
                except OSError as exc:
                    self.fn_logger.exception(
                        f"Could not copy '{name_builder_item(media)}' from '{src_path_str}'."
                    )
                    self._note_item_failure(media, f"OSError: {exc}")
                    return DownloadOutcome.FAILED, ""
                try:
                    shutil.copystat(src_path_str, dest_copy)
                except OSError as exc:
                    self.fn_logger.warning(
                        f"Copied '{name_builder_item(media)}' from '{src_path_str}' "
                        f"but could not copy file flags ({exc})."
                    )
                else:
                    self.fn_logger.info(f"Copied '{name_builder_item(media)}' from '{src_path_str}'.")
                register_downloaded_track(path_copy_dst)
                return DownloadOutcome.COPIED, path_copy_dst
            else:
                # Source gone — fall through to normal download
                self.fn_logger.warning(f"Copy source missing for '{name_builder_item(media)}'; re-downloading.")
                bypass_isrc = True
                path_media_dst, file_extension_dummy, skip_file, skip_download = (
                    self._prepare_file_paths_and_skip_logic(
                        media, file_template, quality_audio, list_position, list_total, bypass_isrc=True
                    )
                )

        if skip_file:
            self.fn_logger.debug(f"Download skipped, since file exists: '{path_media_dst}'")

            return DownloadOutcome.SKIPPED, path_media_dst

        # Step 3: Download and process media. Quality is applied per-call inside
        # `_get_stream_info` under the shared session lock so peer workers cannot
        # clobber each other on the Tidal singleton.
        download_success, path_media_dst = self._download_and_process_media(
            media,
            path_media_dst,
            skip_download,
            is_parent_album,
            file_extension_dummy,
            event_stop,
            download_delay,
            quality_audio,
            quality_video,
        )

        # Step 4: Post-processing
        self._perform_post_processing(
            media,
            path_media_dst,
            quality_audio,
            quality_video,
            None,
            None,
            download_delay,
            skip_file,
            event_stop,
        )

        outcome = DownloadOutcome.DOWNLOADED if download_success else DownloadOutcome.FAILED

        if outcome == DownloadOutcome.DOWNLOADED:
            note = getattr(self, "_note_accepted_lossless_fallback", None)
            if callable(note):
                note()
        else:
            self._note_item_failure(media, "download failed", overwrite=False)

        # Record the ISRC after a verified download so future duplicate checks work.
        # Upgrades pass defer_identity_collapse=True so quality verification &
        # cancellation run before deleting or renaming any existing library file.
        if outcome == DownloadOutcome.DOWNLOADED and isinstance(media, Track):
            file_ready = bool(
                path_media_dst
                and pathlib.Path(path_media_dst).is_file()
                and pathlib.Path(path_media_dst).stat().st_size > 0
            )
            dst_ready = _is_verified_readable_audio(path_media_dst)
            isrc = getattr(media, "isrc", None)
            library_db = self._library_db_for_current_thread()
            if not defer_identity_collapse and isrc:
                # Never let unreadable/corrupt bytes overwrite an existing live ISRC path;
                # only fall back to file_ready when no live ISRC exists yet (test_downloads WAV-in-FLAC stub).
                if self.settings.data.skip_duplicate_isrc and (
                    dst_ready or (file_ready and not library_db.has_live_isrc(isrc))
                ):
                    library_db.register_isrc_path(isrc, path_media_dst, commit=True)
                if dst_ready:
                    removed = collapse_folder_identity(
                        library_db,
                        isrc=isrc,
                        keep_path=path_media_dst,
                    )
                    path_media_dst = adopt_original_name(
                        path_media_dst, removed, library_db, isrc=isrc
                    )
                    library_db.commit()
            self._on_successful_track()
            register_downloaded_track(path_media_dst)
            if (
                not defer_identity_collapse
                and isrc
                and self.settings.data.skip_duplicate_isrc
                and dst_ready
            ):
                _ensure_live_isrc_preserved(library_db, isrc, path_media_dst)

        return outcome, path_media_dst

    def _validate_and_prepare_media(
        self,
        media: Track | Video | Album | Playlist | UserPlaylist | Mix | Artist | None,
        media_id: str | None,
        media_type: MediaType | None,
        video_download: bool = True,
    ) -> Track | Video | Album | Playlist | UserPlaylist | Mix | Artist | None:
        """Validate and prepare media instance for download.

        Args:
            media (Track | Video | Album | Playlist | UserPlaylist | Mix | None): Media instance.
            media_id (str | None): Media ID if creating new instance.
            media_type (MediaType | None): Media type if creating new instance.
            video_download (bool, optional): Whether video downloads are allowed. Defaults to True.

        Returns:
            Track | Video | Album | Playlist | UserPlaylist | Mix | Artist | None: Prepared media instance or None if invalid.
        """
        try:
            if media_id and media_type:
                # If no media instance is provided, we need to create the media instance.
                # Throws `tidalapi.exceptions.ObjectNotFound` if item is not available anymore.
                prefer_hifi = self.tidal.active_source == DownloadSource.HIFI_API and self.tidal.hifi_client is not None
                oauth_fallback = bool(getattr(self.settings.data, "download_source_fallback", True))
                media = instantiate_media(
                    session=self.session,
                    media_type=media_type,
                    id_media=media_id,
                    cache=self._api_cache,
                    hifi_client=self.tidal.hifi_client,
                    prefer_hifi=prefer_hifi,
                    oauth_fallback=oauth_fallback,
                )
            elif isinstance(media, Track | Video):
                # Check if media is available not deactivated / removed from TIDAL.
                if not media.allow_streaming:
                    self._note_item_unavailable(media, UNAVAILABLE_ON_TIDAL_REASON)
                    self.fn_logger.info(
                        f"{UNAVAILABLE_ON_TIDAL_REASON} Skipping: {name_builder_item(media)}"
                    )
                    return None
                elif isinstance(media, Track):
                    # Re-create media instance with full album information.
                    # Skip the OAuth re-fetch when the track was resolved via
                    # Hi-Fi (marker attribute) OR the active source is Hi-Fi
                    # and the track already carries album data.
                    is_hifi_resolved = bool(getattr(media, "_resolved_via_hifi", False))
                    has_album_from_hifi = (
                        self.tidal.active_source == DownloadSource.HIFI_API
                        and self.tidal.hifi_client is not None
                        and getattr(media, "album", None) is not None
                    )
                    if not (is_hifi_resolved or has_album_from_hifi):
                        media = self.session.track(str(media.id), with_album=True)
            elif isinstance(media, Album):
                # Check if media is available not deactivated / removed from TIDAL.
                if not media.allow_streaming:
                    self.fn_logger.info(
                        f"This item is not available for listening anymore on TIDAL. Skipping: {name_builder_title(media)}"
                    )
                    return None
            elif not media:
                self._raise_media_missing()
        except Exception:  # noqa: BLE001 — unavailable media skips this item; it must not abort the run
            return None

        # If video download is not allowed and this is a video, return None
        if not video_download and isinstance(media, Video):
            self.fn_logger.info(
                f"Video downloads are deactivated (see settings). Skipping video: {name_builder_item(media)}"
            )
            return None

        return media

    def _raise_media_missing(self) -> None:
        """Raise MediaMissing exception.

        Helper method to abstract raise statement as per TRY301.
        """
        raise MediaMissing

    def _prepare_file_paths_and_skip_logic(
        self,
        media: Track | Video,
        file_template: str,
        quality_audio: Quality | None,
        list_position: int,
        list_total: int,
        bypass_isrc: bool = False,
    ) -> tuple[pathlib.Path, str, bool, bool]:
        """Prepare file paths and determine skip logic.

        Args:
            media (Track | Video): Media item.
            file_template (str): Template for file naming.
            quality_audio (Quality | None): Audio quality setting.
            list_position (int): Position in list.
            list_total (int): Total items in list.

        Returns:
            tuple[pathlib.Path, str, bool, bool]: (path_media_dst, file_extension_dummy, skip_file, skip_download)
        """
        # Create file name and path
        metadata_tags = [] if isinstance(media, Video) else (media.media_metadata_tags or [])
        quality_for_extension = quality_audio if quality_audio is not None else Quality.high_lossless

        file_extension_dummy: str = self.extension_guess(
            cast(Quality, quality_for_extension),
            metadata_tags=metadata_tags,
            is_video=isinstance(media, Video),
        )

        file_name_relative: str = format_path_media(
            file_template,
            media,
            self.settings.data.album_track_num_pad_min,
            list_position,
            list_total,
            delimiter_artist=self.settings.data.filename_delimiter_artist,
            delimiter_album_artist=self.settings.data.filename_delimiter_album_artist,
            use_primary_album_artist=self.settings.data.use_primary_album_artist,
        )
        file_name_relative = resolve_library_relative(self.path_base, file_name_relative)

        path_media_dst: pathlib.Path = (
            pathlib.Path(self.path_base).expanduser() / (file_name_relative + file_extension_dummy)
        ).absolute()

        # Sanitize final path_file to fit into OS boundaries.
        # Do not uniquify yet: the real container extension is not known until
        # stream info is fetched, and pre-baking _01 here breaks skip_existing.
        path_media_dst = pathlib.Path(path_file_sanitize(path_media_dst, adapt=True))

        # Compute if and how downloads need to be skipped.
        skip_download: bool = False

        if self.skip_existing:
            skip_file = check_file_exists(path_media_dst, extension_ignore=False)

            if self.settings.data.symlink_to_track and not isinstance(media, Video):
                # Compute symlink tracks path, sanitize and check if file exists
                file_name_track_dir_relative: str = format_path_media(
                    self.settings.data.format_track,
                    media,
                    delimiter_artist=self.settings.data.filename_delimiter_artist,
                    delimiter_album_artist=self.settings.data.filename_delimiter_album_artist,
                    use_primary_album_artist=self.settings.data.use_primary_album_artist,
                )
                file_name_track_dir_relative = resolve_library_relative(self.path_base, file_name_track_dir_relative)
                path_media_track_dir: pathlib.Path = (
                    pathlib.Path(self.path_base).expanduser() / (file_name_track_dir_relative + file_extension_dummy)
                ).absolute()
                path_media_track_dir = pathlib.Path(path_file_sanitize(path_media_track_dir, adapt=True))
                file_exists_track_dir: bool = check_file_exists(path_media_track_dir, extension_ignore=False)
                file_exists_playlist_dir: bool = (
                    not file_exists_track_dir and skip_file and not path_media_dst.is_symlink()
                )
                skip_download = file_exists_playlist_dir or file_exists_track_dir

                # If file exists in playlist dir but not in track dir, we don't skip the file itself
                if skip_file and file_exists_playlist_dir:
                    skip_file = False
        else:
            skip_file = False

        # ISRC-based cross-context dedup: skip if the same recording was already
        # downloaded to *any* path (independent of skip_existing path check).
        # bypass_isrc=True is set for redownload overrides decided in pre-flight.
        media_isrc = getattr(media, "isrc", None) if isinstance(media, Track) else None
        folder_identity = live_identity_paths(
            isrc=media_isrc,
            directory=path_media_dst.parent,
            db=self._library_db_for_current_thread() if isinstance(media, Track) else None,
            dest_path=path_media_dst,
        )
        if not bypass_isrc and not skip_file and self.settings.data.skip_duplicate_isrc and isinstance(media, Track):
            isrc_already_live = bool(
                media_isrc and self._library_db_for_current_thread().has_live_isrc(media_isrc)
            )
            if isrc_already_live or folder_identity:
                skip_file = True

        if (
            not bypass_isrc
            and not skip_file
            and self.skip_existing
            and folder_identity
        ):
            skip_file = True

        if skip_file and folder_identity:
            dest_match = next(
                (path for path in folder_identity if path.resolve() == path_media_dst.resolve()),
                None,
            )
            path_media_dst = dest_match or folder_identity[0]

        return path_media_dst, file_extension_dummy, skip_file, skip_download

    def _adjust_quality_settings(
        self, quality_audio: Quality | None, quality_video: QualityVideo | None
    ) -> tuple[Quality | None, QualityVideo | None]:
        """Adjust quality settings and return previous values.

        Args:
            quality_audio (Quality | None): Audio quality setting.
            quality_video (QualityVideo | None): Video quality setting.

        Returns:
            tuple[Quality | None, QualityVideo | None]: Previous quality settings.
        """
        quality_audio_old: Quality | None = None
        quality_video_old: QualityVideo | None = None

        if quality_audio:
            quality_audio_old = self.adjust_quality_audio(quality_audio)

        if quality_video:
            quality_video_old = self.adjust_quality_video(quality_video)

        return quality_audio_old, quality_video_old

    def _download_and_process_media(
        self,
        media: Track | Video,
        path_media_dst: pathlib.Path,
        skip_download: bool,
        is_parent_album: bool,
        file_extension_dummy: str,
        event_stop: Event | None = None,
        download_delay: bool = False,
        quality_audio: Quality | None = None,
        quality_video: QualityVideo | None = None,
    ) -> tuple[bool, pathlib.Path]:
        """Download and process media file.

        Args:
            media (Track | Video): Media item.
            path_media_dst (pathlib.Path): Destination file path.
            skip_download (bool): Whether to skip download.
            is_parent_album (bool): Whether this is a parent album.
            file_extension_dummy (str): Dummy file extension.
            event_stop (Event | None, optional): Event to stop the download. Defaults to None.
            download_delay (bool, optional): Pace Tidal API/auth calls only. Defaults to False.
            quality_audio (Quality | None, optional): Per-call audio quality. Defaults to None.
            quality_video (QualityVideo | None, optional): Per-call video quality. Defaults to None.

        Returns:
            tuple[bool, pathlib.Path]: Whether download was successful and the final output path.
        """
        if skip_download:
            return True, path_media_dst

        # Get stream information and final file extension
        stream_manifest, file_extension, do_flac_extract, media_stream = self._get_stream_info(
            media,
            pace_api=download_delay,
            quality_audio=quality_audio,
            quality_video=quality_video,
        )

        if stream_manifest is None and isinstance(media, Track):
            return False, path_media_dst

        # Resolve the final path only after the real stream extension is known.
        if path_media_dst.suffix != file_extension:
            path_media_dst = path_media_dst.with_suffix(file_extension)
        path_media_dst = pathlib.Path(path_file_sanitize(path_media_dst, adapt=True, uniquify=True))

        os.makedirs(win_long_path(path_media_dst).parent, exist_ok=True)

        # Perform actual download
        result_download = self._perform_actual_download(
            media,
            path_media_dst,
            stream_manifest,
            do_flac_extract,
            is_parent_album,
            media_stream,
            event_stop,
        )

        if isinstance(result_download, tuple):
            return result_download

        return result_download, path_media_dst

    def _perform_actual_download(
        self,
        media: Track | Video,
        path_media_dst: pathlib.Path,
        stream_manifest: StreamManifest | HiFiStreamManifest | None,
        do_flac_extract: bool,
        is_parent_album: bool,
        media_stream: Stream | None,
        event_stop: Event | None = None,
    ) -> tuple[bool, pathlib.Path]:
        """Perform the actual download and processing.

        Args:
            media (Track | Video): Media item.
            path_media_dst (pathlib.Path): Destination file path.
            stream_manifest (StreamManifest | None): Stream manifest.
            do_flac_extract (bool): Whether to extract FLAC.
            is_parent_album (bool): Whether this is a parent album.
            media_stream (Stream | None): Media stream.
            event_stop (Event | None, optional): Event to stop the download. Defaults to None.

        Returns:
            tuple[bool, pathlib.Path]: Whether download succeeded and the final destination path.
        """
        # Create a temp directory and file.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_path_dir:
            tmp_path_file: pathlib.Path = pathlib.Path(tmp_path_dir) / str(uuid4())
            tmp_path_file.touch()

            # Download media.
            result_download, tmp_path_file = self._download(
                media=media,
                stream_manifest=stream_manifest,
                path_file=tmp_path_file,
                event_stop=event_stop,
            )

            if not result_download:
                return False, path_media_dst

            # Convert video from TS to MP4
            if isinstance(media, Video) and self.settings.data.video_convert_mp4:
                tmp_path_file = self._video_convert(tmp_path_file)

            # Native FLAC when the stream is FLAC, even if Tidal boxed it in MP4.
            # Empty codec + dest .m4a still extracts when the box itself contains FLAC.
            if isinstance(media, Track):
                codecs = getattr(stream_manifest, "codecs", "") if stream_manifest is not None else ""
                boxed_flac = self._flac_stream_in_mp4_container(tmp_path_file, codecs, path_media_dst.suffix)
                if boxed_flac or (self.settings.data.extract_flac and do_flac_extract):
                    if not self.settings.data.extract_flac:
                        self.fn_logger.error(
                            "FLAC is boxed in MP4 but extract_flac is off (FFmpeg missing?). "
                            "Refusing to write a lying .flac or keep .m4a."
                        )
                        return False, path_media_dst
                    try:
                        tmp_path_file = self._extract_flac(tmp_path_file)
                    except Exception:
                        self.fn_logger.exception(
                            "FFmpeg failed to extract FLAC from an MP4 box. Failing closed."
                        )
                        return False, path_media_dst
                    path_media_dst = pathlib.Path(
                        path_file_sanitize(path_media_dst.with_suffix(AudioExtensions.FLAC), adapt=True, uniquify=True)
                    )
                    os.makedirs(win_long_path(path_media_dst).parent, exist_ok=True)

            if isinstance(media, Track):
                codecs = getattr(stream_manifest, "codecs", "") if stream_manifest is not None else ""
                detected_extension = self._detect_downloaded_audio_extension(
                    tmp_path_file, path_media_dst.suffix, codecs=codecs
                )
                if detected_extension != path_media_dst.suffix:
                    path_media_dst = pathlib.Path(
                        path_file_sanitize(path_media_dst.with_suffix(detected_extension), adapt=True, uniquify=True)
                    )
                    os.makedirs(win_long_path(path_media_dst).parent, exist_ok=True)

            # Handle metadata, lyrics, and cover
            self._handle_metadata_and_extras(media, tmp_path_file, path_media_dst, is_parent_album, media_stream)

            if self._downloaded_audio_is_preview(media, tmp_path_file, stream_manifest):
                return False, path_media_dst

            self.fn_logger.info(f"Downloaded item '{name_builder_item(media)}'.")

            # Move final file to the configured destination directory without fcopyfile.
            try:
                safe_move_file(tmp_path_file, win_long_path(path_media_dst), verify=True)
            except OSError as exc:
                self.fn_logger.exception(
                    f"Destination write verification failed for '{name_builder_item(media)}'"
                )
                self._note_item_failure(media, f"OSError: {exc}")
                return False, path_media_dst

            return True, path_media_dst

    def _downloaded_audio_is_preview(
        self,
        media: Track | Video,
        path_media_src: pathlib.Path,
        stream_manifest: StreamManifest | HiFiStreamManifest | None,
    ) -> bool:
        """Refuse a preview clip before it is moved or recorded.

        The manifest flag is authoritative. Decoded duration is the backstop
        for a container whose STREAMINFO claims the full track.
        """
        from tidal_dl.download.quality import duration_is_far_short, is_preview_presentation

        if not isinstance(media, Track):
            return False
        presentation = getattr(stream_manifest, "asset_presentation", None)
        label = str(getattr(media, "id", "track"))
        if is_preview_presentation(presentation):
            reason = f"Stream for track {label} is assetPresentation PREVIEW. Refusing to save it."
            self.fn_logger.error(reason)
            self._note_item_failure(media, reason)
            return True
        decoded = self._decoded_audio_seconds(path_media_src)
        catalog = getattr(media, "duration", None)
        if duration_is_far_short(decoded, catalog):
            reason = (
                f"Decoded audio for track {label} is {decoded:.2f}s but the track is {catalog}s. "
                "Refusing to save a preview."
            )
            self.fn_logger.error(reason)
            self._note_item_failure(media, reason)
            return True
        return False

    def _decoded_audio_seconds(self, path_media_src: pathlib.Path) -> float | None:
        """Seconds of the audio stream. Cover art must not replace this."""
        from tidal_dl.download_ffmpeg import audio_stream_duration_seconds

        return audio_stream_duration_seconds(
            path_media_src,
            getattr(self.settings.data, "path_binary_ffmpeg", None),
        )

    def _ensure_failure_store(self) -> None:
        if getattr(self, "_item_failure_lock", None) is not None:
            if not hasattr(self, "_item_unavailable_reasons"):
                self._item_unavailable_reasons = {}
            return
        with _FAILURE_INIT_LOCK:
            if getattr(self, "_item_failure_lock", None) is None:
                self._item_failure_reasons = {}
                self._item_unavailable_reasons = {}
                self._item_failure_lock = Lock()

    def _note_item_failure(self, media: object, reason: str, *, overwrite: bool = True) -> None:
        self._ensure_failure_store()
        key = str(getattr(media, "id", "") or id(media))
        with self._item_failure_lock:
            if overwrite or key not in self._item_failure_reasons:
                self._item_failure_reasons[key] = reason

    def _take_item_failure(self, media: object) -> str:
        self._ensure_failure_store()
        key = str(getattr(media, "id", "") or id(media))
        with self._item_failure_lock:
            return self._item_failure_reasons.pop(key, "")

    def _note_item_unavailable(self, media: object, reason: str) -> None:
        self._ensure_failure_store()
        key = str(getattr(media, "id", "") or id(media))
        with self._item_failure_lock:
            self._item_unavailable_reasons[key] = reason

    def _peek_item_unavailable(self, media: object | None) -> str:
        if media is None:
            return ""
        self._ensure_failure_store()
        key = str(getattr(media, "id", "") or id(media))
        with self._item_failure_lock:
            return self._item_unavailable_reasons.get(key, "")

    def _take_item_unavailable(self, media: object) -> str:
        self._ensure_failure_store()
        key = str(getattr(media, "id", "") or id(media))
        with self._item_failure_lock:
            return self._item_unavailable_reasons.pop(key, "")

    def _flac_stream_in_mp4_container(
        self, path_media_src: pathlib.Path, codecs: str, current_extension: str
    ) -> bool:
        """True when a FLAC stream was written into an MP4/M4A box.

        Codec and planned `.flac` dest are enough. Empty codec + dest `.m4a`
        (DASH / audio/mp4 mime) still matches when the box itself has fLaC/dfLa.
        """
        from tidal_dl.download.streams import is_flac_codec, mp4_box_contains_flac

        try:
            # 16 bytes decide the container; reading the whole file cost a full
            # pass over every downloaded track.
            with open(path_media_src, "rb") as handle:
                header = handle.read(16)
        except OSError:
            return False
        if len(header) < 8 or header[4:8] != b"ftyp":
            return False
        return (
            is_flac_codec(codecs)
            or current_extension == str(AudioExtensions.FLAC)
            or mp4_box_contains_flac(path_media_src)
        )

    def _detect_downloaded_audio_extension(
        self, path_media_src: pathlib.Path, current_extension: str, codecs: str = ""
    ) -> str:
        """Infer the output extension from codec + file header.

        Keep `.m4a` only when Tidal actually sent AAC/lossy. Boxed FLAC
        (codec, planned `.flac` dest, or fLaC/dfLa in the box) stays `.flac`.
        Extract or fail closed — do not rename boxed FLAC to `.m4a`.
        """
        from tidal_dl.download.streams import is_flac_codec, mp4_box_contains_flac

        try:
            with open(path_media_src, "rb") as handle:
                header = handle.read(16)
        except OSError:
            return str(AudioExtensions.FLAC) if is_flac_codec(codecs) else current_extension

        if header.startswith(b"fLaC"):
            return str(AudioExtensions.FLAC)

        boxed_flac = (
            is_flac_codec(codecs)
            or current_extension == str(AudioExtensions.FLAC)
            or mp4_box_contains_flac(path_media_src)
        )
        if boxed_flac:
            return str(AudioExtensions.FLAC)

        if len(header) >= 8 and header[4:8] == b"ftyp":
            return str(AudioExtensions.M4A)

        return current_extension

    def _handle_metadata_and_extras(
        self,
        media: Track | Video,
        tmp_path_file: pathlib.Path,
        path_media_dst: pathlib.Path,
        is_parent_album: bool,
        media_stream: Stream | None,
    ) -> None:
        """Handle metadata, lyrics, and cover processing.

        Args:
            media (Track | Video): Media item.
            tmp_path_file (pathlib.Path): Temporary file path.
            path_media_dst (pathlib.Path): Destination file path.
            is_parent_album (bool): Whether this is a parent album.
            media_stream (Stream | None): Media stream.
        """
        if isinstance(media, Video):
            return

        tmp_path_lyrics: pathlib.Path | None = None
        tmp_path_cover: pathlib.Path | None = None

        # Write metadata to file.  media_stream may be None for Hi-Fi API
        # downloads; metadata_write handles this gracefully.
        _result_metadata, tmp_path_lyrics, tmp_path_cover = self.metadata_write(
            media, tmp_path_file, is_parent_album, media_stream
        )

        # Move lyrics file
        if self.settings.data.lyrics_file and tmp_path_lyrics:
            self._move_lyrics(tmp_path_lyrics, path_media_dst)

        # Move cover file
        if self.settings.data.cover_album_file and tmp_path_cover:
            self._move_cover(tmp_path_cover, path_media_dst)

    def _perform_post_processing(
        self,
        media: Track | Video,
        path_media_dst: pathlib.Path,
        quality_audio: Quality | None,
        quality_video: QualityVideo | None,
        quality_audio_old: Quality | None,
        quality_video_old: QualityVideo | None,
        download_delay: bool,
        skip_file: bool,
        event_stop: Event | None = None,
    ) -> None:
        """Perform post-processing tasks.

        Args:
            media (Track | Video): Media item.
            path_media_dst (pathlib.Path): Destination file path.
            quality_audio (Quality | None): Audio quality setting.
            quality_video (QualityVideo | None): Video quality setting.
            quality_audio_old (Quality | None): Previous audio quality.
            quality_video_old (QualityVideo | None): Previous video quality.
            download_delay (bool): Unused. API pacing happens before stream-info, not after bytes.
            skip_file (bool): Whether file was skipped.
            event_stop (Event | None, optional): Event to stop the download. Defaults to None.
        """
        # If files needs to be symlinked, do postprocessing here.
        if self.settings.data.symlink_to_track and not isinstance(media, Video):
            # Determine file extension for symlink
            file_extension = path_media_dst.suffix
            self.media_move_and_symlink(media, path_media_dst, file_extension)

        # Reset quality settings
        if quality_audio_old is not None:
            self.adjust_quality_audio(quality_audio_old)

        if quality_video_old is not None:
            self.adjust_quality_video(quality_video_old)

        # download_delay used to sleep 3–5s here after the file was already on disk.
        # That sat on the media path and throttled Gbps links. API pacing lives in
        # `_pace_tidal_api` / `_get_stream_info(pace_api=...)` instead.
        _ = (download_delay, skip_file, event_stop)

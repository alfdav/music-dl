"""Download segments helpers."""

import threading

from tidal_dl.download._common import *
from tidal_dl.helper.local_log import record_stream_failure

_SEGMENT_SESSIONS = threading.local()


def _segment_session() -> requests.Session:
    """Per-worker session so CDN TLS connections survive across tracks."""
    session = getattr(_SEGMENT_SESSIONS, "session", None)
    if session is None:
        session = requests.Session()
        session.mount("https://", HTTPAdapter(max_retries=Retry(total=5, backoff_factor=1)))
        _SEGMENT_SESSIONS.session = session
    return session


class SegmentMixin:
    def _get_media_urls(
        self,
        media: Track | Video,
        stream_manifest: StreamManifest | HiFiStreamManifest | None = None,
    ) -> list[str]:
        """Extract URLs for the given media item."""
        # Get urls for media.
        if isinstance(media, Track):
            if stream_manifest is None:
                return []
            return stream_manifest.get_urls()
        elif isinstance(media, Video):
            quality_video = self.settings.data.quality_video
            m3u8_variant: m3u8.M3U8 = m3u8.load(media.get_url())
            # Find the desired video resolution or the next best one.
            m3u8_playlist, _ = self._extract_video_stream(m3u8_variant, int(quality_video))
            if m3u8_playlist is None:
                return []
            return [segment for segment in m3u8_playlist.files if segment is not None]
        else:
            return []

    def _setup_progress(
        self,
        media_name: str,
        urls: list[str],
        progress_to_stdout: bool,
    ) -> tuple[TaskID, float | None, int | None]:
        """Set up the progress bar/task and compute progress total and block size.

        Returns (TaskID, progress_total, block_size).
        """
        urls_count: int = len(urls)
        progress_total: float | None = None
        block_size: int | None = None

        # Compute total iterations for progress. A single URL has no known size
        # yet; _download_segment sets the total from the GET content-length so
        # the download needs no extra HEAD round trip.
        if urls_count > 1:
            progress_total = float(urls_count)
            block_size = None
        elif urls_count == 1:
            block_size = 1048576
            progress_total = None
        else:
            raise ValueError

        # Create progress Task
        p_task: TaskID = self.progress.add_task(
            f"[blue]Item '{media_name[:30]}'",
            total=progress_total,
            visible=progress_to_stdout,
        )
        return p_task, progress_total, block_size

    def _download_segments(
        self,
        urls: list[str],
        path_base: pathlib.Path,
        block_size: int | None,
        p_task: TaskID,
        progress_to_stdout: bool,
        event_stop: Event | None = None,
    ) -> tuple[bool, list[DownloadSegmentResult]]:
        """Download all segments with progress reporting and abort handling.

        Returns (result_segments, list of segment results).
        """
        result_segments: bool = True
        dl_segment_results: list[DownloadSegmentResult] = []
        attempted_indices: set[int] = set()

        # Download segments until progress is finished. The loop only re-enters
        # for URLs that produced no result yet (a segment can fail without
        # advancing progress); a URL that already has a result is never
        # re-downloaded, so `dl_segment_results` cannot contain duplicates.
        while not self.progress.tasks[p_task].finished and len(attempted_indices) < len(urls):
            pending = [(index, url) for index, url in enumerate(urls) if index not in attempted_indices]
            with futures.ThreadPoolExecutor(
                max_workers=self.settings.data.downloads_simultaneous_per_track_max
            ) as executor:
                # Dispatch all download tasks to worker threads
                index_by_future: dict[futures.Future, int] = {}
                l_futures: list[futures.Future] = []
                for index, url in pending:
                    future = executor.submit(
                        self._download_segment, url, path_base, block_size, p_task, progress_to_stdout
                    )
                    index_by_future[future] = index
                    l_futures.append(future)

                # Report results as they become available
                for future in futures.as_completed(l_futures):
                    # Retrieve result
                    result_dl_segment: DownloadSegmentResult = future.result()

                    attempted_indices.add(index_by_future[future])
                    dl_segment_results.append(result_dl_segment)

                    # Check for a link that was skipped
                    if not result_dl_segment.result and (result_dl_segment.url is not urls[-1]):
                        # Sometimes it happens, if a track is very short (< 8 seconds or so), that the last URL
                        # in `urls` is invalid (HTTP Error 500) and not necessary. File won't be corrupt.
                        # If this is NOT the case, but any other URL has resulted in an error,
                        # mark the whole thing as corrupt.
                        result_segments = False

                        self.fn_logger.error("Something went wrong while downloading. File is corrupt!")

                    # If app is terminated (CTRL+C) or item stopped
                    if self.event_abort.is_set() or (event_stop and event_stop.is_set()):
                        # Cancel all not yet started tasks
                        for f in l_futures:
                            f.cancel()

                        return False, dl_segment_results

        return result_segments, dl_segment_results

    def _download_postprocess(
        self,
        result_segments: bool,
        path_file: pathlib.Path,
        dl_segment_results: list[DownloadSegmentResult],
        media: Track | Video,
        stream_manifest: StreamManifest | HiFiStreamManifest | None = None,
    ) -> tuple[bool, pathlib.Path]:
        """Merge segments, decrypt if needed, and return the final file path.

        Returns (Success, path to downloaded or decrypted file).
        """
        tmp_path_file_decrypted: pathlib.Path = path_file
        result_merge: bool = False

        # Only if no error happened while downloading.
        if result_segments:
            # Bring list into right order, so segments can be easily merged.
            dl_segment_results.sort(key=lambda x: x.id_segment)

            result_merge = self._segments_merge(path_file, dl_segment_results)

            if not result_merge:
                self.fn_logger.error(f"Something went wrong while writing to {media.name}. File is corrupt!")
            elif isinstance(media, Track) and stream_manifest is not None and stream_manifest.is_encrypted:
                encryption_key = stream_manifest.encryption_key
                if encryption_key is None:
                    return False, tmp_path_file_decrypted
                key, nonce = decrypt_security_token(encryption_key)
                tmp_path_file_decrypted = path_file.with_suffix(".decrypted")

                decrypt_file(path_file, tmp_path_file_decrypted, key, nonce)

        return result_merge, tmp_path_file_decrypted

    def _download(
        self,
        media: Track | Video,
        path_file: pathlib.Path,
        stream_manifest: StreamManifest | HiFiStreamManifest | None = None,
        event_stop: Event | None = None,
    ) -> tuple[bool, pathlib.Path]:
        """Download a media item (track or video), handling segments and merging.

        Returns (Success, path to downloaded or decrypted file).
        """
        media_name: str = name_builder_item(media)

        try:
            urls: list[str] = self._get_media_urls(media, stream_manifest)
        except Exception:  # noqa: BLE001
            return False, path_file

        # Always output progress to stdout (no GUI)
        progress_to_stdout: bool = True

        try:
            p_task, _progress_total, block_size = self._setup_progress(media_name, urls, progress_to_stdout)
        except Exception:  # noqa: BLE001
            return False, path_file

        result_segments, dl_segment_results = self._download_segments(
            urls, path_file.parent, block_size, p_task, progress_to_stdout, event_stop
        )

        result_merge, tmp_path_file_decrypted = self._download_postprocess(
            result_segments, path_file, dl_segment_results, media, stream_manifest
        )

        return result_merge, tmp_path_file_decrypted

    def _segments_merge(
        self,
        path_file: pathlib.Path,
        dl_segment_results: list[DownloadSegmentResult],
        *,
        fsync_fn=os.fsync,
    ) -> bool:
        """Merge downloaded segments into a single file and clean up segment files."""
        result: bool = True
        merged_and_synced: bool = False

        # Copy the content of all segments into one file and sync before unlinking.
        try:
            with path_file.open("wb") as f_target:
                for dl_segment_result in dl_segment_results:
                    with dl_segment_result.path_segment.open("rb") as f_segment:
                        # Read and write chunks, which gives better HDD write performance
                        while segment := f_segment.read(CHUNK_SIZE):
                            f_target.write(segment)

                f_target.flush()
                fsync_fn(f_target.fileno())
            merged_and_synced = True
        except Exception:  # noqa: BLE001
            result = False

        if merged_and_synced:
            for dl_segment_result in dl_segment_results:
                try:
                    dl_segment_result.path_segment.unlink(missing_ok=True)
                except OSError as exc:
                    self.fn_logger.debug(
                        f"Could not delete segment `{dl_segment_result.path_segment}`: {exc}"
                    )

        return result

    def _task_total(self, p_task: TaskID) -> float | None:
        # Rich Progress.tasks is a list; test doubles use a dict keyed by id.
        tasks = self.progress.tasks
        if isinstance(tasks, dict):
            task = tasks.get(p_task)
        else:
            task = next((t for t in tasks if getattr(t, "id", None) == p_task), None)
        return None if task is None else getattr(task, "total", None)

    def _download_segment(
        self, url: str, path_base: pathlib.Path, block_size: int | None, p_task: TaskID, progress_to_stdout: bool
    ) -> DownloadSegmentResult:
        """Download a single segment of a media file."""
        result: bool = False
        path_segment: pathlib.Path = path_base / url_to_filename(url)
        # Calculate the segment ID based on the file name within the URL.
        filename_stem: str = str(path_segment.stem).split("_")[-1]
        # CAUTION: This is a workaround, so BTS (LOW quality) track will work. They usually have only ONE link.
        id_segment: int = int(filename_stem) if filename_stem.isdecimal() else 0

        # If app is terminated (CTRL+C)
        if self.event_abort.is_set():
            return DownloadSegmentResult(
                result=False, url=url, path_segment=path_segment, id_segment=id_segment, error=None
            )

        if not self.event_run.is_set():
            self.event_run.wait()

        # Retry download on failed segments, with an exponential delay between retries
        s = _segment_session()
        response = None
        try:
            # Create the request object with stream=True, so the content won't be loaded into memory at once.
            response = s.get(url, stream=True, timeout=REQUESTS_TIMEOUT_SEC)

            response.raise_for_status()

            # Write the content to disk. If `chunk_size` is set to `None` the whole file will be written at once.
            expected_size: int = int(response.headers.get("content-length", 0))
            if expected_size > 0 and block_size and self._task_total(p_task) is None:
                self.progress.update(p_task, total=float(expected_size) / float(block_size))
            with path_segment.open("wb") as f:
                for data in response.iter_content(chunk_size=block_size):
                    f.write(data)
                    # Advance progress bar.
                    self.progress.advance(p_task)

            # Integrity check: compare actual bytes written to Content-Length.
            if expected_size > 0 and path_segment.is_file():
                actual_size = path_segment.stat().st_size
                if actual_size != expected_size:
                    path_segment.unlink(missing_ok=True)
                    self.fn_logger.warning(
                        f"Integrity check failed for '{path_segment.name}': "
                        f"expected {expected_size} B, got {actual_size} B. Segment discarded."
                    )
                    result = False
                else:
                    result = True
            else:
                result = True
        except Exception as exc:  # noqa: BLE001
            exc_response = getattr(exc, "response", None)
            status = getattr(exc_response, "status_code", None)
            record_stream_failure("download", status, type(exc).__name__)
            self.progress.advance(p_task)
        finally:
            if response is not None:
                response.close()
            if self._task_total(p_task) is None:
                # Unknown length: finish the indeterminate task now that the
                # segment attempt is over, or the caller's loop would spin.
                self.progress.update(p_task, total=1, completed=1)

        return DownloadSegmentResult(
            result=result, url=url, path_segment=path_segment, id_segment=id_segment, error=None
        )

#!/usr/bin/env python
import pathlib as _pathlib
import signal
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import FrameType
from typing import Annotated, Any, Protocol, cast
from urllib.parse import urlparse

import requests
import typer
from rich.console import Console, Group
from rich.live import Live
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
)
from rich.table import Table
from tidalapi.album import Album
from tidalapi.artist import Artist
from tidalapi.exceptions import ObjectNotFound, TidalAPIError
from tidalapi.media import Track, Video
from tidalapi.mix import Mix
from tidalapi.playlist import Playlist

from tidal_dl import __version__
from tidal_dl.config import HandlingApp, Settings, Tidal
from tidal_dl.constants import CTX_TIDAL, FAVORITES, DownloadSource, MediaType
from tidal_dl.download import Download
from tidal_dl.download.streams import QualityMismatchError
from tidal_dl.helper.cli import parse_timestamp
from tidal_dl.helper.exceptions import MediaUnknown
from tidal_dl.helper.path import get_format_template, path_config_base, path_file_settings
from tidal_dl.helper.playlist_import import PlaylistImporter
from tidal_dl.helper.tidal import (
    all_artist_album_ids,
    get_tidal_media_id,
    get_tidal_media_type,
    instantiate_media,
    url_ending_clean,
)
from tidal_dl.hifi_api import HiFiApiClient
from tidal_dl.model.cfg import SETTINGS_HELP
from tidal_dl.model.downloader import DownloadOutcome


def _progress_logger(print_fn: Callable[..., Any], *, debug: bool = False):
    import traceback

    class _Logger:
        def debug(self, value: Any) -> None:
            if debug:
                print_fn(str(value))

        def info(self, value: Any) -> None:
            print_fn(str(value))

        def warning(self, value: Any) -> None:
            print_fn(str(value))

        def error(self, value: Any) -> None:
            print_fn(str(value))

        def critical(self, value: Any) -> None:
            print_fn(str(value))

        def exception(self, value: Any) -> None:
            print_fn(str(value))
            if debug:
                tb = traceback.format_exc()
                if tb and tb.strip() != "NoneType: None":
                    print_fn(tb)

    return _Logger()


app = typer.Typer(context_settings={"help_option_names": ["-h", "--help"]}, add_completion=True)
app_source = typer.Typer(
    context_settings={"help_option_names": ["-h", "--help"]},
    add_completion=True,
    help="Inspect and manage download source settings.",
)
app_scan = typer.Typer(
    context_settings={"help_option_names": ["-h", "--help"]},
    add_completion=True,
    help="Scan local music directories and seed the ISRC duplicate index.",
)
app_dl_fav = typer.Typer(
    context_settings={"help_option_names": ["-h", "--help"]},
    add_completion=True,
    help="Download from a favorites collection.",
)

app.add_typer(app_dl_fav, name="dl_fav")
app.add_typer(app_source, name="source")
app.add_typer(app_scan, name="scan")

from tidal_dl.cli_scan import register_scan_commands
from tidal_dl.cli_sync import register_sync_command

register_sync_command(app)
register_scan_commands(app_scan)

TrackOrVideo = Track | Video
CollectionMedia = Album | Playlist | Mix | Artist


class FavoriteMedia(Protocol):
    share_url: str
    user_date_added: datetime | None


def _ctx_tidal(ctx: typer.Context) -> Tidal:
    tidal = ctx.obj.get(CTX_TIDAL) if isinstance(ctx.obj, dict) else None
    if not isinstance(tidal, Tidal):
        raise TypeError("TIDAL context is not initialized")
    return tidal


def _ctx_settings(ctx: typer.Context) -> Settings:
    return _ctx_tidal(ctx).settings


def version_callback(value: bool):
    """Callback to print version and exit if version flag is set."""
    if value:
        print(f"{__version__}")

        raise typer.Exit()


@app.callback()
def callback_app(
    ctx: typer.Context,
    version: Annotated[bool | None, typer.Option("--version", "-v", callback=version_callback, is_eager=True)] = None,
):
    """App callback to initialize context and handle version option."""
    from tidal_dl.helper.redact import install_redacting_logging

    install_redacting_logging()
    ctx.obj = {"tidal": None}


def _handle_track_or_video(
    dl: Download,
    ctx: typer.Context,
    media: TrackOrVideo,
    file_template: str,
    idx: int,
    urls_pos_last: int,
) -> bool:
    """Handle downloading a track or video item.

    Args:
        dl (Download): The Download instance.
        ctx (typer.Context): Typer context object.
        media: The media object to download.
        file_template (str): The file template for saving the media.
        idx (int): The index of the item in the list.
        urls_pos_last (int): The last index in the URLs list.

    Returns:
        bool: False when the track failed.
    """
    settings = _ctx_settings(ctx)
    download_delay: bool = bool(settings.data.download_delay and idx < urls_pos_last)

    outcome, _path = dl.item(
        media=media,
        file_template=file_template,
        download_delay=download_delay,
        quality_audio=settings.data.quality_audio,
        quality_video=settings.data.quality_video,
    )
    return outcome != DownloadOutcome.FAILED


def _handle_album_playlist_mix_artist(
    ctx: typer.Context,
    dl: Download,
    handling_app: HandlingApp,
    media_type: MediaType,
    media: CollectionMedia,
    item_id: str,
    file_template: str,
) -> bool:
    """Handle downloading albums, playlists, mixes, or artist collections.

    Args:
        ctx (typer.Context): Typer context object.
        dl (Download): The Download instance.
        handling_app (HandlingApp): The HandlingApp instance.
        media_type (MediaType): The type of media (album, playlist, mix, or artist).
        media: The media object to download.
        item_id (str): The ID of the media item.
        file_template (str): The file template for saving the media.

    Returns:
        bool: False if aborted, True otherwise.
    """
    item_ids: list[str] = []
    settings = _ctx_settings(ctx)

    if media_type == MediaType.ARTIST:
        media_type = MediaType.ALBUM
        artist_media = cast(Artist, media)
        item_ids.extend(str(album_id) for album_id in all_artist_album_ids(artist_media) if album_id is not None)
    else:
        item_ids.append(item_id)

    any_failed = False
    for _item_id in item_ids:
        if handling_app.event_abort.is_set():
            return False

        if (
            dl.items(
                media_id=_item_id,
                media_type=media_type,
                file_template=file_template,
                video_download=settings.data.video_download,
                download_delay=settings.data.download_delay,
                quality_audio=settings.data.quality_audio,
                quality_video=settings.data.quality_video,
            )
            is False
        ):
            any_failed = True

    return not any_failed


def _process_url(
    dl: Download,
    ctx: typer.Context,
    handling_app: HandlingApp,
    url: str,
    idx: int,
    urls_pos_last: int,
) -> bool:
    """Process a single URL or ID for download.

    Args:
        dl (Download): The Download instance.
        ctx (typer.Context): Typer context object.
        handling_app (HandlingApp): The HandlingApp instance.
        url (str): The URL or identifier to process.
        idx (int): The index of the url in the list.
        urls_pos_last (int): The last index in the URLs list.

    Returns:
        bool: False if aborted, True otherwise.
    """
    settings = _ctx_settings(ctx)

    if handling_app.event_abort.is_set():
        return False

    if "http" not in url:
        print(f"It seems like you have supplied an invalid URL: {url}")
        return False

    url_clean: str = url_ending_clean(url)

    media_type = get_tidal_media_type(url_clean)
    if not isinstance(media_type, MediaType):
        print(f"Could not determine media type for: {url_clean}")
        return False

    url_clean_id = get_tidal_media_id(url_clean)
    file_template = get_format_template(media_type, settings)
    if not isinstance(file_template, str):
        print(f"Could not determine file template for: {url_clean}")
        return False
    tidal = _ctx_tidal(ctx)
    prefer_hifi = tidal.active_source == DownloadSource.HIFI_API and tidal.hifi_client is not None

    try:
        media = instantiate_media(
            session=tidal.session,
            media_type=media_type,
            id_media=url_clean_id,
            hifi_client=tidal.hifi_client,
            prefer_hifi=prefer_hifi,
            oauth_fallback=bool(settings.data.download_source_fallback),
        )
    except (ObjectNotFound, TidalAPIError, MediaUnknown, requests.RequestException, AttributeError, KeyError, TypeError, ValueError, OSError):
        print(f"Media not found (ID: {url_clean_id}). Maybe it is not available anymore.")
        return False

    if media_type in [MediaType.TRACK, MediaType.VIDEO]:
        return _handle_track_or_video(dl, ctx, cast(TrackOrVideo, media), file_template, idx, urls_pos_last)
    elif media_type in [MediaType.ALBUM, MediaType.PLAYLIST, MediaType.MIX, MediaType.ARTIST]:
        return _handle_album_playlist_mix_artist(
            ctx,
            dl,
            handling_app,
            media_type,
            cast(CollectionMedia, media),
            url_clean_id,
            file_template,
        )


def _download(
    ctx: typer.Context,
    urls: list[str],
    try_login: bool = True,
    debug: bool = False,
    output_path: Path | None = None,
) -> bool:
    """Invokes download function and tracks progress.

    Args:
        ctx (typer.Context): The typer context object.
        urls (list[str]): The list of URLs to download.
        try_login (bool, optional): If true, attempts to login to TIDAL. Defaults to True.
        debug (bool, optional): If true, enables debug output with full tracebacks. Defaults to False.
        output_path (Path | None, optional): Override download destination. Defaults to None.

    Returns:
        bool: True if ran successfully.
    """
    if try_login and not _resolve_session(ctx):
        return False

    settings = _ctx_settings(ctx)
    tidal = _ctx_tidal(ctx)
    handling_app: HandlingApp = HandlingApp()

    # One-off output path override — does not mutate persisted settings.
    path_base: str = str(output_path) if output_path else settings.data.download_base_path

    progress: Progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        SpinnerColumn(),
        BarColumn(),
        TaskProgressColumn(),
        refresh_per_second=20,
        auto_refresh=True,
        expand=True,
        transient=False,
    )

    progress_overall = Progress(
        TextColumn("[progress.description]{task.description}"),
        SpinnerColumn(),
        BarColumn(),
        TaskProgressColumn(),
        refresh_per_second=20,
        auto_refresh=True,
        expand=True,
        transient=False,
    )

    fn_logger = _progress_logger(progress.print, debug=debug)

    dl = Download(
        tidal_obj=tidal,
        skip_existing=settings.data.skip_existing,
        path_base=path_base,
        fn_logger=fn_logger,
        progress=progress,
        progress_overall=progress_overall,
        event_abort=handling_app.event_abort,
        event_run=handling_app.event_run,
    )

    progress_table = Table.grid()
    progress_table.add_row(progress)
    progress_table.add_row(progress_overall)
    progress_group = Group(progress_table)

    urls_pos_last = len(urls) - 1

    with Live(progress_group, refresh_per_second=20, vertical_overflow="visible"):
        try:
            for idx, item in enumerate(urls):
                if _process_url(dl, ctx, handling_app, item, idx, urls_pos_last) is False:
                    return False
        except QualityMismatchError as exc:
            print(str(exc))
            return False
        finally:
            progress.refresh()
            progress.stop()

    return True


@app.command(name="cfg")
def settings_management(
    names: Annotated[list[str] | None, typer.Argument()] = None,
    editor: Annotated[
        bool, typer.Option("--editor", "-e", help="Open the settings file in your default editor.")
    ] = False,
    reset: Annotated[
        bool,
        typer.Option(
            "--reset",
            help="Reset all settings to defaults (current file is backed up as settings.json.bak).",
        ),
    ] = False,
) -> None:
    """Print or set an option, or open the settings file in an editor.

    Args:
        names (list[str] | None, optional): None (list all options), one (list the value only for this option) or two arguments (set the value for the option). Defaults to None.
        editor (bool, optional): If set, your default system editor will be opened. Defaults to False.
        reset (bool, optional): Reset settings to defaults. Defaults to False.
    """
    console = Console()

    if reset:
        config_path = Path(path_file_settings())

        if config_path.is_file():
            bak_path = config_path.with_suffix(".json.bak")
            _ = config_path.rename(bak_path)
            console.print(f"[yellow]Existing config backed up to:[/yellow] {bak_path}")

        from tidal_dl.config import reset_singletons

        reset_singletons()

        fresh = Settings()
        fresh.save()
        console.print(f"[green]Settings reset to defaults:[/green] {fresh.file_path}")
        return

    if editor:
        config_path = Path(path_file_settings())

        if not config_path.is_file():
            _ = config_path.write_text('{"version": "1.0.0"}')

        _ = typer.launch(str(config_path))
    else:
        settings = Settings()
        d_settings = settings.data.to_dict()

        if names:
            if names[0] not in d_settings:
                print(f'Option "{names[0]}" is not valid!')
            elif len(names) == 1:
                print(f'{names[0]}: "{d_settings[names[0]]}"')
            elif len(names) > 1:
                settings.set_option(names[0], names[1])
                settings.save()
        else:
            table = Table(title=f"Config: {path_file_settings()}")
            table.add_column("Key", style="cyan", no_wrap=True)
            table.add_column("Value", style="magenta")
            table.add_column("Description", style="green")

            for key, value in sorted(d_settings.items()):
                table.add_row(key, str(value), SETTINGS_HELP.get(key, ""))

            console.print(table)


def _resolve_session(ctx: typer.Context) -> bool:
    """Resolve the configured download source.

    Used internally by commands that need a TIDAL session but don't require
    explicit OAuth login. Sets up ctx.obj[CTX_TIDAL].

    Args:
        ctx (typer.Context): Typer context object.

    Returns:
        bool: True if a download source was resolved.
    """
    settings = Settings()
    tidal = Tidal(settings)

    result = tidal.resolve_source(fn_print=print, allow_interactive_login=False)
    ctx.obj[CTX_TIDAL] = tidal
    if not result:
        print("Not logged in. Run 'music-dl login' to connect this device.")

    return result


@app.command(name="login")
def login(ctx: typer.Context) -> bool:
    """Login to TIDAL via interactive OAuth.

    Args:
        ctx (typer.Context): Typer context object.

    Returns:
        bool: True if login was successful, False otherwise.
    """
    settings = Settings()
    tidal = Tidal(settings)

    # Always do interactive OAuth when user explicitly runs 'login'
    result = tidal.login(fn_print=print)

    # Also set up Hi-Fi API if available (for download source)
    if result:
        hifi_instances = tidal._configured_hifi_instances() or None
        tidal.hifi_client = HiFiApiClient(instances=hifi_instances)
        health = tidal.hifi_client.health_check()
        if health:
            tidal.active_source = DownloadSource.HIFI_API
            print(f"Hi-Fi API also available via {health}")
        else:
            tidal.active_source = DownloadSource.OAUTH

    ctx.obj[CTX_TIDAL] = tidal

    # Typer discards command return values — exit non-zero so failed
    # logins are visible to callers and scripts.
    if not result:
        raise typer.Exit(code=1)

    return result


@app_source.callback(invoke_without_command=True)
def source_callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is not None:
        return
    source_show()


@app_source.command(name="show")
def source_show() -> None:
    settings = Settings()
    preferred = DownloadSource(settings.data.download_source).value
    fallback = bool(settings.data.download_source_fallback)
    instances = [x.strip() for x in (settings.data.hifi_api_instances or "").split(",") if x.strip()]
    print(f"preferred_source: {preferred}")
    print(f"fallback_enabled: {fallback}")
    print(f"hifi_instances_count: {len(instances)} (0 means auto-discover)")


@app_source.command(name="set")
def source_set(source: DownloadSource) -> None:
    settings = Settings()
    settings.data.download_source = source
    settings.save()
    print(f"Preferred source set to: {source.value}")


@app_source.command(name="instances")
def source_instances() -> None:
    settings = Settings()
    configured = [x.strip().rstrip("/") for x in (settings.data.hifi_api_instances or "").split(",") if x.strip()]
    if not configured:
        tidal = Tidal(settings)
        tidal.hifi_client = tidal.hifi_client or HiFiApiClient()
        configured = tidal.hifi_client.instances

    for url in configured:
        status = "down"
        try:
            r = requests.get(url + "/", timeout=8)
            r.raise_for_status()
            status = "up"
        except requests.RequestException:
            status = "down"
        print(f"{url} [{status}]")


@app_source.command(name="add")
def source_add(url: str) -> None:
    settings = Settings()
    current = [x.strip().rstrip("/") for x in (settings.data.hifi_api_instances or "").split(",") if x.strip()]
    normalized = url.strip().rstrip("/")
    if normalized and normalized not in current:
        current.append(normalized)
        settings.data.hifi_api_instances = ",".join(current)
        settings.save()
    print(f"Configured instances: {settings.data.hifi_api_instances}")


@app_source.command(name="remove")
def source_remove(url: str) -> None:
    settings = Settings()
    current = [x.strip().rstrip("/") for x in (settings.data.hifi_api_instances or "").split(",") if x.strip()]
    normalized = url.strip().rstrip("/")
    current = [x for x in current if x != normalized]
    settings.data.hifi_api_instances = ",".join(current)
    settings.save()
    print(f"Configured instances: {settings.data.hifi_api_instances}")


@app.command(name="logout")
def logout() -> bool:
    """Logout from TIDAL.

    Returns:
        bool: True if logout was successful, False otherwise.
    """
    settings = Settings()
    tidal = Tidal(settings)
    result = tidal.logout()

    if result:
        print("You have been successfully logged out.")

    # Typer discards command return values — exit non-zero on failure.
    if not result:
        raise typer.Exit(code=1)

    return result


@app.command(name="dl")
def download(
    ctx: typer.Context,
    urls: Annotated[list[str] | None, typer.Argument()] = None,
    file_urls: Annotated[
        Path | None,
        typer.Option(
            "--list",
            "-l",
            exists=True,
            file_okay=True,
            dir_okay=False,
            writable=False,
            readable=True,
            resolve_path=True,
            help="File with URLs to download. One URL per line.",
        ),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            help="Override the download destination for this run only (does not change saved config).",
        ),
    ] = None,
    debug: Annotated[
        bool,
        typer.Option(
            "--debug",
            "-d",
            help="Enable debug mode with full error tracebacks.",
        ),
    ] = False,
) -> bool:
    """Download media from provided URLs or a file containing URLs.

    Args:
        ctx (typer.Context): Typer context object.
        urls (list[str] | None, optional): List of URLs to download. Defaults to None.
        file_urls (Path | None, optional): Path to file containing URLs. Defaults to None.
        output (Path | None, optional): One-off output directory override. Defaults to None.
        debug (bool, optional): Enable debug mode with full error tracebacks. Defaults to False.

    Returns:
        bool: True if download was successful, False otherwise.
    """
    if not urls:
        # Read the text file provided. Skip blank lines so an empty URL
        # cannot abort the remaining downloads with exit code 1.
        if file_urls:
            text: str = file_urls.read_text()
            urls = [line.strip() for line in text.splitlines() if line.strip()]
        else:
            print("Provide either URLs or a file containing URLs (one per line).")

            raise typer.Abort()
        if not urls:
            print("The URL file contains no URLs.")

            raise typer.Abort()

    result = _download(ctx, urls, debug=debug, output_path=output)
    if not result:
        raise typer.Exit(code=1)
    return result


@app_dl_fav.command(
    name="tracks",
    help="Download your favorite track collection.",
)
def download_fav_tracks(
    ctx: typer.Context,
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            "-s",
            help="Download only tracks added to favorites after this timestamp (UTC). Format: YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS or Unix timestamp.",
        ),
    ] = None,
) -> bool:
    """Download your favorite track collection.

    Args:
        ctx (typer.Context): Typer context object.
        since (str | None, optional): Timestamp filter (UTC) for incremental downloads. Defaults to None.

    Returns:
        bool: Download result.
    """
    # Method name
    func_name_favorites: str = FAVORITES["fav_tracks"]["function_name"]

    # Parse timestamp if provided
    since_datetime: datetime | None = None
    if since:
        since_datetime = parse_timestamp(since)

    return _download_fav_factory(ctx, func_name_favorites, since_datetime)


@app_dl_fav.command(
    name="artists",
    help="Download your favorite artist collection.",
)
def download_fav_artists(
    ctx: typer.Context,
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            "-s",
            help="Download only artists added to favorites after this timestamp (UTC). Format: YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS or Unix timestamp.",
        ),
    ] = None,
) -> bool:
    """Download your favorite artist collection.

    Args:
        ctx (typer.Context): Typer context object.
        since (str | None, optional): Timestamp filter (UTC) for incremental downloads. Defaults to None.

    Returns:
        bool: Download result.
    """
    # Method name
    func_name_favorites: str = FAVORITES["fav_artists"]["function_name"]

    # Parse timestamp if provided
    since_datetime: datetime | None = None
    if since:
        since_datetime = parse_timestamp(since)

    return _download_fav_factory(ctx, func_name_favorites, since_datetime)


@app_dl_fav.command(
    name="albums",
    help="Download your favorite album collection.",
)
def download_fav_albums(
    ctx: typer.Context,
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            "-s",
            help="Download only albums added to favorites after this timestamp (UTC). Format: YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS or Unix timestamp.",
        ),
    ] = None,
) -> bool:
    """Download your favorite album collection.

    Args:
        ctx (typer.Context): Typer context object.
        since (str | None, optional): Timestamp filter (UTC) for incremental downloads. Defaults to None.

    Returns:
        bool: Download result.
    """
    # Method name
    func_name_favorites: str = FAVORITES["fav_albums"]["function_name"]

    # Parse timestamp if provided
    since_datetime: datetime | None = None
    if since:
        since_datetime = parse_timestamp(since)

    return _download_fav_factory(ctx, func_name_favorites, since_datetime)


@app_dl_fav.command(
    name="videos",
    help="Download your favorite video collection.",
)
def download_fav_videos(
    ctx: typer.Context,
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            "-s",
            help="Download only videos added to favorites after this timestamp (UTC). Format: YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS or Unix timestamp.",
        ),
    ] = None,
) -> bool:
    """Download your favorite video collection.

    Args:
        ctx (typer.Context): Typer context object.
        since (str | None, optional): Timestamp filter (UTC) for incremental downloads. Defaults to None.

    Returns:
        bool: Download result.
    """
    # Method name
    func_name_favorites: str = FAVORITES["fav_videos"]["function_name"]

    # Parse timestamp if provided
    since_datetime: datetime | None = None
    if since:
        since_datetime = parse_timestamp(since)

    return _download_fav_factory(ctx, func_name_favorites, since_datetime)


def _download_fav_factory(ctx: typer.Context, func_name_favorites: str, since: datetime | None = None) -> bool:
    """Factory which helps to download items from the favorites collections.

    Args:
        ctx (typer.Context): Typer context object.
        func_name_favorites (str): Method name to call from `tidalapi` favorites object.
        since (datetime | None, optional): Only include items added after this timestamp. Defaults to None.

    Returns:
        bool: Download result.
    """
    if not _resolve_session(ctx):
        # _resolve_session already printed the "not logged in" hint.
        raise typer.Exit(code=1)
    tidal = _ctx_tidal(ctx)
    user = cast(Any, tidal.session.user)
    func_favorites = cast(Callable[[], list[FavoriteMedia]], getattr(user.favorites, func_name_favorites))

    all_media = list(func_favorites())

    if since is not None:
        console: Console = Console()
        console.print(f"[cyan]Filtering favorites added since: {since.strftime('%Y-%m-%d %H:%M:%S')}[/cyan]")

        filtered_media: list[FavoriteMedia] = []
        for media in all_media:
            if media.user_date_added is not None:
                if media.user_date_added >= since:
                    filtered_media.append(media)
            else:
                # If no timestamp available, include the item (conservative approach)
                filtered_media.append(media)

        console.print(f"[cyan]Found {len(all_media)} total favorites, {len(filtered_media)} match filter[/cyan]")
        media_urls = [media.share_url for media in filtered_media]
    else:
        media_urls = [media.share_url for media in all_media]

    result = _download(ctx, media_urls, try_login=False)
    if not result:
        raise typer.Exit(code=1)
    return result


@app.command(name="import")
def import_playlist(
    ctx: typer.Context,
    file_path: Annotated[
        Path,
        typer.Argument(
            exists=True,
            file_okay=True,
            dir_okay=False,
            readable=True,
            resolve_path=True,
            help="Path to the import file (CSV/TSV with title+artist[+isrc] columns, or plain text 'Artist - Title' lines).",
        ),
    ],
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            help="Override the download destination for this run only.",
        ),
    ] = None,
    debug: Annotated[
        bool,
        typer.Option("--debug", "-d", help="Enable debug mode with full error tracebacks."),
    ] = False,
) -> None:
    """Import a playlist from any platform and download matched tracks from TIDAL.

    Accepts a CSV/TSV file (with 'title', 'artist', and optional 'isrc' columns)
    or a plain-text file with one 'Artist - Title' entry per line.
    Each entry is matched to a TIDAL track via ISRC (exact) or title/artist
    search (fallback), then downloaded using the configured track format.

    Args:
        ctx (typer.Context): Typer context object.
        file_path (Path): Path to the import file.
        output (Path | None, optional): One-off output directory override.
        debug (bool, optional): Enable debug mode.
    """
    _ = _resolve_session(ctx)

    settings = _ctx_settings(ctx)
    tidal = _ctx_tidal(ctx)
    handling_app: HandlingApp = HandlingApp()
    path_base: str = str(output) if output else settings.data.download_base_path

    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        SpinnerColumn(),
        BarColumn(),
        TaskProgressColumn(),
        refresh_per_second=20,
        auto_refresh=True,
        expand=True,
        transient=False,
    )
    progress_overall = Progress(
        TextColumn("[progress.description]{task.description}"),
        SpinnerColumn(),
        BarColumn(),
        TaskProgressColumn(),
        refresh_per_second=20,
        auto_refresh=True,
        expand=True,
        transient=False,
    )

    fn_logger = _progress_logger(progress.print, debug=debug)

    dl = Download(
        tidal_obj=tidal,
        skip_existing=settings.data.skip_existing,
        path_base=path_base,
        fn_logger=fn_logger,
        progress=progress,
        progress_overall=progress_overall,
        event_abort=handling_app.event_abort,
        event_run=handling_app.event_run,
    )

    importer = PlaylistImporter(session=tidal.session)

    progress_table = Table.grid()
    progress_table.add_row(progress)
    progress_table.add_row(progress_overall)

    with Live(progress_table, refresh_per_second=20, vertical_overflow="visible"):
        try:
            importer.import_and_download(
                path=file_path,
                dl=dl,
                file_template=settings.data.format_track,
            )
        finally:
            progress.refresh()
            progress.stop()


def handle_sigint_term(signum: int, frame: FrameType | None) -> None:
    """Set app abort event, so threads can check it and shutdown.

    Args:
        signum: Signal number.
        frame: Current stack frame.
    """
    handling_app: HandlingApp = HandlingApp()

    handling_app.event_abort.set()


@app.command(name="isrc-tag")
def isrc_tag(
    ctx: typer.Context,
    directory: Annotated[
        str,
        typer.Argument(
            help="Directory to scan for audio files missing ISRC tags.",
        ),
    ],
    limit: Annotated[
        int,
        typer.Option(
            "--limit",
            "-n",
            help="Stop after tagging this many files (0 = no limit).",
        ),
    ] = 0,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Show what would be tagged without writing.",
        ),
    ] = False,
    rescan: Annotated[
        bool,
        typer.Option(
            "--rescan",
            help="Force a full rescan, ignoring the library DB cache.",
        ),
    ] = False,
) -> None:
    """Look up and write missing ISRC tags via Tidal search.

    Phase 1 (scan): Walks the directory and records every audio file in a
    local SQLite DB. Files already in the DB are skipped — only new files
    are opened and read. This makes repeat runs cheap.

    Phase 2 (tag): Pulls 'needs_isrc' entries from the DB, searches Tidal,
    and writes the ISRC back to the file.
    """
    import os as _os
    import time as _time

    import mutagen as _mutagen
    import mutagen.flac
    import mutagen.mp3
    import mutagen.mp4
    import mutagen.oggvorbis
    from mutagen.id3 import TSRC

    from tidal_dl.helper.library_db import LibraryDB, canonical_library_path
    from tidal_dl.helper.library_scanner import (
        SCAN_EXTENSIONS,
        _extract_isrc,
        drop_skipped_scan_paths,
        is_skipped_scan_dir,
        path_has_skipped_scan_dir,
    )

    dir_path = Path(directory).expanduser().resolve()
    console = Console()

    if not dir_path.is_dir():
        console.print(f"[red]'{dir_path}' is not a directory or is not accessible.[/red]")
        raise typer.Exit(code=1)

    _db_path = _pathlib.Path(path_config_base()) / "library.db"
    db = LibraryDB(_db_path)
    db.open()

    known_paths = set() if rescan else {canonical_library_path(path) for path in db.known_paths()}
    console.print(f"[cyan]Scanning {dir_path} (skipping {len(known_paths)} known files)...[/cyan]")

    new_files = 0
    skipped_known = 0
    pending: list[tuple[str, dict]] = []

    def flush_pending() -> None:
        if not pending:
            return
        with db.write_transaction():
            for path_str, fields in pending:
                db.record(
                    path_str,
                    metadata_complete=False,
                    preserve_metadata=True,
                    **fields,
                )
        pending.clear()

    # In dry-run nothing may be written, so scan results stay in memory.
    dry_pending: list[tuple[str, dict]] = []

    def queue_record(path_str: str, **fields) -> None:
        if dry_run:
            dry_pending.append((path_str, fields))
            return
        pending.append((path_str, fields))
        if len(pending) >= 100:
            flush_pending()

    for walk_root, dirs, walk_files in _os.walk(str(dir_path)):
        dirs[:] = [name for name in dirs if not is_skipped_scan_dir(name)]
        for fname in walk_files:
            file_path = Path(walk_root) / fname
            if path_has_skipped_scan_dir(file_path):
                continue
            if file_path.suffix.lower() not in SCAN_EXTENSIONS:
                continue

            listed = str(file_path)
            path_key = canonical_library_path(listed)

            if path_key in known_paths:
                skipped_known += 1
                continue

            new_files += 1

            isrc = _extract_isrc(file_path)
            if isrc:
                queue_record(listed, status="has_isrc", isrc=isrc)
                continue

            # Read artist + title from the walk path, not its NFC key.
            try:
                audio = _mutagen.File(file_path, easy=True)
            except (OSError, _mutagen.MutagenError, KeyError, TypeError, ValueError):
                queue_record(listed, status="error")
                continue

            if audio is None or audio.tags is None:
                queue_record(listed, status="no_tags")
                continue

            artist_list = audio.tags.get("artist") or audio.tags.get("albumartist")
            title_list = audio.tags.get("title")

            if not artist_list or not title_list:
                queue_record(listed, status="no_tags")
                continue

            artist = str(artist_list[0]) if isinstance(artist_list, list) else str(artist_list)
            title = str(title_list[0]) if isinstance(title_list, list) else str(title_list)

            if artist.strip() and title.strip():
                queue_record(
                    listed,
                    status="needs_isrc",
                    artist=artist.strip(),
                    title=title.strip(),
                )
            else:
                queue_record(listed, status="no_tags")

    flush_pending()
    if not dry_run:
        dropped = drop_skipped_scan_paths(db)
        if dropped:
            console.print(f"[dim]Dropped {dropped} rows under skipped directories[/dim]")

    counts = db.count_by_status()
    console.print(
        f"[cyan]Scan done. {new_files} new files, {skipped_known} cached.[/cyan]\n"
        f"[dim]DB totals: {counts}[/dim]"
    )

    candidates = db.untagged(limit=limit)
    if dry_run:
        # Dry-run scan results were never written — fold the in-memory
        # needs_isrc entries in so they are previewed too.
        seen = {path for path, _artist, _title in candidates}
        for path_str, fields in dry_pending:
            if fields.get("status") != "needs_isrc" or path_str in seen:
                continue
            seen.add(path_str)
            candidates.append((path_str, fields.get("artist") or "", fields.get("title") or ""))
        if limit > 0:
            candidates = candidates[:limit]

    if not candidates:
        console.print("[green]No files need tagging.[/green]")
        db.close()
        raise typer.Exit()

    console.print(f"[cyan]Tagging {len(candidates)} files via Tidal search...[/cyan]")

    if not _resolve_session(ctx):
        db.close()
        raise typer.Exit(code=1)

    tidal = _ctx_tidal(ctx)

    if tidal.session.user is None:
        console.print("[red]ISRC tagging requires OAuth login. Run [bold]music-dl login[/bold] first.[/red]")
        db.close()
        raise typer.Exit(code=1)

    tagged = 0
    not_found = 0
    errors = 0

    def _write_isrc(path: Path, isrc: str) -> bool:
        """Write ISRC tag to an audio file using the correct format."""
        try:
            audio = _mutagen.File(str(path), easy=False)
            if audio is None:
                return False

            if isinstance(audio, mutagen.flac.FLAC):
                if audio.tags is None:
                    audio.add_tags()
                audio.tags["ISRC"] = isrc
            elif isinstance(audio, mutagen.mp3.MP3):
                if audio.tags is None:
                    audio.add_tags()
                audio.tags.add(TSRC(encoding=3, text=isrc))
            elif isinstance(audio, mutagen.mp4.MP4):
                if audio.tags is None:
                    audio.add_tags()
                audio.tags["isrc"] = isrc
            elif isinstance(audio, mutagen.oggvorbis.OggVorbis):
                if audio.tags is None:
                    audio.add_tags()
                audio.tags["ISRC"] = isrc
            else:
                return False

            audio.save()
            return True
        except (OSError, mutagen.MutagenError, KeyError, TypeError, ValueError):
            return False

    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        SpinnerColumn(),
        BarColumn(),
        TaskProgressColumn(),
        TextColumn("[dim]{task.fields[status]}[/dim]"),
        refresh_per_second=5,
    )

    with progress:
        task_id = progress.add_task("Tagging ISRCs", total=len(candidates), status="")

        for path_str, artist, title in candidates:
            progress.update(task_id, status=f"{artist} - {title}"[:60])
            file_path = Path(path_str)

            try:
                results = tidal.session.search(f"{artist} {title}", models=[Track], limit=5)
                tracks = results.get("tracks", []) or results.get("top_hit", [])
                if not tracks:
                    if not dry_run:
                        with db.write_transaction():
                            db.record(path_str, status="not_found", artist=artist, title=title)
                    not_found += 1
                    progress.advance(task_id)
                    continue

                # Find best match — exact artist+title match preferred
                matched_isrc = None
                for track in tracks:
                    track_title = (track.name or "").strip().lower()
                    track_artist = (track.artist.name or "").strip().lower() if track.artist else ""
                    if track_title == title.lower() and track_artist == artist.lower():
                        matched_isrc = track.isrc
                        break

                # Fallback: use first result if no exact match
                if not matched_isrc and tracks:
                    matched_isrc = tracks[0].isrc

                if not matched_isrc:
                    if not dry_run:
                        with db.write_transaction():
                            db.record(path_str, status="not_found", artist=artist, title=title)
                    not_found += 1
                    progress.advance(task_id)
                    continue

                matched_isrc = matched_isrc.strip().upper()

                if dry_run:
                    progress.print(f"  [dim]Would tag:[/dim] {file_path.name} → {matched_isrc}")
                    tagged += 1
                else:
                    if _write_isrc(file_path, matched_isrc):
                        with db.write_transaction():
                            db.record(path_str, status="tagged", isrc=matched_isrc, artist=artist, title=title)
                            db.register_isrc_path(matched_isrc, file_path)
                        tagged += 1
                    else:
                        with db.write_transaction():
                            db.record(path_str, status="error", artist=artist, title=title)
                        errors += 1

            except (TidalAPIError, ObjectNotFound, requests.RequestException, AttributeError, KeyError, TypeError, ValueError, OSError):
                if not dry_run:
                    with db.write_transaction():
                        db.record(path_str, status="error", artist=artist, title=title)
                errors += 1

            progress.advance(task_id)
            _time.sleep(0.2)

    db.close()

    # Summary
    console.print()
    action = "Would tag" if dry_run else "Tagged"
    console.print(f"[green]{action}: {tagged}[/green]  [yellow]Not found: {not_found}[/yellow]  [red]Errors: {errors}[/red]")

    if not dry_run and tagged > 0:
        console.print(f"[dim]Library ISRC entries: {db.isrc_entry_count()}.[/dim]")


@app.command("playlist-sync")
def playlist_sync(
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Print what would be added, removed, or downloaded. No Plex writes and no Tidal downloads.",
        ),
    ] = True,
) -> None:
    """Run one playlist sync cycle. This command never writes."""
    from tidal_dl.playlist_sync.dry_run import main as dry_main

    if not dry_run:
        print("playlist-sync does not write. Re-run with --dry-run.")
        raise typer.Exit(code=2)
    raise typer.Exit(code=dry_main())


@app.command()
def gui(
    port: int = typer.Option(8765, help="Port to serve on."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Don't auto-open browser."),
    setup_bot: bool = typer.Option(
        False,
        "--setup-bot",
        help="Print a reminder that Discord bot setup is GUI-only (DJAI panel / Bot Control).",
    ),
) -> None:
    """Launch the music-dl web interface."""
    from tidal_dl.gui.bot_onboarding import (
        TokenSource,
        bot_token_source,
        print_setup_hint,
        run_setup_force,
        shared_token_path,
    )
    from tidal_dl.gui.server import run

    # --setup-bot prints a GUI-only setup reminder.
    # Never aborts server startup.
    if setup_bot:
        run_setup_force()
    else:
        # One-line non-blocking hint when the bot has not been configured
        # yet. No prompt, no pause.
        print_setup_hint()

    # Startup canary: report where the backend will resolve the bot
    # shared secret from. One visible line here confirms the plumbing
    # is wired.
    source = bot_token_source()
    if source is TokenSource.ENV:
        typer.echo("Discord bot: shared token loaded from MUSIC_DL_BOT_TOKEN env var.")
    elif source is TokenSource.FILE:
        typer.echo(f"Discord bot: shared token loaded from {shared_token_path()}.")
    # TokenSource.NONE → silent; print_setup_hint already directed the
    # user to the GUI.

    run(port=port, open_browser=not no_browser)


def main() -> None:
    """Installed entry-point wrapper.

    Applies bare-URL rewriting so that ``music-dl <URL>`` works identically
    to ``music-dl dl <URL>`` when invoked via the installed script.
    """
    # Ensure UTF-8 output on Windows to prevent Rich/Unicode crashes (cp1252).
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                cast(Any, stream).reconfigure(encoding="utf-8", errors="replace")

    signal.signal(signal.SIGINT, handle_sigint_term)
    signal.signal(signal.SIGTERM, handle_sigint_term)

    if len(sys.argv) > 1:
        first_arg = sys.argv[1]
        parsed_url = urlparse(first_arg)

        if parsed_url.scheme in ["http", "https"] and parsed_url.netloc:
            sys.argv.insert(1, "dl")

    app()


if __name__ == "__main__":
    main()

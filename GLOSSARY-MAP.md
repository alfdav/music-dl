# Glossary Map

## Contexts

- [Local Music Library](./GLOSSARY.md): identifies and presents local releases without changing the underlying audio files
- [Playlist Sync](./tidaldl-py/tidal_dl/playlist_sync/GLOSSARY.md): one-way, append-only sync of source playlists into a Plex playlist

## Relationships

- **Playlist Sync → Local Music Library**: Playlist Sync looks up a track's ISRC in the local library to find an existing file; the library's **Release** and **Grouping** terms do not apply to sync decisions.
- **Playlist Sync ↔ Local Music Library**: both answer "is this the same recording?" and keep separate match policies.

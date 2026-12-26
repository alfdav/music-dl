# Local Music Library

Terms used to describe how music-dl identifies and presents local releases without changing the underlying audio files.

## Language

**Release**:
A specific published edition of an album, such as the standard, extended, remastered, or clean edition.
_Avoid_: Album version, release group

**Local Album Group**:
Tracks currently grouped by their exact resolved album title and album root folder (folding multi-disc subfolders such as `CD 01` or `Disc 1` up to the parent album folder) before duplicate-release assessment.
_Avoid_: Album, release

**Embedded Metadata**:
Track artist, album, and title read directly from tags stored inside the audio file.
_Avoid_: File tags, raw tags

**Inferred Metadata**:
Index-only artist, album, or title derived from folder layout or filename conventions when **Embedded Metadata** is absent.
_Avoid_: Guessed tags, heuristic metadata

**Unresolved Track**:
A scanned track whose artist or album remains missing or placeholder (`Unknown Artist` or `Unknown Album`) after reading **Embedded Metadata** and **Inferred Metadata**.
_Avoid_: Broken track, untagged stub

**Duplicate Release Candidate**:
Two Local Album Groups that may represent copies or partial copies of the same Release.
_Avoid_: Duplicate cover, duplicate album

**Recording**:
A specific recorded performance of a track, identified by recording identifiers such as ISRC; ISRC is a corroborating identifier that can be reused across editions, remasters, or live recordings, while version markers like live, remix, or radio edit distinguish Recordings.
_Avoid_: Track, file

**Audio Digest**:
A read-only content fingerprint of a track's audio stream (excluding embedded tags and cover art), captured as a FLAC header `flac_md5` at scan time when non-zero or a tag-stripped `stream_blake2b` computed lazily on explicit verification, and invalidated whenever file size or modification time changes.
_Avoid_: File hash, acoustic fingerprint, audio checksum

**Edition Token**:
A canonical marker in album or path text that identifies which edition of a Release is present, such as remaster, live, deluxe, or instrumental.
_Avoid_: Edition tag, version

**Recording Title**:
A track title folded for case, punctuation, and accents while keeping version markers such as live, remix, or radio edit that identify a Recording.
_Avoid_: Base title, normalized title

**Recording Slot**:
One represented track position within a Local Album Group after physical copies are collapsed, carrying zero, one, or conflicting recording identifiers.
_Avoid_: File, duplicate track

**Grouping Assessment**:
An explainable confidence result built from corroborating evidence, source diversity, and contradictions for one Duplicate Release Candidate.
_Avoid_: AI decision, fuzzy match

**Evidence Family**:
A score category whose related signals share a contribution cap so one kind of evidence cannot inflate confidence.
_Avoid_: Evidence Source, field count

**Evidence Source**:
The provenance from which evidence was obtained, used to measure corroboration across independent origins.
_Avoid_: Evidence Family, field

**Grouping Decision**:
The automatic or user-confirmed instruction to present two Local Album Groups as one Release card or keep them separate. Groups with the same title and album artist are one Release by default, even with no song in common, unless edition markers, album folder names, bit depth, or identifiers conflict.
_Avoid_: Merge, deduplication

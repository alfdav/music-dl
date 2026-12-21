# Playlist Sync

One-way, append-only sync of source playlists into a Plex playlist. Every decision is recorded per track.

## Language

**Cycle**:
One run of the sync over the allowlisted playlists. A **Cycle** ends when every track is decided or a **Halt** stops it.

**Ledger**:
The durable record of what the sync has seen, decided and written, used to resume the next **Cycle**.

**Ledger Status**:
What the next **Cycle** retries from. One of a closed set the ledger accepts.
_Avoid_: Status (unqualified)

**Outcome**:
What the report says happened to a track in this **Cycle**. Wider than a **Ledger Status** and not written to the ledger.
_Avoid_: Status (unqualified)

**Verdict**:
The decision about one track: an **Action**, an **Outcome**, the evidence behind it, and the **Provenance** of any matching copy.

**Prior Decision**:
An earlier **Verdict** for the same recording within one playlist, used to recognize a repeat as a duplicate in the source.
_Avoid_: Previous entry, duplicate flag

**Action**:
What the **Cycle** decided to do with a track: append, skip, review, download, unobtainable, or halt.

**Provenance**:
Where a matching copy is, or came from. It decides which report buckets a **Verdict** reaches.
_Avoid_: Source

**Present**:
Already on the playlist. A track that is **Present** is never appended again.
_Avoid_: Found, matched

**Review**:
An uncertain match. A track in **Review** is never treated as **Present** and never queued.
_Avoid_: Maybe, ambiguous

**Halt**:
A latched stop of the **Cycle**, caused by an auth failure, a rate limit, or an unavailable Plex. The first reason is kept.

**Pending**:
Written to Plex but not yet indexed by it. The **Ledger Status** stays at the pre-append value until a later **Cycle** sees the track.

**Append**:
The only permitted Plex mutation. Existing playlist rows are never removed or reordered by the sync.

# Tidal OAuth playback quality by client

Verified 2026-12-31 against live Tidal OAuth playback (`playbackinfopostpaywall`).
Client IDs and secrets live in `tidal_dl/api.py`.

## Finding: quality is bound to the token's issuing client

Tidal binds playback capability to the OAuth client that issued the access
token, not to the `client_id` set on an existing session. `GET /v1/sessions`
returns a `client.name` for the token, and `GET /tracks/{id}/playbackinfopostpaywall`
returns `audioQuality` and `codec` from that binding.

| Issuing client | `GET sessions` client name | Hi-Res track (`HI_RES_LOSSLESS`) | CD-only track (`LOSSLESS`) |
| --- | --- | --- | --- |
| Default `fX2JxdmntZWK0ixT` | `Android Automotive HiRes` | `HI_RES_LOSSLESS` FLAC | `HIGH` MP4A (even when requesting `LOSSLESS`) |
| Web `4N3n6Q1x95LL5K7p` | `Android Automotive_new2` | `LOSSLESS` FLAC (capped) | `LOSSLESS` FLAC 16/44.1 |
| Fire TV `7m7Ap0JC9j1cOM3n` | n/a | 401 on playback | 401 on playback |
| Android Auto `zU4XHVVkc2tDPo4t` | n/a | 401 on playback | 401 on playback |

- Changing `session.config.client_id`/`client_secret` on an already-loaded
  session does not change the token's client or quality.
- Refreshing the same refresh token under a different client's credentials
  mints an access token bound to that client. The refresh token is unchanged,
  and the previously minted access token stays valid until expiry.
- The client credentials are not sent on `GET sessions` or playback requests;
  the access token alone determines the binding.
- The Web client cannot deliver Hi-Res; the default client cannot deliver CD
  lossless. Both qualities need both client-bound tokens.

## Implementation

`Tidal.lossless_fallback_stream` (`tidal_dl/config.py`) mints a Web-client
access token from the primary refresh token when the default client returns
lossy `HIGH` for a lossless request. `StreamMixin._get_track_stream_info`
(`tidal_dl/download/streams.py`) catches `QualityMismatchError`, retries
through that session, and re-runs `_require_exact_quality`. Hi-Res tracks
stay 24-bit through the default client; CD-only tracks get FLAC 16/44.1.

Keep the default client token as the stored login. A Web-client token alone
caps every download at CD and the Hi-Fi API source is not a dependable Hi-Res
substitute (all tracker instances were down on 2026-12-31).

## Device login request shape

`POST https://auth.tidal.com/v1/oauth2/device_authorization` requires a form
body (`data={"client_id": ..., "scope": "r_usr w_usr w_sub"}`). Query params
return 415. Poll `POST https://auth.tidal.com/v1/oauth2/token` with
`grant_type=urn:ietf:params:oauth:grant-type:device_code`. `tidalapi`'s
`get_link_login` sends query params and fails against this endpoint.

## Executable checks

- `tidaldl-py/tests/test_oauth_quality_fallback.py` — Web token minting,
  caching, and failure paths in `Tidal.lossless_fallback_stream`.
- `tidaldl-py/tests/test_phase2_resilience.py` — lossy delivery retry through
  the fallback and re-validation.
- `scripts/check_oauth_quality.py` — live contract check: Hi-Res track stays
  Hi-Res, CD-only track returns FLAC; prints JSON and exits nonzero on failure.

## Repro

Use an isolated config dir (`MUSIC_DL_CONFIG_DIR`) with a copied `token.json`
so probes do not touch the real login.

1. Build a session per client: `Session(Config())` with `client_id` and
   `client_secret` set from `api.getItem(i)` before `load_oauth_session`.
2. Call `session.request.request("GET", "sessions")` and read
   `client.name`.
3. Request `tracks/<id>/playbackinfopostpaywall` with `playbackmode=STREAM`,
   `audioquality=HI_RES_LOSSLESS`, `assetpresentation=FULL`; check
   `audioQuality`, `codec`, `bitDepth`, `sampleRate`.
4. To mint a Web-bound token: create a Web-configured `Session`, assign the
   primary `token_type`/`access_token`/`refresh_token`, call
   `token_refresh(refresh_token)`, then `load_oauth_session(...)` with the
   refreshed fields.

# Web API contract

Plan step **M7.2**. This file is the contract between the web listener (`src/chromecastplaylist/web/`, built in M7.3 to M7.10) and the web page (M7.11 onwards). `tests/test_api_contract.py` reads it: the route index, the command and event tables, the object and enum tables and the error-code tables are checked against the code, so a change on either side that is not made on the other side fails the tests. Keep the table layouts as they are (the test parses them).

Sources: `core/commands.py`, `core/events.py`, `core/messages.py`, `core/errors.py`, `core/browse.py`, `core/settings.py`, the web UI design spec (sections 5.0 and 13) and the decision log (M4.6, M5.7, M6.8.3, "Manual device addresses are sent to web clients", "Web Play now confirms before replacing").

## 1. Overview

- **Two listeners.** The media server (Chromecast-facing, token in the URL, device IP only) and the web interface (this API, user-facing) never share an app, a port or a route table. Nothing in this file is served by the media server.
- **Off by default.** The web listener runs only while `settings.web_interface_enabled` is true (desktop menu, `UpdateSettings(web_interface_enabled=true)` from the desktop, or `chromecastplaylist serve --web`). It binds `settings.web_bind:settings.web_port` (default `0.0.0.0:8765`).
- **Commands in, events out.** Every action is one core `Command` (`core/commands.py`). The page gets a full snapshot on WebSocket connect, then events (`core/events.py`). REST routes and WebSocket frames are two ways to send the same commands; both decode with the same codec (`core/messages.py`) and so apply the same validation.
- **Asynchronous results.** A command route answers `202` once the command is valid and handed to the core. What the core does with it shows up as events on the WebSocket; a core failure is an `error` event with a stable code. Only the web layer's own checks (auth, body shape, allow-lists, browse) fail the HTTP request itself.
- **Plain HTTP on the LAN.** The page and API are served over `http://` on the LAN; the session cookie therefore has no `Secure` flag (see 3).

## 2. Versioning

- One number, `PROTOCOL_VERSION` in `core/messages.py`, currently **1**. Every WebSocket frame (both ways) and every JSON body that is a message (`GET /api/state`) carries it as `"v": 1`.
- REST request bodies carry no `v`: the page is served by the same listener as the API, so they always match. The routes have no version prefix (`/api/...`).
- **Additive changes keep the version**: a new route, a new optional field (with a default), a new command or event type, a new enum value in a field the page only displays, a new error code. Peers ignore unknown keys; the page ignores unknown event types and shows `GENERIC_TEXT` ("Something went wrong.") for an unknown error code.
- **Breaking changes bump the version**: a removed or renamed field, a changed type or meaning, a removed route or message type. A WebSocket frame with another `v` gets a `reply` with the code `protocol_version` (its text tells the user to reload the page); the page reloads itself.

## 3. Authentication and request safety

| Rule | Detail | Step |
|---|---|---|
| PIN | 4 to 12 ASCII digits (`core/settings.py` `check_pin`, `web_pin_invalid`). Generated (6 digits) when the web interface is turned on without one (an empty PIN while it is on makes a new one), shown in the desktop app, can be regenerated there. Never sent by the API (not in the snapshot, `GET /api/settings` or any log). | M7.4.1 |
| Login | `POST /api/login` with `{"pin": "..."}`. Success: `200` with `{"csrf_token": "..."}` and `Set-Cookie: cp_session=<signed value>; HttpOnly; SameSite=Strict; Path=/; Max-Age=2592000` (30 days). The PIN is compared in constant time. | M7.4.1, M7.4.2 |
| Throttling | Failed logins are counted per client address with backoff (M7.4: 3 free failures, then a wait of 1 s doubling per failure up to 300 s; an address with no failure for 1 hour starts again from zero). While throttled: `429`, code `login_throttled`, `Retry-After` header and `error.retry_after_s` (whole seconds). A correct PIN sent while throttled is refused too. | M7.4.2 |
| Session | Every route under `/api/` except `POST /api/login` needs a valid session cookie. No cookie or an unknown one: `401 not_signed_in`. A cookie that was valid but has ended: `401 session_expired`. Sessions end on logout, on a new PIN, when the web interface is turned off, and when the listener restarts (the signing key lives in memory). | M7.4.1 |
| CSRF | Every request with a method other than `GET` (except `POST /api/login`) must send the header `X-CSRF-Token` with the token of its session (from login or `GET /api/session`); else `403 csrf_invalid`. | M7.4.3 |
| Origin / Host | An `/api/` request that carries `Origin` must name the same scheme, host and port as `Host`; else `403 origin_rejected`. The WebSocket upgrade and every non-`GET` request (login included) need a matching `Origin` (browsers always send it there). | M7.4.3 |
| Static files | `GET /` and `GET /static/...` need no session (the login page must load). They hold no user data. | M7.3.3 |

The session cookie is the only credential. The page never stores the PIN, the session or the CSRF token in `localStorage`; it gets the CSRF token again from `GET /api/session` after a reload.

Headers on every response: `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`. HTML: `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`. API responses: `Cache-Control: no-store`, with one exception: a `200` from the seek-preview sheet route `GET /api/thumbnails/{key}/{n}.jpg` carries `Cache-Control: private, max-age=86400, immutable` and `ETag: "<key>-<n>"` (the key names the content, so a cached sheet is never wrong; M8.2, 7.9). No CORS headers anywhere on this listener (no `Access-Control-Allow-Origin`).

## 4. Request and response format

- JSON in UTF-8. A request with a body must send `Content-Type: application/json` (else `415`, code `invalid_data`); the subtitle upload is `multipart/form-data`. JSON bodies are at most 1 MiB (`413 request_too_large`).
- **Command routes**: the body holds the command's fields (the `Fields` column of 6), without `v` or `type`. A path parameter fills the field of the same name; a body key that a path parameter already sets is refused (`400 invalid_data`). Missing fields take their defaults (the `?` mark in 6). Values follow the codec rules of `core/messages.py`: `true`/`false` are never numbers, numbers are finite, `null` only where the type says `| null`, enums take their listed values. Unknown keys are ignored.
- **Command route success**: `202` with `{"ok": true}`.
- **Error response** (every `4xx`/`5xx` from `/api/`):

```json
{"error": {"code": "invalid_data", "message": "The app received data it cannot read.", "field": "position"}}
```

| Key | Type | Meaning |
|---|---|---|
| `code` | `string` | stable code: section 9 (core) or 10 (web layer) |
| `message` | `string` | `errors.user_text(code)`, the sentence to show; never raw exception text, a path or an address |
| `field` | `string \| null` | the request field the error is about (body key, path or query parameter), when known |
| `retry_after_s` | `integer` | only with `login_throttled` |

HTTP status per code: `400` `invalid_data`, `protocol_version`, `playlist_name_invalid`, `browse_path_invalid`, `browse_not_loadable`, `manual_host_invalid` and the settings check codes (`config_invalid` and its subclasses, `language_invalid`); `401` `not_signed_in`, `session_expired`, `pin_wrong`; `403` `csrf_invalid`, `origin_rejected`, `setting_not_allowed`, `command_not_allowed`, `browse_unreadable`; `404` `route_not_found`, `browse_not_found`, `playlist_not_found`, `playlist_item_not_found`, `thumbnail_not_found`, `webstream_image_not_found`; `405` `method_not_allowed`; `413` `request_too_large`, `subtitle_too_large`; `415` `invalid_data` (wrong content type), `subtitle_unsupported`; `429` `login_throttled`; `500` `internal_error` and any other core code raised synchronously.

## 5. Route index

`Auth`: `public` (no session), `session` (cookie), `session+csrf` (cookie and `X-CSRF-Token`). `Step`: the plan step that builds the route; once every task of that step is ticked, the contract test requires the route in the app.

| Method | Path | Auth | Command / response | Step |
|---|---|---|---|---|
| GET | `/` | public | `index.html` | M7.3 |
| GET | `/static/{tail}` | public | static assets from the package | M7.3 |
| POST | `/api/login` | public | body `{"pin"}`; `200 {"csrf_token"}` + cookie | M7.4 |
| POST | `/api/logout` | session+csrf | `200 {"ok": true}`, cookie cleared, this session's sockets closed (`4401`) | M7.4 |
| GET | `/api/session` | session | `200 {"csrf_token"}` | M7.4 |
| GET | `/api/state` | session | web snapshot (7.1) | M7.6 |
| GET | `/api/ws` | session | WebSocket upgrade (8) | M7.6 |
| POST | `/api/playback/play` | session+csrf | `play` | M7.5 |
| POST | `/api/playback/pause` | session+csrf | `pause` | M7.5 |
| POST | `/api/playback/stop` | session+csrf | `stop` | M7.5 |
| POST | `/api/playback/next` | session+csrf | `next` | M7.5 |
| POST | `/api/playback/previous` | session+csrf | `previous` | M7.5 |
| POST | `/api/playback/seek` | session+csrf | `seek` | M7.5 |
| POST | `/api/playback/volume` | session+csrf | `set_volume` | M7.5 |
| POST | `/api/playback/mute` | session+csrf | `set_muted` | M7.5 |
| POST | `/api/playback/reload` | session+csrf | `reload` | M7.5 |
| GET | `/api/devices` | session | `DeviceState` | M7.5 |
| POST | `/api/devices/select` | session+csrf | `select_device` | M7.5 |
| POST | `/api/devices/manual` | session+csrf | `add_manual_device` | M7.5 |
| POST | `/api/devices/manual/remove` | session+csrf | `remove_manual_device` | M7.5 |
| POST | `/api/devices/profile` | session+csrf | `set_profile_override` | M7.5 |
| GET | `/api/playlists` | session | `PlaylistsState` | M7.7 |
| POST | `/api/playlists` | session+csrf | `create_playlist` | M7.7 |
| PATCH | `/api/playlists/{playlist_id}` | session+csrf | `rename_playlist` | M7.7 |
| DELETE | `/api/playlists/{playlist_id}` | session+csrf | `delete_playlist` | M7.7 |
| POST | `/api/playlists/{playlist_id}/items/move` | session+csrf | `move_items` | M7.7 |
| POST | `/api/playlists/{playlist_id}/items/remove` | session+csrf | `remove_items` | M7.7 |
| POST | `/api/playlists/{playlist_id}/sort` | session+csrf | `sort_playlist` | M7.7 |
| POST | `/api/playlists/{playlist_id}/dedupe` | session+csrf | `dedupe_playlist` | M7.7 |
| POST | `/api/playlists/{playlist_id}/remove-watched` | session+csrf | `remove_watched` | M7.7 |
| POST | `/api/playlists/{playlist_id}/shuffle` | session+csrf | `set_shuffle` | M7.7 |
| POST | `/api/playlists/{playlist_id}/repeat` | session+csrf | `set_repeat` | M7.7 |
| POST | `/api/items/{item_id}/play` | session+csrf | `play_item` | M7.7 |
| GET | `/api/browse` | session | `{"roots": BrowseRoot[]}` or `BrowsePage` (7.3) | M7.8 |
| POST | `/api/load` | session+csrf | `load_files`, `play_next`, `add_items`, `import_folder`, `import_m3u` (7.4) | M7.8 |
| POST | `/api/items/{item_id}/subtitles` | session+csrf | subtitle upload -> `add_external_subtitle` (7.5) | M7.8 |
| GET | `/api/playlists/{playlist_id}/export.m3u` | session | M3U8 download (7.6) | M7.8 |
| GET | `/api/tracks` | session | `TrackState` | M7.9 |
| POST | `/api/tracks/audio` | session+csrf | `select_audio` | M7.9 |
| POST | `/api/tracks/subtitle` | session+csrf | `select_subtitle` | M7.9 |
| POST | `/api/tracks/subtitle-delay` | session+csrf | `set_subtitle_delay` | M7.9 |
| POST | `/api/tracks/subtitle-style` | session+csrf | `update_settings` with `subtitle_style` only (7.8) | M7.9 |
| GET | `/api/plan` | session | `PlanInfo \| null` | M7.9 |
| GET | `/api/thumbnails` | session | `ThumbnailInfo \| null` (7.9) | M8.2 |
| GET | `/api/thumbnails/{key}/{n}.jpg` | session | `image/jpeg` sheet `n` of the current sprite (7.9) | M8.2 |
| GET | `/api/settings` | session | `{"settings": Settings, "editable": string[], "version": string}` (7.7) | M7.10 |
| PATCH | `/api/settings` | session+csrf | `update_settings`, allow-list only (7.7) | M7.10 |
| POST | `/api/power/off` | session+csrf | `power_off_now` | M11.21 |
| POST | `/api/power/after-current` | session+csrf | `set_shutdown_after_current` | M11.21 |
| POST | `/api/power/cancel` | session+csrf | `cancel_pending_shutdown` | M11.21 |
| POST | `/api/web-stream/play` | session+csrf | `play_web_stream` | FT2.8 |
| POST | `/api/web-stream/episode` | session+csrf | `play_web_episode` | FT2.8 |
| POST | `/api/web-stream/cancel` | session+csrf | `cancel_web_stream_wait` | FT2.8 |
| POST | `/api/web-stream/clear` | session+csrf | `clear_web_stream` | FT2.8 |
| GET | `/api/web-stream/poster` | session | poster image of the current web stream (7.10) | FT2.8 |
| GET | `/api/web-stream/favicon` | session | site icon of the current web stream (7.10) | FT2.8 |

A `HEAD` route that aiohttp adds next to a `GET` is not listed. Any other path under `/api/`: `404 route_not_found`; a listed path with another method: `405 method_not_allowed`.

Playlist routes always name the playlist in the path; the client takes `playlists.active_id` from the snapshot for "the active playlist" (the player's shuffle and repeat buttons). Over the WebSocket a `null` `playlist_id` still means the active playlist, as in the core.

## 6. Commands

Every type of `core/commands.py`. `Fields`: name, `?` when the field has a default (may be left out), type (7, 11). `REST`: the route that sends it, or why there is none. `WebSocket`: whether a client may send it as a frame (8.3).

| Type | Fields | REST | WebSocket |
|---|---|---|---|
| `play` | none | `POST /api/playback/play` | yes |
| `pause` | none | `POST /api/playback/pause` | yes |
| `stop` | none | `POST /api/playback/stop` | yes |
| `seek` | `position: number` | `POST /api/playback/seek` | yes |
| `next` | none | `POST /api/playback/next` | yes |
| `previous` | none | `POST /api/playback/previous` | yes |
| `set_volume` | `level: number` | `POST /api/playback/volume` | yes |
| `set_muted` | `muted: boolean` | `POST /api/playback/mute` | yes |
| `select_device` | `uuid: string \| null` | `POST /api/devices/select` | yes |
| `add_manual_device` | `host: string` | `POST /api/devices/manual` | yes |
| `remove_manual_device` | `host: string` | `POST /api/devices/manual/remove` | yes |
| `set_profile_override` | `uuid: string`; `profile_id: string \| null` | `POST /api/devices/profile` | yes |
| `load_files` | `paths: string[]`; `start_index?: integer` | `POST /api/load` (`play_now`) | no: paths |
| `play_item` | `item_id: string`; `resume?: boolean` | `POST /api/items/{item_id}/play` | yes |
| `select_audio` | `track_id: string` | `POST /api/tracks/audio` | yes |
| `select_subtitle` | `track_id: string \| null` | `POST /api/tracks/subtitle` | yes |
| `add_external_subtitle` | `item_id: string`; `path: string` | `POST /api/items/{item_id}/subtitles` (the file is uploaded, the server picks the path) | no: paths |
| `set_subtitle_delay` | `delay_ms: integer` | `POST /api/tracks/subtitle-delay` | yes |
| `reload` | none | `POST /api/playback/reload` | yes |
| `create_playlist` | `name: string` | `POST /api/playlists` | yes |
| `rename_playlist` | `playlist_id: string`; `name: string` | `PATCH /api/playlists/{playlist_id}` | yes |
| `delete_playlist` | `playlist_id: string` | `DELETE /api/playlists/{playlist_id}` | yes |
| `add_items` | `paths: string[]`; `playlist_id?: string \| null`; `before?: string \| null` | `POST /api/load` (`add`) | no: paths |
| `play_next` | `paths: string[]` | `POST /api/load` (`play_next`) | no: paths |
| `remove_items` | `item_ids: string[]`; `playlist_id?: string \| null` | `POST /api/playlists/{playlist_id}/items/remove` | yes |
| `move_items` | `item_ids: string[]`; `before?: string \| null`; `playlist_id?: string \| null` | `POST /api/playlists/{playlist_id}/items/move` | yes |
| `sort_playlist` | `key: SortKey`; `playlist_id?: string \| null` | `POST /api/playlists/{playlist_id}/sort` | yes |
| `dedupe_playlist` | `playlist_id?: string \| null` | `POST /api/playlists/{playlist_id}/dedupe` | yes |
| `remove_watched` | `playlist_id?: string \| null` | `POST /api/playlists/{playlist_id}/remove-watched` | yes |
| `set_shuffle` | `enabled: boolean`; `playlist_id?: string \| null` | `POST /api/playlists/{playlist_id}/shuffle` | yes |
| `set_repeat` | `mode: RepeatMode`; `playlist_id?: string \| null` | `POST /api/playlists/{playlist_id}/repeat` | yes |
| `import_folder` | `path: string`; `playlist_id?: string \| null`; `recursive?: boolean` | `POST /api/load` (`add`, folder) | no: paths |
| `import_m3u` | `path: string`; `playlist_id?: string \| null` | `POST /api/load` (`add`, M3U) | no: paths |
| `export_m3u` | `playlist_id: string`; `path: string` | none: it writes a file on the server; the web downloads the playlist instead (7.6) | no: paths |
| `update_settings` | `audio_languages?: string[] \| null`; `subtitle_languages?: string[] \| null`; `subtitles_enabled?: boolean \| null`; `web_interface_enabled?: boolean \| null`; `resume_on_play?: boolean \| null`; `connect_last_device?: boolean \| null`; `on_quit?: OnQuit \| null`; `theme?: Theme \| null`; `ui_style?: UiStyle \| null`; `video_quality?: VideoQuality \| null`; `hardware_accel?: HardwareAccel \| null`; `ffmpeg_path?: string \| null`; `server_port_first?: integer \| null`; `server_port_last?: integer \| null`; `temp_dir?: string \| null`; `temp_cap_gib?: number \| null`; `web_port?: integer \| null`; `web_bind?: string \| null`; `web_roots?: string[] \| null`; `web_pin?: string \| null`; `subtitle_style?: SubtitleStyle \| null`; `web_stream_autostart?: boolean \| null`; `web_stream_auto_next?: boolean \| null`; `web_stream_show_tab?: boolean \| null` | `PATCH /api/settings` (allow-list); `POST /api/tracks/subtitle-style` (`subtitle_style` only, 7.8) | allow-list only |
| `power_off_now` | none | `POST /api/power/off` | yes |
| `set_shutdown_after_current` | `enabled: boolean` | `POST /api/power/after-current` | yes |
| `cancel_pending_shutdown` | none | `POST /api/power/cancel` | yes |
| `play_web_stream` | `resume?: boolean` | `POST /api/web-stream/play` | yes |
| `clear_web_stream` | none | `POST /api/web-stream/clear` | yes |
| `cancel_web_stream_wait` | none | `POST /api/web-stream/cancel` | yes |
| `play_web_episode` | `index: integer` | `POST /api/web-stream/episode` | yes |
| `show_episode_tab` | none | none (desktop only) | no: desktop only |

Rules that are not visible in the types (the core enforces them; a violation is `invalid_data` unless named):

- `seek.position` >= 0 seconds of the media. `set_volume.level` 0.0 to 1.0. `set_subtitle_delay.delay_ms` -600000 to 600000 (positive shows subtitles later).
- Ids (`uuid`, `item_id`, `playlist_id`, `track_id`, `before`, `profile_id`) are non-empty strings. Ids are opaque: never parse them. Track ids are `a:<n>` (audio), `s:<n>` (embedded subtitle), `x:<n>` (external subtitle file).
- `item_ids` is non-empty and has no repeats; `move_items.before` is not one of the moved ids. Playlist names are not blank and at most 200 characters.
- `select_device.uuid` `null` disconnects. `select_subtitle.track_id` `null` turns subtitles off.
- `add_manual_device.host` / `remove_manual_device.host`: an IP address, no DNS name, no port (`manual_host_invalid`); at most 32 addresses; adding one that is listed, or removing one that is not, does nothing. The device appears in `devices.available` when it answers (up to 30 s).
- `set_profile_override.profile_id`: an `id` of `devices.profiles` (case does not matter), or `null` for the automatic choice. Over REST an empty string `""` also clears the override (the handler turns it into `null`); over the WebSocket send `null`. Unknown id: `unknown_profile`; unknown device: `device_not_found`.
- `play_item.resume`: `true` starts the playlist's remembered item where `play` would resume it (when `resume_on_play` is on); otherwise the item starts at 0.
- `add_external_subtitle`: the file is added to the item as an external track after the files found next to the media (`x:<n>`, numbered on). For the current item it is selected at once and, while casting, loaded again at the current position (a Gen1 reads tracks only at the LOAD). The same file twice is added once. Kept in memory until the app quits. Unknown item: `playlist_item_not_found`; a file that is not a text subtitle: `subtitle_unsupported`.
- `play_web_stream.resume`: `true` starts the sent web stream at its stored position (when `resume_on_play` is on), `false` from 0. No stream held: `webstream_not_ready` event.
- `play_web_episode.index`: 0-based index into `web_stream.episodes` (not the episode number, which may be missing or repeated); no stream or out of range: `webstream_not_ready` event. The core asks the paired browser extension to load that episode in the user's tab; the web never talks to the extension and cannot send a stream (`show_episode_tab` is desktop-only). `cancel_web_stream_wait` ends a wait for the browser (phases `switching`, `needs_*`, `refreshing`); `clear_web_stream` stops the web stream if it plays (its position is saved) and forgets it.
- `load_files` replaces the items of the **active** playlist. The page asks first when that playlist is not empty ("Replace the items of {playlist}?"; user decision 2026-11-21); the API itself does not ask.

Example frames (each block is decoded by the contract test):

```json command
{"v": 1, "type": "seek", "position": 261.0}
```

```json command
{"v": 1, "type": "move_items", "item_ids": ["3f2a"], "before": null, "playlist_id": "9c1d"}
```

```json command
{"v": 1, "type": "set_profile_override", "uuid": "a1b2c3", "profile_id": null}
```

```json command
{"v": 1, "type": "update_settings", "subtitle_style": {"font_scale": 1.2, "foreground_color": "#FFFF00FF", "edge_type": "OUTLINE", "edge_color": "#000000FF", "font_family": null, "font_style": "NORMAL", "background_color": "#00000000", "position_percent": null}}
```

## 7. REST resources

### 7.1 Web snapshot (`GET /api/state`, WebSocket `snapshot`)

The `Snapshot` of `core/events.py` with the web filter applied: the `settings` section leaves out `ffmpeg_path`, `temp_dir`, `web_roots`, `web_bind` and `web_port` (server paths and listener details; library roots go out as labels through `GET /api/browse`). The PIN is never in any snapshot. `settings_changed` events get the same filter.

Everything else is sent as the core makes it. In particular `devices.manual[].host` is the address the user typed, sent as is to signed-in clients so the device sheet can list and remove manual devices (user decision 2026-11-21). Discovered devices carry no address. The plan's `command` holds file names without directories. Titles from file names that are not valid UTF-8 have the bad bytes replaced with U+FFFD before they are sent (M7.6.5).

Over the WebSocket the snapshot frame also carries `seq` (8.2). The "Continue" card needs no own route: it is `playlists.playlists[].remembered_item_id` and `stopped_at`, with the entry's `resume_position`.

### 7.2 Sections

`GET /api/devices`, `/api/playlists`, `/api/tracks`, `/api/plan`, `/api/thumbnails` return that section of the web snapshot as the JSON object of section 11 (`plan`, `thumbnails`: the object or `null`). No `v` or `type`.

### 7.3 Browse (`GET /api/browse`)

Query parameters: `root` (integer, optional), `path` (string, `/`-separated below the root, default `""`), `offset` (integer >= 0, default 0), `limit` (1 to 1000, default 200).

- Without `root`: `200 {"roots": BrowseRoot[]}` (the configured library folders by folder name only; an empty list when none is configured).
- With `root`: `200 BrowsePage`. Folders first, then natural order. Hidden entries and links that leave the root are left out. `total` counts the entries of the folder (up to 100 000, then `truncated` is true). `media` entries carry their `duration` when known; a page with unknown ones asks the server to probe them in the background (at most 2 at a time, each file once per run, kept in the store) and says `durations_pending: true` until each was tried, so a client fetches the page again (the web UI: every 2 s, at most 30 times per folder). No event announces them.
- Numbers are plain ASCII digits (at most 9; no sign, space or `_`), else `400 invalid_data` with `field` the parameter (`root`, `offset`, `limit`; also an `offset`/`limit` out of range).
- Errors (`field` `path`): `400 browse_path_invalid` (`..`, absolute, NUL, too long), `404 browse_not_found` (unknown root, missing or hidden entry, outside its root: one code for all, so nothing outside can be probed), `403 browse_unreadable`. The query is decoded once by HTTP and never again: `%2e%2e` in the URL is `..` (refused), `%252e%252e` is the file name `%2e%2e`.

No absolute server path is ever sent or accepted (`core/browse.py`, decision M5.7).

### 7.4 Load (`POST /api/load`)

The only way to name files from the web. The client sends browse addresses, the server resolves each through `core/browse.py` (allow-list and containment check) and builds the commands.

| Key | Type | Meaning |
|---|---|---|
| `action` | `"play_now" \| "play_next" \| "add"` | what to do |
| `items` | `{"root": integer, "path": string}[]` | 1 to 1000 browse addresses, in the order the user chose |
| `playlist_id` | `string \| null` | `add` only: the target playlist; `null` creates a new playlist per folder or M3U |
| `start_index` | `integer` | `play_now` only, default 0: the item to play first |

- `play_now`: media files only -> one `load_files(paths, start_index)` (replaces the active playlist's items).
- `play_next`: media files only -> one `play_next(paths)`.
- `add`: media files -> one `add_items(paths, playlist_id)` (in order, at the end), sent first; then each folder -> `import_folder(path, playlist_id, recursive=true)` and each `.m3u`/`.m3u8` -> `import_m3u(path, playlist_id)`, in the order of `items`. With `playlist_id` `null` (or left out) only folders and M3U files are accepted (each becomes a new playlist named after it); for loose files the page creates the playlist first (`create_playlist`, then this route with its id). The address of the root itself (`path` `""`) is a folder.
- `playlist_id` other than `null` is refused with `play_now`/`play_next`, a `start_index` other than 0 with `play_next`/`add` (`400 invalid_data`, `field` the key).
- A link inside the root is loaded by its real path (the file it points to); the kind is judged by the name the listing shows.
- Errors (nothing is sent to the core when one item fails): the browse codes of 7.3 with `field` `items` (an unknown or non-integer `root` is `browse_not_found`, a non-string `path` `browse_path_invalid`), `browse_not_loadable` (a kind the action does not take: `other`, or a folder/M3U for `play_now`/`play_next`), `invalid_data` (`field` `action`, `items`, `playlist_id` or `start_index`).
- Success: `202 {"ok": true}`.

### 7.5 Subtitle upload (`POST /api/items/{item_id}/subtitles`)

`multipart/form-data` whose **first** part is the file part `file` (with a file name; other parts are not read): a text subtitle that `core/subtitles.py` reads (`.srt`, `.ass`, `.ssa`, `.vtt`, a MicroDVD `.sub`; never VobSub), at most 16 MiB (`subtitles.MAX_BYTES`, 16777216 bytes; the 1 MiB JSON limit does not apply). The type is judged by the extension of the file name (case-insensitive) and, for `.sub`, by its first bytes (an MPEG-PS VobSub is refused).

The server saves the file in a new private folder under its cache folder, named after the uploaded file without any folder part (control characters, `\/:*?"<>|` and leading dots removed, the stem cut to 100 characters; language tags such as `film.en.srt` are kept and name the track's language), then sends `add_external_subtitle(item_id, path)` (6). The track appears as `x:<n>` in `tracks_changed` when the item is the current one, else when it plays. The item is checked against the snapshot's playlists first.

Success: `202 {"ok": true}`. Errors (`field` `file` unless named): `404 playlist_item_not_found` (`field` `item_id`), `415 invalid_data` (not `multipart/form-data`), `400 invalid_data` (no `file` part first, no file name, a malformed body), `413 subtitle_too_large`, `415 subtitle_unsupported`. Conversion failures (`subtitle_encoding_unknown`, `subtitle_invalid`) arrive as `error` events when the track is loaded.

### 7.6 M3U export (`GET /api/playlists/{playlist_id}/export.m3u`)

`200`, `Content-Type: audio/x-mpegurl; charset=utf-8`, `Content-Disposition: attachment; filename="<name>.m3u8"; filename*=UTF-8''<name, percent-encoded>.m3u8`. The name is the playlist name without control characters, `\/:*?"<>|` and leading or trailing dots (`playlist` when nothing is left); in `filename` every non-ASCII character is `_`.

The content is built from the playlist's stored items (manual order) with the M5.5 formatter (`playlist_files.format_m3u_names`) and written into the response; no server file is written. No server directory appears in it: each entry is the item's **file name** only, as if the playlist were saved beside the files (an `#EXTINF` line before it when the item has a title or duration). A name that cannot stand as a plain relative line is written as `/<name>` (a leading `#`) or `file:///<name>` (line breaks, bytes that are not UTF-8). The importing player therefore finds the files when the playlist is saved in the files' folder. Unknown playlist: `404 playlist_not_found` (`field` `playlist_id`).

### 7.7 Settings (`GET` and `PATCH /api/settings`)

`GET` returns `{"settings": Settings, "editable": [...], "version": "1.1.0"}`: the web view of the settings (7.1 filter), the names a web client may change, and the app version (Settings > About; M7.15, M11.28). `PATCH` takes a JSON object with some of the editable fields (values as in `update_settings`).

The **allow-list** (`editable`): `resume_on_play`, `connect_last_device`, `on_quit`, `video_quality`, `subtitles_enabled`, `audio_languages`, `subtitle_languages`, `subtitle_style`, `web_stream_auto_next` (the Web stream card's Autoplay switch). Any other key, known or not, is refused with `403 setting_not_allowed` (`field` = the key) and nothing changes: never `ffmpeg_path` (runs a program), `web_roots` (file access), `temp_dir`, `temp_cap_gib`, `hardware_accel`, the port settings, `web_*`, `web_pin`, `theme` and `ui_style` (the desktop's). The same allow-list applies to `update_settings` frames on the WebSocket (`reply` with `setting_not_allowed`).

`PATCH` checks types and runs the core's settings check (`settings.validate`) on the merged values before it sends the command, so a bad value fails the request: `400` with the check's code (`language_invalid`, `config_invalid`, ...) and `field`. Success: `202 {"ok": true, "restart_required": [...]}` (names among the changed fields that apply only after a restart; none of the allow-listed fields does today, so it is `[]`). The new values arrive as `settings_changed`; a save failure (`settings_unwritable`) as an `error` event.

### 7.8 Tracks and plan (`/api/tracks...`, `GET /api/plan`)

- `GET /api/tracks`: `TrackState` of the current item (no item: `available` empty, ids `null`, delay 0). `GET /api/plan`: `PlanInfo` or `null` when nothing is loaded; `reasons` are the sentences for the "Why transcoding?" view, `command` the ffmpeg command with file names only (7.1).
- `POST /api/tracks/audio` `{"track_id": "a:<n>"}`, `POST /api/tracks/subtitle` `{"track_id": "s:<n>" | "x:<n>" | null}` (`null`: subtitles off; the key is required), `POST /api/tracks/subtitle-delay` `{"delay_ms": integer}`: command routes (4, 6). A track id that is not one of the current item's arrives as an `error` event (`audio_track_invalid`, `subtitle_track_invalid`), as does `nothing_loaded`.
- `POST /api/tracks/subtitle-style` `{"subtitle_style": SubtitleStyle}`: sends `update_settings(subtitle_style=...)` with that one field (the whole style; missing fields take their defaults). Every other key of the body is ignored, so no other setting can be changed here. `subtitle_style` missing or `null`, or a bad style: `400 invalid_data`, `field` `subtitle_style`. The new style arrives as `settings_changed`; while something with text tracks plays it is applied at once.
- Success: `202 {"ok": true}`. The new state comes as `tracks_changed`, `plan_changed` (a reload for an audio switch or a burn-in subtitle) or `settings_changed` events; read it again with the `GET` routes.

### 7.9 Seek-preview thumbnails (`GET /api/thumbnails...`, M8.2)

- `GET /api/thumbnails`: the `thumbnails` section, `ThumbnailInfo` or `null` (nothing loaded). `pending`: a sprite may come for the current item (it is made after the item first plays); `unavailable`: none will (no video stream, cover art only, unknown duration, generation failed). A page shows a time-only preview for both.
- `GET /api/thumbnails/{key}/{n}.jpg`: sheet `n` (0-based) of the current item's sprite, a 1600 x 900 JPEG of 10 x 10 cells of `frame_width` x `frame_height` (160 x 90). Frame `i` (the picture at `i * interval_s` seconds, `i < count`) is in sheet `i // 100`, at column `i % 10`, row `(i % 100) // 10`. Cells past `count` are black.
- The sheet route answers only when `key` matches `^[0-9a-f]{32}$`, `n` matches `^[0-9]{1,3}$`, `key` is the snapshot's `thumbnails.key` with `status` `ready`, and `n < sheets`. Everything else, also a sheet file gone from the cache, is `404 thumbnail_not_found` (`field` `key` or `n`): one code for every miss, so nothing can be probed. The file is found by the core from the checked key and number, never from a path in the URL; the cache is not a browse root.
- Success: `200`, `Content-Type: image/jpeg`, `Cache-Control: private, max-age=86400, immutable`, `ETag: "<key>-<n>"` (the exception of 3).

### 7.10 Web stream (`/api/web-stream/...`, FT2.8)

The phone's Web stream view renders `snapshot.web_stream` (`WebStreamState`, 11) and sends the four commands of 6 (REST routes or WebSocket frames). Nothing in this API reaches the browser extension listener (a separate loopback-only listener of the desktop app), shows its pairing code or token, or accepts a stream: streams only come from the paired extension. The snapshot never holds a page URL, stream URL, header or image address; `page_key` is an opaque hash.

- `GET /api/web-stream/poster`, `GET /api/web-stream/favicon`: the image bytes the extension sent with the current stream (poster at most 64 KB, favicon at most 8 KB; type, magic bytes and size were checked when the stream arrived), `200` with its `Content-Type` (`image/webp`, `image/jpeg` or `image/png`) and `Cache-Control: no-store`. No stream, or a stream without that image (`web_stream.stream.has_poster` / `has_favicon` false): `404 webstream_image_not_found`. Query parameters are ignored; the page adds `?v=<page_key>-<sent_at>` so a new stream's picture is fetched again.
- The page draws the poster in the 2:3 slot (portrait fills it, anything else sits on a blurred copy) and, without one, the default poster coloured by the FNV-1a hash of the title (`core/webstream.py` `poster_shift`, same value as the desktop).

## 8. WebSocket (`GET /api/ws`)

### 8.1 Connection

- Upgrade needs the session cookie and a matching `Origin` (else `401`/`403` before the upgrade). One JSON object per text frame. Frames are at most 64 KiB (bigger: close `1009`).
- The server sends a WebSocket ping every 45 s and closes a socket that does not answer (aiohttp `heartbeat`); browsers answer pings on their own.
- Close codes: `1000` normal, `1001` the listener stops (web interface turned off, app quits), `1009` frame too large, `4401` the session ended (logout, new PIN at once; the 30-day limit at the next 45 s heartbeat tick), `4408` the client stalled (8.4).
- The page reconnects with backoff (0.5 s doubling to 8 s, with jitter); every new connection starts with a snapshot.

### 8.2 Server to client

1. On connect: one `snapshot` frame (7.1).
2. Then every event of 9 in order, after the core's throttle (`position_changed` at most once per second; any other event lets the next position through at once).

Every server frame carries `seq`: an integer, 0 for the first snapshot of the connection, then +1 per frame on this connection. `error` frames also carry `message` (`user_text(code, detail)`, web need W9; for `transcode_filter_missing` the text names the missing filter from `detail` and, in the Flatpak, says the sandbox ffmpeg lacks it, so it can differ from the section 9 row, which is the text without a `detail` outside the Flatpak). The Python codec ignores both keys, so frames still decode with `decode_event`.

| Type | Fields | Meaning |
|---|---|---|
| `state_changed` | `state: PlayerState` | replaces `snapshot.state` |
| `position_changed` | `progress: Progress` | replaces `snapshot.progress` (throttled) |
| `devices_changed` | `devices: DeviceState` | replaces `snapshot.devices` |
| `volume_changed` | `volume: VolumeState` | replaces `snapshot.volume` |
| `queue_changed` | `queue: QueueState` | replaces `snapshot.queue` |
| `playlists_changed` | `playlists: PlaylistsState` | replaces `snapshot.playlists` |
| `plan_changed` | `plan: PlanInfo \| null` | replaces `snapshot.plan` |
| `tracks_changed` | `tracks: TrackState` | replaces `snapshot.tracks` |
| `settings_changed` | `settings: Settings` | replaces `snapshot.settings` (web filter) |
| `thumbnails_changed` | `thumbnails: ThumbnailInfo \| null` | replaces `snapshot.thumbnails` (M8.2): on an item change, and when a sprite job starts or ends |
| `power_changed` | `power: PowerState` | replaces `snapshot.power` (M11.21): host capability, armed toggle, and 1 Hz post-file countdown |
| `media_changed` | `media: MediaSummary \| null` | replaces `snapshot.media` (M11.34): path-free probed metadata summary of the active item |
| `web_stream_changed` | `web_stream: WebStreamState` | replaces `snapshot.web_stream` (FT2.6): URL-free web stream status, metadata and episode list |
| `error` | `code: string`; `item_id?: string \| null`; `skipped?: boolean`; `detail?: string \| null` | something failed; changes no section. `item_id`: the item it is about; `skipped`: the core went on to the next item; `detail`: a stable token that refines `message` (M9.4.5: `subtitles` or `zscale`, the filter `transcode_filter_missing` lacks; `null` otherwise). Plus `message` |
| `snapshot` | `state?: PlayerState`; `progress?: Progress`; `devices?: DeviceState`; `volume?: VolumeState`; `queue?: QueueState`; `plan?: PlanInfo \| null`; `tracks?: TrackState`; `settings?: Settings`; `playlists?: PlaylistsState`; `thumbnails?: ThumbnailInfo \| null`; `power?: PowerState`; `media?: MediaSummary \| null`; `web_stream?: WebStreamState` | replaces everything |
| `reply` | `req: string \| null`; `ok: boolean`; `error?: Error`; `playlist_id?: string \| null` | web layer only: the answer to one client frame (8.3). `playlist_id`: only in the reply to an accepted `create_playlist` (M7.21.4) |

A section event replaces its whole section (`Snapshot.apply`). The page keeps one store and renders from it.

```json event
{"v": 1, "type": "position_changed", "progress": {"position": 261.0, "duration": 734.0, "buffered_start": null, "buffered_end": null}, "seq": 42}
```

```json event
{"v": 1, "type": "error", "code": "transcode_filter_missing", "item_id": "3f2a", "skipped": true, "detail": "zscale", "seq": 43, "message": "The ffmpeg build has no zscale filter (libzimg), so HDR video cannot be converted for the device. Install an ffmpeg built with libzimg."}
```

```json event
{"v": 1, "type": "devices_changed", "devices": {"available": [], "selected": null, "profiles": [{"id": "gen3", "name": "Chromecast (3rd generation)"}], "manual": [{"host": "192.0.2.10", "uuid": null}]}, "seq": 44}
```

### 8.3 Client to server

| Type | Fields | Meaning |
|---|---|---|
| any command of 6 marked `yes` | the command's fields, plus `req?: string` | sends the command; same decoding and validation as REST |
| `resync` | `req?: string` | asks for a fresh `snapshot` frame (8.4) |

`req` is an optional client tag (at most 64 characters) echoed in the `reply`. The server answers every client frame with one `reply`: `{"v": 1, "type": "reply", "req": "c17", "ok": true}` when the command was accepted (handed to the core), or `ok: false` with `error` (the error object of 4) when it was refused: bad JSON or fields (`invalid_data`), another `v` (`protocol_version`), a command marked `no` in 6 (`command_not_allowed`), a setting outside the allow-list (`setting_not_allowed`). Accepted means valid, not done: results come as events. A refused frame changes nothing and does not close the socket.

The one exception is an accepted `create_playlist` (M7.21.4, added without a version bump: a new field only): its `reply` is sent after the core has run the command, so it comes after the `playlists_changed` event that holds the new playlist, and it carries `playlist_id`, the id of the playlist this frame created (`{"v": 1, "type": "reply", "req": "c18", "ok": true, "playlist_id": "12"}`). `playlist_id` is `null` when the core did not create it (for example a store failure; its `error` event says why). A client uses this id instead of guessing from `playlists_changed`, so another client's playlist made at the same moment, even with the same name, is never taken for its own. No `reply` comes when the core stops before it runs the command (the socket closes). `POST /api/playlists` is unchanged (`202 {"ok": true}`, no id).

### 8.4 Slow clients and resync

Each socket has its own bounded send queue (256 frames). When it is full the server drops the queued frames and sends one fresh `snapshot` (with the next `seq`) instead, so a slow phone cannot hold up others or the core. If the queue fills again within 10 s while the server is still stuck sending the same frame as at the first overflow (the client reads nothing: stalled), the socket is closed with `4408`; a client that keeps reading gets another `snapshot` instead, however often it is flooded. A client that sees a `seq` gap, or that wants a clean state, sends `resync`; the answer is a `snapshot`.

## 9. Error codes (core)

Every stable code of `core/errors.py` with its user text (`USER_TEXT`, one table for the CLI, Qt and web). The `message` of an error response or `error` frame is this text; the page shows the code only under "Details". A code missing here, or a text that differs, fails the contract test.

| Code | User text |
|---|---|
| `internal_error` | Something went wrong. |
| `invalid_data` | The app received data it cannot read. |
| `protocol_version` | This remote and the app speak different versions. Reload the page. |
| `profile_invalid` | No capability profile can be built for this device. |
| `unknown_profile` | Unknown capability profile. |
| `media_not_found` | The file was not found. |
| `media_unreadable` | The file cannot be read. |
| `probe_failed` | ffprobe could not read the file. Is it a video or audio file? |
| `no_media_streams` | The file has no video or audio stream. |
| `probe_timeout` | ffprobe took too long to read the file. |
| `ffmpeg_unavailable` | ffmpeg cannot be used. Install ffmpeg, then try again. |
| `ffmpeg_missing` | ffmpeg is not installed. Install it, then try again. |
| `ffmpeg_path_missing` | The ffmpeg file you chose no longer exists, and ffmpeg is not installed. Choose the ffmpeg file again, or install ffmpeg, then try again. |
| `ffmpeg_unusable` | The ffmpeg that was found does not work. Install ffmpeg again. |
| `ffmpeg_too_old` | The installed ffmpeg is too old. Install a newer version. |
| `plan_not_playable` | This device cannot play any stream of the file. |
| `audio_track_invalid` | That audio track is not in this file. |
| `subtitle_track_invalid` | That subtitle track cannot be shown for this file. |
| `transcode_failed` | ffmpeg could not convert the file. |
| `transcode_plan_unsupported` | The file cannot be converted with the chosen plan. |
| `transcode_disk_full` | The disk is full: ffmpeg could not write the converted file. |
| `transcode_encoder_missing` | The ffmpeg build lacks an encoder needed for the file. |
| `transcode_filter_missing` | The ffmpeg build lacks a filter needed for the file. Install a full ffmpeg build. |
| `transcode_bad_input` | ffmpeg could not read the file. It may be damaged or incomplete. |
| `network_error` | Network problem. Check that this computer and the device are on the same network. |
| `no_route_to_device` | No network address of this computer routes to the device. |
| `interface_override_invalid` | The network interface in the settings is not an address of this computer. |
| `port_range_invalid` | The media server port range in the settings is not usable. |
| `no_free_port` | No free port for the media server. Check the port range in the settings. |
| `local_address_invalid` | The local network address is not usable. |
| `web_port_in_use` | The web interface port is used by another program. Choose another port in the settings. |
| `web_listen_failed` | The web interface cannot start on the address and port in the settings. |
| `cast_error` | The device reported a problem. |
| `cast_connect_failed` | Could not connect to the device. |
| `cast_not_connected` | Not connected to the device. |
| `cast_no_device` | No device is connected. Choose a device, then press Play again. |
| `cast_command_failed` | The device did not accept the command. |
| `cast_timeout` | The device did not answer in time. |
| `cast_playback_failed` | The device could not play the file. |
| `cast_taken_over` | Playback ended on the device: the receiver app was closed or another app took over. |
| `cast_device_lost` | Lost the device: the connection did not come back. |
| `device_not_found` | The device is no longer on the network. |
| `profile_probe_failed` | The first test clip did not play, so the device cannot be profiled. Check that the firewall lets the device fetch media from this computer. |
| `nothing_loaded` | Nothing is loaded yet. |
| `manual_host_invalid` | The device address is not a valid IP address. |
| `config_invalid` | A setting is not valid. |
| `config_unparsable` | The config file cannot be read. |
| `temp_dir_not_directory` | The temp folder is not a directory. |
| `temp_dir_not_writable` | The temp folder cannot be created or written to. |
| `temp_cap_invalid` | The temp cap must be a number of GiB. |
| `temp_cap_too_small` | The temp cap is too small (the minimum is 1 GiB). |
| `settings_unwritable` | The settings cannot be saved. The change was not applied. |
| `language_invalid` | A preferred language is not a language code such as en or fre. |
| `ffmpeg_path_invalid` | The ffmpeg path does not name a program file. |
| `web_port_invalid` | The web interface port must be 1024 to 65535 and differ from the media server port. |
| `web_bind_invalid` | The web interface address is not an IP address. |
| `web_pin_invalid` | The PIN must be 4 to 12 digits. |
| `web_root_invalid` | A library folder for the web interface is not a folder. |
| `subtitle_error` | The subtitle file cannot be used. |
| `subtitle_not_found` | The subtitle file was not found. |
| `subtitle_unreadable` | The subtitle file cannot be read. |
| `subtitle_unsupported` | This subtitle format is not supported; only text subtitles can be added. |
| `subtitle_too_large` | The subtitle file is too large. |
| `subtitle_encoding_unknown` | The text encoding of the subtitle file is not recognised. |
| `subtitle_invalid` | The subtitle file has no cues that can be read. |
| `subtitle_cache_failed` | The converted subtitles cannot be saved in the cache folder. |
| `subtitle_extract_failed` | The subtitle track cannot be read from the file. |
| `subtitle_extract_timeout` | Reading the subtitle track from the file took too long. |
| `store_error` | The library database cannot be read or written. |
| `store_open_failed` | The library database cannot be opened. Is another copy of the app running? |
| `store_migration_failed` | The library database could not be upgraded. It was left as it was. |
| `store_too_new` | The library database was saved by a newer version of the app. |
| `playlist_not_found` | That playlist no longer exists. |
| `playlist_item_not_found` | That item is no longer in the playlist. |
| `playlist_name_invalid` | Use a playlist name of 1 to 200 characters. |
| `folder_unreadable` | The folder was not found or cannot be read. |
| `folder_too_large` | The folder holds too many files to import. Pick a smaller folder. |
| `import_empty` | No media files were found to import. |
| `playlist_file_unreadable` | The playlist file was not found or cannot be read. |
| `playlist_file_encoding_unknown` | The text encoding of the playlist file is not known. |
| `playlist_file_unwritable` | The playlist file cannot be saved there. |
| `browse_error` | The library folder cannot be shown. |
| `browse_path_invalid` | That library path is not valid. |
| `browse_not_found` | That file or folder is not in the library. |
| `browse_unreadable` | That library file or folder cannot be read. |
| `browse_not_loadable` | That file is not a video, audio or playlist file. |
| `not_signed_in` | Sign in with the PIN shown in the desktop app. |
| `session_expired` | You were signed out. Enter the PIN again. |
| `pin_wrong` | That PIN isn't right. |
| `login_throttled` | Too many attempts. Wait a moment, then try again. |
| `origin_rejected` | The request came from another site and was refused. |
| `csrf_invalid` | The page is out of date. Reload it, then try again. |
| `route_not_found` | That action does not exist. |
| `thumbnail_not_found` | This preview is not available. |
| `method_not_allowed` | That action is not allowed here. |
| `request_too_large` | The request is too large. |
| `command_not_allowed` | This action is not available from the web interface. |
| `setting_not_allowed` | This setting can only be changed in the desktop app. |
| `power_off_failed` | The computer could not be shut down. |
| `power_unavailable` | Computer shutdown isn't available on this system. |
| `power_permission_denied` | This computer didn't allow ChromecastPlaylist to shut it down. |
| `webstream_not_connected` | No browser is connected for web streams. Click Connect in the ChromecastPlaylist extension's panel. |
| `webstream_pair_denied` | The app did not allow this browser. |
| `webstream_pair_expired` | The request expired. Try again. |
| `webstream_pair_busy` | Another browser is asking to connect. Try again in a moment. |
| `webstream_pair_blocked` | Too many requests. Try again in 10 minutes. |
| `webstream_listen_failed` | The connection for the browser extension cannot start. Restart the app; if it keeps failing, another program may be using its port. |
| `webstream_message_invalid` | The browser extension sent data the app cannot read. Reload the extension from the folder shown in Settings > Web stream. |
| `webstream_extension_outdated` | The browser extension does not match this version of the app. Reload it from the folder shown in Settings > Web stream. |
| `webstream_no_stream` | No video stream was found. Play the video in your browser first, then press Send to app again. |
| `webstream_protected` | This video uses copy protection (DRM), so it can't be cast. |
| `webstream_browser_only` | This video's server only answers inside the browser, so it can't be cast. |
| `webstream_expired` | The web stream expired and could not be refreshed. Send it again from your browser. |
| `webstream_relay_failed` | The web stream stopped answering. Try again, or send it again from your browser. |
| `webstream_no_video` | The web stream sent no picture. Send it again from your browser. |
| `webstream_not_ready` | There is no web stream to play. Send one from your browser. |
| `webstream_extension_off` | Send to app is off in your browser. Turn it on in the extension's panel to load episodes. |
| `webstream_browser_closed` | Open your browser to continue. The episode loads when the extension connects. |
| `webstream_needs_click` | Press play in your browser. Casting continues when the video starts. |
| `webstream_episode_timeout` | The next episode did not start in your browser in time. Start it on the page and press Send to app. |
| `webstream_no_next` | This was the last episode in the list. |
| `webstream_image_not_found` | This picture is not available. |

An unknown code (a newer server, a bug) is shown as "Something went wrong." (`GENERIC_TEXT`).

## 10. Error codes (web layer, planned)

Codes only the web listener raises. They are **not yet** in `core/errors.py`: the step that first raises one adds it there (an error class with the code and its `USER_TEXT` sentence, so every front end reads one table), then moves its row from this table to section 9. The contract test fails if a code is in both tables.

| Code | HTTP | User text | Step |
|---|---|---|---|

## 11. Objects

Field types: `string`, `integer`, `number` (finite), `boolean`, `X[]` (array), `X | null`, an object name (this section) or an enum name (12). Every field is always present in what the server sends.

### Object: Snapshot

| Field | Type | Notes |
|---|---|---|
| `state` | `PlayerState` | player state |
| `progress` | `Progress` | |
| `devices` | `DeviceState` | |
| `volume` | `VolumeState` | |
| `queue` | `QueueState` | the active playlist in play order |
| `plan` | `PlanInfo \| null` | null: nothing loaded |
| `tracks` | `TrackState` | |
| `settings` | `Settings` | web view (7.1) |
| `playlists` | `PlaylistsState` | |
| `thumbnails` | `ThumbnailInfo \| null` | seek-preview sprite of the current item; null: nothing loaded (M8.2) |
| `power` | `PowerState` | host computer shutdown state (M11.21) |
| `media` | `MediaSummary \| null` | path-free probed metadata summary of the current item; null when nothing is playing/loaded (M11.34) |
| `web_stream` | `WebStreamState` | URL-free web stream state, extension status and episode list (FT2.6) |

### Object: MediaSummary

| Field | Type | Notes |
|---|---|---|
| `container` | `string` | canonical container name (e.g. `matroska`, `mp4`, `webm`); never a file path |
| `size` | `integer` | file size in bytes |
| `duration` | `number \| null` | seconds; null when unknown |
| `bit_rate` | `integer \| null` | overall bit rate in bits per second |
| `faststart` | `boolean \| null` | MP4 only: true when `moov` precedes `mdat`, null otherwise |
| `chapter_count` | `integer` | number of chapters |
| `video` | `VideoSummary \| null` | active video stream; null for audio-only |
| `audio` | `AudioSummary \| null` | active audio stream; null when silent |
| `source` | `WebSourceSummary \| null` | web stream source details for Now Playing; null for local files (FT2.6) |

### Object: WebSourceSummary

| Field | Type | Notes |
|---|---|---|
| `domain` | `string` | page domain only (never a path or query) |
| `server_label` | `string \| null` | display server label shown on the page, or null |
| `browser` | `string \| null` | connected browser name, or null |

### Object: WebStreamState

| Field | Type | Notes |
|---|---|---|
| `extension` | `WebStreamExtension` | secret-free browser extension status |
| `stream` | `WebStreamSummary \| null` | latest sent stream in memory; null when empty |
| `episodes` | `WebStreamEpisode[]` | episode list in page order (empty when none) |
| `up_next` | `integer \| null` | episode number of the next episode, or null |
| `up_next_index` | `integer \| null` | 0-based index into `episodes` of the next episode, or null |
| `phase` | `WebStreamPhase` | current Web stream view state |
| `target_episode` | `integer \| null` | target episode number while switching or waiting |
| `switch_step` | `SwitchStep \| null` | active sub-step during `switching` |
| `current_source` | `PlaybackSource` | whether `queue` or `web_stream` owns playback |
| `playing_title` | `string \| null` | formatted title of the currently playing web stream (preserved in W11) |

### Object: WebStreamExtension

| Field | Type | Notes |
|---|---|---|
| `status` | `ExtensionStatus` | connection state |
| `browser` | `string \| null` | paired browser name, or null |

### Object: WebStreamSummary

| Field | Type | Notes |
|---|---|---|
| `domain` | `string` | page domain only |
| `title` | `string` | series or page title |
| `season` | `integer \| null` | season number |
| `episode` | `integer \| null` | episode number |
| `episode_title` | `string \| null` | episode title |
| `audio_label` | `string \| null` | audio label shown on the page (e.g. `Dub`) |
| `server_label` | `string \| null` | display server label |
| `height` | `integer \| null` | video height in pixels |
| `subtitle_languages` | `string[]` | display labels of captured subtitle tracks |
| `subtitle_count` | `integer` | number of captured subtitle tracks |
| `sent_at` | `number` | UTC Unix timestamp (seconds) when sent |
| `page_key` | `string` | opaque hash of the normalised page URL |
| `duration` | `number \| null` | seconds, or null |
| `resume_position` | `number \| null` | stored resume position (after `ResumeRule`), or null |
| `watched` | `boolean` | true when played to the end or past 95 % |
| `has_poster` | `boolean` | true when a poster image is held in memory |
| `has_favicon` | `boolean` | true when a site favicon is held in memory |

### Object: WebStreamEpisode

| Field | Type | Notes |
|---|---|---|
| `number` | `integer \| null` | episode number, or null |
| `label` | `string` | display label |
| `title` | `string \| null` | episode title, or null |
| `current` | `boolean` | true for the current episode |
| `watched` | `boolean` | true when watched in the app |
| `opened` | `boolean` | true when visited in browser history |
| `resume_fraction` | `number \| null` | 0.0 to 1.0 when in progress |
| `remaining_s` | `number \| null` | seconds remaining when in progress |

### Object: VideoSummary

| Field | Type | Notes |
|---|---|---|
| `codec` | `string` | probed codec name (e.g. `h264`, `hevc`) |
| `width` | `integer` | pixels |
| `height` | `integer` | pixels |
| `profile` | `string \| null` | codec profile (e.g. `High`, `Main 10`) |
| `level` | `integer \| null` | raw ffprobe level integer |
| `fps` | `number \| null` | frames per second |
| `bit_depth` | `integer` | bits per sample (1 to 32) |
| `interlaced` | `boolean` | true when interlaced |
| `hdr` | `HdrFormat` | dynamic range |
| `bit_rate` | `integer \| null` | video stream bit rate in bits per second |

### Object: AudioSummary

| Field | Type | Notes |
|---|---|---|
| `codec` | `string` | probed codec name (e.g. `eac3`, `aac`) |
| `channels` | `integer` | channel count |
| `channel_layout` | `string \| null` | probed channel layout (e.g. `5.1(side)`) |
| `sample_rate` | `integer \| null` | Hz |
| `bit_rate` | `integer \| null` | audio stream bit rate in bits per second |
| `profile` | `string \| null` | codec profile |
| `language` | `string \| null` | BCP-47 / ISO language tag |
| `title` | `string \| null` | stream title tag |

### Object: PowerState

| Field | Type | Notes |
|---|---|---|
| `can_shutdown` | `boolean` | true when this computer can be shut down by the app |
| `shutdown_after_current` | `boolean` | true while armed to shut down after the current file finishes |
| `countdown_remaining_s` | `integer \| null` | seconds left in the post-file shutdown countdown (30 down to 0); null when no countdown is active |

### Object: Progress

| Field | Type | Notes |
|---|---|---|
| `position` | `number` | seconds of the media |
| `duration` | `number \| null` | null: unknown |
| `buffered_start` | `number \| null` | written part of a growing output; both set or both null |
| `buffered_end` | `number \| null` | |

### Object: DeviceState

| Field | Type | Notes |
|---|---|---|
| `available` | `DeviceSummary[]` | devices found now |
| `selected` | `string \| null` | uuid of the device in use; null: not casting |
| `profiles` | `ProfileOption[]` | every built-in capability profile, then the exported profiles loaded from the profiles folder at start (ids `user_...`, M9.6.3) |
| `manual` | `ManualDevice[]` | addresses the user entered |

### Object: DeviceSummary

| Field | Type | Notes |
|---|---|---|
| `uuid` | `string` | |
| `name` | `string` | |
| `model_name` | `string \| null` | |
| `cast_type` | `string` | `cast`, `audio` or `group` |
| `profile_override` | `string \| null` | pinned profile id; null: automatic |

### Object: ProfileOption

| Field | Type | Notes |
|---|---|---|
| `id` | `string` | value for `set_profile_override.profile_id` |
| `name` | `string` | display name |

### Object: ManualDevice

| Field | Type | Notes |
|---|---|---|
| `host` | `string` | the IP address the user typed (sent to signed-in clients, user decision 2026-11-21) |
| `uuid` | `string \| null` | the device found there; null: nothing answers |

### Object: VolumeState

| Field | Type | Notes |
|---|---|---|
| `level` | `number \| null` | 0.0 to 1.0; null until the device reports it |
| `muted` | `boolean` | |

### Object: QueueState

| Field | Type | Notes |
|---|---|---|
| `entries` | `QueueEntry[]` | play order (shuffled while shuffle is on) |
| `current_item_id` | `string \| null` | |

### Object: QueueEntry

| Field | Type | Notes |
|---|---|---|
| `item_id` | `string` | |
| `title` | `string` | item title, or the file name without extension; never a directory |
| `duration` | `number \| null` | seconds |
| `resume_position` | `number \| null` | where `play` resumes the remembered item; null: from the start |
| `watched` | `boolean` | |
| `missing` | `boolean` | file not there at the last check |
| `audio_language` | `string \| null` | of the remembered audio choice |
| `subtitle_language` | `string \| null` | of the remembered subtitle choice |
| `mode` | `PlayMode \| null` | of the last plan made for the file |

### Object: PlaylistsState

| Field | Type | Notes |
|---|---|---|
| `playlists` | `PlaylistInfo[]` | |
| `active_id` | `string \| null` | the playlist the queue plays |

### Object: PlaylistInfo

| Field | Type | Notes |
|---|---|---|
| `playlist_id` | `string` | |
| `name` | `string` | |
| `entries` | `QueueEntry[]` | manual order |
| `repeat` | `RepeatMode` | |
| `shuffle` | `boolean` | |
| `sort` | `SortKey \| null` | last sort applied |
| `remembered_item_id` | `string \| null` | the "Continue" item |
| `stopped_at` | `number \| null` | raw stored position of that item (seconds) |

### Object: PlanInfo

| Field | Type | Notes |
|---|---|---|
| `plan` | `PlayPlan` | |
| `reasons` | `string[]` | the reasons as sentences, ready to show |
| `command` | `string \| null` | the ffmpeg command of the latest job, file names only, secrets masked; null: direct plan or no job yet |

### Object: ThumbnailInfo

| Field | Type | Notes |
|---|---|---|
| `item_id` | `string` | the current item it belongs to |
| `status` | `ThumbnailStatus` | `ready`: the sheets can be fetched (7.9) |
| `key` | `string \| null` | 32 lower-case hex digits naming the sprite; only when `ready`. Holds no path or file name |
| `interval_s` | `number` | seconds between frames (0 unless `ready`) |
| `count` | `integer` | number of frames |
| `columns` | `integer` | cells per sheet row (10) |
| `rows` | `integer` | cell rows per sheet (10) |
| `frame_width` | `integer` | cell width in px (160) |
| `frame_height` | `integer` | cell height in px (90) |
| `sheets` | `integer` | number of sheets |

### Object: PlayPlan

| Field | Type | Notes |
|---|---|---|
| `mode` | `PlayMode` | |
| `container` | `string` | |
| `video_index` | `integer \| null` | ffprobe stream index |
| `audio_index` | `integer \| null` | |
| `video_codec` | `string` | `copy` or the target codec |
| `audio_codec` | `string` | `copy` or the target codec |
| `audio_channels` | `integer \| null` | |
| `max_width` | `integer \| null` | |
| `max_height` | `integer \| null` | |
| `max_fps` | `number \| null` | |
| `deinterlace` | `boolean` | |
| `tone_map` | `boolean` | |
| `burn_subtitle_index` | `integer \| null` | |
| `reasons` | `string[]` | reason codes (`PlanInfo.reasons` has the sentences) |

### Object: TrackState

| Field | Type | Notes |
|---|---|---|
| `available` | `Track[]` | tracks of the current item |
| `audio_id` | `string \| null` | |
| `subtitle_id` | `string \| null` | null: subtitles off |
| `subtitle_delay_ms` | `integer` | |

### Object: Track

| Field | Type | Notes |
|---|---|---|
| `id` | `string` | `a:<n>`, `s:<n>`, `x:<n>` |
| `kind` | `TrackKind` | |
| `codec` | `string` | |
| `language` | `string \| null` | |
| `title` | `string \| null` | |
| `channels` | `integer \| null` | audio only |
| `default` | `boolean` | |
| `forced` | `boolean` | |
| `hearing_impaired` | `boolean` | |
| `external` | `boolean` | a separate subtitle file (its name is not sent) |
| `needs_burn_in` | `boolean` | bitmap subtitle: shown by re-encoding the video |

### Object: Settings

The web view: `ffmpeg_path`, `temp_dir`, `web_roots`, `web_bind` and `web_port` are left out (7.1). Only the fields of the allow-list (7.7) can be changed from the web.

| Field | Type | Notes |
|---|---|---|
| `audio_languages` | `string[]` | editable |
| `subtitle_languages` | `string[]` | editable |
| `subtitles_enabled` | `boolean` | editable |
| `web_interface_enabled` | `boolean` | |
| `resume_on_play` | `boolean` | editable |
| `connect_last_device` | `boolean` | editable |
| `on_quit` | `OnQuit` | editable |
| `theme` | `Theme` | the desktop's theme; the web remote keeps its own |
| `ui_style` | `UiStyle` | the desktop's visual style; not editable from the web |
| `video_quality` | `VideoQuality` | editable |
| `hardware_accel` | `HardwareAccel` | |
| `server_port_first` | `integer` | |
| `server_port_last` | `integer` | |
| `temp_cap_gib` | `number` | |
| `subtitle_style` | `SubtitleStyle` | editable (send the whole style) |
| `web_stream_autostart` | `boolean` | start playing a sent web stream when the TV is idle (desktop-only) |
| `web_stream_auto_next` | `boolean` | editable |
| `web_stream_show_tab` | `boolean` | briefly show the episode tab when switching episodes (desktop-only) |

### Object: SubtitleStyle

| Field | Type | Notes |
|---|---|---|
| `font_scale` | `number` | 0.5 to 3.0 |
| `foreground_color` | `string` | `#RRGGBBAA` |
| `edge_type` | `EdgeType` | |
| `edge_color` | `string` | `#RRGGBBAA` |
| `font_family` | `FontFamily \| null` | null: the TV's own font |
| `font_style` | `FontStyle` | |
| `background_color` | `string` | `#RRGGBBAA` |
| `position_percent` | `integer \| null` | 0 to 90, top of the cue from the top; null: the TV's place |

### Object: BrowseRoot

| Field | Type | Notes |
|---|---|---|
| `id` | `integer` | value for `root` |
| `name` | `string` | folder name only |

### Object: BrowsePage

| Field | Type | Notes |
|---|---|---|
| `root` | `integer` | |
| `path` | `string` | below the root, `/`-separated |
| `entries` | `BrowseEntry[]` | this page |
| `offset` | `integer` | |
| `total` | `integer` | entries in the folder (capped, see `truncated`) |
| `truncated` | `boolean` | the folder holds more than could be read |
| `durations_pending` | `boolean` | (M7.23.4, additive) true while the server still looks up the duration of a `media` entry of this page in the background; fetch the page again a little later. Absent in older servers: read as false |

### Object: BrowseEntry

| Field | Type | Notes |
|---|---|---|
| `name` | `string` | |
| `path` | `string` | below the root: send it back as `path` |
| `kind` | `EntryKind` | |
| `size` | `integer \| null` | bytes; null for folders |
| `duration` | `number \| null` | (M7.23.4, additive) seconds, for a `media` file whose duration the server knows (played, in a playlist, or probed in the background); null otherwise, always null for other kinds. Absent in older servers: read as null |

### Web object: Error

The `error` object of 4 and of `reply` frames: `code: string`, `message: string`, `field: string | null`, and `retry_after_s: integer` with `login_throttled`.

## 12. Enums

| Enum | Values |
|---|---|
| `PlayerState` | `disconnected`, `connecting`, `idle`, `loading`, `buffering`, `playing`, `paused`, `finished` |
| `PlayMode` | `direct`, `remux`, `audio_transcode`, `video_transcode` |
| `TrackKind` | `audio`, `subtitle` |
| `RepeatMode` | `off`, `all`, `one` |
| `SortKey` | `title`, `path`, `duration` |
| `OnQuit` | `stop`, `leave_playing` |
| `Theme` | `system`, `light`, `dark` |
| `UiStyle` | `default`, `glass` |
| `VideoQuality` | `fast`, `balanced`, `quality` |
| `HardwareAccel` | `off`, `auto`, `vaapi`, `nvenc`, `qsv` |
| `EdgeType` | `NONE`, `OUTLINE`, `DROP_SHADOW`, `RAISED`, `DEPRESSED` |
| `FontFamily` | `SANS_SERIF`, `MONOSPACED_SANS_SERIF`, `SERIF`, `MONOSPACED_SERIF`, `CASUAL`, `CURSIVE`, `SMALL_CAPITALS` |
| `FontStyle` | `NORMAL`, `BOLD`, `ITALIC`, `BOLD_ITALIC` |
| `EntryKind` | `dir`, `media`, `playlist`, `other` |
| `ThumbnailStatus` | `pending`, `ready`, `unavailable` |
| `HdrFormat` | `none`, `hdr10`, `hlg`, `dolby_vision` |
| `ExtensionStatus` | `not_connected`, `disconnected`, `off`, `connected`, `unavailable` |
| `WebStreamPhase` | `idle`, `ready`, `loading`, `playing`, `switching`, `needs_click`, `needs_browser`, `needs_tab`, `needs_pick`, `refreshing` |
| `SwitchStep` | `opened`, `capturing`, `starting` |
| `PlaybackSource` | `queue`, `web_stream` |

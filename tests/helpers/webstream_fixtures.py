"""Local two-origin fixture site for unpacked-extension Playwright tests (FT2.4).

Serves generated media from ``tests/media/webstream/`` (built by ``scripts/make_fixtures.py``) on
two separate loopback origins:

- ``site_origin`` (``http://127.0.0.1:<port_a>``): episode pages, metadata, server switcher,
  episode lists, decoys, posters and favicons.
- ``player_origin`` (``http://localhost:<port_b>``): cross-origin player iframes and media files.

No real site names, no external network calls.
"""

import asyncio
import json
import mimetypes
import threading
from pathlib import Path
from typing import Any

from aiohttp import web

ROOT = Path(__file__).resolve().parents[2]
MEDIA_DIR = ROOT / "tests" / "media" / "webstream"

_MINI_HLS_JS = """
class MiniHls {
  constructor(video, master) {
    this.video = video;
    this.master = new URL(master, location.href).href;
    this.stopped = false;
  }
  stop() { this.stopped = true; }
  load() {
    this.ready = (async () => {
      const m = await (await fetch(this.master)).text();
      const lines = m.split(/\\r?\\n/);
      const i = lines.findIndex((l) => l.startsWith("#EXT-X-STREAM-INF"));
      const cm = /CODECS="([^"]+)"/.exec(lines[i] || "");
      this.codecs = cm ? cm[1] : "avc1.42c01e,mp4a.40.2";
      this.media = new URL(lines[i + 1].trim(), this.master).href;
      const p = (await (await fetch(this.media)).text()).split(/\\r?\\n/);
      const mapLine = p.find((l) => l.startsWith("#EXT-X-MAP"));
      this.init = new URL(/URI="([^"]+)"/.exec(mapLine)[1], this.media).href;
      this.segs = p
        .filter((l) => l && !l.startsWith("#"))
        .map((l) => new URL(l.trim(), this.media).href);
    })();
    return this.ready;
  }
  attach() {
    const ms = new MediaSource();
    this.video.src = URL.createObjectURL(ms);
    ms.addEventListener("sourceopen", async () => {
      await this.ready;
      if (this.stopped) return;
      const sb = ms.addSourceBuffer(`video/mp4; codecs="${this.codecs}"`);
      const append = async (url) => {
        if (this.stopped) return;
        const buf = await (await fetch(url)).arrayBuffer();
        if (this.stopped) return;
        sb.appendBuffer(buf);
        await new Promise((r) => sb.addEventListener("updateend", r, { once: true }));
      };
      await append(this.init);
      for (const s of this.segs) {
        if (this.stopped) return;
        await append(s);
      }
      if (!this.stopped && ms.readyState === "open") ms.endOfStream();
    }, { once: true });
  }
}
"""


def _mime_for(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".m3u8":
        return "application/vnd.apple.mpegurl"
    if ext == ".vtt":
        return "text/vtt; charset=utf-8"
    if ext in (".m4s", ".mp4"):
        return "video/mp4"
    if ext == ".png":
        return "image/png"
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


# BF7.4 boundaries: episode link hrefs per case (episode N is the Nth link).
CARRY_LINKS: dict[str, list[str]] = {
    "link-sets-audio": ["?ep=1&audio=sub", "?ep=2&audio=sub"],
    "relative-absolute": [
        "?ep=1",
        "/watch/carry/relative-absolute?ep=2",
        "{site}/watch/carry/x?ep=3",
    ],
    "other-path": ["/watch/other-show?ep=1", "/watch/other-show?ep=2"],
    "other-host": ["{player}/watch/carry/x?ep=1", "{player}/watch/carry/x?ep=2", "?ep=3", "?ep=4"],
    "encoded": ["?ep=1&name=caf%C3%A9+x%20y", "?ep=2&name=caf%C3%A9+x%20y"],
    "episode-param": ["?episode=1", "?episode=2"],
    "upper-ep": ["?EP=1", "?EP=2"],
    "fragment": ["?ep=1#player", "?ep=2#player"],
    "path": ["/watch/show/1", "/watch/show/2"],
}

# BF7.1.3 decoys: each case's body after the <h1>; the expected poster is named in the test.
COVER_DECOYS: dict[str, str] = {
    # A cover class on a wide image is not a cover: the plain portrait near the title wins.
    "wide-class": """
    <img src="/img/a/plain.png?s=210x315" width="140" height="210">
    <img class="w-full object-cover" src="/img/a/wide.png?s=480x270" width="320" height="180">""",
    # A cover class on an image too small in natural size is skipped.
    "tiny-natural": """
    <img src="/img/a/plain.png?s=210x315" width="140" height="210">
    <img class="object-cover" src="/img/a/tiny.png?s=100x150" width="68" height="102">""",
    # Class tier before path tier; within the class tier the image nearest the title wins.
    "nearest": """
    <img src="/img/x/covers/p.png?s=250x375" width="68" height="102">
    <img class="cover-near" src="/img/a/near.png?s=220x330" width="68" height="102">
    <img src="/img/a/plain.png?s=210x315" width="200" height="300">
    <div style="margin-top: 900px">
      <img class="cover-far" src="/img/a/far.png?s=240x360" width="200" height="300">
    </div>""",
    # Cover-classed portraits in header/nav/aside/footer or over the player never count.
    "regions": """
    <div style="position: relative">
      <img class="cover" src="/img/a/over.png?s=248x372" width="68" height="102"
           style="position: absolute; left: 20px; top: -240px; z-index: 2">
    </div>
    <img src="/img/a/plain.png?s=210x315" width="140" height="210">
    <header><img class="cover" src="/img/a/h.png?s=241x361" width="68" height="102"></header>
    <nav><img class="cover" src="/img/a/n.png?s=242x363" width="68" height="102"></nav>
    <aside><img class="cover" src="/img/a/s.png?s=244x366" width="68" height="102"></aside>
    <footer><img class="cover" src="/img/a/f.png?s=246x369" width="68" height="102"></footer>""",
    # /discover/, /recover/ and a file named cover.png are not "cover" path segments.
    "no-segment": """
    <img src="/img/discover/a.png?s=241x361" width="60" height="90">
    <img src="/img/recover/b.png?s=242x363" width="60" height="90">
    <img src="/img/x/cover.png?s=244x366" width="60" height="90">""",
    # A small image under a /covers/ segment is a cover (path tier) and beats og:image.
    "path-only": """
    <img src="/img/x/covers/c.png?s=248x372" width="60" height="90">""",
    # JSON-LD still comes before any hint.
    "jsonld": """
    <img class="object-cover" src="/img/a/near.png?s=220x330" width="68" height="102">""",
    # BF7.3.2, the real miruro page: JSON-LD TVSeries.image is the show's wide banner, og:image
    # too; the small object-cover image under /cover/ must win over both.
    "jsonld-banner": """
    <img src="/img/file/anilistcdn/media/anime/cover/large/bx172192.png" alt=""
         width="68" height="102" loading="lazy" decoding="async"
         class="size-full object-cover svelte-1sw9d0m">""",
    # BF7.3.2 boundaries: a square JSON-LD image is not wider than tall and still wins; a wide
    # partOfSeries.image is skipped like a wide TVSeries.image; with no portrait image on the
    # page a wide JSON-LD image falls through to og:image.
    "jsonld-square": """
    <img class="object-cover" src="/img/a/near.png?s=220x330" width="68" height="102">""",
    "jsonld-part-banner": """
    <img class="object-cover" src="/img/a/near.png?s=220x330" width="68" height="102">""",
    "jsonld-banner-only": "",
    # A hidden (display: none) cover is skipped.
    "hidden": """
    <img class="cover" src="/img/a/hidden.png?s=250x375" width="68" height="102"
         style="display: none">
    <img src="/img/a/plain.png?s=210x315" width="140" height="210">""",
}


class FixtureSite:
    """Two-origin aiohttp test site running on its own daemon asyncio thread."""

    def __init__(self, media_dir: Path = MEDIA_DIR) -> None:
        self.media_dir = media_dir
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self._runners: list[web.AppRunner] = []
        self.site_port = 0
        self.player_port = 0
        self._call(self._start())

    @property
    def site_origin(self) -> str:
        return f"http://127.0.0.1:{self.site_port}"

    @property
    def player_origin(self) -> str:
        return f"http://localhost:{self.player_port}"

    def _call(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    async def _start(self) -> None:
        site_app = web.Application()
        site_app.router.add_get("/watch/starfall-academy/{ep}", self._episode_page)
        site_app.router.add_get("/watch/preroll", self._preroll_page)
        site_app.router.add_get("/watch/plain", self._plain_page)
        site_app.router.add_get("/watch/page-choice", self._page_choice_page)
        site_app.router.add_get("/watch/drm-hls", self._drm_hls_page)
        site_app.router.add_get("/watch/drm-eme", self._drm_eme_page)
        site_app.router.add_get("/watch/fullscreen", self._fullscreen_page)
        site_app.router.add_get("/watch/portrait-img", self._portrait_img_page)
        site_app.router.add_get("/watch/cover-hint", self._cover_hint_page)
        site_app.router.add_get("/img/{path:.+}", self._serve_cover_image)
        site_app.router.add_get("/watch/cover-decoys/{case}", self._cover_decoys_page)
        site_app.router.add_get("/watch/polled-ad-flood", self._polled_ad_flood_page)
        site_app.router.add_get("/watch/iframe-nav", self._iframe_nav_page)
        site_app.router.add_get("/watch/edge-cases", self._edge_cases_page)
        site_app.router.add_get("/watch/carry-params", self._carry_params_page)
        site_app.router.add_get("/watch/carry/{case}", self._carry_case_page)
        site_app.router.add_get("/watch/card-titles", self._card_titles_page)
        site_app.router.add_get("/watch/buttons-only", self._buttons_only_page)
        site_app.router.add_get("/watch/dash-drm", self._dash_drm_page)
        site_app.router.add_get("/watch/unfetched-child-drm", self._unfetched_child_drm_page)
        site_app.router.add_get("/sub/bom.srt", self._serve_bom_srt)
        site_app.router.add_get("/sub/bom.ass", self._serve_bom_ass)
        site_app.router.add_get("/media/clear_aes/master.m3u8", self._serve_clear_aes_master)
        site_app.router.add_get("/media/clear_aes/stream.m3u8", self._serve_clear_aes_stream)
        site_app.router.add_get("/media/drm.mpd", self._serve_drm_mpd)
        site_app.router.add_get("/media/bad.svg", self._serve_bad_svg)
        site_app.router.add_get("/media/poster_excluded.png", self._serve_excluded_poster)
        site_app.router.add_get("/watch/no-stream-video", self._no_stream_video_page)
        site_app.router.add_get("/watch/same-path-flood", self._same_path_flood_page)
        site_app.router.add_get("/watch/ct-only-near-max", self._ct_only_near_max_page)
        site_app.router.add_get("/watch/many-tracks", self._many_tracks_page)
        site_app.router.add_get("/watch/trusted-click", self._trusted_click_page)
        site_app.router.add_get("/watch/next-control", self._next_control_page)
        site_app.router.add_get("/watch/no-next-control", self._no_next_control_page)
        site_app.router.add_get("/stream/no-ext-master", self._serve_no_ext_master)
        site_app.router.add_get("/stream/no-ext-media", self._serve_no_ext_media)
        site_app.router.add_get("/beacon", self._serve_beacon)
        site_app.router.add_get("/no-video", self._no_video_page)
        site_app.router.add_get("/media/{path:.+}", self._serve_media)
        site_app.router.add_get("/minihls.js", self._serve_minihls)

        player_app = web.Application()
        player_app.router.add_get("/player/hls", self._player_hls)
        player_app.router.add_get("/player/preroll", self._player_preroll)
        player_app.router.add_get("/player/polled-ad-flood", self._player_polled_ad_flood)
        player_app.router.add_get("/player/same-path-flood", self._player_same_path_flood)
        player_app.router.add_get("/media/same-path.m3u8", self._serve_same_path_master)
        player_app.router.add_get("/player/plain", self._player_plain)
        player_app.router.add_get("/player/trusted", self._player_trusted)
        player_app.router.add_get("/player/drm-hls", self._player_drm_hls)
        player_app.router.add_get("/media/{path:.+}", self._serve_media)
        player_app.router.add_get("/minihls.js", self._serve_minihls)

        site_runner = web.AppRunner(site_app, access_log=None)
        await site_runner.setup()
        await web.TCPSite(site_runner, "127.0.0.1", 0).start()
        self.site_port = int(site_runner.addresses[0][1])
        self._runners.append(site_runner)

        player_runner = web.AppRunner(player_app, access_log=None)
        await player_runner.setup()
        await web.TCPSite(player_runner, "127.0.0.1", 0).start()
        self.player_port = int(player_runner.addresses[0][1])
        self._runners.append(player_runner)

    async def _stop(self) -> None:
        for runner in self._runners:
            await runner.cleanup()
        self._runners.clear()

    def close(self) -> None:
        self._call(self._stop())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()

    async def _serve_minihls(self, _request: web.Request) -> web.Response:
        return web.Response(
            text=_MINI_HLS_JS,
            content_type="application/javascript",
            headers={"Access-Control-Allow-Origin": "*"},
        )

    async def _serve_media(self, request: web.Request) -> web.Response:
        rel = request.match_info["path"]
        candidate = (self.media_dir / rel).resolve()
        root = self.media_dir.resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise web.HTTPNotFound()
        return web.Response(
            body=candidate.read_bytes(),
            headers={
                "Content-Type": _mime_for(candidate),
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def _episode_page(self, request: web.Request) -> web.Response:
        ep = int(request.match_info["ep"])
        titles = {1: "Arrival", 7: "The Quiet Comet", 8: "Eclipse Drill"}
        ep_title = titles.get(ep, f"Chapter {ep}")
        ld = {
            "@context": "https://schema.org",
            "@type": "TVEpisode",
            "name": ep_title,
            "episodeNumber": ep,
            "partOfSeason": {"@type": "TVSeason", "seasonNumber": 1},
            "partOfSeries": {
                "@type": "TVSeries",
                "name": "Starfall Academy",
                "image": "/media/poster_portrait.png",
            },
        }
        items = "".join(
            f'<li><a href="/watch/starfall-academy/{n}?audio=dub"'
            f"{' aria-current=page' if n == ep else ''}>"
            f"Episode {n}: {titles[n]}</a></li>"
            for n in (1, 7, 8)
        )
        html = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Starfall Academy - Episode {ep} | StreamExample</title>
  <link rel="icon" href="/media/favicon.png">
  <script type="application/ld+json">{json.dumps(ld)}</script>
</head>
<body>
  <a href="#main">Skip to content</a>
  <main id="main">
    <h1>Starfall Academy</h1>
    <iframe id="player" src="{self.player_origin}/player/hls"
            width="640" height="360" allow="autoplay; fullscreen"></iframe>
    <div class="server-picker">
      <h3>Server</h3>
      <button type="button" aria-pressed="true">HD-1</button>
      <button type="button" aria-pressed="false">HD-2</button>
    </div>
    <ul class="episodes">{items}</ul>
    <video id="ad-decoy" width="240" height="135" muted autoplay playsinline></video>
    <video id="preview-decoy" width="160" height="90" src="/media/preview.mp4"
           muted autoplay playsinline></video>
  </main>
  <script src="/minihls.js"></script>
  <script>
    const ad = document.getElementById("ad-decoy");
    const hls = new MiniHls(ad, "/media/ad/master.m3u8");
    hls.load();
    hls.attach();
    ad.play().catch(() => {{}});
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _player_hls(self, _request: web.Request) -> web.Response:
        html = """<!doctype html>
<html>
<body style="margin:0;background:#000">
  <video id="v" width="640" height="360" muted autoplay playsinline controls>
    <track kind="subtitles" srclang="en" label="English" src="/media/subs_en.vtt" default>
  </video>
  <script src="/minihls.js"></script>
  <script>
    const v = document.getElementById("v");
    const hls = new MiniHls(v, "/media/main/master.m3u8");
    hls.load();
    hls.attach();
    fetch("/media/subs_fr.vtt").catch(() => {});
    fetch("/media/thumbs.vtt").catch(() => {});
    v.play().catch(() => {});
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _preroll_page(self, _request: web.Request) -> web.Response:
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Preroll Show - Episode 2</title></head>
<body>
  <iframe id="player" src="{self.player_origin}/player/preroll"
          width="640" height="360" allow="autoplay"></iframe>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _player_preroll(self, _request: web.Request) -> web.Response:
        # Plays ad first, switches to main, then keeps polling ad master with 0 new ad segments (T1)
        html = """<!doctype html>
<html>
<body style="margin:0;background:#000">
  <video id="v" width="640" height="360" muted autoplay playsinline controls></video>
  <script src="/minihls.js"></script>
  <script>
    (async () => {
      const v = document.getElementById("v");
      const ad = new MiniHls(v, "/media/ad/master.m3u8");
      await ad.load();
      ad.attach();
      await v.play().catch(() => {});
      await new Promise((r) => setTimeout(r, 300));
      ad.stop();
      const main = new MiniHls(v, "/media/main/master.m3u8");
      await main.load();
      main.attach();
      await v.play().catch(() => {});
      document.body.dataset.mainReady = "1";
      // Poll ad master repeatedly without fetching new ad segments (FT2.1 T1 attack)
      setInterval(() => fetch("/media/ad/master.m3u8?poll=" + Date.now()).catch(() => {}), 300);
    })();
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _plain_page(self, _request: web.Request) -> web.Response:
        html = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Harbor Lights</title>
  <meta property="og:title" content="Harbor Lights">
  <meta property="og:image" content="/media/poster_wide.png">
</head>
<body>
  <main>
    <h1>Harbor Lights</h1>
    <video id="v" width="640" height="360" src="/media/plain.mp4"
         muted autoplay playsinline controls>
      <track kind="subtitles" srclang="en" label="English" src="/media/subs_en.vtt" default>
      <track kind="subtitles" srclang="xx" label="Sprite Thumbs" src="/media/thumbs.vtt">
    </video>
  </main>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _page_choice_page(self, _request: web.Request) -> web.Response:
        # BF7.5: the player plays the non-default "Japanese" rendition (its playlist and segments
        # are fetched after the master; "English" is DEFAULT=YES) and draws its own captions from
        # a fetched French file (no <track>, so no native track shows).
        html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Page Choice</title></head>
<body>
  <main>
    <h1>Page Choice</h1>
    <video id="v" width="640" height="360" muted autoplay playsinline controls></video>
  </main>
  <script src="/minihls.js"></script>
  <script>
    const v = document.getElementById("v");
    const hls = new MiniHls(v, "/media/main/master.m3u8");
    hls.load().then(async () => {
      await fetch("/media/main/v_low.m3u8");
      await fetch("/media/main/init_low.mp4");
      await fetch("/media/main/seg_low_000.m4s");
      await fetch("/media/subs_fr.vtt");
      document.body.dataset.fetched = "1";
    });
    hls.attach();
    v.play().catch(() => {});
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _drm_hls_page(self, _request: web.Request) -> web.Response:
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Protected Movie</title></head>
<body>
  <iframe id="player" src="{self.player_origin}/player/drm-hls"
          width="640" height="360" allow="autoplay"></iframe>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _player_drm_hls(self, _request: web.Request) -> web.Response:
        html = """<!doctype html>
<html>
<body style="margin:0;background:#000">
  <video id="v" width="640" height="360" muted autoplay playsinline controls></video>
  <script src="/minihls.js"></script>
  <script>
    const v = document.getElementById("v");
    const hls = new MiniHls(v, "/media/drm/master.m3u8");
    hls.load();
    hls.attach();
    v.play().catch(() => {});
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _drm_eme_page(self, _request: web.Request) -> web.Response:
        html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Encrypted Film</title></head>
<body>
  <video id="v" width="640" height="360" src="/media/plain.mp4"
         muted autoplay playsinline controls></video>
  <script>
    const v = document.getElementById("v");
    v.addEventListener("playing", () => v.dispatchEvent(new Event("encrypted")), { once: true });
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _fullscreen_page(self, _request: web.Request) -> web.Response:
        html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Fullscreen Test</title></head>
<body>
  <div id="box" style="width:640px;height:360px;background:#000">
    <video id="v" width="640" height="360" src="/media/plain.mp4"
         muted autoplay playsinline controls></video>
  </div>
  <button id="fs-box" type="button"
          onclick="document.getElementById('box').requestFullscreen()">Box FS</button>
  <button id="fs-vid" type="button"
          onclick="document.getElementById('v').requestFullscreen()">Vid FS</button>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _portrait_img_page(self, _request: web.Request) -> web.Response:
        # No JSON-LD and no og:image: poster comes from the portrait <img> near <h1> (design 4.3a)
        html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Clockwork Valley - Episode 3</title></head>
<body>
  <header><img src="/media/poster_portrait.png" width="120" height="180" alt="header logo"></header>
  <main>
    <h1>Clockwork Valley</h1>
    <img id="cover" src="/media/poster_portrait.png" width="140" height="210" alt="cover">
    <video id="v" width="640" height="360" src="/media/plain.mp4"
         muted autoplay playsinline controls></video>
  </main>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _cover_hint_page(self, _request: web.Request) -> web.Response:
        # Shaped like the miruro watch page of BF7: the show's cover is shown small (68x102) with
        # Tailwind's object-cover class and an AniList-like /cover/ src path; larger portrait
        # decoys sit nearer the title, a wide object-cover banner and a small /discover/ image
        # must not count as covers, and og:image is a wide still.
        html = """<!doctype html>
<html>
<head>
  <meta charset="utf-8"><title>Harbor Lights - Episode 11</title>
  <meta property="og:image" content="/media/poster_wide.png">
</head>
<body>
  <main>
    <h1>Harbor Lights</h1>
    <img id="decoy" src="/media/poster_portrait.png" width="140" height="210" alt="">
    <img class="w-full object-cover" src="/img/banner/wide.png" width="320" height="180" alt="">
    <img src="/img/discover/tall.png" width="60" height="90" alt="">
    <video id="v" width="640" height="360" src="/media/plain.mp4"
         muted autoplay playsinline controls></video>
    <div style="margin-top: 400px">
      <img src="/img/file/anilistcdn/media/anime/cover/large/bx172192.png" alt=""
           width="68" height="102" loading="lazy" decoding="async"
           class="size-full object-cover svelte-1sw9d0m">
    </div>
  </main>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _serve_cover_image(self, request: web.Request) -> web.Response:
        from script_modules import load_script

        mf = load_script("make_fixtures")
        path = request.match_info["path"]
        sizes = {"banner/wide.png": (480, 270), "discover/tall.png": (260, 390)}
        size = sizes.get(path, (230, 326))
        if "s" in request.query:  # ?s=WxH: a distinct natural size to tell images apart
            w, h = request.query["s"].split("x")
            size = (int(w), int(h))
        return web.Response(
            body=mf.png_bytes(*size, (40, 120, 200)),
            headers={"Content-Type": "image/png", "Access-Control-Allow-Origin": "*"},
        )

    async def _cover_decoys_page(self, request: web.Request) -> web.Response:
        case = request.match_info["case"]
        body = COVER_DECOYS.get(case)
        if body is None:
            raise web.HTTPNotFound()
        ld_image = {
            "jsonld": "/media/poster_portrait.png",
            "jsonld-banner": "/img/banner/wide.png",
            "jsonld-banner-only": "/img/banner/wide.png",
            "jsonld-square": "/img/ld/square.png?s=300x300",
        }
        ld = ""
        if case in ld_image:
            ld = (
                '<script type="application/ld+json">{"@context": "https://schema.org",'
                ' "@type": "TVSeries", "name": "Harbor Lights",'
                f' "image": "{ld_image[case]}"}}</script>'
            )
        elif case == "jsonld-part-banner":
            ld = (
                '<script type="application/ld+json">{"@context": "https://schema.org",'
                ' "@type": "TVEpisode", "name": "Episode 2", "partOfSeries": {"@type":'
                ' "TVSeries", "name": "Harbor Lights", "image": "/img/banner/wide.png"}}</script>'
            )
        html = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8"><title>Harbor Lights - Episode 2</title>
  <meta property="og:image" content="/media/poster_wide.png">
  <style>img, video {{ display: block; }}</style>
  {ld}
</head>
<body>
  <main>
    <h1>Harbor Lights</h1>
    <video id="v" width="640" height="360" src="/media/plain.mp4"
         muted autoplay playsinline controls></video>{body}
  </main>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _no_video_page(self, _request: web.Request) -> web.Response:
        return web.Response(
            text=(
                "<!doctype html><html><head><title>Notes</title></head>"
                "<body><p>No video here.</p></body></html>"
            ),
            content_type="text/html",
        )

    async def _serve_bom_srt(self, _request: web.Request) -> web.Response:
        body = "\ufeff1\r\n00:00:01,000 --> 00:00:03,000\r\nHello from SRT\r\n"
        return web.Response(
            body=body.encode("utf-8"),
            headers={
                "Content-Type": "text/plain; charset=utf-8",
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def _serve_bom_ass(self, _request: web.Request) -> web.Response:
        body = (
            "\ufeff[Script Info]\nTitle: Test\n\n"
            "[Events]\nDialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,Hello ASS\n"
        )
        return web.Response(
            body=body.encode("utf-8"),
            headers={
                "Content-Type": "text/plain; charset=utf-8",
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def _serve_clear_aes_master(self, _request: web.Request) -> web.Response:
        text = (
            "#EXTM3U\n#EXT-X-VERSION:7\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=320x180,CODECS="avc1.42c01e,mp4a.40.2"\n'
            "stream.m3u8\n"
        )
        return web.Response(
            text=text,
            headers={
                "Content-Type": "application/vnd.apple.mpegurl",
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def _serve_clear_aes_stream(self, _request: web.Request) -> web.Response:
        text = (
            "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:2\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="/media/clear.key",KEYFORMAT="identity"\n'
            '#EXT-X-MAP:URI="../main/init_low.mp4"\n'
            "#EXTINF:2.0,\n../main/seg_low_000.m4s\n#EXT-X-ENDLIST\n"
        )
        return web.Response(
            text=text,
            headers={
                "Content-Type": "application/vnd.apple.mpegurl",
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def _serve_drm_mpd(self, _request: web.Request) -> web.Response:
        xml = (
            '<?xml version="1.0"?><MPD><Period><AdaptationSet>'
            '<ContentProtection schemeIdUri="urn:uuid:00000000-0000-0000-0000-000000000001"/>'
            "</AdaptationSet></Period></MPD>"
        )
        return web.Response(
            text=xml,
            headers={"Content-Type": "application/dash+xml", "Access-Control-Allow-Origin": "*"},
        )

    async def _serve_bad_svg(self, _request: web.Request) -> web.Response:
        return web.Response(
            text='<svg xmlns="http://www.w3.org/2000/svg" width="200" height="300"></svg>',
            headers={"Content-Type": "image/svg+xml", "Access-Control-Allow-Origin": "*"},
        )

    async def _serve_excluded_poster(self, _request: web.Request) -> web.Response:
        # Larger portrait PNG (260x390) placed inside excluded regions (<nav>, <aside>,
        # overlapping <video>) so picking it would produce (260, 390) instead of (200, 300).
        from script_modules import load_script

        mf = load_script("make_fixtures")
        return web.Response(
            body=mf.png_bytes(260, 390, (200, 40, 40)),
            headers={"Content-Type": "image/png", "Access-Control-Allow-Origin": "*"},
        )

    async def _no_stream_video_page(self, _request: web.Request) -> web.Response:
        # Playing <video> fed by canvas.captureStream() (no HTTP URL or playlist) -> B4 after 3 s.
        html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Canvas Stream</title></head>
<body>
  <canvas id="c" width="320" height="180"></canvas>
  <video id="v" width="640" height="360" muted autoplay playsinline controls></video>
  <script>
    const c = document.getElementById("c");
    const ctx = c.getContext("2d");
    ctx.fillStyle = "#123456";
    ctx.fillRect(0, 0, 320, 180);
    const v = document.getElementById("v");
    v.srcObject = c.captureStream(10);
    v.play().catch(() => {});
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _polled_ad_flood_page(self, _request: web.Request) -> web.Response:
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Ad Flood Show - Episode 4</title></head>
<body>
  <iframe id="player" src="{self.player_origin}/player/polled-ad-flood"
          width="640" height="360" allow="autoplay"></iframe>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _player_polled_ad_flood(self, _request: web.Request) -> web.Response:
        # Loads main HLS once, then fires 45 unique polled ad-master URLs (0 ad segments).
        html = """<!doctype html>
<html>
<body style="margin:0;background:#000">
  <video id="v" width="640" height="360" muted autoplay playsinline controls></video>
  <script src="/minihls.js"></script>
  <script>
    (async () => {
      const v = document.getElementById("v");
      const main = new MiniHls(v, "/media/main/master.m3u8");
      await main.load();
      main.attach();
      await v.play().catch(() => {});
      for (let i = 1; i <= 45; i++) {
        await fetch("/media/ad/master.m3u8?poll=" + i);
      }
      document.body.dataset.floodDone = "1";
    })();
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _iframe_nav_page(self, _request: web.Request) -> web.Response:
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Iframe Nav Show - Episode 5</title></head>
<body>
  <iframe id="player" src="{self.player_origin}/player/hls"
          width="640" height="360" allow="autoplay"></iframe>
  <button id="switch" type="button"
          onclick="document.getElementById('player').src='{self.player_origin}/player/plain'">
    Switch</button>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _player_plain(self, _request: web.Request) -> web.Response:
        html = """<!doctype html>
<html>
<body style="margin:0;background:#000">
  <video id="v" width="640" height="360" src="/media/plain.mp4"
         muted autoplay playsinline controls></video>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _edge_cases_page(self, _request: web.Request) -> web.Response:
        # Non-numeric episode order, duplicate fragment URLs, space-separated title,
        # constant query param, year-prefixed nav, <select> server picker, BOM SRT/ASS,
        # duplicate subtitle URL, broken SVG JSON-LD falling back to portrait <img> near
        # full-width <h1> (ignoring <aside> and overlapping-<video> portraits), compact video,
        # sub-threshold videos (199x112, 200x111), and click-propagation trap.
        ld = {
            "@context": "https://schema.org",
            "@type": "TVSeries",
            "name": "Nebula Drift",
            "image": "/media/bad.svg",
        }
        html = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Nebula Drift | Example</title>
  <script type="application/ld+json">{json.dumps(ld)}</script>
  <style>
    body {{ margin: 0; }}
    .layout {{ display: flex; gap: 12px; }}
    h1 {{ width: 100%; margin: 8px 0; }}
    .wrap {{ position: relative; width: 320px; height: 180px; }}
    .overlap {{ position: absolute; left: 0; top: 0; width: 120px; height: 180px; }}
  </style>
</head>
<body>
  <div class="layout">
    <nav aria-label="Main navigation">
      <a href="/news/2026">2026 News</a>
      <img src="/media/poster_excluded.png" width="180" height="270" alt="nav-img">
    </nav>
    <aside>
      <img src="/media/poster_excluded.png" width="200" height="300" alt="aside-img">
    </aside>
    <main style="flex:1">
      <h1>Nebula Drift</h1>
      <img id="near-cover" src="/media/poster_portrait.png" width="120" height="180" alt="cover">
      <div id="click-trap" class="wrap">
        <img class="overlap" src="/media/poster_excluded.png" width="160" height="240" alt="ov">
        <video id="v" width="320" height="180" src="/media/plain.mp4"
               muted autoplay playsinline controls>
          <track kind="subtitles" srclang="en" label="English" src="/media/subs_en.vtt" default>
        </video>
      </div>
      <video id="too-narrow" width="199" height="112" src="/media/preview.mp4"
             muted autoplay playsinline></video>
      <video id="too-short" width="200" height="111" src="/media/preview.mp4"
             muted autoplay playsinline></video>
      <label for="srv">Server</label>
      <select id="srv"><option>Mirror-A</option><option selected>Mirror-B</option></select>
      <ul class="eps">
        <li><a href="#skip">Skip to content</a></li>
        <li><a href="/watch/edge-cases?ep=12&audio=dub">12</a></li>
        <li><a href="/watch/edge-cases?ep=11&audio=dub">11</a></li>
        <li><a href="/watch/edge-cases?ep=1&audio=dub#top">1 Arrival</a></li>
        <li><a href="/watch/edge-cases?ep=1&audio=dub#comments">1 Arrival</a></li>
        <li><a href="/watch/edge-cases?ep=7&audio=dub"
               aria-current="page">7 The Quiet Comet</a></li>
      </ul>
    </main>
  </div>
  <script>
    window.__parentClicks = 0;
    document.getElementById("click-trap").addEventListener("click", () => window.__parentClicks++);
    fetch("/media/subs_en.vtt").catch(() => {{}});
    fetch("/sub/bom.srt").catch(() => {{}});
    fetch("/sub/bom.ass").catch(() => {{}});
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _carry_params_page(self, _request: web.Request) -> web.Response:
        # BF7.4: episode links carry only the episode (and their own server=2); the page URL
        # holds the user's choice (audio=dub, server=1), which a switch must keep.
        items = "".join(
            f'<li><a href="/watch/carry-params?ep={n}&server=2"'
            f"{' aria-current=page' if n == 11 else ''}>Episode {n}</a></li>"
            for n in (1, 11, 12)
        )
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Dub Show - Episode 11</title></head>
<body>
  <main>
    <h1>Dub Show</h1>
    <video id="v" width="640" height="360" src="/media/plain.mp4"
           muted autoplay playsinline controls></video>
    <ul class="eps">{items}</ul>
  </main>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _card_titles_page(self, _request: web.Request) -> web.Response:
        # Episode cards: number, title and a description as separate blocks in one link.
        cards = {
            17: "The Black Dragon Descends -Pen Draig-",
            18: "The Will of the People Shines Bright -Resistance-",
        }
        items = "".join(
            f'<li><a href="/watch/card-titles?ep={n}"><div>Episode {n}</div> '
            f"<div>{t}</div> <p>Doc bursts into battle in mysterious armor.</p></a></li>"
            for n, t in cards.items()
        )
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Card Show - Episode 1</title></head>
<body>
  <main>
    <h1>Card Show</h1>
    <video id="v" width="640" height="360" src="/media/plain.mp4"
           muted autoplay playsinline controls></video>
    <ul class="eps">{items}</ul>
  </main>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _carry_case_page(self, request: web.Request) -> web.Response:
        # BF7.4 boundaries: the episode links of each CARRY_LINKS case; the page query is the
        # test's choice. {site} and {player} expand to the two fixture origins.
        hrefs = CARRY_LINKS.get(request.match_info["case"])
        if hrefs is None:
            raise web.HTTPNotFound()
        items = "".join(
            f'<li><a href="{h.format(site=self.site_origin, player=self.player_origin)}">'
            f"Episode {n}</a></li>"
            for n, h in enumerate(hrefs, start=1)
        )
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Carry Show - Episode 1</title></head>
<body>
  <main>
    <h1>Carry Show</h1>
    <video id="v" width="640" height="360" src="/media/plain.mp4"
           muted autoplay playsinline controls></video>
    <ul class="eps">{items}</ul>
  </main>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _buttons_only_page(self, _request: web.Request) -> web.Response:
        html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Clear Key Show - Episode 1</title></head>
<body>
  <video id="v" width="640" height="360" muted autoplay playsinline controls></video>
  <div class="ep-buttons">
    <button type="button">1</button>
    <button type="button">2</button>
    <button type="button">3</button>
  </div>
  <script src="/minihls.js"></script>
  <script>
    const v = document.getElementById("v");
    const hls = new MiniHls(v, "/media/clear_aes/master.m3u8");
    hls.load();
    hls.attach();
    v.play().catch(() => {});
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _dash_drm_page(self, _request: web.Request) -> web.Response:
        html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Dash DRM Show</title></head>
<body>
  <video id="v" width="640" height="360" src="/media/plain.mp4"
         muted autoplay playsinline controls></video>
  <script>fetch("/media/drm.mpd").catch(() => {});</script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _unfetched_child_drm_page(self, _request: web.Request) -> web.Response:
        html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Lazy Child DRM Show</title></head>
<body>
  <video id="v" width="640" height="360" src="/media/plain.mp4"
         muted autoplay playsinline controls></video>
  <script>fetch("/media/drm/master.m3u8").catch(() => {});</script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _serve_same_path_master(self, request: web.Request) -> web.Response:
        # Same pathname serves either main or ad master depending on ?id=
        which = "main" if request.query.get("id") == "main" else "ad"
        raw = (self.media_dir / which / "master.m3u8").read_text(encoding="utf-8")
        lines = []
        for line in raw.splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                lines.append(f"/media/{which}/{s}")
            elif "URI=" in s and not s.startswith("#EXT-X-KEY"):
                lines.append(s.replace('URI="', f'URI="/media/{which}/'))
            else:
                lines.append(line)
        return web.Response(
            text="\n".join(lines) + "\n",
            headers={
                "Content-Type": "application/vnd.apple.mpegurl",
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def _same_path_flood_page(self, _request: web.Request) -> web.Response:
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Same Path Show - Episode 6</title></head>
<body>
  <iframe id="player" src="{self.player_origin}/player/same-path-flood"
          width="640" height="360" allow="autoplay"></iframe>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _player_same_path_flood(self, _request: web.Request) -> web.Response:
        # Loads main master on /media/same-path.m3u8?id=main, then floods both same-path
        # ?id=ad&poll=1..50 and bare-timestamp rotating query keys /media/ad/master.m3u8?1001..1050.
        html = """<!doctype html>
<html>
<body style="margin:0;background:#000">
  <video id="v" width="640" height="360" muted autoplay playsinline controls></video>
  <script src="/minihls.js"></script>
  <script>
    (async () => {
      const v = document.getElementById("v");
      const main = new MiniHls(v, "/media/same-path.m3u8?id=main");
      await main.load();
      main.attach();
      await v.play().catch(() => {});
      for (let i = 1; i <= 50; i++) {
        await fetch("/media/same-path.m3u8?id=ad&poll=" + i);
        await fetch("/media/ad/master.m3u8?" + (1000 + i));
      }
      document.body.dataset.floodDone = "1";
    })();
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _serve_no_ext_master(self, _request: web.Request) -> web.Response:
        # Playlist URL has no .m3u8 suffix: detected solely via Content-Type in onCompleted.
        text = (
            "#EXTM3U\n#EXT-X-VERSION:7\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=600000,RESOLUTION=640x360,CODECS="avc1.42c01e,mp4a.40.2"\n'
            "/stream/no-ext-media\n"
        )
        return web.Response(
            text=text,
            headers={
                "Content-Type": "application/vnd.apple.mpegurl",
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def _serve_no_ext_media(self, _request: web.Request) -> web.Response:
        raw = (self.media_dir / "main" / "v_high.m3u8").read_text(encoding="utf-8")
        lines = []
        for line in raw.splitlines():
            s = line.strip()
            if s.startswith("#EXT-X-MAP:"):
                lines.append(s.replace('URI="', 'URI="/media/main/'))
            elif s and not s.startswith("#"):
                lines.append(f"/media/main/{s}")
            else:
                lines.append(line)
        return web.Response(
            text="\n".join(lines) + "\n",
            headers={
                "Content-Type": "application/vnd.apple.mpegurl",
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def _serve_beacon(self, _request: web.Request) -> web.Response:
        return web.Response(
            text="ok",
            headers={"Content-Type": "text/plain", "Access-Control-Allow-Origin": "*"},
        )

    async def _ct_only_near_max_page(self, _request: web.Request) -> web.Response:
        # Fires 2495 non-candidate beacons to approach MAX_REQS (2500), loads a Content-Type-only
        # HLS playlist across the trim boundary, then fires 200 more beacons.
        html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>CT Only Show</title></head>
<body>
  <video id="v" width="640" height="360" muted autoplay playsinline controls></video>
  <script src="/minihls.js"></script>
  <script>
    async function burst(start, count) {
      const step = 40;
      for (let i = start; i < start + count; i += step) {
        const end = Math.min(start + count, i + step);
        await Promise.all(
          Array.from({ length: end - i }, (_, k) => fetch("/beacon?n=" + (i + k)))
        );
      }
    }
    (async () => {
      await burst(0, 2495);
      const v = document.getElementById("v");
      const hls = new MiniHls(v, "/stream/no-ext-master");
      await hls.load();
      hls.attach();
      await v.play().catch(() => {});
      await burst(2495, 200);
      document.body.dataset.ready = "1";
    })();
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _many_tracks_page(self, request: web.Request) -> web.Response:
        # HLS video with 40 <track> subtitle elements (well below core's MAX_SUBTITLES=128).
        track_lines = [
            f'    <track kind="subtitles" srclang="en" label="Track {i:02d}" '
            f'src="/media/subs_en.vtt?lang={i:02d}">'
            for i in range(1, 41)
        ]
        if request.query.get("thumb") == "1":
            track_lines.append(
                '    <track kind="subtitles" srclang="xx" label="Sprite Thumbs" '
                'src="/media/thumbs.vtt">'
            )
        tracks = "\n".join(track_lines)
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Multi Sub Show - Episode 9</title></head>
<body>
  <video id="v" width="640" height="360" muted autoplay playsinline controls>
{tracks}
  </video>
  <script src="/minihls.js"></script>
  <script>
    const v = document.getElementById("v");
    const hls = new MiniHls(v, "/media/main/master.m3u8");
    hls.load();
    hls.attach();
    v.play().catch(() => {{}});
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _trusted_click_page(self, _request: web.Request) -> web.Response:
        # Episode page whose player requires a real (isTrusted) click before loading any stream.
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Starfall Academy - Episode 8</title></head>
<body>
  <main>
    <h1>Starfall Academy</h1>
    <iframe id="player" src="{self.player_origin}/player/trusted"
            width="640" height="360" allow="autoplay"></iframe>
  </main>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _player_trusted(self, _request: web.Request) -> web.Response:
        html = """<!doctype html>
<html>
<body style="margin:0;background:#000;position:relative">
  <video id="v" width="640" height="360" muted playsinline controls></video>
  <button id="play-overlay" type="button" aria-label="Play video"
          style="position:absolute;inset:0;width:100%;height:100%;background:rgba(0,0,0,0.6);color:#fff;font-size:24px;border:0;cursor:pointer">
    Play
  </button>
  <script src="/minihls.js"></script>
  <script>
    const btn = document.getElementById("play-overlay");
    const v = document.getElementById("v");
    btn.addEventListener("click", (e) => {
      if (!e.isTrusted) return;
      btn.style.display = "none";
      const hls = new MiniHls(v, "/media/main/master.m3u8");
      hls.load();
      hls.attach();
      v.play().catch(() => {});
    });
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _next_control_page(self, _request: web.Request) -> web.Response:
        # Buttons-only page (no episode URLs) with a U-NEXT brand decoy and a real Next button.
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Button Show - Episode 1</title></head>
<body>
  <main>
    <h1>Button Show</h1>
    <iframe id="player" src="{self.player_origin}/player/hls"
            width="640" height="360" allow="autoplay"></iframe>
    <a id="brand-decoy" href="/no-video">U-NEXT</a>
    <button id="next-ep" type="button">Next episode</button>
  </main>
  <script>
    document.getElementById("next-ep").addEventListener("click", () => {{
      document.title = "Button Show - Episode 2";
      document.getElementById("player").src = "{self.player_origin}/player/plain";
    }});
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def _no_next_control_page(self, _request: web.Request) -> web.Response:
        # Buttons-only page with NO Next control (triggers W7 needs_pick + follow-tab auto-send).
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Manual Show - Episode 1</title></head>
<body>
  <main>
    <h1>Manual Show</h1>
    <iframe id="player" src="{self.player_origin}/player/hls"
            width="640" height="360" allow="autoplay"></iframe>
    <button id="manual-ep2" type="button">Open part two</button>
  </main>
  <script>
    document.getElementById("manual-ep2").addEventListener("click", () => {{
      document.title = "Manual Show - Episode 2";
      document.getElementById("player").src = "{self.player_origin}/player/plain";
    }});
  </script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

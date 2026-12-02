"""A fake device that fetches the active subtitle track at LOAD (and on re-enable), like
the Gen1 does.
"""

from collections.abc import Sequence

import aiohttp

from chromecastplaylist.core.cast_adapter import LoadRequest
from fake_cast import FakeCastAdapter


class FetchingFake(FakeCastAdapter):
    """Fetches the active track at LOAD; ``refetch``: again on every re-enable."""

    refetch = True

    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []  # every fetched track body, across reloads

    async def load(self, request: LoadRequest) -> None:
        self.urls = {t.track_id: t.url for t in request.tracks}
        await super().load(request)
        await self._fetch(request.active_track_ids)

    async def set_active_tracks(self, track_ids: Sequence[int]) -> None:
        await super().set_active_tracks(track_ids)
        if self.refetch:
            await self._fetch(tuple(track_ids))

    async def _fetch(self, ids: tuple[int, ...]) -> None:
        async with aiohttp.ClientSession() as http:
            for i in ids:
                async with http.get(self.urls[i]) as response:
                    assert response.status == 200
                    self.texts.append(await response.text())

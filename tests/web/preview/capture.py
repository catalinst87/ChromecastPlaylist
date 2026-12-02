"""Screenshot matrix of the style preview (M11.13, docs/design/web-ui.md 2).

Run: uv run python tests/web/preview/capture.py
Writes tests/web/screens/m1113-<variant>-<width>-<scheme>[-full].png (git-ignored) and prints,
per run, the computed material styles, so the glass-off fallbacks can be checked as numbers:
glass on = translucent background + backdrop-filter; any fallback = alpha 1 and no filter.
Not a test (pytest does not collect it); the tester may wrap the same checks in one.
"""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import Page, sync_playwright

HERE = Path(__file__).resolve().parent
OUT = HERE.parent / "screens"
URL = (HERE / "index.html").as_uri()
SIZES = {320: 568, 360: 740, 768: 1024, 1280: 800}
PROBE = """() => ['.mat-card', '.mat-bar', '.mat-sheet', '.mat-popover'].map(sel => {
  const el = document.querySelector(sel === '.mat-card' ? '.card' : sel);
  const cs = getComputedStyle(el);
  return [sel, cs.backgroundColor, cs.backdropFilter || cs.webkitBackdropFilter];
})"""


def setup(page: Page, variant: str) -> None:
    if variant == "reduced-transparency":
        cdp = page.context.new_cdp_session(page)
        cdp.send(
            "Emulation.setEmulatedMedia",
            {"features": [{"name": "prefers-reduced-transparency", "value": "reduce"}]},
        )
    page.goto(URL)
    if variant == "glass-off":  # same tokens as @supports not (backdrop-filter)
        page.evaluate("document.documentElement.dataset.glass = 'off'")
    if variant == "contrast-more":
        page.emulate_media(contrast="more")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    variants = ["glass", "glass-off", "reduced-transparency", "contrast-more"]
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for variant in variants:
            for width, height in SIZES.items():
                for scheme in ("light", "dark"):
                    if variant != "glass" and width != 360:  # 320: glass only
                        continue  # fallbacks: phone width is enough
                    ctx = browser.new_context(
                        viewport={"width": width, "height": height}, color_scheme=scheme
                    )
                    page = ctx.new_page()
                    setup(page, variant)
                    stem = OUT / f"m1113-{variant}-{width}-{scheme}"
                    page.screenshot(path=f"{stem}.png")
                    page.screenshot(path=f"{stem}-full.png", full_page=True)
                    if variant == "glass" and width == 360:  # icon-only badge: tooltip open
                        page.locator(".pv-rows .badge--remux").hover()
                        page.screenshot(path=OUT / f"m1113-badge-tooltip-360-{scheme}.png")
                        page.mouse.move(0, 0)
                    if variant == "glass" and width in (360, 1280):
                        page.add_style_tag(content=".pv-player { display: none; }")
                        page.locator(".pv-rows").screenshot(
                            path=OUT / f"m1113-badge-final-{width}-{scheme}.png"
                        )
                    if width == 360:
                        print(variant, scheme, page.evaluate(PROBE))  # noqa: T201 (script output)
                    ctx.close()
        browser.close()


if __name__ == "__main__":
    main()

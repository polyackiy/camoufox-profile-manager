"""The actual browser runs the last hit check and the DOM click together."""

import asyncio
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from camoufox import AsyncCamoufox

from camoufox_pm.core.action_sync import Click
from camoufox_pm.core.action_sync_tabs import ReviewedTab, ReviewedTabRejected
from camoufox_pm.core.models import Profile
from tests.browser.support import offline_launch

VIEWPORT = {"width": 900, "height": 700}
PAGE_STYLE = """<!doctype html><style>
#target {position:absolute;left:10px;top:10px;width:100px;height:100px;}
</style>"""
BUTTON = """<button id=target type=button
    onclick="document.body.dataset.clicked = String(event.isTrusted)">Go</button>"""


async def exercise_reviewed_click(page, url, other_origin):
    session = SimpleNamespace(context=page.context)
    origin = url.rstrip("/")
    click = Click(1, 40, 40)
    await page.goto(url, wait_until="domcontentloaded", timeout=90_000)

    @asynccontextmanager
    async def review(html=BUTTON):
        await page.set_content(PAGE_STYLE + html, wait_until="load")
        tab = await ReviewedTab.review(session, page, origin=origin, **VIEWPORT)
        try:
            yield tab
        finally:
            await tab.close()

    with pytest.raises(ReviewedTabRejected):
        await ReviewedTab.review(session, page, origin=other_origin.rstrip("/"), **VIEWPORT)

    async with review() as tab:
        send = await tab.prepare_click(click)
        assert await page.locator("body").get_attribute("data-clicked") is None
        await send()
        assert await page.locator("body").get_attribute("data-clicked") == "false"
        with pytest.raises(ReviewedTabRejected):
            await send()

    async with review() as tab:
        send = await tab.prepare_click(click)
        await page.evaluate("""() => {
            document.querySelector('button').outerHTML = '<input id=target type=password>';
        }""")
        with pytest.raises(ReviewedTabRejected):
            await send()
        assert await page.locator("body").get_attribute("data-clicked") is None

    for unsupported in (
        "<em id=target contenteditable>text</em>",
        "<iframe id=target srcdoc='<p>frame</p>'></iframe>",
        """<div id=target></div><script>
        document.getElementById('target').attachShadow({mode:'closed'}).innerHTML =
            '<input type=password>';
        </script>""",
    ):
        async with review(unsupported) as tab:
            with pytest.raises(ReviewedTabRejected):
                await tab.prepare_click(click)

    async with review() as tab:
        send = await tab.prepare_click(click)
        await page.evaluate("""() => {
            document.body.appendChild(document.createElement('dialog')).showModal();
        }""")
        with pytest.raises(ReviewedTabRejected):
            await send()

    async with review() as tab:
        send = await tab.prepare_click(click)
        await page.evaluate("() => alert('Synthetic browser dialog')")
        assert not tab.is_current()
        with pytest.raises(ReviewedTabRejected):
            await send()

    async with review() as tab:
        send = await tab.prepare_click(click)
        await page.evaluate("""() => {
            document.documentElement.replaceWith(document.documentElement.cloneNode(true));
        }""")
        with pytest.raises(ReviewedTabRejected):
            await send()
        assert await page.locator("body").get_attribute("data-clicked") is None

    async with review() as tab:
        send = await tab.prepare_click(click)
        await page.reload()
        assert page.url == url
        with pytest.raises(ReviewedTabRejected):
            await send()


@pytest.mark.browser
async def test_browser_dispatch_stays_in_reviewed_document(local_sites, tmp_path):
    options = offline_launch(Profile(name="Reviewed click").to_camoufox_launch_options())
    options.update(
        headless=True, viewport=VIEWPORT, user_data_dir=str(tmp_path), persistent_context=True
    )
    async with AsyncCamoufox(**options) as context:
        page = await context.new_page()
        await exercise_reviewed_click(page, local_sites.first, local_sites.second)


@pytest.mark.browser
async def test_measured_scrolling_moves_only_the_reviewed_nested_element(local_sites, tmp_path):
    from camoufox_pm.core.action_sync import Scroll

    options = offline_launch(Profile(name="Reviewed scroll").to_camoufox_launch_options())
    options.update(
        headless=True, viewport=VIEWPORT, user_data_dir=str(tmp_path), persistent_context=True
    )
    html = """<!doctype html><style>
    body { margin: 0; height: 1500px; }
    #outer { width: 400px; height: 200px; overflow: auto; scrollbar-width: none; }
    #inner { width: 300px; height: 150px; overflow: auto; scrollbar-width: none; }
    #inner em { display: block; height: 900px; }
    footer { height: 1200px; }
    </style>
    <div id=outer><div id=inner><em>Inner region</em></div><footer></footer></div>"""
    async with AsyncCamoufox(**options) as context:
        page = await context.new_page()
        await page.goto(local_sites.first, wait_until="domcontentloaded", timeout=90_000)
        await page.set_content(html)
        session = SimpleNamespace(context=context)

        async def positions():
            return await page.evaluate(
                "[scrollY, document.querySelector('#outer').scrollTop,"
                " document.querySelector('#inner').scrollTop]"
            )

        async def review():
            return await ReviewedTab.review(
                session, page, origin=local_sites.first.rstrip("/"), **VIEWPORT
            )

        size = (300, 150, 300, 900)
        rect = (0, 0, 300, 150)

        def movement(sequence, mode, before, after, lifetime=30):
            return Scroll(
                sequence,
                25,
                30,
                mode,
                (0, before),
                (0, after),
                size,
                rect,
                (time.time() + lifetime) * 1000,
            )

        tab = await review()
        try:
            pixels = await tab.prepare_action(movement(1, 0, 0, 18))
            assert await positions() == [0, 0, 0]
            await pixels()
            assert await positions() == [0, 0, 18]
            lines = await tab.prepare_action(movement(2, 1, 18, 71))
            await lines()
            assert await positions() == [0, 0, 71]
            with pytest.raises(ReviewedTabRejected):
                await lines()
        finally:
            await tab.close()

        tab = await review()
        try:
            send = await tab.prepare_action(movement(3, 1, 71, 103))
            await page.evaluate("""() => {
                const former = document.querySelector('#inner');
                const replacement = former.cloneNode(true);
                former.replaceWith(replacement);
                replacement.scrollTop = 71;
            }""")
            with pytest.raises(ReviewedTabRejected):
                await send()
            assert await positions() == [0, 0, 71]
        finally:
            await tab.close()

        tab = await review()
        try:
            send = await tab.prepare_action(movement(4, 0, 71, 98))
            await page.evaluate("""() => {
                const input = document.createElement('input');
                input.type = 'password';
                input.style = 'position:fixed;inset:0 auto auto 0;width:100px;height:60px';
                document.body.appendChild(input);
            }""")
            with pytest.raises(ReviewedTabRejected):
                await send()
            assert await positions() == [0, 0, 71]
        finally:
            await tab.close()

        await page.locator("input").evaluate("input => input.remove()")
        for mutation in (
            "document.querySelector('#inner').style.marginLeft = '2px'",
            "document.querySelector('#inner').scrollTop = 72",
            "document.querySelector('#inner em').replaceWith(document.querySelector('#inner em').cloneNode(true))",
        ):
            await page.evaluate("""() => {
                const region = document.querySelector('#inner');
                region.scrollTop = 71;
                region.style.marginLeft = '0';
            }""")
            tab = await review()
            try:
                send = await tab.prepare_action(movement(5, 0, 71, 101))
                await page.evaluate(f"() => {{{mutation}}}")
                with pytest.raises(ReviewedTabRejected):
                    await send()
                assert await positions() in ([0, 0, 71], [0, 0, 72])
            finally:
                await tab.close()

        await page.locator("#inner").evaluate("region => region.scrollTop = 71")
        tab = await review()
        try:
            send = await tab.prepare_action(movement(6, 0, 71, 110, lifetime=0.8))
            await asyncio.sleep(0.9)
            with pytest.raises(ReviewedTabRejected):
                await send()
            assert await positions() == [0, 0, 71]
        finally:
            await tab.close()

        await page.locator("#inner em").evaluate("child => child.style.width = '900px'")
        tab = await review()
        try:
            send = await tab.prepare_action(
                Scroll(
                    7,
                    25,
                    30,
                    0,
                    (0, 71),
                    (41, 86),
                    (300, 150, 900, 900),
                    rect,
                    (time.time() + 30) * 1000,
                )
            )
            await send()
            assert await page.locator("#inner").evaluate(
                "region => [region.scrollLeft, region.scrollTop]"
            ) == [41, 86]
            assert await positions() == [0, 0, 86]
        finally:
            await tab.close()


@pytest.mark.browser
async def test_https_isolated_playback_pins_click_and_only_scrolls_the_document(tmp_path):
    """Serve a hostile page locally under a synthetic HTTPS origin, without network."""
    from camoufox_pm.core.action_sync import Scroll

    origin = "https://reviewed.invalid"
    options = offline_launch(Profile(name="Isolated review").to_camoufox_launch_options())
    options.update(
        headless=True, viewport=VIEWPORT, user_data_dir=str(tmp_path), persistent_context=True
    )
    html = (
        PAGE_STYLE
        + """
    <style>html {scrollbar-width:none}body {margin:0}p {margin:0;height:3000px}</style>
    <body><p>Ordinary document text</p>
    """
        + BUTTON
        + """
    <script>
      // These page-world hooks must not see the manager's hit checks or commands.
      const intercept = () => { document.body.dataset.intercepted = 'yes'; throw Error(); };
      Document.prototype.elementFromPoint = intercept;
      Element.prototype.scrollTo = intercept;
      HTMLElement.prototype.click = intercept;
      document.body.dataset.installed = 'yes';
    </script>"""
    )
    async with AsyncCamoufox(**options) as context:
        page = await context.new_page()
        await page.route(origin + "/**", lambda r: r.fulfill(body=html, content_type="text/html"))
        await page.goto(origin + "/example", wait_until="domcontentloaded", timeout=90_000)
        assert await page.locator("body").get_attribute("data-installed") == "yes"
        session = SimpleNamespace(context=context)

        async def review():
            return await ReviewedTab.review(session, page, origin=origin, **VIEWPORT)

        click = Click(1, 40, 40)
        tab = await review()
        try:
            send = await tab.prepare_click(click)
            await page.evaluate(
                "() => document.querySelector('button').replaceWith("
                "document.querySelector('button').cloneNode(true))"
            )
            with pytest.raises(ReviewedTabRejected):
                await send()
            assert await page.locator("body").get_attribute("data-clicked") is None
        finally:
            await tab.close()

        tab = await review()
        try:
            send = await tab.prepare_click(click)
            await send()
            assert await page.locator("body").get_attribute("data-clicked") == "false"
            scroll = Scroll(
                2,
                220,
                220,
                0,
                (0, 0),
                (0, 120),
                (900, 700, 900, 3000),
                (0, 0, 900, 700),
                (time.time() + 30) * 1000,
            )
            await (await tab.prepare_action(scroll))()
            assert await page.evaluate("scrollY") == 120
            assert await page.locator("body").get_attribute("data-intercepted") is None
            with pytest.raises(ReviewedTabRejected):
                await tab.prepare_click(Click(3, 220, 220))
        finally:
            await tab.close()

        # A generic hit cannot opt an inner scroll area into document-only playback.
        await page.evaluate("""() => {
            const p = document.querySelector("p");
            p.style.cssText = "height:150px;width:300px;overflow:auto;scrollbar-width:none";
            p.innerHTML = '<div style="height:900px"></div>';
        }""")
        tab = await review()
        try:
            nested = Scroll(
                4,
                220,
                100,
                0,
                (0, 0),
                (0, 120),
                (300, 150, 300, 900),
                (0, 0, 300, 150),
                (time.time() + 30) * 1000,
            )
            with pytest.raises(ReviewedTabRejected):
                await tab.prepare_action(nested)
            assert await page.evaluate("document.querySelector('p').scrollTop") == 0
        finally:
            await tab.close()

        # Execute the very same review expression in the ordinary page
        # world. A page-defined constructor alone must not qualify it.
        from camoufox_pm.core.action_sync_tabs import _CLICK

        await page.add_script_tag(
            content="""
            window.XPCNativeWrapper = (value) => value;
            document.body.dataset.world = String(("""
            + _CLICK
            + """)(
                {root:document.documentElement},
                {url:location.href,origin:location.origin,width:900,height:700,point:null}
            ));
            """
        )
        assert await page.locator("body").get_attribute("data-world") == "false"

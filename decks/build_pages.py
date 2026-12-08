#!/usr/bin/env python3
"""Build a self-contained, unlisted HTML deck from the Slides-artifact project files.

Usage: build_pages.py <deck_dir> <out_html>
<deck_dir> holds project/deck.json, project/deck.css, project/slides/<id>.html.
"""
import html
import json
import pathlib
import re
import sys

deck = pathlib.Path(sys.argv[1]).resolve()
out = pathlib.Path(sys.argv[2])
proj = deck / "project"
idx = json.loads((proj / "deck.json").read_text(encoding="utf-8"))
deck_css = (proj / "deck.css").read_text(encoding="utf-8")

slides = []
for sid in idx["order"]:
    t = (proj / "slides" / f"{sid}.html").read_text(encoding="utf-8").strip()
    assert t.startswith("<section") and t.endswith("</section>"), sid
    # the Slides runtime handles transitions; this viewer does its own fade
    t = t.replace(' data-transition="fade"', "")
    slides.append(t)

font_links = "\n".join(
    f'<link rel="stylesheet" href="{html.escape(f["href"])}">'
    for f in idx.get("faces", {}).values() if f.get("href")
)

# Base rules of the Slides type (so the deck renders as it does there), then the deck's own CSS.
base_css = """
* { margin: 0 }
body { font: 32px/1.2 sans-serif }
h1 { font-size: 96px; font-weight: 600 }
h2 { font-size: 64px; font-weight: 600 }
h3 { font-size: 44px; font-weight: 600 }
p, li, h1, h2, h3, td, th { overflow-wrap: break-word; text-wrap: pretty }
table { width: 100%; border-collapse: separate; border-spacing: 0; border: solid #0003; border-width: 2px 0 0 2px }
th, td { padding: .35em .6em; text-align: left; border: solid #0003; border-width: 0 2px 2px 0 }
x-shape, x-icon, x-embed { display: block }
"""

viewer_css = """
html, body { height: 100%; background: #0B121C; overflow: hidden }
#stage { position: absolute; left: 50%; top: 50%; width: 1920px; height: 1080px;
         transform: translate(-50%, -50%) scale(var(--s, 0.5)); transform-origin: 50% 50% }
#stage > section { position: absolute; inset: 0; width: 1920px; height: 1080px; box-sizing: border-box;
                   overflow: hidden; isolation: isolate }
html.js #stage > section:not(.active) { display: none !important }
html.js #stage > section.active { animation: fadein 320ms ease-out both }
x-shape[kind="arrow-right"] { clip-path: polygon(0 32%, 58% 32%, 58% 0, 100% 50%, 58% 100%, 58% 68%, 0 68%) }
#bar { position: fixed; right: 16px; bottom: 12px; display: flex; gap: 8px; align-items: center;
       font: 600 14px/1 Inter, Arial, sans-serif; color: #E6ECF3; background: rgba(11, 18, 28, .78);
       border-radius: 10px; padding: 4px; opacity: .8; transition: opacity .2s; user-select: none }
#bar:hover { opacity: 1 }
#bar button { font: inherit; color: inherit; background: #1B2A3E; border: 1px solid #2C3D55; border-radius: 6px;
              padding: 6px 10px; cursor: pointer }
#count { min-width: 56px; text-align: center }
/* Reading mode (html.read): a portrait phone cannot show a 1920x1080 canvas legibly, so the slides
   are laid out one under another on a 960px-wide canvas, zoomed to the screen width (--z), with
   their rows stacked as columns. Navigation is plain scrolling. */
html.read, html.read body { height: auto; overflow: auto }
html.read #stage { position: static; transform: none; width: auto; height: auto }
html.read #stage > section, html.read.js #stage > section:not(.active) {
  display: flex !important; position: relative; width: 960px; height: auto; min-height: 0;
  padding: 72px 56px; gap: 36px; zoom: var(--z, .4); animation: none }
html.read #stage > section * { animation: none !important; opacity: 1 !important; transform: none !important }
html.read #stage > section [style*="display:flex"]:not([style*="flex-direction:column"]):not([style*="flex-direction: column"]):not(.keep-row) {
  flex-direction: column !important; align-items: stretch !important }
html.read #stage > section [style*="grid-template-columns"]:not(.keep-row) { grid-template-columns: 1fr !important }
/* 24px reads as ~10px at phone zoom: lift the small text sizes to 30px (~12px on screen) */
html.read #stage > section :is(.text, .tag, .eyebrow, .num, [style*="font-size:24px"]) { font-size: 30px !important }
html.read #stage > section .row:not(.keep-row) { flex-direction: column !important; align-items: stretch !important }
html.read #stage > section .keep-row { gap: 12px !important }
html.read #stage > section .keep-row .bar { width: 100% !important }
html.read #stage > section .keep-row .mono { font-size: 22px !important }
html.read #stage > section x-shape[kind="arrow-right"] { transform: rotate(90deg) !important; align-self: center !important }
html.read #stage > section [style*="width:"]:not(x-shape) { max-width: 100% }
html.read #bar { display: none }
html:not(.js) body { overflow: auto }
html:not(.js) #stage { position: static; transform: none }
html:not(.js) #stage > section { position: relative; margin-bottom: 16px }
html:not(.js) #bar { display: none }
@page { size: 1920px 1080px; margin: 0 }
@media print {
  html, body { overflow: visible; height: auto; background: none }
  #stage { position: static; transform: none; width: auto; height: auto }
  #stage > section, html.js #stage > section:not(.active) { display: flex !important; position: relative;
                     break-after: page; page-break-after: always }
  *, *::before, *::after { animation: none !important; transition: none !important }
  #bar { display: none }
}
"""

viewer_js = """
(function () {
  var root = document.documentElement; root.classList.add('js');
  var stage = document.getElementById('stage');
  var slides = Array.prototype.slice.call(stage.children);
  var count = document.getElementById('count');
  var cur = 0;
  // A portrait screen up to 760px wide. Measured here, not with matchMedia: Firefox's MediaQueryList
  // can still hold the old answer inside the resize event.
  function phone() { return window.innerWidth <= 760 && window.innerHeight > window.innerWidth; }
  function reading() { return root.classList.contains('read'); }
  function fit() {
    var was = reading(), top = cur;
    var narrow = phone();
    if (was && !narrow) {  // leaving reading mode (a phone turned sideways): page to the slide on screen
      for (var i = 0; i < slides.length; i++) { if (slides[i].getBoundingClientRect().bottom > window.innerHeight / 3) { top = i; break; } }
    }
    root.classList.toggle('read', narrow);
    var s = Math.min(window.innerWidth / 1920, window.innerHeight / 1080);
    stage.style.setProperty('--s', s);
    root.style.setProperty('--z', document.documentElement.clientWidth / 960);
    if (was !== reading()) show(top, false);
  }
  function show(n, push) {
    n = Math.max(0, Math.min(slides.length - 1, n));
    if (reading()) { if (push === false && n > 0) slides[n].scrollIntoView(); return; }
    slides[cur].classList.remove('active');
    cur = n; slides[cur].classList.add('active');
    count.textContent = (cur + 1) + ' / ' + slides.length;
    if (push !== false) history.replaceState(null, '', '#' + (cur + 1));
  }
  function fromHash() { var n = parseInt(location.hash.slice(1), 10); return isNaN(n) ? 0 : n - 1; }
  document.getElementById('prev').onclick = function (e) { e.stopPropagation(); show(cur - 1); };
  document.getElementById('next').onclick = function (e) { e.stopPropagation(); show(cur + 1); };
  document.addEventListener('keydown', function (e) {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    var k = e.key;
    if (k === 'ArrowRight' || k === 'PageDown' || k === ' ' || k === 'Enter') { show(cur + 1); e.preventDefault(); }
    else if (k === 'ArrowLeft' || k === 'PageUp' || k === 'Backspace') { show(cur - 1); e.preventDefault(); }
    else if (k === 'Home') { show(0); e.preventDefault(); }
    else if (k === 'End') { show(slides.length - 1); e.preventDefault(); }
  });
  document.addEventListener('click', function (e) {
    if (reading() || e.target.closest('#bar') || window.getSelection().toString()) return;
    show(e.clientX < window.innerWidth / 3 ? cur - 1 : cur + 1);
  });
  var x0 = null;
  document.addEventListener('touchstart', function (e) { x0 = e.touches[0].clientX; }, { passive: true });
  document.addEventListener('touchend', function (e) {
    if (x0 === null || reading()) return; var dx = e.changedTouches[0].clientX - x0; x0 = null;
    if (Math.abs(dx) > 40) show(cur + (dx < 0 ? 1 : -1));
  });
  window.addEventListener('hashchange', function () { show(fromHash(), false); });
  window.addEventListener('resize', fit);
  fit(); slides[0].classList.add('active'); show(fromHash(), false);
})();
"""

title = html.escape(idx.get("title", "Deck"))
page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>{title}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
{font_links}
<style>{base_css}
{deck_css}
{viewer_css}</style>
</head>
<body>
<!-- Generated from the Slides artifact project files by build_pages.py. Use ← → / click / swipe; Ctrl+P prints one slide per page. -->
<main id="stage">
{chr(10).join(slides)}
</main>
<div id="bar"><button id="prev" aria-label="Previous slide">←</button><span id="count"></span><button id="next" aria-label="Next slide">→</button></div>
<script>{viewer_js}</script>
</body>
</html>
"""
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(page, encoding="utf-8")
print(out, len(page), "bytes,", len(slides), "slides")

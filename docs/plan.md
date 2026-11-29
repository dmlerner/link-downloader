# Link downloader: design

Written 2026-11-09 by the planning session (ticket LDL-fwf9uw). This is the design every
ticket builds toward. If a ticket finds the design wrong, fix this file in the same commit.

## What Alex asked for

> to make a tool to download all files from the source of a list of links or the url to download the source.

And, the same day, his real test case:

> as a real test case, download all the magnet links (and start them) for
> https://thepiratebay.org/search.php?q=ubuntu (may need to render th javascript)

So the tool takes a page (by URL, or as HTML source he already has), or a plain list of
links, finds every downloadable link, and fetches them all. "Downloadable" covers two
kinds: ordinary files over HTTP, and torrents (magnet links, `.torrent` URLs), which are
handed to his torrent client and started. He had been adding that page's magnets to
qBittorrent by hand, one at a time; six were in when planning started.

## Command

One command, `ldl`, Python package `ldl/` in this folder, run from `.venv`.

    ldl INPUT [INPUT...] [options]

| INPUT | Treated as |
|---|---|
| `http(s)://...` | A page: fetch it, extract its links, act on the downloadable ones. If the response is not HTML, it is a file: download it. |
| path to a file that looks like HTML | Page source Alex already has. `--base URL` resolves relative links. |
| path to any other text file | A list: every `http(s)://` or `magnet:` link in it is acted on directly, not scraped. |
| `-` | stdin, sniffed the same way (so `xclip -o \| ldl -` works on copied source). |
| `magnet:...` | One direct link. |

Pages are scraped one level deep. No recursion or crawling; `wget -r` already does that.

### Pipeline

inputs -> fetch or render -> extract links -> classify -> filter -> act -> summary

1. **Fetch.** `requests`, browser-like User-Agent, 30 s timeout.
2. **Render.** If a page gives zero matching links from its static HTML, fetch it again
   through headless Chrome and say so on stderr. `--render` forces this, `--no-render`
   forbids it. The command, verified on the test page on 2026-11-09 (79 magnet links;
   static HTML had 0):

       google-chrome --headless=new --disable-gpu --no-first-run \
         --user-data-dir=<fresh temp dir> --virtual-time-budget=15000 --dump-dom URL

   `--render-wait MS` sets the budget. Always a throwaway profile, never one of Alex's.
3. **Extract.** `a[href]` and `area[href]`. With `--embedded`, also `img[src]`, `srcset`,
   `video`/`audio`/`source`/`track` `src`, `embed[src]`, `object[data]`. Resolve against
   `<base href>`, then `--base`, then the page URL. Drop fragments, de-duplicate, keep
   page order, keep the link text.
4. **Classify.**
   - `magnet` — `magnet:` URIs.
   - `torrent` — http(s) URLs whose path ends `.torrent`.
   - `file` — http(s) URLs whose path has an extension that is not a web page
     (not `.html .htm .php .asp .aspx .jsp .cgi`, and not empty).
   - `page` — everything else over http(s). Skipped. (`--probe`, extra 2 below, checks
     these with a HEAD request.)
   - other schemes (`mailto:`, `javascript:`, `tel:`) — dropped silently.
   - `video`, `gallery` — `page` links yt-dlp or gallery-dl claims (extra 3 below).
5. **Filter.** `--kind file,magnet,torrent` (default: all three), `--ext pdf,zip`,
   `--match REGEX` and `--exclude REGEX` (against URL and link text), `--same-host`,
   `--limit N` (first N after the other filters).
6. **Act.**
   - `--dry-run`: print the surviving links to stdout, one bare URL per line, nothing
     else on stdout. Counts and commentary go to stderr. So
     `ldl URL --kind magnet --dry-run > magnets.txt` saves a list that `ldl magnets.txt`
     accepts later.
   - `file`: download into `-o DIR`. Default DIR is a new folder in the current
     directory named `<host>-<last path segment or "index">`, or the list file's stem for
     a list. Flat, no directory mirroring. Stream to `NAME.part`, rename when complete,
     resume a `.part` with a Range request, 3 tries with backoff, `-j N` in parallel
     (default 4), `Referer` set to the source page. Name from `Content-Disposition`, else
     the URL path, sanitized; a name clash from a different URL gets `-1`, `-2`. A file
     already complete is skipped, so re-running is cheap. Each result is appended to
     `DIR/ldl-manifest.jsonl` (url, file, bytes, status, source page, time).
   - `magnet` and `torrent`: hand to qBittorrent (next section).
7. **Summary** on stderr: found, skipped, done, failed, with the failures listed.
   Exit 0 if nothing failed, 1 if something did, 2 for usage errors.

### Torrents go to qBittorrent

Facts checked on this machine, 2026-11-09:

- Alex's client is **qBittorrent v4.4.1**, a GUI app running on `DISPLAY=:0`, and the
  system handler for `magnet:`. Its Web UI is off. Do not turn it on.
- A second `qbittorrent` invocation forwards its arguments to the running one and exits:

      qbittorrent --skip-dialog=true --add-paused=false [--save-path=DIR] [--category=NAME] LINK [LINK...]

  It needs `DISPLAY`; use the environment's, or `:0` if unset.
- qBittorrent keeps one `<infohash>.fastresume` (lower-case hex) per torrent in
  `~/.local/share/qBittorrent/BT_backup/`, written as soon as a magnet is added, before
  any metadata arrives. That directory is how `ldl` knows what the client already has:
  skip a magnet whose hash is there, and confirm an add by waiting for the file to appear.
- Read-only on that directory. Never write, move or delete anything in it.

Options: `--save-path DIR`, `--category NAME`, `--paused` (add without starting; the
default is started). The client command comes from `--torrent-cmd` or the environment
variable `LDL_TORRENT_CMD`, default `qbittorrent`, so tests can substitute a fake. The
`BT_backup` path comes from `LDL_QBT_BACKUP_DIR` for the same reason.

Hand links over in batches of 10 with a short pause between batches, then wait up to 30 s
for the hashes to appear. A link whose hash never appears is a failure. If qBittorrent is
not running, start it detached (`setsid qbittorrent`, `DISPLAY=:0`) and wait for it
before handing anything over.

## Layout

    CLAUDE.md            project instructions, rules, pointers
    README.md            how Alex uses it (written by the install ticket)
    docs/plan.md         this file
    pyproject.toml       package metadata, console script `ldl`, deps
    ldl/cli.py           argument parsing and the pipeline wiring only
    ldl/inputs.py        INPUT sniffing -> pages and direct links
    ldl/extract.py       HTML -> links; classify; filter
    ldl/render.py        headless Chrome
    ldl/torrents.py      qBittorrent hand-off
    ldl/download.py      HTTP file downloads and the manifest
    ldl/pages.py         next-page links (extra 1)
    ldl/probe.py         --probe for extension-less links (extra 2)
    ldl/media.py         yt-dlp and gallery-dl (extra 3)
    ldl/chrome.py        --logged-in through the automation Chrome (extra 4)
    tests/               pytest; fixtures in tests/fixtures/

Dependencies: `requests`, `beautifulsoup4`; `pytest` for tests. Make the venv with
`python3.13 -m venv .venv` (works here; `python3.12 -m venv` fails on this machine),
then `.venv/bin/pip install -e '.[test]'`.

## Defaults chosen without asking Alex

He can overrule any of these; they are here so he can see them in one place.

- Both readings of the brief are supported: a page is scraped, a list is taken as is.
- One level deep, no crawling.
- Only `<a>` links unless `--embedded`.
- Extension-less links are skipped rather than probed (until `--probe`, below).
- Files land in a new folder under the current directory, flat.
- Torrents are added started, to qBittorrent's own default save path unless `--save-path`.
- Pages behind his logins: `--logged-in` (below). The saved-source input still works too:
  he copies the source from his browser and pipes it in.

- Details settled while building the scaffold (LDL-ayf89j):
  - A path "extension" is a dot and 1-10 letters or digits, so `/user/john.smith-jr` is a page.
  - Links taken directly (list entries, a URL that answers with non-HTML) are acted on as
    they are: an http(s) link there that is not `.torrent` counts as a `file`, even without
    an extension.
  - `--kind` also accepts `page`, which is handy with `--dry-run`.
  - `--match` and `--exclude` ignore case.
  - `--same-host` compares a link with its page's host (`--base` for saved source).
    Magnets and directly listed links always pass.
  - Direct links come first in the output, then each page's links in argument order.

- Details settled while building rendering (LDL-5qjfdv):
  - The fallback renders when no link survives the filters, not when the page has no
    links at all: the test page's static HTML has one unrelated page link and no magnets.
  - A render failure (Chrome missing, non-zero exit, over budget + 45 s) counts as a
    failed page, like a fetch error.
  - The test page's magnets carry UPPER-case hex infohashes (`btih:DC66ACD7...`), while
    `BT_backup` file names are lower-case. Compare them case-insensitively.

- Details settled while building the qBittorrent hand-off (LDL-yh7qiy):
  - The is-it-running check and the detached start apply only when the command's program
    is `qbittorrent`. A substitute (`--torrent-cmd`, `LDL_TORRENT_CMD`, the test fake) is
    called as is.
  - "Up" after a start means a `qbittorrent` process exists and it has created its IPC
    socket `~/.config/qBittorrent/.*/s` since we launched it, plus 2 s; 60 s limit.
  - The 30 s wait for `.fastresume` files runs once, after the last batch.
  - Magnets with the same hash (different name or trackers) are handed over once.
    A magnet with no readable v1 hash (e.g. v2-only `btmh`) is treated like a `.torrent`
    URL: done if the client command exits 0.
  - A batch whose command exits non-zero fails all its links. If the command cannot be
    run at all, the remaining batches are not tried.
  - Magnets and `.torrent` links are handed over in separate rounds (one per kind).
  - `tests/conftest.py` points every test at `/bin/false` and an empty BT_backup, so no
    test can reach the real client; `tests/fake_qbittorrent.py` stands in for it.

- Details settled while building HTTP downloads (LDL-1sqoo7):
  - The default folder comes from the first INPUT only: `<host>-<last path segment or
    index>` for a URL, the file's stem for a list or saved page, `ldl-download` for stdin.
  - A file is named after the final URL (after redirects) when there is no
    Content-Disposition. Multi-part extensions keep together on a clash: `x.tar.gz` ->
    `x-1.tar.gz`.
  - A name is taken if another URL owns it in the manifest or this run, or if a file not
    recorded in the manifest is already there, so `ldl` never overwrites a file it did not
    write. A recorded file that went missing or changed size is fetched again into its
    own name.
  - Which `.part` to resume is guessed before the request (the manifest's name, else the
    URL's). If the response names a different file that has a `.part`, one more request
    resumes that one. A server that ignores Range sends the whole file, which overwrites
    the `.part`; a 416 moves the `.part` aside as `NAME.part.bad-<time>` (never deleted).
  - Retried (3 tries, 2 s then 4 s): connection errors, timeouts, 5xx, and a body shorter
    than its Content-Length, which resumes from the `.part` on the next try. Not retried:
    4xx, and an HTML response where a file was expected.
  - The manifest gets one line per finished attempt (done or failed, with `error`);
    skips write nothing.

- Details settled while building next pages (LDL-xp5p2n):
  - `--next REGEX` is tested against an `<a>`'s URL, text, `aria-label` and `title`. It
    skips the page itself and pages already visited, so `--next 'page=\d+'` walks a
    numbered pager. The default rule does not skip: a `rel=next` back to a visited page
    stops paging.
  - Only http(s) next links count. `#` and `javascript:` "Next" links are passed over.
  - Next pages fetched statically get no render fallback. Otherwise a last page with no
    matching links would cost a 15 s render.
  - A next URL that answers with something other than HTML stops paging, without failing.
  - "Another host" compares the next URL with the page it was found on (after redirects).
  - `--limit` is checked before each next page, against all links gathered so far.
  - The Pirate Bay (checked 2026-11-09): the rendered search page lists every result (79
    for `ubuntu`) on one page with client-side sorting and no pager, so `--pages` changes
    nothing there.
  - Hacker News answers `requests` with a 419 on `?p=2` when it sends the Chrome
    User-Agent; the front page, curl, and requests' own User-Agent get 200. Rendered
    pages page through fine (`--render`). The browser User-Agent stays the default.

- Details settled while building --probe (LDL-30506o):
  - Probes and downloads of probed links send **no Referer**, against the original plan.
    Given its own page as Referer, SourceForge answers `.../file/download` with an HTML
    "your download will start" page (200) instead of a 302 to a mirror, so the download
    would fail as "got an HTML page". Checked 2026-11-09 with HEAD, with and without it.
    `Link.probed` marks these links for `download.py`.
  - Cloudflare challenges (`403`/`503` with `cf-mitigated: challenge`) are retried once
    with requests' own User-Agent (`python-requests/x.y`), for every request ldl makes
    (page fetch, probe, download): `inputs.request`. SourceForge challenges the Chrome
    User-Agent on its pages, `/download` links and mirrors, and lets the plain one through.
    A plain 403 is not retried.
  - Redirects are followed by hand (10 at most) so a redirect to `magnet:` is seen.
    A redirect to another non-http scheme, or 4xx/5xx on both HEAD and GET, leaves the
    link a page and stderr names it ("unanswered"). That is not a failure of the run.
  - A probed `file` keeps its own URL (so the manifest skips it next run, though SourceForge's
    mirror URLs change); a probed `torrent` becomes the final URL; a file name ending
    `.torrent` (Content-Disposition, or the final URL) also makes a `torrent`.
  - `Link.name` holds the probed file name (Content-Disposition, else the final URL's last
    segment); `--ext` tests it instead of the URL path.
  - Each URL is probed once per run, across pages; the cap counts distinct URLs.
  - Probes happen per page as it is scraped (static, rendered, and next pages), so the
    render fallback and `--limit` before next pages both see probed kinds.
  - "Any non-HTML Content-Type is a file" catches RSS feeds and, now and then, LinkedIn's
    bot answers. On a real page, narrow the probes: SourceForge is
    `--probe --same-host --match '/download$'` (5 probes instead of 63).

- Details settled while building --logged-in (LDL-d14ysk):
  - Cookies are taken for the page (and its final URL) plus every link that passes the
    filters, ignoring `--limit`, or would be probed. They go into one in-memory
    `requests` jar with Chrome's domain, path and secure flags, so requests sends each
    cookie only where it matches. A probe's or download's redirect to a host whose
    host-only cookies were not asked for gets only the domain cookies that match it.
  - Cookies go with probes and HTTP downloads only. yt-dlp, gallery-dl and qBittorrent
    get none (yt-dlp has its own `--cookies-from-browser`).
  - The window is opened with `Target.createTarget {newWindow, background}`; Page,
    Network and Fetch are enabled only on that tab's flattened session, and events from
    other sessions are ignored. It is closed with `Target.closeTarget`, or with
    `GET /json/close/<id>` if the socket died; on Ctrl-C too.
  - Document loads in the tab (main frame and iframes) go through `Fetch` at request and
    response stage: an amazon URL is failed before it is sent (a redirect of the main
    frame to amazon fails the page), and a main document that is a file
    (`Content-Disposition: attachment`, or a non-HTML Content-Type) is failed so Chrome
    does not save it into that profile's downloads; the URL becomes a direct link, as it
    does without `--logged-in`. A main document with HTTP 4xx/5xx fails the page.
  - The wait: the load event, then no request in flight for 0.5 s, all capped at
    `--render-wait`. Google pages keep connections open, so myaccount.google.com takes the
    whole 15 s; the DOM is taken as it is at the cap.
  - Amazon INPUTs are refused (exit 2) before anything is opened. `is_amazon` covers
    `amazon.<tld>`, its subdomains, `amzn.*` and `a.co`, not `amazonaws.com`.
  - Live check (2026-11-09): `ldl https://myaccount.google.com/ --logged-in --kind page
    --dry-run` lists 23 links including `/personal-info`, `/security` and
    `/data-and-privacy`; without `--logged-in` the same page has 12 sign-up and marketing
    links.
  - Google cookies sent from Python work, and did not sign that Chrome out (checked
    2026-11-09, LDL-8tladu, after Alex said to try it and fix any fallout): `ldl
    'https://drive.google.com/uc?export=download&id=<his 211-byte README.txt>'
    --logged-in` saved the file; curl without cookies gets the sign-in page; myaccount
    was still signed in right after and minutes later. The earlier sign-out (2026-11-01)
    came from copying Google cookies into another Chrome, which this does not do.
  - When the URL is itself a file (that Drive link: 303 to drive.usercontent.google.com,
    `Content-Disposition: attachment`), cookies are taken for the INPUT URL and the
    file's URL before the window closes.
  - `--logged-in` implies `--scrape` for URL INPUTs: yt-dlp's GoogleDrive extractor claims
    every `drive.google.com` link as a video and, with no cookies, gets a 403.

## Extras Alex chose (2026-11-09)

He was asked which extras to build (ticket LDL-yz1wk8) and answered "do all the extras".
Each is one ticket, built in this order because each touches `cli.py` and the README and
the later ones build on the earlier ones: next pages, probe, yt-dlp/gallery-dl, logged-in
pages. All four are opt-in except one: a URL INPUT that yt-dlp or gallery-dl claims is
handed to that tool (section 3). Defaults below were chosen without asking him, like the
ones above.

With the extras, the pipeline is:

    inputs -> (media URL? hand to yt-dlp/gallery-dl) -> fetch, render or logged-in Chrome
           -> extract -> next pages -> classify (+ video, gallery) -> probe -> filter -> act

### 1. Next pages: `--pages N`

- `--pages N` scrapes up to N pages per URL INPUT: the page itself plus up to N-1 "next"
  pages. Default 1, which is today's behaviour. Saved source and stdin stay one page.
- The next link is, in order: `<link rel=next>` or an `<a>` whose `rel` contains `next`;
  else the first `<a>` whose text, `aria-label` or `title` (whitespace collapsed, case
  ignored) is one of `next`, `next page`, `next ›`, `next »`, `›`, `»`, `>`, `>>`, `older`,
  `older posts`. `--next REGEX` replaces that rule: the first `<a>` whose URL or text
  matches.
- Paging stops at N, when there is no next link, when the next URL was already visited,
  when it is on another host, or when a page fails (the failure counts; the links already
  gathered are kept). It also stops once `--limit` links survive the filters.
- Each next page is loaded the way its first page ended up being loaded: if page 1 was
  rendered (`--render` or the fallback), the rest are rendered straight away.
- One second between pages of the same INPUT. Stderr names each page: `page 2/5: URL: 40 links`.
- Code: `ldl/pages.py` (`find_next(html, page_url, next_re, visited)`), the loop in
  `cli.follow_next`, called from `cli.gather`.

### 2. Extension-less download links: `--probe`

Download buttons like `/download?id=123` or SourceForge's `.../file.tar.gz/download` are
`page` links today and are skipped.

- `--probe` asks the server what each `page` link is, for links that pass `--match`,
  `--exclude` and `--same-host`. HEAD with redirects followed; if HEAD gives 4xx/5xx, a
  streamed GET that is closed after the headers. Browser User-Agent, `Referer` = the
  source page, `-j` in parallel. At most `--probe-max` (default 100) probes per run;
  the rest stay `page` and stderr says how many were not probed.
- Result: a redirect to `magnet:` is a `magnet`; `application/x-bittorrent` or a final
  URL ending `.torrent` is a `torrent`; `Content-Disposition: attachment` or a filename
  in it, or any non-HTML Content-Type, is a `file`; anything else stays a `page`.
- `--ext` is tested against the probed file name (from Content-Disposition, else the final
  URL) for probed links.
- With `--probe`, the render fallback is decided after probing: render only if nothing
  survives the filters once the static page's links are probed.
- Code: `ldl/probe.py`, wired in `cli.py` between gathering and filtering. `download.py`
  already names files from Content-Disposition.

### 3. Video and gallery pages: yt-dlp and gallery-dl

- Two new kinds. `video`: an http(s) link one of yt-dlp's site extractors claims
  (`yt_dlp.extractor.gen_extractor_classes()`, every `suitable()` except the generic one).
  `gallery`: a link gallery-dl claims (`gallery_dl.extractor.find(url)`, except its
  `directlink` and `generic` extractors). gallery-dl is asked first (changed while
  building it; see "Details settled"). Only links that would
  otherwise be `page` are checked, so a `.mp4` link stays a `file` and `.torrent` a `torrent`.
- A URL INPUT that one of them claims is handed to that tool directly instead of being
  scraped (`ldl 'https://www.youtube.com/watch?v=...'`, `ldl https://imgur.com/a/...`).
  `--scrape` forces scraping it as a page.
- Links of these kinds found on a page are not in the default `--kind` (a page linking 50
  videos should not download 50 videos unasked): `--kind video`, `--kind file,gallery`.
- Act, one URL at a time, into the same `-o DIR` as files:
  - `video`: `python -m yt_dlp -P DIR --download-archive DIR/ldl-yt-dlp-archive.txt URL`
  - `gallery`: `python -m gallery_dl -d DIR --download-archive DIR/ldl-gallery-dl-archive.sqlite3 URL`
    (gallery-dl's own `DIR/<site>/<gallery>/` layout)
  - `--yt-dlp-args "..."` and `--gallery-dl-args "..."` (shlex-split) are appended.
  - A non-zero exit is a failure. One manifest line per URL: url, tool, status, exit code.
  - The archives make a re-run skip what is already done.
- `yt-dlp` and `gallery-dl` become dependencies of the package and are run with the
  venv's own Python, so matching and downloading use the same version. The copies in
  `~/.local/bin` are left alone. When a site breaks: `.venv/bin/pip install -U yt-dlp gallery-dl`.
- Tests substitute the tools through `LDL_YTDLP_CMD` and `LDL_GALLERYDL_CMD`;
  `tests/conftest.py` points both at `/bin/false`, as it does for qBittorrent.
- Code: `ldl/media.py` (claiming and the hand-off).

### 4. Pages behind Alex's logins: `--logged-in`

- `--logged-in` loads URL INPUTs (and their next pages) in the logged-in automation
  Chrome (CDP `http://127.0.0.1:9333`, profile `~/.config/chrome-automation`; see the
  drive-chrome skill) instead of `requests` or headless Chrome. It takes the DOM after
  JavaScript. It cannot be combined with `--render` or `--no-render`.
- ldl talks CDP itself with `websocket-client` instead of calling a separate webdriver helper,
  so it does not depend on another repo: `Target.createTarget` with `newWindow: true`
  (its own window), navigate, wait for the load event and then for the network to be
  quiet for 0.5 s (capped by `--render-wait`), read `document.documentElement.outerHTML`,
  then `Network.getCookies` for the page URL and every kept http(s) link, and close its
  window in a `finally`. It never touches another tab, never starts, stops or restarts
  that Chrome, and never changes its profile. If :9333 is not answering, the page fails
  with a message naming `launch_chrome.sh`. `LDL_CDP_URL` overrides
  the address (tests).
- Downloads and probes from that page send the cookies Chrome returned for each URL, held
  in memory only: never written to disk, the manifest, or stderr.
- Guards, in code: amazon hosts are refused (exit 2; Amazon is off-limits to all
  automation). Only INPUT URLs and their same-host next pages are opened in that Chrome,
  never discovered links. Magnets and `.torrent` links are handled as usual.
- The CLAUDE.md rule still binds agents: never use `--logged-in` on a torrent site or any
  untrusted site. The tool cannot tell which sites are trusted; Alex's explicit flag is
  the opt-in.
- Code: `ldl/chrome.py`.

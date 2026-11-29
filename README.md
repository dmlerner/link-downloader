# ldl: link downloader

`ldl` takes a web page (by URL, as saved source, or piped from the clipboard) or a plain
list of links. It finds every downloadable link and fetches them all. Ordinary files are
downloaded over HTTP into a folder. Magnet and `.torrent` links go to your running
qBittorrent and are started. If a page has no matching links until its JavaScript runs,
`ldl` renders it with headless Chrome, using a throwaway profile. Re-running is cheap:
files already downloaded and torrents qBittorrent already has are skipped. Video pages
(YouTube and the ~1,800 other sites yt-dlp knows) go to yt-dlp, and image galleries
(imgur, reddit, twitter, boorus, ...) go to gallery-dl. It goes one level deep and never
crawls.

`ldl` is on your PATH as `~/bin/ldl`, a wrapper around this folder's `.venv`.

## The two you'll use most

Every magnet on a Pirate Bay search, added to qBittorrent and started:

    ldl 'https://thepiratebay.org/search.php?q=ubuntu' --save-path /zfs/linux-isos/ubuntu

Every file a page links to, here only the `.sig` files, into `./ftp.gnu.org-hello/`:

    ldl https://ftp.gnu.org/gnu/hello/ --ext sig

Run the same command again and it downloads nothing new ("all 19 already done").

Add `--dry-run` to either one to see the links without doing anything.

## Inputs

A page URL, as above. If the URL turns out to be a file rather than HTML, `ldl`
downloads it.

Saved page source, with `--base` so that relative links resolve:

    curl -s https://ftp.gnu.org/gnu/hello/ > hello.html
    ldl hello.html --base https://ftp.gnu.org/gnu/hello/ --ext sig

Source copied from your browser (view-source, select all, Ctrl+C), piped in as `-`:

    xclip -o -selection clipboard | ldl - --base https://ftp.gnu.org/gnu/hello/ --ext sig

Plain `xclip -o` reads the mouse selection instead of the Ctrl+C clipboard.

A list file. Every `http(s)://` or `magnet:` link in it is taken as is, not scraped:

    ldl sigs.txt

A single magnet:

    ldl 'magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567&dn=ubuntu-24.04-desktop-amd64.iso'

You can mix several inputs in one command.

## Filters

Links are sorted into kinds: `file` (a path with a non-web-page extension), `magnet`,
`torrent` (a URL ending in `.torrent`), `video` and `gallery` (sites yt-dlp or
gallery-dl handle, skipped by default; see below), and `page` (everything else, skipped
by default).

    ldl https://ftp.gnu.org/gnu/hello/ --kind page --dry-run            # only the page links
    ldl https://ftp.gnu.org/gnu/hello/ --ext tar.gz --exclude '\.sig$' --limit 3
    ldl https://ftp.gnu.org/gnu/ --kind page --same-host --match hello --dry-run

`--match` and `--exclude` are regexes tested against both the URL and the link text, and
they ignore case. `--limit N` keeps the first N links after the other filters.

Images and other embedded media are skipped unless you pass `--embedded`:

    ldl https://en.wikipedia.org/wiki/GNU_Hello --embedded --match 'thumb\.wikimedia' --dry-run

## Next pages

`--pages N` follows each page's "next" link, up to N pages per URL. The next link is a
`rel=next` link, else a link reading "Next", "Next »", "»", "Older posts" and the like:

    ldl 'https://en.wikipedia.org/wiki/Category:Free_software_programmed_in_Python' \
        --pages 3 --kind page --match 'wiki/[^:]+$' --dry-run

That category has two pages, so it stops after page 2 ("no next page after page 2").
Paging also stops at a page already visited, a next link on another host, a failed page,
or once `--limit` links are found. If page 1 had to be rendered, the rest are rendered
too.

`--next REGEX` picks the next link yourself: the first link whose URL or text matches
(ignoring case), skipping pages already seen. Match the link's text where you can:

    ldl 'https://en.wikipedia.org/wiki/Category:Free_software_programmed_in_Python' \
        --pages 3 --next '^next page$' --kind page --match 'wiki/[^:]+$' --dry-run

A loose URL pattern can land on the same page under another URL. On that category,
`--next 'pagefrom='` makes page 3 a copy of page 2 (`...&useparsoid=0`).

Hacker News refuses its later pages to `ldl`'s plain fetch, so render it:

    ldl https://news.ycombinator.com/ --pages 3 --kind page --render --dry-run

The Pirate Bay's search shows all results on one page, so `--pages` isn't needed there.
Saved source and stdin are always one page.

## Download buttons with no file extension: --probe

Links like `/download?id=123` or SourceForge's `.../file.tar.gz/download` look like web
pages, so they are skipped. `--probe` asks the server what each one is (a HEAD request,
or a GET stopped after the headers) and treats it as a file, `.torrent` or magnet when
the server says so:

    ldl 'https://sourceforge.net/projects/optipng/files/OptiPNG/optipng-0.7.8/' \
        --probe --same-host --match '/download$' --kind file --dry-run

That lists the 5 download links. Drop `--dry-run` to download them, named the way the
server names them (`optipng-0.7.8-win32.zip`, not `download`):

    ldl 'https://sourceforge.net/projects/optipng/files/OptiPNG/optipng-0.7.8/' \
        --probe --same-host --match 'win32\.zip/download$' -o optipng

Running it again downloads nothing ("all 1 already done").

- Only page links that pass `--match`, `--exclude` and `--same-host` are probed, so narrow
  them: without the two filters that page costs 63 probes and also turns up its RSS
  feed as a "file".
- `--probe-max N` caps the probes per run (default 100). The rest stay pages, and stderr
  says how many.
- `--ext` checks the name the server gives, so `--probe --ext zip` works on these links.

## Videos and galleries: yt-dlp and gallery-dl

A URL that yt-dlp or gallery-dl knows how to handle is given to that tool instead of being
scraped. Files land in the same `-o DIR` as ordinary files:

    ldl 'https://www.youtube.com/watch?v=jNQXAC9IVRw' -o media
    ldl 'https://safebooru.org/index.php?page=post&s=list&tags=cat+landscape' \
        -o gallery --gallery-dl-args '--range 1-3'

Run either again and it downloads nothing: each tool keeps a download archive in the
folder (`ldl-yt-dlp-archive.txt`, `ldl-gallery-dl-archive.sqlite3`). gallery-dl
puts files in its own `DIR/<site>/<gallery>/` folders. Video and gallery URLs in a list
file are handed over the same way.

- `--yt-dlp-args ARGS` and `--gallery-dl-args ARGS` add arguments to every run of that
  tool, e.g. `--yt-dlp-args '-f best[height<=720]'`. A single argument that starts
  with `-` needs `=`: `--yt-dlp-args=-x`.
- `--scrape` scrapes such a URL as a page instead of handing it over.
- Links to videos and galleries found *on* a page are skipped unless you ask for them,
  so a page linking 50 videos doesn't download 50 videos:

      ldl https://en.wikipedia.org/wiki/Me_at_the_zoo --kind video --match 'youtube\.com' --dry-run

  yt-dlp also claims news sites' articles (CNN, BBC, NYT, The Verge, ...), which is why
  that example adds `--match`. Without it, that page lists 13 "videos".
- When a site both tools know comes up, gallery-dl gets it, because it fetches a
  post's pictures as well as its videos. Wikipedia, archive.org item pages and Dropbox
  shares are always scraped, since `ldl` gets their files better itself.
- yt-dlp warns that it has no JavaScript runtime for YouTube. Downloads still work, but
  a few formats may be missing.
- When a site breaks, update the tools: `.venv/bin/pip install -U yt-dlp gallery-dl`.

## Save a list with --dry-run, act on it later

`--dry-run` prints one bare URL per line on stdout, with commentary on stderr, so its
output can be fed straight back in as a list file:

    ldl https://ftp.gnu.org/gnu/hello/ --ext sig --match '2\.12' --dry-run > sigs.txt
    ldl sigs.txt                        # downloads those 4 into ./sigs/

    ldl 'https://thepiratebay.org/search.php?q=ubuntu' --kind magnet --dry-run > ubuntu-magnets.txt

## Files

    ldl https://ftp.gnu.org/gnu/hello/ --ext sig -o hello-sigs -j 8

- `-o DIR` sets the folder. The default is `<host>-<last path part>` of the first input,
  or a list file's name.
- `-j N` sets how many downloads run in parallel. The default is 4.
- Downloads go to `NAME.part` and are renamed when they finish. An interrupted file
  resumes. Each download gets 3 tries.
- `ldl` never overwrites a file it did not write. A name clash becomes `NAME-1.ext`.
- `DIR/ldl-manifest.jsonl` records every download: URL, file, bytes, status, source page.
  Videos and galleries get a line too: URL, tool, status, exit code.

## Torrents

    ldl ubuntu-magnets.txt --save-path /zfs/linux-isos/ubuntu --category ubuntu --paused

- `--save-path DIR` sets where qBittorrent saves. The default is the client's own.
- `--category NAME` sets the qBittorrent category.
- `--paused` adds the torrents without starting them.

Links are handed to qBittorrent's GUI through its command line. If qBittorrent isn't
running, `ldl` starts it on `DISPLAY=:0` first. An add counts as done once its
`<infohash>.fastresume` appears in `~/.local/share/qBittorrent/BT_backup/`; magnets
already there are skipped. `ldl` never changes qBittorrent's settings and never turns on
its Web UI.

## Rendering

`ldl` renders with headless Chrome only when the static page gives no matching links
(with `--probe`, once the static page's links have been probed).
To change that:

- `--render`: render straight away and skip the static fetch.
- `--no-render`: never render.
- `--render-wait MS`: how long the page's JavaScript gets (default 15000).

## Pages behind your logins: --logged-in

`--logged-in` loads URL pages in your logged-in automation Chrome (the one on CDP port
9333, profile `~/.config/chrome-automation`) instead of fetching them, so it sees what
you see when signed in. Your Google account page, signed in (without `--logged-in` you
get the sign-up page):

    ldl https://myaccount.google.com/ --logged-in --kind page --dry-run

It opens its own window in that Chrome and always closes it; it never touches your other
tabs, never starts or restarts that Chrome, and never changes its settings. Next pages
(`--pages`) load there too. It takes the page after its JavaScript has run, waiting for
the network to go quiet for at most `--render-wait` (default 15 s), so it replaces
`--render` and `--no-render`.

Probes and downloads from those pages send that Chrome's cookies for each link, held in
memory only: they are never written to disk, the manifest, or the screen. Videos,
galleries and torrents get no cookies.

If that Chrome isn't running, the page fails and `ldl` says how to start it
(`launch_chrome.sh`). Amazon is refused outright (exit 2).

Only use it on sites you trust: the page runs in a browser that is signed in to your
accounts.

A file in your own Google Drive, by its download link (without `--logged-in` this gets
Google's sign-in page):

    ldl 'https://drive.google.com/uc?export=download&id=FILE_ID' --logged-in

With `--logged-in`, URL INPUTs are always loaded in that Chrome, never handed to yt-dlp
or gallery-dl (as if `--scrape` were given): those tools would get none of its cookies,
and yt-dlp claims every Google Drive link as a video.

## Sites that challenge bots

`ldl` sends a Chrome User-Agent. If Cloudflare answers with a bot challenge (SourceForge
does), it asks once more with a plain `python-requests` User-Agent, which those sites let
through.

## Exit codes

- 0: everything worked.
- 1: something failed. The failures are listed on stderr.
- 2: usage error.

## Rebuilding the venv

From this folder (`python3.12 -m venv` is broken on this machine, so use 3.13):

    python3.13 -m venv .venv
    .venv/bin/pip install -e '.[test]'
    .venv/bin/pytest

`~/bin/ldl` calls `.venv/bin/ldl`, so it keeps working after a rebuild.
The design and its decisions are in `docs/plan.md`.

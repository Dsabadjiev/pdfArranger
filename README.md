# pdfcompose
Written by Claude, with some minor modifications by authors based on use. 


Arrange plots and pages from many PDFs into one document. You describe the layout in a
short text file (or a Python script). pdfcompose writes an **editable LaTeX file** and
compiles it to PDF. Plots are embedded with `\includegraphics[page=…, trim=…, clip]`, so
they stay vector, and text pages are plain LaTeX, so math just works.

```bash
python pdfcompose.py weekly.spec                      # -> weekly.tex + weekly.pdf
python pdfcompose.py weekly.spec --set mode=beamer -o slides/weekly.pdf
python pdfcompose.py --info plots/*.pdf               # page counts and sizes
```

## Quick install

```bash
# 1. put the pdfcompose folder somewhere, then:
cd pdfcompose
pip install -r requirements.txt        # add --user on a shared cluster without a venv

# 2. check the non-Python tools
pdflatex --version                     # required
kpsewhich pdfpages.sty                 # optional; prints a path if installed
gs --version                           # optional (better trimming)

# 3. try the example
cd example
python ../pdfcompose.py weekly.spec    # -> weekly.tex + weekly.pdf
```

To run it from anywhere, add an alias to your shell config, for example
`alias pdfcompose='python /path/to/pdfcompose/pdfcompose.py'`. To use the Python API
from your own scripts, add the folder to `PYTHONPATH`.

If pdflatex or Ghostscript is missing:

| system | pdflatex | Ghostscript |
|---|---|---|
| Ubuntu/Debian | `sudo apt install texlive-latex-extra` | `sudo apt install ghostscript` |
| macOS (Homebrew) | `brew install --cask mactex-no-gui` | `brew install ghostscript` |
| Windows | MiKTeX (miktex.org), which installs packages on demand | Ghostscript installer (ghostscript.com) |
| HPC cluster | check `module avail texlive`, or ask your admins | check `module avail ghostscript`, or `conda install -c conda-forge ghostscript` |

If `kpsewhich pdfpages.sty` prints nothing, you can install it with `tlmgr install pdfpages`
(on a cluster without admin rights: `tlmgr init-usertree` once, then
`tlmgr --usermode install pdfpages`), or `sudo apt install texlive-latex-extra` on
Ubuntu/Debian. On MiKTeX, `kpsewhich` stays empty until a package is first used,
and MiKTeX installs it automatically on the first compile.

Ghostscript is optional. Without it, trimming uses PyMuPDF (from `requirements.txt`),
and with neither, plots just aren't trimmed and you get a warning.

## Requirements

- Python ≥ 3.8 with `pypdf ≥ 3.0`
- `pdflatex` with `graphicx` (part of every TeX install)
- Optional: `pdfpages`, used for `pages` blocks (whole pages included verbatim). Without it,
  those pages are still included, but inside the normal page margins instead of edge to edge.
- For whitespace trimming: Ghostscript (preferred), or PyMuPDF ≥ 1.24.3, < 2 + numpy.
  PyMuPDF is pinned below 2.0 because 2.x pulls in machine-learning add-ons
  (onnxruntime and friends) that pdfcompose doesn't need. If you already have 2.x
  installed for something else, it works fine with pdfcompose too.

## Conventions

- **Files** are 0-based, like the Python list (`0`, `1`, …), or referred to by an alias
  you define (`run0`, `eff`, …).
- **Pages** are 1-based, like in a PDF viewer. Negative numbers count from the end.

| page spec | meaning |
|---|---|
| `3` | page 3 |
| `2-5` | pages 2, 3, 4, 5 |
| `2,4,7` | those pages |
| `3-` | page 3 to the end |
| `-1` | last page |
| `-2--1` or `-2-` | last two pages |
| `:` | all pages |

A single plot is written `FILE:PAGE`, for example `0:2`, `run1:-1`, or `eff:3`.

## The spec format

One command per line. `#` starts a comment, except inside quotes. Quote anything with
spaces. Backslashes are passed through literally, so LaTeX in titles and captions works
as you'd type it.

```text
# ---- setup -------------------------------------------------------------
set paper=letter landscape=yes margin=1.2cm      # settings (see table below)

file run0 = plots/run0_summary.pdf               # one file with an alias
file run1 = plots/run1_summary.pdf
file run2 = plots/run2_summary.pdf
file hit  = plots/hitmap.pdf
files plots/scan_*.pdf                           # glob: added in sorted order (index only)

preamble                                         # extra packages / macros
  \usepackage{siunitx}
  \newcommand{\Vth}{V_{\mathrm{th}}}
end

# ---- content -----------------------------------------------------------
title Weekly update                              # centered divider page

text "Summary"                                   # a text page: body is raw LaTeX
  Plateau at $\Vth \approx \SI{3.2}{mV}$.
  \[ \varepsilon(V) = \tfrac12\bigl[1+\operatorname{erf}((V-V_0)/\sqrt2 s)\bigr] \]
end

grid run0:1 run0:2                               # side by side on ONE page
grid run0:1="Efficiency" run0:2="Residuals ($\sigma_x$)" title="Run 0"
grid run0:1-4 cols=2                             # page range -> 4 plots, 2x2

each files=run0,run1,run2 pages=2-3 nocollate per_page=3 captions=auto
each files=: pages=-1 collate per_page=4         # last page of every file, 4-up

pages hit:1 run0:4-5                             # include whole pages untouched

latex                                            # anything else, raw (own page)
  \section*{Backup}
  \includegraphics[page=5,width=.5\linewidth]{plots/run0_summary.pdf}
end
```

### Commands

| command | what it does |
|---|---|
| `set key=value …` | Change settings. Can appear anywhere; applies to the whole document. |
| `file ALIAS = path.pdf` | Add one file under a name (it also gets the next index). |
| `files a.pdf b.pdf plots/*.pdf` | Add files by index, with globs expanded in sorted order. |
| `grid PLOTS… [options]` | Put the plots on **one** page, laid out automatically. |
| `each [options]` | Same pages from several files, tiled `per_page` at a time. |
| `pages FILE:PAGES …` | Include full pages verbatim (scaled to the paper). |
| `title TEXT` | A centered divider page. |
| `text "TITLE"` … `end` | A page with a title and a raw-LaTeX body. |
| `latex` … `end` | Raw LaTeX on its own page (in beamer mode, write your own frames). |
| `preamble` … `end` | Raw LaTeX added to the preamble. |

Paths are relative to the spec file's directory. Paths you type inside `latex`/`text` blocks are raw LaTeX, so they are relative to the output `.tex` (by default that's next to the spec, so the same thing).

### `grid` options

| option | meaning |
|---|---|
| `FILE:PAGE="caption"` | Caption under one plot. LaTeX allowed; `_ & % # ^` outside `$…$` are escaped for you. |
| `title="…"` | Page title (frame title in beamer). |
| `cols=N` / `rows=N` | Force the layout (otherwise chosen to make plots as large as possible). |
| `captions=none\|auto\|file\|page` | Automatic captions: `auto` = "run0 p.2", `file` = "run0", `page` = "p.2". |

### `each` options

| option | meaning |
|---|---|
| `files=…` | `:` (all), `0,2`, `0-2`, or aliases `run0,run1` |
| `pages=…` | Any page spec, applied to every file |
| `collate` (default) | File by file: f0p2 f0p3 f1p2 f1p3 … |
| `nocollate` | Page by page: f0p2 f1p2 f2p2 f0p3 … (good for comparing runs) |
| `per_page=N` | Plots per output page (default 1) |
| `title=`, `cols=`, `rows=`, `captions=` | As for `grid`; applied to each generated page |

### Settings

| setting | default | meaning |
|---|---|---|
| `mode` | `pages` | `pages` (article) or `beamer` (slides) |
| `paper` | `letter` | `letter legal a3 a4 a5 16:9 4:3`, or a size like `30cmx20cm` (pages mode) |
| `landscape` | `yes` | Turn portrait papers sideways |
| `margin` | `1.5cm` | Page margin (pages mode) |
| `gap` | `8pt` | Space between plots |
| `fontsize` | `11` | Document font size (10/11/12 in pages mode; 8, 9, 10, 11, 12, 14, 17, 20 in beamer) |
| `trim` | `yes` | Crop whitespace around each plot |
| `pad` | `2pt` | Whitespace kept around a trimmed plot |
| `captions` | `none` | Default caption mode for all grids |
| `capsize` | `small` | LaTeX size command for captions (`footnotesize`, `scriptsize`, …) |
| `min_scale` | `0.5` | Warn when a plot is shrunk below this factor |
| `max_per_page` | `12` | Warn when a page holds more plots than this |
| `aspect` | `169` | Beamer aspect ratio: `169 1610 149 43 32 54` |
| `theme` | `default` | Beamer theme |

Any setting can be overridden from the command line: `--set paper=a4 --set mode=beamer`.

## Layout

pdfcompose reads each source page's size, measures its drawn content (for trimming),
and tries every row/column arrangement. It picks the one that gives the plots the most
total area. Within a row, plots share one height and their widths follow their aspect
ratios ("justified rows"), so a square hitmap next to a wide 1D plot doesn't waste
space. Use `cols=`/`rows=` to override.

## Checks and warnings

Errors stop with the spec line that caused them, for example a page out of range, an
unknown alias or setting, a typo'd command, a missing file, or a `text` block without
`end`. If pdflatex fails, the error is mapped back to the block and spec line that
produced the offending LaTeX.

Warnings point out things that compile but probably aren't what you want:

- **Plots shrunk too much.** Reports the effective size of 10pt labels next to your
  body text.
- **Plots in one grid scaled very differently.** Their axis labels will look
  inconsistent; usually this means the figures were made at different sizes.
- **A grid or divider that spilled onto a second page,** or a text page that runs long.
  These are detected after compiling.
- **A verbatim page whose orientation doesn't match the output paper.**
- **Blank or rotated source pages,** missing trim tools, filenames LaTeX may choke on,
  and overfull boxes.

## Python API

Everything in the spec has a one-to-one method:

```python
from pdfcompose import Composer

c = Composer(["plots/run0_summary.pdf", "plots/run1_summary.pdf"], paper="a4")
c.add_file("plots/hitmap.pdf", alias="hit")
c.preamble(r"\usepackage{siunitx}")

c.divider("Weekly update")
c.text("Summary", r"Plateau at $V_{\mathrm{th}} \approx \SI{3.2}{mV}$.")
c.grid("0:1", (1, 1, r"run 1, $\epsilon$"), "hit:1", title="Overview")
c.each(files=[0, 1], pages="2-3", collate=False, per_page=2, captions="auto")
c.pages("hit", 1)
c.latex(r"\section*{Backup} ...")

c.write("out/summary.pdf")            # writes out/summary.tex and compiles it
c.write("out/summary.pdf", compile=False)
print(c.warnings)                     # list of warning strings
print(c.info())                       # page counts/sizes of the inputs

c2 = Composer.from_spec("weekly.spec", mode="beamer")   # spec + overrides
```

Plots can be given as `"FILE:PAGE"` strings (ranges allowed: `"0:1-4"`), `(file, page)`
or `(file, page, caption)` tuples, where `file` is an index or alias.

## Editing the output

The `.tex` file is meant to be edited. Each block starts with a comment such as
`% [4] grid (line 21)`, and every plot is one line:

```latex
\pcplot{0.492}{12.84cm}{page=2,trim=13.6bp 1.5bp 42.6bp 23.7bp,clip}{plots/run0_summary.pdf}{Residuals}
%       width (fraction of \linewidth)  max height  includegraphics options  file  caption
```

The helper macros `\pcplot`, `\pctitle` and `\pccapfont` are defined at the top, so
you can restyle all plots or captions in one place. Frames from a beamer build can be
pasted into an existing talk. Copy the `\pcplot` definition along with them, or replace
`\pcplot{…}` with plain `\includegraphics`.

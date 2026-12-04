#!/usr/bin/env python3
"""
pdfcompose -- arrange plots/pages from many PDFs into a LaTeX document (and PDF).

Two ways to use it (they are equivalent):

  1. A plain-text spec file           ->  python pdfcompose.py talk.spec
  2. The Python API                   ->  see Composer below

Output is an editable .tex file (plus the compiled .pdf). Plots are included with
\\includegraphics[page=..., trim=..., clip], so they stay vector and you can tweak
the LaTeX by hand afterwards. Text pages are raw LaTeX, so math just works.

Conventions
  * files are 0-based (like a Python list) or referred to by alias
  * pages are 1-based (like a PDF viewer); negative counts from the end (-1 = last)
  * page specs: 3   2-5   2,4,7   3-  (3 to end)   -2--1   :  (all)

Requires: python >= 3.8, pypdf, pdflatex. For whitespace trimming: Ghostscript
(preferred) or PyMuPDF; if neither is found, trimming is skipped with a warning.
See README.md for the spec format.
"""
from __future__ import annotations

import argparse
import glob
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
from dataclasses import dataclass, field
from typing import Optional

from pypdf import PdfReader

__all__ = ["Composer", "SpecError", "parse_pages"]

# --------------------------------------------------------------------------- #
# units, paper sizes
# --------------------------------------------------------------------------- #
UNITS = {"pt": 72 / 72.27, "bp": 1.0, "mm": 72 / 25.4, "cm": 72 / 2.54, "in": 72.0}

PAPERS = {  # (width, height) in bp, portrait unless inherently landscape
    "letter": (612, 792), "legal": (612, 1008),
    "a3": (841.89, 1190.55), "a4": (595.28, 841.89), "a5": (419.53, 595.28),
    "16:9": (960, 540), "4:3": (720, 540),          # slide-shaped pages
}
BEAMER_ASPECT = {"169": (160, 90), "1610": (160, 100), "149": (140, 90),
                 "43": (128, 96), "32": (135, 90), "54": (125, 100)}  # mm

DEFAULTS = dict(
    mode="pages",        # pages | beamer
    paper="letter",      # name from PAPERS, or e.g. 30cmx20cm
    landscape=True,      # rotate portrait papers to landscape (pages mode)
    margin="1.5cm",
    gap="8pt",           # space between plots
    fontsize=11,         # 10, 11, 12
    trim=True,           # crop whitespace around plots
    pad="2pt",           # whitespace kept around trimmed plots
    min_scale=0.5,       # warn if a plot is shrunk below this factor
    max_per_page=12,     # warn if more plots than this on one page
    captions="none",     # default for grids: none | auto | file | page
    capsize="small",     # LaTeX size for captions
    theme="default",     # beamer theme
    aspect="169",        # beamer aspect ratio
)


def to_bp(x) -> float:
    if isinstance(x, (int, float)):
        return float(x)
    m = re.fullmatch(r"\s*([\d.]+)\s*(pt|bp|mm|cm|in)?\s*", str(x))
    if not m:
        raise ValueError(f"can't parse length {x!r} (use e.g. 1.5cm, 10mm, 8pt, 0.5in)")
    return float(m.group(1)) * UNITS[m.group(2) or "bp"]


def to_bool(x) -> bool:
    if isinstance(x, bool):
        return x
    s = str(x).lower()
    if s in ("1", "yes", "true", "on", "y"):
        return True
    if s in ("0", "no", "false", "off", "n"):
        return False
    raise ValueError(f"expected yes/no, got {x!r}")


class SpecError(Exception):
    pass


# --------------------------------------------------------------------------- #
# page specs
# --------------------------------------------------------------------------- #
def parse_pages(spec, npages: int, what: str = "file") -> list[int]:
    """Page spec -> list of 0-based indices.  Accepts int, list, or string."""
    if spec is None or (isinstance(spec, str) and spec.strip() in (":", "all", "")):
        return list(range(npages))
    if isinstance(spec, int):
        spec = [spec]
    if isinstance(spec, str):
        nums = []
        for part in spec.split(","):
            part = part.strip()
            if re.fullmatch(r"-?\d+", part):
                nums.append(int(part))
                continue
            m = re.fullmatch(r"(-?\d+)-(-?\d*)", part)
            if not m:
                raise SpecError(f"bad page spec {part!r} (use 3, 2-5, 3-, -1, 2,4)")
            a = int(m.group(1))
            b = int(m.group(2)) if m.group(2) else -1
            a = a if a > 0 else npages + a + 1
            b = b if b > 0 else npages + b + 1
            if a > b:
                raise SpecError(f"empty page range {part!r} ({what} has {npages} pages)")
            nums.extend(range(a, b + 1))
        spec = nums
    out = []
    for p in spec:
        i = p - 1 if p > 0 else npages + p
        if p == 0 or not 0 <= i < npages:
            raise SpecError(f"page {p} out of range: {what} has {npages} page(s)")
        out.append(i)
    return out


# --------------------------------------------------------------------------- #
# LaTeX helpers
# --------------------------------------------------------------------------- #
_SPECIAL = {"_": r"\_", "&": r"\&", "%": r"\%", "#": r"\#", "^": r"\^{}"}


def tex_text(s: str) -> str:
    """Escape _ & % # ^ outside $...$ so filenames etc. are safe; keeps \\commands and math."""
    if s is None:
        return ""
    parts = re.split(r"(\$\$.*?\$\$|\$.*?\$)", s)
    for k in range(0, len(parts), 2):
        parts[k] = re.sub(r"(?<!\\)[_&%#^]", lambda m: _SPECIAL[m.group()], parts[k])
    return "".join(parts)


def tex_path(path: str, outdir: str) -> str:
    try:
        rel = os.path.relpath(path, outdir)
    except ValueError:          # different drive on Windows
        rel = path
    return rel.replace(os.sep, "/")


# --------------------------------------------------------------------------- #
# data model
# --------------------------------------------------------------------------- #
@dataclass
class Source:
    path: str
    alias: Optional[str]
    reader: PdfReader = field(repr=False)
    npages: int = 0

    @property
    def stem(self):
        return os.path.splitext(os.path.basename(self.path))[0]

    def box(self, i):
        """(width, height, rotation) of page i as pdfTeX sees it (crop box)."""
        p = self.reader.pages[i]
        cb = p.cropbox
        return float(cb.width), float(cb.height), int(p.get("/Rotate", 0) or 0) % 360


@dataclass
class Item:
    file: int
    page: int                 # 0-based
    caption: Optional[str] = None


@dataclass
class Block:
    kind: str                 # grid | verbatim | text | latex
    where: str                # for messages, e.g. "line 12"
    items: list = field(default_factory=list)
    title: Optional[str] = None
    body: str = ""
    cols: Optional[int] = None
    rows: Optional[int] = None
    file: int = 0
    pages: list = field(default_factory=list)


# --------------------------------------------------------------------------- #
# whitespace measurement
# --------------------------------------------------------------------------- #
def _bbox_gs(path, pages0, gs):
    """Content boxes (x0,y0,x1,y1) relative to crop box lower-left, via gs bbox device."""
    cmd = [gs, "-q", "-dSAFER", "-dNOPAUSE", "-dBATCH", "-dUseCropBox", "-sDEVICE=bbox",
           "-sPageList=" + ",".join(str(p + 1) for p in pages0), path]
    r = subprocess.run(cmd, capture_output=True, text=True)
    boxes = [tuple(map(float, m.groups())) for m in re.finditer(
        r"%%HiResBoundingBox:\s*([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)", r.stderr + r.stdout)]
    if len(boxes) != len(pages0):
        raise RuntimeError(f"ghostscript returned {len(boxes)} boxes for {len(pages0)} pages")
    return dict(zip(pages0, boxes))


def _bbox_raster(path, pages0):
    """Fallback: render at 144 dpi with PyMuPDF and find non-white pixels."""
    import numpy as np
    import pymupdf
    doc = pymupdf.open(path)
    out = {}
    for i in pages0:
        pg = doc[i]
        pix = pg.get_pixmap(dpi=144, colorspace=pymupdf.csGRAY, alpha=False)
        a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)[:, :pix.width]
        ys, xs = np.nonzero(a < 250)
        if len(xs) == 0:
            out[i] = (0, 0, 0, 0)
            continue
        s = pg.rect.width / pix.width
        H = pg.rect.height
        out[i] = (float(xs.min() * s), float(H - (ys.max() + 1) * s),
                  float((xs.max() + 1) * s), float(H - ys.min() * s))
    return out


# --------------------------------------------------------------------------- #
# the composer
# --------------------------------------------------------------------------- #
class Composer:
    """Build a document block by block, then .write("out.pdf").

    >>> c = Composer(["run0.pdf", "run1.pdf"], paper="a4", landscape=True)
    >>> c.grid("0:1", "0:2", title="Side by side")
    >>> c.each(files=":", pages="2-3", collate=False, per_page=2, captions="auto")
    >>> c.text("Fit results", r"$\\sigma = 12.3 \\pm 0.4\\,\\mu$m")
    >>> c.write("summary.pdf")
    """

    def __init__(self, files=None, basedir=".", **settings):
        self.basedir = basedir
        self.sources: list[Source] = []
        self.aliases: dict[str, int] = {}
        self.blocks: list[Block] = []
        self.extra_preamble: list[str] = []
        self.warnings: list[str] = []
        self.settings = dict(DEFAULTS)
        self.set(**settings)
        for f in files or []:
            self.add_files(f)

    # ---------------- setup ----------------
    def set(self, **kw):
        for k, v in kw.items():
            if k not in DEFAULTS:
                raise SpecError(f"unknown setting {k!r}; valid: {', '.join(DEFAULTS)}")
            self.settings[k] = v
        self._geometry()                       # validate paper/mode/aspect/margin early
        for k in ("gap", "pad"):
            to_bp(self.settings[k])
        to_bool(self.settings["trim"]), to_bool(self.settings["landscape"])
        return self

    def add_file(self, path, alias=None) -> int:
        full = path if os.path.isabs(path) else os.path.join(self.basedir, path)
        if not os.path.isfile(full):
            raise SpecError(f"file not found: {full}")
        if re.search(r"[%#~]", os.path.basename(full)):
            self._warn(f"filename {os.path.basename(full)!r} contains % # or ~, "
                       "which LaTeX may choke on; consider renaming")
        r = PdfReader(full)
        self.sources.append(Source(os.path.abspath(full), alias, r, len(r.pages)))
        idx = len(self.sources) - 1
        if alias:
            if not re.fullmatch(r"[A-Za-z_]\w*", alias):
                raise SpecError(f"alias {alias!r} must be a name like eff, run_2")
            self.aliases[alias] = idx
        return idx

    def add_files(self, pattern) -> list[int]:
        """Add one path or a glob pattern (sorted)."""
        full = pattern if os.path.isabs(pattern) else os.path.join(self.basedir, pattern)
        if any(ch in pattern for ch in "*?["):
            hits = sorted(glob.glob(full))
            if not hits:
                raise SpecError(f"no files match {pattern!r}")
            return [self.add_file(h) for h in hits]
        return [self.add_file(pattern)]

    def preamble(self, latex: str):
        """Extra preamble lines, e.g. r'\\usepackage{physics}'."""
        self.extra_preamble.append(latex.strip("\n"))
        return self

    # ---------------- references ----------------
    def _file(self, ref) -> int:
        if isinstance(ref, int):
            if not 0 <= ref < len(self.sources):
                raise SpecError(f"file index {ref} out of range (have {len(self.sources)} files)")
            return ref
        ref = str(ref).strip()
        if re.fullmatch(r"-?\d+", ref):
            return self._file(int(ref) if int(ref) >= 0 else len(self.sources) + int(ref))
        if ref in self.aliases:
            return self.aliases[ref]
        raise SpecError(f"unknown file {ref!r}; aliases: {', '.join(self.aliases) or '(none)'}")

    def _files(self, spec) -> list[int]:
        if spec is None or spec in (":", "all"):
            return list(range(len(self.sources)))
        if isinstance(spec, slice):
            return list(range(len(self.sources)))[spec]
        if isinstance(spec, (list, tuple)):
            return [self._file(f) for f in spec]
        out = []
        for part in str(spec).split(","):
            m = re.fullmatch(r"\s*(\d+)-(\d+)\s*", part)
            out += list(range(int(m.group(1)), int(m.group(2)) + 1)) if m else [self._file(part)]
        return [self._file(i) for i in out]

    def _items(self, refs) -> list[Item]:
        """'0:1', '0:2-4', 'eff:-1', (0, 1), (0, 1, 'caption'), Item -> [Item]"""
        out = []
        for r in refs:
            if isinstance(r, Item):
                out.append(r)
                continue
            cap = None
            if isinstance(r, (tuple, list)):
                f, p, *rest = r
                cap = rest[0] if rest else None
            else:
                r = str(r)
                ref, _, cap = r.partition("=")
                cap = cap or None
                if ":" not in ref:
                    raise SpecError(f"plot reference {r!r} should look like FILE:PAGE, e.g. 0:2")
                f, p = ref.split(":", 1)
            cap = tex_text(cap) if cap else None
            fi = self._file(f)
            src = self.sources[fi]
            pages = parse_pages(p, src.npages, src.stem + ".pdf")
            for k, pi in enumerate(pages):
                out.append(Item(fi, pi, cap if k == 0 else None))
        return out

    # ---------------- building blocks ----------------
    def grid(self, *items, title=None, cols=None, rows=None, captions=None, where=None):
        """Put several plots on ONE page. items: '0:1', (0, 2), 'eff:3=Caption', ..."""
        if len(items) == 1 and isinstance(items[0], list):
            items = items[0]
        its = self._items(items)
        if not its:
            raise SpecError("grid with no plots")
        self._apply_captions(its, captions)
        self.blocks.append(Block("grid", where or f"block {len(self.blocks) + 1}",
                                 items=its, title=title, cols=_int(cols), rows=_int(rows)))
        return self

    def each(self, files=":", pages=":", collate=True, per_page=1, title=None,
             cols=None, rows=None, captions=None, where=None):
        """Same pages from several files.
        collate=True : f0p2 f0p3 f1p2 f1p3 ...  (file by file)
        collate=False: f0p2 f1p2 f2p2 f0p3 ...  (page by page; good for comparing runs)
        per_page     : how many plots per output page (tiled with grid)"""
        fl = self._files(files)
        per = {fi: parse_pages(pages, self.sources[fi].npages, self.sources[fi].stem + ".pdf")
               for fi in fl}
        if to_bool(collate):
            seq = [Item(fi, p) for fi in fl for p in per[fi]]
        else:
            longest = max(len(v) for v in per.values())
            seq = [Item(fi, per[fi][j]) for j in range(longest) for fi in fl if j < len(per[fi])]
        per_page = int(per_page)
        for k in range(0, len(seq), per_page):
            self.grid(seq[k:k + per_page], title=title, cols=cols, rows=rows,
                      captions=captions, where=where)
        return self

    def pages(self, file, pages=":", where=None):
        """Include pages verbatim (full page, scaled to fit)."""
        fi = self._file(file)
        src = self.sources[fi]
        self.blocks.append(Block("verbatim", where or f"block {len(self.blocks) + 1}", file=fi,
                                 pages=parse_pages(pages, src.npages, src.stem + ".pdf")))
        return self

    def text(self, title="", body="", where=None):
        """A page of LaTeX text. With no body it's a centered divider page."""
        self.blocks.append(Block("text", where or f"block {len(self.blocks) + 1}",
                                 title=title, body=textwrap.dedent(body).strip("\n")))
        return self

    def divider(self, title, where=None):
        return self.text(title, "", where=where)

    def latex(self, code, where=None):
        """Raw LaTeX, inserted as-is (starts a new page in pages mode;
        in beamer mode write your own \\begin{frame}...\\end{frame})."""
        self.blocks.append(Block("latex", where or f"block {len(self.blocks) + 1}",
                                 body=textwrap.dedent(code).strip("\n")))
        return self

    def _apply_captions(self, its, mode):
        mode = mode or self.settings["captions"]
        if mode in (None, "none"):
            return
        for it in its:
            if it.caption is None:
                s = self.sources[it.file]
                it.caption = {"auto": f"{s.stem} p.{it.page + 1}", "file": s.stem,
                              "page": f"p.{it.page + 1}"}.get(mode)
                if it.caption is None:
                    raise SpecError(f"captions= must be none|auto|file|page, got {mode!r}")
                it.caption = tex_text(it.caption)

    # ---------------- spec files ----------------
    @classmethod
    def from_spec(cls, path, **overrides):
        with open(path) as fh:
            text = fh.read()
        c = cls(basedir=os.path.dirname(os.path.abspath(path)))
        c.run_spec(text)
        c.set(**overrides)
        return c

    def run_spec(self, text: str):
        lines = text.splitlines()
        i = 0
        while i < len(lines):
            raw = lines[i]
            i += 1
            lineno = i
            if not raw.strip() or raw.strip().startswith("#"):
                continue
            try:
                toks = _tokenize(raw)
            except ValueError as e:
                raise SpecError(f"line {lineno}: {e} (unbalanced quotes?)")
            if not toks:
                continue
            cmd, args = toks[0], toks[1:]
            where = f"line {lineno}"
            try:
                if cmd in ("text", "latex", "preamble"):
                    body = []
                    while i < len(lines) and lines[i].strip() != "end":
                        body.append(lines[i])
                        i += 1
                    if i >= len(lines):
                        raise SpecError(f"'{cmd}' block has no closing 'end'")
                    i += 1
                    body = "\n".join(body)
                    if cmd == "text":
                        self.text(args[0] if args else "", body, where=where)
                    elif cmd == "latex":
                        self.latex(body, where=where)
                    else:
                        self.preamble(body)
                    continue
                if cmd == "files":
                    for p in args:
                        self.add_files(p)
                    continue
                if cmd == "file":
                    # file eff = path   |   file eff path   |   file eff=path
                    a = " ".join(args).replace("=", " ", 1).split(None, 1)
                    if len(a) != 2:
                        raise SpecError("use:  file ALIAS = path.pdf")
                    self.add_file(a[1].strip(), a[0])
                    continue
                if cmd in ("title", "divider"):
                    self.divider(" ".join(args), where=where)
                    continue
                pos, kw, flags = _split_args(args)
                if cmd == "set":
                    self.set(**kw)
                elif cmd == "grid":
                    if pos:
                        raise SpecError(f"unexpected {pos[0]!r}; plots look like FILE:PAGE, options key=value")
                    self.grid(flags.get("items", []), where=where, **kw)
                elif cmd == "each":
                    if pos:
                        raise SpecError(f"unexpected {pos[0]!r}; each takes key=value options")
                    if "collate" in flags:
                        kw["collate"] = flags["collate"]
                    self.each(where=where, **kw)
                elif cmd == "pages":
                    for p in pos + flags.get("items", []):
                        f, _, pg = p.partition(":")
                        self.pages(f, pg or ":", where=where)
                else:
                    raise SpecError(f"unknown command {cmd!r} "
                                    "(set, files, file, grid, each, pages, title, text, latex, preamble)")
            except (SpecError, ValueError, TypeError) as e:
                msg = str(e)
                if isinstance(e, TypeError) and "unexpected keyword" in msg:
                    msg = "unknown option " + msg.split("argument")[-1].strip()
                raise SpecError(f"line {lineno}: {raw.strip()}\n  -> {msg}") from None
        return self

    # ---------------- geometry & layout ----------------
    def _geometry(self):
        s = self.settings
        if s["mode"] == "beamer":
            a = str(s["aspect"]).replace(":", "")
            if a not in BEAMER_ASPECT:
                raise SpecError(f"aspect must be one of {', '.join(BEAMER_ASPECT)}")
            w, h = (x * UNITS["mm"] for x in BEAMER_ASPECT[a])
            return w, h, 1 * UNITS["cm"]
        p = str(s["paper"]).lower()
        if p in PAPERS:
            w, h = PAPERS[p]
        else:
            m = re.fullmatch(r"(.+?)x(.+)", p)
            if not m:
                raise SpecError(f"paper must be one of {', '.join(PAPERS)} or WxH like 30cmx20cm")
            w, h = to_bp(m.group(1)), to_bp(m.group(2))
        if to_bool(s["landscape"]) and h > w:
            w, h = h, w
        return w, h, to_bp(s["margin"])

    def _measure(self):
        """Trimmed size and trim amounts for every plot in a grid."""
        need: dict[int, set] = {}
        for b in self.blocks:
            for it in b.items:
                need.setdefault(it.file, set()).add(it.page)
        trims: dict[tuple, tuple] = {}
        if not to_bool(self.settings["trim"]):
            return trims
        gs = shutil.which("gs") or shutil.which("gswin64c") or shutil.which("gswin32c")
        have_mupdf = _importable("pymupdf") and _importable("numpy")
        if not gs and not have_mupdf:
            self._warn("trim=yes but neither Ghostscript (gs) nor PyMuPDF is available; "
                       "plots are not trimmed (pip install pymupdf, or install ghostscript)")
            return trims
        pad = to_bp(self.settings["pad"])
        for fi, pages in need.items():
            src = self.sources[fi]
            pages = sorted(pages)
            try:
                boxes = _bbox_gs(src.path, pages, gs) if gs else _bbox_raster(src.path, pages)
            except Exception as e:  # noqa: BLE001
                self._warn(f"could not measure whitespace in {src.stem}.pdf ({e}); not trimming it")
                continue
            for p, (x0, y0, x1, y1) in boxes.items():
                w, h, rot = src.box(p)
                if rot:
                    self._warn(f"{src.stem}.pdf p.{p + 1} is rotated ({rot} deg); not trimmed")
                    continue
                if x1 - x0 <= 0 or y1 - y0 <= 0:
                    self._warn(f"{src.stem}.pdf p.{p + 1} looks blank")
                    continue
                trims[(fi, p)] = (max(0, x0 - pad), max(0, y0 - pad),
                                  max(0, w - x1 - pad), max(0, h - y1 - pad))
        return trims

    def _size(self, it, trims):
        w, h, rot = self.sources[it.file].box(it.page)
        if rot in (90, 270):
            w, h = h, w
        t = trims.get((it.file, it.page))
        if t:
            w, h = w - t[0] - t[2], h - t[1] - t[3]
        return w, h

    def _layout(self, b: Block, W, H, trims):
        s = self.settings
        gap = to_bp(s["gap"])
        fs = float(s["fontsize"])
        capfs = fs * {"normalsize": 1, "small": .9, "footnotesize": .8, "scriptsize": .7,
                      "tiny": .5}.get(s["capsize"], .9)
        title_h = 0
        if b.title and s["mode"] != "beamer":
            title_h = fs * 1.44 * 1.3 + 10
        H_avail = (H - title_h) * 0.97          # a little slack so TeX never overflows
        sizes = [self._size(it, trims) for it in b.items]
        aspects = [w / h for w, h in sizes]
        n = len(b.items)

        def cap_h(cw):
            lines = 0
            for it in b.items:
                if it.caption:
                    est = len(re.sub(r"\\\w+|[{}$]", "", it.caption)) * capfs * 0.5
                    lines = max(lines, math.ceil(est / cw) if cw > 0 else 1)
            return lines * capfs * 1.25 + (3 if lines else 0)

        if b.cols:
            cands = [(b.cols, math.ceil(n / b.cols))]
        elif b.rows:
            cands = [(math.ceil(n / b.rows), b.rows)]
        else:
            cands = [(c, math.ceil(n / c)) for c in range(1, n + 1)]
        best = None
        for c, r in cands:
            ch = (H_avail - (r - 1) * gap) / r - cap_h((W - (c - 1) * gap) / c)
            if ch <= 0:
                continue
            # justified rows: plots in a row share one height, widths follow aspect ratio
            rows, area = [], 0.0
            for j in range(0, n, c):
                idx = list(range(j, min(j + c, n)))
                wav = W - (len(idx) - 1) * gap
                h = min(ch, wav / sum(aspects[i] for i in idx))
                rows.append([(i, h * aspects[i], h) for i in idx])
                area += sum(h * h * aspects[i] for i in idx)
            if best is None or area > best[0] * 1.0001:
                best = (area, rows, ch)
        if best is None:
            raise SpecError(f"{b.where}: no room for {n} plots on a page; use fewer per page")
        _, rows, ch = best

        # ---- sanity checks ----
        if n > int(s["max_per_page"]):
            self._warn(f"{b.where}: {n} plots on one page (max_per_page={s['max_per_page']})")
        scales = {}
        for row in rows:
            for i, fw, _ in row:
                scales[i] = fw / sizes[i][0]
        small = {i: sc for i, sc in scales.items() if sc < float(s["min_scale"])}
        if small:
            lo, hi = min(small.values()), max(small.values())
            if len(small) == 1:
                it = b.items[next(iter(small))]
                what = f"{self.sources[it.file].stem}.pdf p.{it.page + 1} is"
            else:
                what = f"{len(small)} of {n} plots are"
            rng = f"{lo:.0%}" if hi - lo < 0.01 else f"{lo:.0%}-{hi:.0%}"
            self._warn(f"{b.where}: {what} shrunk to {rng} (10pt labels become "
                       f"~{10 * lo:.1f}pt next to {s['fontsize']}pt text); consider fewer "
                       "plots per page, a larger paper, or min_scale=... to silence")
        if n > 1 and max(scales.values()) / min(scales.values()) > 1.5:
            lo = min(scales, key=scales.get)
            hi = max(scales, key=scales.get)
            name = lambda i: f"{self.sources[b.items[i].file].stem}.pdf p.{b.items[i].page + 1}"
            self._warn(f"{b.where}: plots are scaled very differently ({name(lo)} at "
                       f"{scales[lo]:.0%}, {name(hi)} at {scales[hi]:.0%}), so their axis labels "
                       "will look different sizes (were they made at different figure sizes?)")
        return rows, gap, cap_h(W / max(len(rw) for rw in rows))

    # ---------------- LaTeX generation ----------------
    def to_latex(self, outdir="."):
        s = self.settings
        beamer = s["mode"] == "beamer"
        if s["mode"] not in ("pages", "beamer"):
            raise SpecError("mode must be pages or beamer")
        PW, PH, M = self._geometry()
        W = PW - 2 * M
        if not beamer and int(float(s["fontsize"])) not in (10, 11, 12):
            raise SpecError("fontsize must be 10, 11 or 12 in pages mode")
        trims = self._measure()
        out = [self._preamble(PW, PH, M, beamer), r"\begin{document}", ""]
        for k, b in enumerate(self.blocks):
            out.append(f"% {'-' * 70}\n% [{k + 1}] {b.kind} ({b.where})")
            if b.kind == "grid":
                if beamer:
                    H = PH - (1.45 if b.title else 0.6) * UNITS["cm"]
                else:
                    H = PH - 2 * M
                out.append(self._tex_grid(b, k, W, H, trims, outdir, beamer))
            elif b.kind == "verbatim":
                srcobj = self.sources[b.file]
                src = tex_path(srcobj.path, outdir)
                pl = ",".join(str(p + 1) for p in b.pages)
                for p in b.pages:
                    w, h, rot = srcobj.box(p)
                    if rot in (90, 270):
                        w, h = h, w
                    if (w > h) != (PW > PH) and abs(w - h) > 0.05 * max(w, h):
                        self._warn(f"{b.where}: {srcobj.stem}.pdf p.{p + 1} is "
                                   f"{'landscape' if w > h else 'portrait'} but the output is "
                                   f"{'landscape' if PW > PH else 'portrait'}; it will be shrunk "
                                   "to fit (maybe use grid instead, or landscape=no)")
                        break
                if beamer:
                    for p in b.pages:
                        out.append(rf"\begin{{frame}}[plain]\pcmark{{{k}}}\centering"
                                   rf"\makebox[\linewidth]{{\includegraphics[page={p + 1},"
                                   rf"width=\paperwidth,height=\paperheight,keepaspectratio]{{{src}}}}}"
                                   r"\end{frame}")
                else:
                    for p in b.pages:
                        out.append(rf"\pcfullpage{{{src}}}{{{p + 1}}}{{\pcmark{{{k}}}}}")
            elif b.kind == "text":
                out.append(self._tex_text(b, k, beamer))
            elif b.kind == "latex":
                out.append(("" if beamer else r"\clearpage" + "\n") + rf"\pcmark{{{k}}}" + "\n" + b.body)
            out.append("")
        out.append(r"\end{document}")
        return "\n".join(out) + "\n"

    def _preamble(self, PW, PH, M, beamer):
        s = self.settings
        fs = int(s["fontsize"])
        if beamer:
            head = [rf"\documentclass[aspectratio={str(s['aspect']).replace(':', '')},{fs}pt]{{beamer}}",
                    rf"\usetheme{{{s['theme']}}}",
                    r"\setbeamertemplate{navigation symbols}{}"]
        else:
            head = [rf"\documentclass[{fs}pt]{{article}}",
                    rf"\usepackage[paperwidth={PW:.2f}bp,paperheight={PH:.2f}bp,margin={M:.2f}bp]{{geometry}}",
                    r"% whole-page inclusion: pdfpages if installed, otherwise a fallback that keeps the margins",
                    r"\IfFileExists{pdfpages.sty}{\usepackage{pdfpages}\let\pchaspdfpages\relax}{}",
                    r"\ifdefined\pchaspdfpages",
                    r"  \newcommand{\pcfullpage}[3]{\includepdf[pages={#2},pagecommand={#3}]{#1}}",
                    r"\else",
                    r"  \newcommand{\pcfullpage}[3]{\clearpage#3\vspace*{\fill}{\centering",
                    r"    \includegraphics[page=#2,width=\linewidth,height=0.97\textheight,keepaspectratio]{#1}\par}\vspace*{\fill}}",
                    r"\fi",
                    r"\pagestyle{empty}",
                    r"\setlength{\parindent}{0pt}"]
        head += [
            r"\IfFileExists{lmodern.sty}{\usepackage[T1]{fontenc}\usepackage{lmodern}}{}",
            r"\usepackage{graphicx}",
            r"\usepackage{amsmath,amssymb}",
            "",
            "% --- pdfcompose helpers (edit freely) ---",
            rf"\newcommand{{\pccapfont}}{{\{s['capsize']}}}",
            r"% \pcplot{width as fraction of \linewidth}{max height}{includegraphics opts}{file}{caption}",
            r"\newcommand{\pcplot}[5]{%",
            r"  \begin{minipage}[c]{#1\linewidth}\centering",
            r"  \includegraphics[width=\linewidth,height=#2,keepaspectratio,#3]{#4}%",
            r"  \if\relax\detokenize{#5}\relax\else\par\vspace{2pt}{\pccapfont #5\par}\fi",
            r"  \end{minipage}}",
            r"\newcommand{\pctitle}[1]{{\centering\Large\bfseries #1\par}\vspace{8pt}}",
            r"% \pcmark records where each block starts (used by pdfcompose's overflow check)",
            r"\makeatletter\newcommand{\pcmark}[1]{\protected@write\@auxout{}{\string\pcpage{#1}{\thepage}}}\makeatother",
            r"\newcommand{\pcpage}[2]{}",
        ]
        if self.extra_preamble:
            head += ["", "% --- user preamble ---"] + self.extra_preamble
        return "\n".join(head) + "\n"

    def _tex_grid(self, b, k, W, H, trims, outdir, beamer):
        rows, gap, caph = self._layout(b, W, H, trims)
        lines = []
        if beamer:
            lines.append(rf"\begin{{frame}}{{{tex_text(b.title) if b.title else ''}}}\pcmark{{{k}}}")
            lines.append(r"\centering")
        else:
            lines.append(r"\clearpage\pcmark{" + str(k) + "}")
            if b.title:
                lines.append(rf"\pctitle{{{tex_text(b.title)}}}")
            lines.append(r"\vspace*{\fill}")
            lines.append(r"{\centering")
        for ri, row in enumerate(rows):
            cells = []
            for i, fw, h in row:
                it = b.items[i]
                src = self.sources[it.file]
                opts = [f"page={it.page + 1}"]
                t = trims.get((it.file, it.page))
                if t:
                    opts.append("trim=" + " ".join(f"{x:.1f}bp" for x in t) + ",clip")
                frac = math.floor(fw / W * 1000 - 1) / 1000     # never exceed the line width
                cells.append(rf"\pcplot{{{frac:.3f}}}{{{h / UNITS['cm']:.2f}cm}}{{{','.join(opts)}}}"
                             rf"{{{tex_path(src.path, outdir)}}}{{{it.caption or ''}}}")
            lines.append((rf"\hspace{{{gap:.1f}bp}}%" + "\n").join(c_ + "%\n" for c_ in cells).rstrip("\n"))
            if ri < len(rows) - 1:
                lines.append(rf"\par\vspace{{{gap:.1f}bp}}")
        if beamer:
            lines.append(r"\end{frame}")
        else:
            lines.append(r"\par}")
            lines.append(r"\vspace*{\fill}")
        return "\n".join(lines)

    def _tex_text(self, b, k, beamer):
        t = tex_text(b.title) if b.title else ""
        if beamer:
            if not b.body:
                return (rf"\begin{{frame}}\pcmark{{{k}}}\centering{{\usebeamerfont{{title}}"
                        rf"\usebeamercolor[fg]{{title}}\Large {t}\par}}\end{{frame}}")
            return rf"\begin{{frame}}{{{t}}}\pcmark{{{k}}}" + "\n" + b.body + "\n" + r"\end{frame}"
        if not b.body:
            return (r"\clearpage\pcmark{" + str(k) + "}\n\\vspace*{\\fill}\n"
                    rf"{{\centering\Huge\bfseries {t}\par}}" + "\n\\vspace*{\\fill}")
        return (r"\clearpage\pcmark{" + str(k) + "}\n" + (rf"\pctitle{{{t}}}" + "\n" if t else "")
                + b.body)

    # ---------------- output ----------------
    def write(self, path="out.pdf", compile=True, keep_aux=False, quiet=False):
        """Write PATH.tex (and compile to PATH.pdf). Returns the output path."""
        if not self.blocks:
            raise SpecError("nothing to write: no grid/each/pages/text blocks")
        base = os.path.splitext(os.path.abspath(path))[0]
        outdir = os.path.dirname(base)
        os.makedirs(outdir, exist_ok=True)
        tex = self.to_latex(outdir)
        with open(base + ".tex", "w") as fh:
            fh.write(tex)
        result = base + ".tex"
        if compile:
            result = self._compile(base, keep_aux)
        if not quiet:
            for w in self.warnings:
                print("[pdfcompose] warning:", w, file=sys.stderr)
        return result

    def _compile(self, base, keep_aux=False):
        exe = shutil.which("pdflatex")
        if not exe:
            raise RuntimeError("pdflatex not found; wrote the .tex only (use compile=False / --no-compile)")
        outdir, name = os.path.split(base)
        r = subprocess.run([exe, "-interaction=nonstopmode", "-halt-on-error", "-file-line-error",
                            name + ".tex"], cwd=outdir, capture_output=True, text=True,
                           errors="replace")
        log = open(base + ".log", errors="replace").read() if os.path.exists(base + ".log") else r.stdout
        if r.returncode != 0:
            ll = log.splitlines()
            errs = [k for k, ln in enumerate(ll) if ln.startswith("!") or re.match(r".*\.tex:\d+: ", ln)]
            ctx = "\n".join("\n".join(ll[k:k + 3]) for k in errs[:3]) or log[-1500:]
            m = re.search(r"\.tex:(\d+): ", log)
            if m:   # map the TeX line back to the block (and spec line) that produced it
                tex = open(base + ".tex").read().splitlines()[:int(m.group(1))]
                origin = next((t for t in reversed(tex) if re.match(r"% \[\d+\] ", t)), None)
                if origin:
                    ctx = f"in block {origin[2:]}:\n{ctx}"
            raise RuntimeError(f"pdflatex failed; see {base}.log\n{ctx}")
        self._check_pages(base)
        for ext in (() if keep_aux else (".aux", ".out", ".nav", ".snm", ".toc")):
            if os.path.exists(base + ext):
                os.remove(base + ext)
        n_over = log.count("Overfull \\hbox")
        if n_over:
            self._warn(f"LaTeX reported {n_over} overfull hbox(es) (something is wider than the "
                       f"page); see {os.path.basename(base)}.log")
        return base + ".pdf"

    def _check_pages(self, base):
        """Did any grid/divider spill onto more than one page?"""
        if not os.path.exists(base + ".aux"):
            return
        marks = {}
        for m in re.finditer(r"\\pcpage\{(\d+)\}\{(\d+)\}", open(base + ".aux").read()):
            marks.setdefault(int(m.group(1)), int(m.group(2)))
        total = len(PdfReader(base + ".pdf").pages)
        starts = sorted(marks.items())
        for j, (k, pg) in enumerate(starts):
            nxt = starts[j + 1][1] if j + 1 < len(starts) else total + 1
            b = self.blocks[k]
            expect = len(b.pages) if b.kind == "verbatim" else 1
            if b.kind in ("grid", "verbatim") or (b.kind == "text" and not b.body):
                if nxt - pg > expect:
                    self._warn(f"{b.where}: {b.kind} took {nxt - pg} pages instead of {expect}; "
                               "content didn't fit (fewer plots, shorter captions, or smaller gap)")
            elif b.kind == "text" and nxt - pg > 1:
                self._warn(f"{b.where}: text page '{b.title}' runs over {nxt - pg} pages")

    def _warn(self, msg):
        if msg not in self.warnings:
            self.warnings.append(msg)

    # ---------------- inspection ----------------
    def info(self) -> str:
        lines = []
        for i, s in enumerate(self.sources):
            sizes = {}
            for p in range(s.npages):
                w, h, rot = s.box(p)
                key = f"{w / 72 * 2.54:.1f}x{h / 72 * 2.54:.1f}cm" + (f" rot{rot}" if rot else "")
                sizes.setdefault(key, []).append(p + 1)
            desc = "; ".join(f"{k} (pages {_compact(v)})" for k, v in sizes.items())
            al = f" [{s.alias}]" if s.alias else ""
            lines.append(f"{i}{al}: {os.path.relpath(s.path)}  {s.npages} page(s)  {desc}")
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _int(x):
    return None if x is None else int(x)


def _importable(mod):
    try:
        __import__(mod)
        return True
    except ImportError:
        return False


def _compact(nums):
    out, start = [], nums[0]
    for a, b in zip(nums, nums[1:] + [None]):
        if b != a + 1:
            out.append(f"{start}" if start == a else f"{start}-{a}")
            start = b
    return ",".join(out)


def _tokenize(line):
    """shlex split with '#' comments, but backslashes kept literally (LaTeX!)."""
    lex = shlex.shlex(line, posix=True)
    lex.whitespace_split = True
    lex.commenters = "#"
    lex.escape = ""
    return list(lex)


def _split_args(args):
    """Separate plot refs (FILE:PAGE[=caption]), key=value options and bare flags."""
    pos, kw, flags = [], {}, {}
    for t in args:
        head = t.split("=", 1)[0]
        if ":" in head:                       # plot reference, maybe with =caption
            flags.setdefault("items", []).append(t)
        elif t in ("collate", "nocollate"):
            flags["collate"] = t == "collate"
        elif "=" in t:
            k, v = t.split("=", 1)
            kw[k] = v
        else:
            pos.append(t)
    return pos, kw, flags


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="pdfcompose", description="Arrange plots from PDFs into a LaTeX/PDF document.",
        epilog="examples:\n  pdfcompose talk.spec\n  pdfcompose talk.spec -o out/summary.pdf "
               "--set mode=beamer\n  pdfcompose --info runs/*.pdf",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("spec", nargs="?", help="spec file")
    ap.add_argument("-o", "--output", help="output PDF (default: SPEC.pdf next to the spec)")
    ap.add_argument("--no-compile", action="store_true", help="only write the .tex")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="override a setting, e.g. --set paper=a4 --set mode=beamer")
    ap.add_argument("--info", nargs="+", metavar="PDF", help="list page counts/sizes and exit")
    a = ap.parse_args(argv)
    try:
        if a.info:
            c = Composer()
            for p in a.info:
                c.add_files(p)
            print(c.info())
            return 0
        if not a.spec:
            ap.error("give a spec file (or --info)")
        overrides = dict(kv.split("=", 1) for kv in a.set)
        c = Composer.from_spec(a.spec, **overrides)
        out = a.output or os.path.splitext(a.spec)[0] + ".pdf"
        res = c.write(out, compile=not a.no_compile)
        print(f"[pdfcompose] wrote {os.path.relpath(res)}"
              + ("" if a.no_compile else f" and {os.path.relpath(os.path.splitext(res)[0] + '.tex')}"))
        return 0
    except (SpecError, RuntimeError) as e:
        print(f"[pdfcompose] error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

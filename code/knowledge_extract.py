"""Phase 3 readers for data/knowledge/*: Walden (PDF, via the installed `pdftotext`), Taylor (plain text), Odoo (.rst)
and the assignment HTML. Standard library only (the PDF needs the external program `pdftotext`, nothing is installed).

Every reader answers one question for the ingest: "is this quote really at this place?". A place is a printed page
(Walden), a line range (Taylor, Odoo, assignment HTML). The quote is compared after one documented normalisation
(`norm_text`) that never changes a word: typographic quotes and dashes become ASCII, ligatures are expanded, glyphs from
the private-use area are dropped, whitespace is collapsed, and an end-of-line hyphen is accepted either joined or kept.
Nothing here knows about a particular concept; the concept catalogue lives in knowledge_catalogue.py.
"""
from __future__ import annotations

import glob
import hashlib
import html as _html
import json
import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path

WALDEN_PAGE_OFFSET = 20          # printed page = PDF page - 20 (verified on every numbered page, see the report)
WALDEN_FIRST_PDF_PAGE = 21       # printed page 1


class ToolMissing(Exception):
    """`pdftotext` is not available. The knowledge ingest stops with a clear message; nothing else is affected."""


class QuoteNotFound(Exception):
    def __init__(self, where: str, quote: str, detail: str = ""):
        super().__init__(f"quote not found at {where}: {quote[:90]!r}" + (f" ({detail})" if detail else ""))
        self.where, self.quote, self.detail = where, quote, detail


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


_PUA = re.compile("[\ue000-\uf8ff\ufffd]")
_QUOTE_MAP = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u201c": '"', "\u201d": '"',
                            "\u201e": '"', "\u2013": "-", "\u2014": "-", "\u2212": "-", "\u2010": "-", "\u2011": "-",
                            "\u00a0": " ", "\u2009": " ", "\u200a": " ", "\u202f": " ", "\u200b": "", "\u00ad": "",
                            "\ufb01": "fi", "\ufb02": "fl", "\ufb00": "ff", "\ufb03": "ffi", "\ufb04": "ffl"})


def norm_text(s: str) -> str:
    """The one normalisation used to compare a quote with a source. Words are never added, removed or reordered."""
    s = unicodedata.normalize("NFKC", s).translate(_QUOTE_MAP)
    s = _PUA.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def _variants(text: str) -> list[str]:
    """A source text in the two readings of an end-of-line hyphen: 'inter-\\nnational' joined, or kept."""
    joined = norm_text(re.sub(r"-\s*\n\s*", "", text))
    kept = norm_text(re.sub(r"-\s*\n\s*", "-", text))
    plain = norm_text(text)
    out = [plain]
    for v in (joined, kept):
        if v not in out:
            out.append(v)
    return out


def contains_quote(source_text: str, quote: str) -> bool:
    q = norm_text(quote)
    return bool(q) and any(q in v for v in _variants(source_text))


# --------------------------------------------------------------------------- Walden (PDF)

WALDEN_CACHE = Path(__file__).resolve().parent.parent / "outputs" / "walden_pages.json"   # git-ignored (outputs/)


def _windows_candidates() -> list[str]:
    """Common Windows install folders for poppler (pdftotext.exe), most specific first."""
    home = os.environ.get("USERPROFILE", "")
    local = os.environ.get("LOCALAPPDATA", "")
    pats = [r"C:\poppler*\Library\bin\pdftotext.exe", r"C:\poppler*\bin\pdftotext.exe",
            r"C:\Program Files\poppler*\Library\bin\pdftotext.exe", r"C:\Program Files\poppler*\bin\pdftotext.exe",
            r"C:\ProgramData\chocolatey\bin\pdftotext.exe", r"C:\ProgramData\chocolatey\lib\poppler*\tools\**\pdftotext.exe"]
    if home:
        pats += [os.path.join(home, "scoop", "shims", "pdftotext.exe"),
                 os.path.join(home, "scoop", "apps", "poppler", "current", "Library", "bin", "pdftotext.exe"),
                 os.path.join(home, "scoop", "apps", "poppler", "current", "bin", "pdftotext.exe")]
    if local:
        pats += [os.path.join(local, "Microsoft", "WinGet", "Packages", "*oppler*", "**", "Library", "bin", "pdftotext.exe"),
                 os.path.join(local, "Microsoft", "WinGet", "Links", "pdftotext.exe")]
    return pats


def find_pdftotext() -> str | None:
    """Order: PDFTOTEXT_PATH (file, or a folder holding pdftotext), then PATH, then common Windows folders."""
    env = os.environ.get("PDFTOTEXT_PATH", "").strip().strip('"')
    if env:
        e = Path(env)
        if e.is_file():
            return str(e)
        for name in ("pdftotext.exe", "pdftotext"):
            if (e / name).is_file():
                return str(e / name)
    found = shutil.which("pdftotext") or shutil.which("pdftotext.exe")
    if found:
        return found
    if os.name == "nt":
        for pat in _windows_candidates():
            hits = sorted(glob.glob(pat, recursive=True), reverse=True)
            if hits:
                return hits[0]
    return None


def _load_cache(pdf_sha: str, cache: Path) -> dict | None:
    try:
        d = json.loads(Path(cache).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(d, dict) and d.get("pdf_sha256") == pdf_sha and isinstance(d.get("pages"), list) and d["pages"]:
        return d
    return None


def _save_cache(pdf_sha: str, pages: list[str], tool_version: str, cache: Path) -> None:
    try:
        cache = Path(cache)
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pdf_sha256": pdf_sha, "tool_version": tool_version, "pages": pages}, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(cache)
    except OSError:
        pass   # the cache is a convenience only


class WaldenReader:
    """Pages of the Walden PDF as extracted by `pdftotext` (one call, then split on form feeds).

    `pages[n]` is PDF page n (1-based). Printed page = PDF page - 20 for PDF pages 21..525; earlier pages are front
    matter (roman numerals) and are never cited. The footer number is read where it parses cleanly and compared with
    the rule; every disagreement is kept in `footer_disagreements` and reported, never silently trusted either way.
    """

    def __init__(self, pdf: Path, exe: str | None = None, cache: Path | None = None):
        self.pdf = Path(pdf)
        cache = Path(cache) if cache is not None else WALDEN_CACHE
        self.exe = exe or find_pdftotext()
        self.source = "pdftotext"
        pdf_sha = sha256_bytes(self.pdf.read_bytes())      # OSError (unreadable PDF) propagates to the caller
        if self.exe:
            try:
                r = subprocess.run([self.exe, "-enc", "UTF-8", str(self.pdf), "-"], capture_output=True, timeout=300)
            except (OSError, subprocess.SubprocessError) as e:
                raise ToolMissing(f"pdftotext could not be run ({type(e).__name__}: {e}). The graph was not changed.") from e
            if r.returncode != 0:
                raise ToolMissing(f"pdftotext failed with exit code {r.returncode}: {r.stderr.decode('utf-8', 'replace')[:200]}")
            self.tool_version = self._version()
            raw = r.stdout.decode("utf-8", errors="replace")
            parts = raw.split("\f")
            if parts and not parts[-1].strip():
                parts.pop()
            _save_cache(pdf_sha, parts, self.tool_version, cache)
        else:
            c = _load_cache(pdf_sha, cache)
            if c is None:
                raise ToolMissing("pdftotext (poppler) was not found (looked at PDFTOTEXT_PATH, PATH and the common Windows "
                                  "folders) and there is no matching page cache (outputs/walden_pages.json), so Walden cannot "
                                  "be read. Install poppler or set PDFTOTEXT_PATH, then run the knowledge ingest again. "
                                  "The graph was not changed.")
            self.source = "cache"
            self.exe = f"(cache {cache})"
            self.tool_version = "cached " + str(c.get("tool_version", "unknown"))
            parts = c["pages"]
        self.pdf_sha256 = pdf_sha
        self.pages: dict[int, dict] = {}
        self.footer_disagreements: list[dict] = []
        self.pages_with_bad_glyphs: list[int] = []
        for i, txt in enumerate(parts, start=1):
            lines = txt.split("\n")
            nonblank = [ln for ln in lines if ln.strip()]
            header = nonblank[0].strip() if nonblank else ""
            footer = None
            if len(nonblank) > 1 and re.fullmatch(r"\d{1,3}", nonblank[-1].strip()):
                footer = int(nonblank[-1].strip())
            body = "\n".join(nonblank[1:-1] if footer is not None else nonblank[1:])
            if "\ufffd" in txt:
                self.pages_with_bad_glyphs.append(i)
            self.pages[i] = {"pdf_page": i, "header": header, "body": body, "footer": footer, "text": txt}
            if i >= WALDEN_FIRST_PDF_PAGE and footer is not None and footer != i - WALDEN_PAGE_OFFSET:
                self.footer_disagreements.append({"pdf_page": i, "rule_printed": i - WALDEN_PAGE_OFFSET, "footer_read": footer})
        self.page_count = len(self.pages)

    def _version(self) -> str:
        try:
            r = subprocess.run([self.exe, "-v"], capture_output=True, timeout=30)
            return (r.stderr or r.stdout).decode("utf-8", "replace").splitlines()[0].strip()
        except Exception:  # noqa: BLE001 - version is informational only
            return "unknown"

    def printed_to_pdf(self, printed: int) -> int:
        return printed + WALDEN_PAGE_OFFSET

    def chapter(self, printed: int) -> str:
        return self.pages[self.printed_to_pdf(printed)]["header"]

    def locate(self, printed_from: int, printed_to: int, quote: str) -> dict:
        """Verify `quote` on printed pages printed_from..printed_to. Returns the locator fields it proves."""
        pf, pt = self.printed_to_pdf(printed_from), self.printed_to_pdf(printed_to)
        if pf < WALDEN_FIRST_PDF_PAGE or pt > self.page_count or pf > pt:
            raise QuoteNotFound(f"Walden printed p.{printed_from}-{printed_to}", quote, "page outside the numbered body")
        chapters = {self.pages[p]["header"] for p in range(pf, pt + 1)}
        text = "\n".join(self.pages[p]["body"] for p in range(pf, pt + 1))
        if not contains_quote(text, quote):
            raise QuoteNotFound(f"Walden printed p.{printed_from}-{printed_to} (PDF {pf}-{pt})", quote)
        warn = [p for p in range(pf, pt + 1) if p in self.pages_with_bad_glyphs]
        loc = {"chapter": self.pages[pf]["header"], "printed_page": printed_from, "pdf_page": pf}
        if printed_to != printed_from:
            loc.update(printed_page_from=printed_from, printed_page_to=printed_to, pdf_page_to=pt)
        if len(chapters) > 1:
            loc["chapter_to"] = self.pages[pt]["header"]
        if warn:
            loc["extraction_warning_pdf_pages"] = warn
        return loc


# --------------------------------------------------------------------------- plain line files

def read_lines_utf8(path: Path) -> list[str]:
    text = Path(path).read_bytes().decode("utf-8-sig")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def lines_contain(lines: list[str], ls: int, le: int, quote: str, plain=lambda s: s) -> bool:
    if ls < 1 or le > len(lines) or ls > le:
        return False
    return contains_quote(plain("\n".join(lines[ls - 1:le])), quote)   # markup can span lines, so strip it jointly


class TaylorReader:
    """Taylor has no page numbers: locators are physical line numbers; chapter by the CHAPTER / INTRODUCTION markers."""

    def __init__(self, path: Path):
        self.lines = read_lines_utf8(path)
        self.markers: list[tuple[int, str]] = []
        for i, ln in enumerate(self.lines, start=1):
            if re.fullmatch(r"(INTRODUCTION|CHAPTER [IVX]+)\s*", ln.strip()) and ln.strip() == ln.rstrip().lstrip() and ln[:1] != " ":
                self.markers.append((i, ln.strip()))
        self.title = "The Principles of Scientific Management"

    def chapter_at(self, line: int) -> str:
        cur = "front matter"
        for ln, name in self.markers:
            if ln <= line:
                cur = name
        return cur

    def locate(self, ls: int, le: int, quote: str) -> dict:
        if not lines_contain(self.lines, ls, le, quote):
            raise QuoteNotFound(f"Taylor l.{ls}-{le}", quote)
        return {"title": self.title, "chapter": self.chapter_at(ls), "line_start": ls, "line_end": le}


# --------------------------------------------------------------------------- Odoo (.rst)

_ADORN = set("=-~*^\"#+`'.:_")
_ROLE = re.compile(r":[a-zA-Z0-9_:+-]+:`([^`]*)`")


def rst_plain(line: str) -> str:
    """The text of one RST line as a reader sees it: roles, emphasis, literals and substitution marks removed."""
    def role(m):
        inner = m.group(1)
        mm = re.match(r"^(.*?)\s*<[^<>]*>$", inner)       # `Title <target>` shows Title
        return mm.group(1) if mm else inner
    s = _ROLE.sub(role, line)
    s = re.sub(r"``([^`]*)``", r"\1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"(?<![\w*])\*([^*\s][^*]*)\*(?![\w*])", r"\1", s)
    s = re.sub(r"`([^`<]*?)(?:\s*<[^`>]*>)?`_*", r"\1", s)
    s = re.sub(r"\|([^|\s]+)\|", r"\1", s)
    return s


def _is_adorn(s: str, minlen: int) -> bool:
    s = s.rstrip()
    return len(s) >= max(minlen, 2) and len(set(s)) == 1 and s[0] in _ADORN


class RstDoc:
    def __init__(self, path: Path, rel: str):
        self.path, self.rel = Path(path), rel
        self.lines = read_lines_utf8(path)
        self.headings: list[tuple[int, str]] = []        # (line of the heading text, text)
        L = self.lines
        for i, ln in enumerate(L):
            if not ln.strip() or ln[:1] in " \t.":
                continue
            nxt = L[i + 1] if i + 1 < len(L) else ""
            prv = L[i - 1] if i > 0 else ""
            if _is_adorn(nxt, len(ln.rstrip())) and not _is_adorn(ln, 1):
                self.headings.append((i + 1, ln.strip()))
            elif _is_adorn(ln, 2) and i + 2 < len(L) and L[i + 1].strip() and _is_adorn(L[i + 2], len(L[i + 1].rstrip())) \
                    and ln.rstrip()[0] == L[i + 2].rstrip()[0]:
                pass                                        # the overline row; the text row is picked up below
        for i, ln in enumerate(L):                          # overlined titles: adorn / text / adorn
            if i >= 1 and i + 1 < len(L) and ln.strip() and not _is_adorn(ln, 1) \
                    and _is_adorn(L[i - 1], len(ln.rstrip())) and _is_adorn(L[i + 1], len(ln.rstrip())) \
                    and L[i - 1].rstrip()[0] == L[i + 1].rstrip()[0] and (i + 1, ln.strip()) not in self.headings:
                self.headings.append((i + 1, ln.strip()))
        self.headings.sort()
        self.title = rst_plain(self.headings[0][1]) if self.headings else Path(rel).stem

    def section_at(self, line: int) -> str:
        cur = self.headings[0][1] if self.headings else ""
        for ln, text in self.headings:
            if ln <= line:
                cur = text
        return rst_plain(cur)

    def locate(self, ls: int, le: int, quote: str) -> dict:
        if not lines_contain(self.lines, ls, le, quote, plain=rst_plain):
            raise QuoteNotFound(f"{self.rel}:{ls}-{le}", quote)
        return {"file": self.rel, "document_title": self.title, "section": self.section_at(ls),
                "line_start": ls, "line_end": le}


# --------------------------------------------------------------------------- assignment HTML

def html_plain(line: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", "", line))


class HtmlDoc:
    def __init__(self, path: Path, rel: str):
        self.rel = rel
        self.lines = read_lines_utf8(path)

    def locate(self, ls: int, le: int, quote: str) -> dict:
        if not lines_contain(self.lines, ls, le, quote, plain=html_plain):
            raise QuoteNotFound(f"{self.rel}:{ls}-{le}", quote)
        return {"file": self.rel, "line_start": ls, "line_end": le}

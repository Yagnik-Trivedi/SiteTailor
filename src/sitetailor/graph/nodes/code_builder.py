"""Scoped edits: the model returns search/replace blocks; code checks scope, matches and parsing, then writes."""
import json
import re
import tempfile
from pathlib import Path, PurePosixPath

from pydantic import ValidationError

from sitetailor.llm import skills
from sitetailor.schemas.scope_plan import EditBlock, EditPlan, ScopePlan
from sitetailor.tools.runner import run

SYSTEM = """You edit an Astro + Tailwind one-page site. Make the requested change with the fewest edits.
Answer with search/replace blocks: `search` is text copied exactly from the current file (include enough
surrounding lines to be unique), `replace` is the new text. Edit only the files you are given.
Use only the theme utilities: colours surface, tint, ink, primary, accent, muted; fonts font-heading, font-body;
rounded-brand; text sizes text-sm, text-base, text-lg, text-xl, text-2xl, text-3xl, text-4xl only
(nothing larger exists). No raw hex colours, no inline styles, no new dependencies, no set:html.
Never add facts (addresses, phones, prices, hours, dates, reviews) that are not already in the files.
Keep exactly one h1 on the page. Answer only with JSON matching the schema."""


class EditError(ValueError):
    pass


SIZES = {"sm", "base", "lg", "xl", "2xl", "3xl", "4xl"}  # = assembler.TEXT_STEPS
OFF_THEME = re.compile(r"\b(?:text-((?:xs|sm|base|lg|\d?xl))\b|[a-z]+-(?:slate|gray|zinc|neutral|stone|red|orange|amber|"
                       r"yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose)-\d{2,3}\b"
                       r"|font-(?:sans|serif|mono)\b)")


def _off_theme(text: str) -> list[str]:
    """Utilities Tailwind would silently drop: the theme resets default colours, fonts and sizes."""
    return sorted({m.group(0) for m in OFF_THEME.finditer(text) if m.group(1) not in SIZES})


def _norm(path: str) -> str:
    p = PurePosixPath(path.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts:
        raise EditError(f"{path}: path must be relative to the site folder")
    return str(p)


def _check_syntax(site_dir: Path, path: str, text: str) -> None:
    if path.endswith(".json"):
        try:
            json.loads(text)
        except json.JSONDecodeError as e:
            raise EditError(f"{path}: invalid JSON after edit ({e})") from None
    elif path.endswith(".css") and text.count("{") != text.count("}"):
        raise EditError(f"{path}: unbalanced braces after edit")
    elif path.endswith(".astro"):
        if text.lstrip().startswith("---") and sum(ln.strip() == "---" for ln in text.splitlines()) < 2:
            raise EditError(f"{path}: frontmatter fence '---' is not closed")
        with tempfile.NamedTemporaryFile("w", suffix=".astro", delete=False, encoding="utf-8") as f:
            f.write(text)
        try:
            r = run(["node", "scripts/check-astro.mjs", f.name], site_dir, timeout=60)
        finally:
            Path(f.name).unlink()
        if not r.ok:
            raise EditError(f"{path}: does not parse after edit: {r.output.replace(f.name, path).strip()[:400]}")


def apply_edits(site_dir: Path, scope: ScopePlan, edits: list[EditBlock], check_syntax=_check_syntax) -> dict[str, str]:
    """Validate every edit, then write all of them or none. Returns the previous text of each changed file."""
    site_dir = Path(site_dir)
    allowed = {_norm(p) for p in scope.allowed_paths} - {_norm(p) for p in scope.protected_paths}
    new: dict[str, str] = {}
    for e in edits:
        path = _norm(e.path)
        if path not in allowed:
            raise EditError(f"{e.path}: outside the allowed scope {sorted(allowed)}")
        text = new[path] if path in new else (site_dir / path).read_text(encoding="utf-8")
        n = text.count(e.search)
        if n != 1:
            hint = "copy the text exactly from the file" if n == 0 else "include more surrounding lines"
            raise EditError(f"{path}: search text found {n} times, needs exactly 1 ({hint}): {e.search[:80]!r}")
        if e.search == e.replace:
            raise EditError(f"{path}: an edit changes nothing (replace equals search); change the text to fulfil the request")
        if bad := _off_theme(e.replace):
            raise EditError(f"{path}: {', '.join(bad)} not in this site's theme; use the listed theme utilities")
        new[path] = text.replace(e.search, e.replace)
    for path, text in new.items():
        check_syntax(site_dir, path, text)
    old = {p: (site_dir / p).read_text(encoding="utf-8") for p in new}
    for path, text in new.items():
        (site_dir / path).write_text(text, encoding="utf-8", newline="\n")  # LF, as in the template
    return old


def restore(site_dir: Path, old: dict[str, str]) -> None:
    base = Path(site_dir).resolve()
    for path, text in old.items():
        if not isinstance(path, str) or not path or ":" in path.replace("\\", "/").split("/")[0]:
            raise EditError(f"{path}: path must be relative to the site folder")
        rel = _norm(path)
        dest = (base / rel).resolve()
        if not rel or rel == "." or not dest.is_relative_to(base):
            raise EditError(f"{path}: path must stay inside the site folder")
        dest.write_text(text, encoding="utf-8", newline="\n")  # LF, as in the template


def build_edits(generate, request: str, site_dir: Path, scope: ScopePlan, max_tries=3, **kw) -> dict[str, str]:
    """Ask for edits, apply them; on a scope/match/parse error re-ask with the error. Returns previous texts."""
    site_dir = Path(site_dir)
    files = "\n\n".join(f"=== {p} ===\n" + (site_dir / p).read_text(encoding="utf-8") for p in scope.allowed_paths)
    base = f"Change requested by the owner: {request}\n\nFiles you may edit:\n\n{files}"
    prompt, error = base, ""
    for _ in range(max_tries):
        raw = generate(prompt, system=skills.system(SYSTEM, "edit"), schema=EditPlan.model_json_schema())
        try:
            return apply_edits(site_dir, scope, EditPlan.model_validate_json(raw).edits, **kw)
        except (ValidationError, EditError) as e:
            error = str(e)
        prompt = base + f"\n\nYour previous edits were rejected: {error}\nTry again."
    raise EditError(error)

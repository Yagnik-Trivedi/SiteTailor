"""Audit tools: axe-core (in the Playwright page), Lighthouse, npm audit, Semgrep / unsafe-code rules."""
import json
import re
import shutil
from pathlib import Path, PurePosixPath

import yaml
from playwright.sync_api import sync_playwright

from sitetailor.tools.runner import run

ROOT = Path(__file__).resolve().parents[3]
NODE_TOOLS = ROOT / "tools" / "node"  # axe-core + lighthouse, installed with `npm ci` there
SEMGREP_RULES = ROOT / "config" / "semgrep.yml"
SOURCE_GLOBS = ("src/**/*.astro", "src/**/*.js", "src/**/*.ts", "src/**/*.mjs")

# Each target also names its top-level section, so the supervisor can find the component file.
# axe files equal fg/bg colours (1:1, invisible text) under "incomplete", not "violations": count measured
# contrast failures from there too.
_AXE_JS = """async () => {
  const where = n => { const el = document.querySelector(n.target.join(' ')), sec = el && el.closest('main > *, body > footer');
    const w = sec ? (sec.id ? `#${sec.id}` : sec.tagName.toLowerCase() === 'footer' ? 'footer' : 'the hero (first section)') : 'page';
    return `${n.target.join(' ')} in section ${w}`; };
  const r = await axe.run(document, {resultTypes: ['violations', 'incomplete']});
  const low = n => n.any.some(a => a.data && a.data.contrastRatio && a.data.contrastRatio < parseFloat(a.data.expectedContrastRatio));  // "4.5:1"
  const pick = (v, nodes) => nodes.length ? [{id: v.id, impact: v.impact || 'serious', help: v.help, targets: nodes.slice(0, 5).map(where)}] : [];
  return [...r.violations.flatMap(v => pick(v, v.nodes)),
          ...r.incomplete.filter(v => v.id === 'color-contrast').flatMap(v => pick(v, v.nodes.filter(low)))];
}"""


def axe(page) -> list[dict]:
    """axe-core violations on the loaded page: [{id, impact, help, targets}]."""
    page.add_script_tag(path=str(NODE_TOOLS / "node_modules" / "axe-core" / "axe.min.js"))
    return page.evaluate(_AXE_JS)


def lighthouse(url: str, timeout: float = 240) -> dict:
    """Scores (0-100) per category and failing SEO/accessibility audits. Error reporting to Google is off."""
    cli = NODE_TOOLS / "node_modules" / "lighthouse" / "cli" / "index.js"
    cmd = ["node", str(cli), url, "--output=json", "--output-path=stdout", "--quiet",
           "--only-categories=seo,accessibility,performance", "--no-enable-error-reporting", "--chrome-flags=--headless=new"]
    r = run(cmd, NODE_TOOLS, timeout=timeout)
    if not r.ok and "No Chrome installations found" in r.output:  # no Chrome installed: use Playwright's own Chromium, like browser.launch
        with sync_playwright() as p:
            r = run(cmd, NODE_TOOLS, timeout=timeout, extra_env={"CHROME_PATH": p.chromium.executable_path})
    try:
        lhr = json.loads(r.output[r.output.index("{"):])
    except ValueError:
        return {"error": r.output[-600:]}
    scores = {k: round((c["score"] or 0) * 100) for k, c in lhr["categories"].items()}
    failing = [f"{cat}: {lhr['audits'][a['id']]['title']}"
               for cat in ("seo", "accessibility") for a in lhr["categories"][cat]["auditRefs"]
               if a["weight"] and (lhr["audits"][a["id"]]["score"] is not None) and lhr["audits"][a["id"]]["score"] < 1]
    return {"scores": scores, "failing": failing}


def worst(results: list[tuple[str, dict]]) -> dict:
    """Lighthouse results of several pages as one: the lowest score per category, failures named by page."""
    if bad := next((r for _, r in results if "error" in r), None):
        return bad
    return {"scores": {k: min(r["scores"][k] for _, r in results) for k in results[0][1]["scores"]},
            "failing": [f + (f" (page {p})" if p else "") for p, r in results for f in r["failing"]]}


def npm_audit(site_dir: Path) -> dict:
    """Advisory counts by severity for the site's production dependencies."""
    r = run(["npm", "audit", "--omit=dev", "--json"], Path(site_dir), timeout=120)  # exit 1 = advisories found
    try:
        meta = json.loads(r.output[r.output.index("{"):])["metadata"]["vulnerabilities"]
    except (ValueError, KeyError):
        return {"error": r.output[-400:]}
    return {k: v for k, v in meta.items() if k != "total" and v}


def _rules() -> list[dict]:
    return yaml.safe_load(SEMGREP_RULES.read_text(encoding="utf-8"))["rules"]


def _compiled_rules() -> list[tuple[str, str, re.Pattern[str]]]:
    return [(r["id"], r["severity"], re.compile(r["pattern-regex"])) for r in _rules()]


def scan_source_texts(entries: list[tuple[str, str]]) -> list[str]:
    """Apply local Semgrep regex rules to (posix_rel_path, text) entries matching SOURCE_GLOBS."""
    source_entries = [
        (rel_path, text)
        for rel_path, text in entries
        if len(parts := PurePosixPath(rel_path).parts) >= 2
        and parts[0] == "src"
        and PurePosixPath(rel_path).suffix in (".astro", ".js", ".ts", ".mjs")
    ]
    if not source_entries:
        return []
    rules = _compiled_rules()
    found: list[str] = []
    for rel_path, text in source_entries:
        for n, line in enumerate(text.splitlines(), 1):
            found += [f"{sev} {rid}: {rel_path}:{n}" for rid, sev, rx in rules if rx.search(line)]
    return found


def unsafe_code(site_dir: Path) -> list[str]:
    """The Semgrep rules applied with Python regexes: always runs, so this guarantee never depends on Semgrep."""
    site_dir = Path(site_dir)
    files = sorted({p for g in SOURCE_GLOBS for p in site_dir.glob(g)})
    return scan_source_texts([(f.relative_to(site_dir).as_posix(), f.read_text(encoding="utf-8")) for f in files])


def semgrep(site_dir: Path) -> list[str] | None:
    """Semgrep with the local rules only (no registry, metrics off). None = not installed (skipped)."""
    if not shutil.which("semgrep"):
        return None
    # --project-root: the site is its own project. Without it Semgrep walks the enclosing git repository
    # (minutes) and skips the site, because workspaces/ is git-ignored.
    r = run(["semgrep", "scan", "--config", str(SEMGREP_RULES), "--project-root", ".", "--metrics=off",
             "--disable-version-check", "--json", "--quiet", "src"], Path(site_dir), timeout=300)
    try:
        out = json.loads(r.output[r.output.index("{"):])
        res, scanned = out["results"], out["paths"]["scanned"]
    except (ValueError, KeyError):
        return [f"ERROR semgrep-failed: {r.output[-300:]}"]
    if not scanned:
        return ["ERROR semgrep-failed: no files were scanned"]
    return [f"{x['extra']['severity']} {x['check_id'].rsplit('.', 1)[-1]}: {Path(x['path']).as_posix()}:{x['start']['line']}" for x in res]

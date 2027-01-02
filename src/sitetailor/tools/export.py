"""The finished site as a folder of its own: opens with a double click and works at any web address, also in a subfolder."""
import re
import shutil
from pathlib import Path

ADDRESS = re.compile(r'(?<=\s)(href|src|srcset|poster)="([^"]*)"')
CSS_URL = re.compile(r"""url\((["']?)/(?!/)""")
NOTE = """{name}: your finished website
{line}

To look at it: open the folder "site" and double-click index.html.

To put it online: upload everything inside the folder "site" to any web host (index.html must be at the top level there).
It needs no database and no special server. A web address (domain) and hosting are yours to choose.

Checks: {checks}
{languages}
The fonts are loaded from Google Fonts when somebody opens the page. The small icons are from Lucide (ISC licence, https://lucide.dev/license).
"""


def _relative(html: str, up: str) -> str:
    """Addresses from the top of the site ("/x") become addresses from this page ("../x"); a folder gets its index.html."""
    def one(url):
        if not url.startswith("/") or url.startswith("//"):
            return url
        path, mark, rest = re.fullmatch(r"([^?#]*)([?#]?)(.*)", url[1:], re.DOTALL).groups()
        return up + path + ("index.html" if not path or path.endswith("/") else "") + mark + rest

    def attribute(m):
        name, value = m.groups()
        if name == "srcset":
            value = ", ".join(" ".join([one(url), *size]) for url, *size in (part.split() for part in value.split(",") if part.strip()))
        else:
            value = one(value)
        return f'{name}="{value}"'
    return CSS_URL.sub(rf"url(\1{up}", ADDRESS.sub(attribute, html))


def export(state: dict, name: str, to: Path) -> Path:
    """state: a run's saved progress. Makes <to>/<name>, or <name>-2 and so on: an earlier export is never touched."""
    site_dir_raw = state.get("site_dir")
    site_dir = Path(site_dir_raw) if site_dir_raw else None
    dist = Path(site_dir, "dist") if site_dir else Path()
    if not site_dir or not state.get("build_ok"):
        raise ValueError("there is no finished site to save yet")
    if not (dist / "index.html").is_file():
        from sitetailor.graph.nodes import assembler

        ok, _ = assembler.build_site(site_dir)
        if ok:
            (site_dir.parent / ".needs_build").unlink(missing_ok=True)
        if not ok or not (dist / "index.html").is_file():
            raise ValueError("there is no finished site to save yet")
    folder, n = Path(to) / name, 1
    while folder.exists():
        n += 1
        folder = Path(to) / f"{name}-{n}"
    site = folder / "site"
    shutil.copytree(dist, site)
    for f in [*site.rglob("*.html"), *site.rglob("*.css")]:
        up = "../" * (len(f.relative_to(site).parts) - 1)
        text = f.read_text(encoding="utf-8")
        f.write_text(_relative(text, up) if f.suffix == ".html" else CSS_URL.sub(rf"url(\1{up}", text), encoding="utf-8", newline="\n")
    issues = state.get("audit_issues", [])
    checks = ("not run." if state.get("audit_passed") is None else "all passed." if state["audit_passed"] else
              "open points:\n" + "\n".join(f"- {i[:300]}" for i in issues))
    if state.get("unchecked"):
        checks += "\nThey ran before the latest changes to the site."
    company = state["brief"]["company_name"]
    languages = "" if state["brief"].get("languages", ["en"]) == ["en"] else "\nA machine wrote the translations: have a fluent reader check them before you publish.\n"
    (folder / "READ ME FIRST.txt").write_text(NOTE.format(name=company, line="=" * (len(company) + 23), checks=checks, languages=languages), encoding="utf-8")
    return folder

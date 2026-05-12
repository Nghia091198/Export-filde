#!/usr/bin/env python3
from __future__ import annotations

import argparse
import difflib
import hashlib
import re
import shutil
import zipfile
from pathlib import Path

INCLUDE_RE = re.compile(r"\{%-?\s*(?:include|render)\s+['\"]([^'\"]+)['\"]\s*[\s\S]*?-?%\}")
ASSET_REF_RE = re.compile(r"['\"]([^'\"]+)['\"]\s*\|\s*(?:asset_url|haravan_asset_url)")
# settings.foo, settings.foo.bar, settings['key'], settings["key.jpg"]
SETTINGS_DOT_KEY_RE = re.compile(r"settings\.(\w+(?:\.\w+)*)")
SETTINGS_BRACKET_STR_RE = re.compile(r"settings\[\s*['\"]([^'\"]+)['\"]\s*\]")
DATA_FILENAME_RE = re.compile(r'data-filename\s*=\s*["\']([^"\']+)["\']', re.I)
DYNAMIC_SECTION_RE = re.compile(r'"section_home_(\d+)"\s*:\s*"([^"]+)"')
FOR_BLOCK_RE = re.compile(
    r"\{%-?\s*for\s+([a-zA-Z_]\w*)\s+in\s+\((\d+)\.\.(\d+)\)\s*-?%\}(.*?)\{%-?\s*endfor\s*-?%\}",
    re.DOTALL,
)
CAPTURE_RE = re.compile(
    r"\{%-?\s*capture\s+([a-zA-Z_]\w*)\s*-?%\}(.*?)\{%-?\s*endcapture\s*-?%\}",
    re.DOTALL,
)
FOOTER_SEED_RE = re.compile(r"^[a-z0-9]+_footer$")
HEADER_SEED_RE = re.compile(r"^[a-z0-9]+_header$")
STYLE_LINK_RE = re.compile(r"<link[^>]+(?:stylesheet|preload)", re.I)
# Provenance block at top of primary snippet .liquid (replaces former source_theme_*.txt).
MODULE_SOURCE_COMMENT_RE = re.compile(
    r"\A\s*\{%-?\s*comment\s*-?%\}\s*\n"
    r"theme=(?P<theme>[^\n]+)\n"
    r"section=(?P<section>[^\n]+)\n"
    r"module=(?P<module>[^\n]+)\n"
    r"primary_file=(?P<primary>[^\n]+)\n"
    r"\s*\{%-?\s*endcomment\s*-?%\}\s*\n?",
    re.MULTILINE | re.IGNORECASE,
)
CSS_ASSET_RE = re.compile(r"['\"][^'\"]*\.(?:scss\.css|css)['\"]\s*\|\s*(?:asset_url|haravan_asset_url)")

SKIP_DIRS = {"__MACOSX"}
SKIP_FILES = {".DS_Store"}
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico")


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="latin-1")


def should_skip_path(name: str) -> bool:
    normalized = name.replace("\\", "/")
    if normalized.startswith("__MACOSX/") or "/__MACOSX/" in normalized:
        return True
    base = Path(normalized).name
    return base in SKIP_FILES or base.startswith("._")


def remove_mac_junk(root: Path) -> None:
    for p in root.rglob("*"):
        if p.name in SKIP_FILES or p.name.startswith("._"):
            if p.is_file():
                p.unlink(missing_ok=True)
    for p in sorted(root.rglob("*"), reverse=True):
        if p.is_dir() and p.name in SKIP_DIRS:
            shutil.rmtree(p, ignore_errors=True)


def parse_includes(content: str) -> list[str]:
    return INCLUDE_RE.findall(content)


def collect_snippet_tree(snippets_dir: Path, seeds: list[str]) -> set[str]:
    seen: set[str] = set()
    stack = list(seeds)
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        f = snippets_dir / f"{cur}.liquid"
        if not f.exists():
            continue
        seen.add(cur)
        for child in parse_includes(read_text(f)):
            if child not in seen:
                stack.append(child)
    return seen


def ensure_components_roots(components_dir: Path) -> None:
    (components_dir / "assets").mkdir(parents=True, exist_ok=True)
    (components_dir / "content").mkdir(parents=True, exist_ok=True)
    (components_dir / "hero-slide").mkdir(parents=True, exist_ok=True)


def resolve_components_dir(workspace: Path, requested: str | None) -> Path:
    """
    Resolve output dir for extracted modules.
    - Default target name is `components_audit`.
    - If a `components_audit` folder already exists in nested branches (depth 2-3),
      reuse that folder.
    """
    name = (requested or "components_audit").strip()
    candidate = Path(name)

    if candidate.is_absolute():
        return candidate.resolve()

    # Keep explicit non-default relative paths deterministic: workspace/<path>.
    if name != "components_audit":
        return (workspace / candidate).resolve()

    direct = (workspace / "components_audit").resolve()
    if direct.exists() and direct.is_dir():
        return direct

    matches: list[Path] = []
    for p in workspace.rglob("components_audit"):
        if not p.is_dir():
            continue
        try:
            depth = len(p.relative_to(workspace).parts)
        except ValueError:
            continue
        if 2 <= depth <= 3:
            matches.append(p.resolve())
    if matches:
        matches.sort(key=lambda x: len(x.relative_to(workspace).parts))
        return matches[0]
    return direct


def find_theme_root(extracted_dir: Path) -> Path:
    if (extracted_dir / "layout" / "theme.liquid").exists():
        return extracted_dir
    candidates: list[Path] = []
    for marker in extracted_dir.rglob("layout/theme.liquid"):
        candidates.append(marker.parent.parent)
    if not candidates:
        return extracted_dir
    candidates.sort(key=lambda p: len(p.relative_to(extracted_dir).parts))
    return candidates[0]


def unzip_theme(zip_path: Path, workspace: Path, clean_unzip: bool) -> tuple[Path, str] | None:
    if not zip_path.exists() or zip_path.suffix.lower() != ".zip":
        hint = ""
        candidates = sorted([p.name for p in workspace.glob("*.zip") if p.is_file()])
        if candidates:
            near = difflib.get_close_matches(zip_path.name, candidates, n=1, cutoff=0.6)
            if near:
                hint = f" (did you mean: {near[0]} ?)"
        print(f"[WARN] Invalid zip: {zip_path}{hint}")
        return None
    label = zip_path.stem
    out_dir = workspace / label
    if clean_unzip and out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/")
            if should_skip_path(rel):
                continue
            dest = (out_dir / rel).resolve()
            try:
                dest.relative_to(out_dir.resolve())
            except ValueError:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(dest, "wb") as out_f:
                out_f.write(src.read())
    remove_mac_junk(out_dir)
    root = find_theme_root(out_dir)
    if not (root / "layout" / "theme.liquid").exists():
        print(f"[WARN] Missing layout/theme.liquid after unzip: {zip_path}")
        return None
    return root, label


def next_version_dir(parent: Path, prefix: str, pattern: re.Pattern[str]) -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    current = 0
    for child in parent.iterdir():
        if not child.is_dir():
            continue
        m = pattern.fullmatch(child.name)
        if m:
            current = max(current, int(m.group(1)))
    return parent / f"{prefix}{current + 1}"


def category_for_include(include_name: str) -> tuple[str, str]:
    lowered = include_name.lower()
    if "hero" in lowered or "home-slider" in lowered:
        return "hero", "hero-slide"
    keys = [
        ("about", "About"),
        ("service", "Service"),
        ("testimonial", "Testimonial"),
        ("team", "Team"),
        ("video", "Video"),
        ("blog", "Blog"),
        ("contact", "Contact"),
        ("form", "Form"),
        ("collection", "Collection"),
        ("product", "Product"),
    ]
    for key, cat in keys:
        if key in lowered:
            return "content", cat
    return "content", "Content"


# Substrings in snippet name → human-readable folder prefix (order: specific before general).
CONTENT_KIND_RULES: list[tuple[str, str]] = [
    ("col-slide", "Collection"),
    ("col-banner", "Banner"),
    ("index-banner", "Banner"),
    ("index-marquee", "Slide-text"),
    ("index-delivery", "Delivery"),
    ("index-partner", "Partner"),
    ("index-review", "Review"),
    ("index-gallery", "Gallery"),
    ("index-counter", "Counter"),
    ("index-policy", "Message"),
    ("index-message", "Message"),
    ("index-category", "Category"),
    ("catelory", "Category"),
    ("index-col", "Collection"),
    ("index-ins", "Partner"),
    ("index-blog", "Blog"),
    ("index-video", "Video"),
    ("index-about", "Core"),
    ("marquee", "Slide-text"),
    ("delivery", "Delivery"),
    ("partner", "Partner"),
    ("review", "Review"),
    ("gallery", "Gallery"),
    ("counter", "Counter"),
    ("policy", "Message"),
    ("blog", "Blog"),
    ("video", "Video"),
    ("about", "Core"),
    ("banner", "Banner"),
]


def content_category_dir(category: str) -> str:
    """Map legacy hero-slide bucket to Content so hero modules sit beside other index blocks."""
    if category == "hero-slide":
        return "Content"
    return category


def display_kind_for_leaf(include_name: str, category: str, group: str) -> str:
    if group == "hero":
        return "Hero"
    if category == "About":
        return "Core"
    if category != "Content":
        return category
    lowered = include_name.lower()
    for needle, kind in CONTENT_KIND_RULES:
        if needle in lowered:
            return kind
    if "-index-" in lowered:
        tail = lowered.split("-index-", 1)[-1]
        tail = re.split(r"[\-_]", tail)[0]
        if tail:
            return tail.title()
    return "Content"


def next_style_dir(parent: Path, display_kind: str) -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    pat = re.compile(re.escape(display_kind) + r" - Style (\d+)")
    current = 0
    for child in parent.iterdir():
        if not child.is_dir():
            continue
        m = pat.fullmatch(child.name)
        if m:
            current = max(current, int(m.group(1)))
    return parent / f"{display_kind} - Style {current + 1:02d}"


def expand_for_loop_capture_settings_keys(body: str, loop_var: str, lo: int, hi: int) -> set[str]:
    """Resolve {% capture x %}...{{i}}...{% endcapture %} when x is used as settings[x] or {{ x | asset_url }}."""
    keys: set[str] = set()
    var_placeholder = re.compile(r"\{\{-?\s*" + re.escape(loop_var) + r"\s*-?\}\}")
    for v in range(lo, hi + 1):
        for cm in CAPTURE_RE.finditer(body):
            cap_var = cm.group(1)
            tpl = cm.group(2)
            used_in_settings = re.search(rf"settings\[\s*{re.escape(cap_var)}\s*\]", body)
            used_as_asset = re.search(rf"\{{\{{-?\s*{re.escape(cap_var)}\s*-?\|", body)
            if not used_in_settings and not used_as_asset:
                continue
            resolved = var_placeholder.sub(str(v), tpl)
            if "{{" in resolved:
                continue
            k = resolved.strip()
            if k:
                keys.add(k)
    return keys


def collect_settings_keys_from_text(text: str) -> set[str]:
    keys: set[str] = set()
    keys.update(SETTINGS_DOT_KEY_RE.findall(text))
    keys.update(SETTINGS_BRACKET_STR_RE.findall(text))
    for fm in FOR_BLOCK_RE.finditer(text):
        lv, a, b, sub = fm.group(1), int(fm.group(2)), int(fm.group(3)), fm.group(4)
        keys |= expand_for_loop_capture_settings_keys(sub, lv, a, b)
        keys |= collect_settings_keys_from_text(sub)
    return keys


def collect_settings_keys_from_sources(theme_dir: Path, snippet_names: set[str]) -> set[str]:
    """Keys from snippet .liquid files and matching theme assets (*.scss.liquid, *.js.liquid, …)."""
    keys: set[str] = set()
    snippets_dir = theme_dir / "snippets"
    assets_dir = theme_dir / "assets"
    for name in sorted(snippet_names):
        sf = snippets_dir / f"{name}.liquid"
        if sf.is_file():
            keys |= collect_settings_keys_from_text(read_text(sf))
        if assets_dir.is_dir():
            for src in sorted(assets_dir.glob(f"{name}*")):
                if not src.is_file():
                    continue
                if src.suffix.lower() != ".liquid":
                    continue
                keys |= collect_settings_keys_from_text(read_text(src))
    return keys


def resolve_index_includes(theme_dir: Path) -> list[str]:
    index_file = theme_dir / "templates" / "index.liquid"
    if not index_file.exists():
        return []
    content = read_text(index_file)
    includes: list[str] = []
    for name in parse_includes(content):
        if name not in includes:
            includes.append(name)
    if "include settings[" in content:
        settings_data = theme_dir / "config" / "settings_data.json"
        if settings_data.exists():
            raw = read_text(settings_data)
            dyn: list[tuple[int, str]] = []
            for m in DYNAMIC_SECTION_RE.finditer(raw):
                idx = int(m.group(1))
                value = m.group(2).strip()
                if value and value != "none":
                    dyn.append((idx, value))
            for _, value in sorted(dyn, key=lambda x: x[0]):
                if value not in includes:
                    includes.append(value)
            # Generic dynamic includes via for/capture:
            # {% for i in (1..N) %}{% capture sectionname %}prefix_{{i}}{% endcapture %}
            # {% include settings[sectionname] %}{% endfor %}
            for for_match in FOR_BLOCK_RE.finditer(content):
                loop_var, start_raw, end_raw, for_body = for_match.groups()
                start_i, end_i = int(start_raw), int(end_raw)
                if end_i < start_i:
                    continue
                capture_match = CAPTURE_RE.search(for_body)
                if not capture_match:
                    continue
                cap_name, key_template = capture_match.groups()
                if f"settings[{cap_name}]" not in for_body:
                    continue
                token_plain = "{{" + loop_var + "}}"
                token_spaced = "{{ " + loop_var + " }}"
                normalized_tpl = key_template.strip().replace(token_spaced, token_plain)
                if token_plain not in normalized_tpl:
                    continue
                for idx in range(start_i, end_i + 1):
                    dynamic_key = normalized_tpl.replace(token_plain, str(idx))
                    m = re.search(rf'"{re.escape(dynamic_key)}"\s*:\s*"([^"]+)"', raw)
                    if not m:
                        continue
                    value = m.group(1).strip()
                    if value and value != "none" and value not in includes:
                        includes.append(value)
    return includes


def resolve_footer_seeds(theme_dir: Path) -> list[str]:
    layout = theme_dir / "layout" / "theme.liquid"
    if not layout.exists():
        return []
    includes = parse_includes(read_text(layout))
    out: list[str] = []
    for name in includes:
        lowered = name.lower()
        if lowered in {"footer-scripts", "footer_scripts"}:
            continue
        if lowered == "footer" or FOOTER_SEED_RE.fullmatch(lowered):
            if name not in out:
                out.append(name)
    return out


def resolve_header_seeds(theme_dir: Path) -> list[str]:
    layout = theme_dir / "layout" / "theme.liquid"
    if not layout.exists():
        return []
    includes = parse_includes(read_text(layout))
    out: list[str] = []
    for name in includes:
        lowered = name.lower()
        if lowered in {"header-scripts", "header_scripts"}:
            continue
        if lowered == "header" or HEADER_SEED_RE.fullmatch(lowered):
            if name not in out:
                out.append(name)
    return out


def safe_primary_stem(body: str, include_name: str) -> str:
    m = DATA_FILENAME_RE.search(body or "")
    if m:
        stem = m.group(1).strip()
        if stem and re.fullmatch(r"[A-Za-z0-9_.-]+", stem):
            return stem
    return include_name


def collect_referenced_assets(snippet_contents: dict[str, str]) -> set[str]:
    names: set[str] = set()
    for c in snippet_contents.values():
        for name in ASSET_REF_RE.findall(c):
            names.add(name)
    return names


def resolve_physical_asset_name(asset_name: str, assets_dir: Path) -> str:
    """
    Map the filename used in | asset_url to the actual file on disk under assets/.
    Example: foo.scss.css -> foo.scss.liquid, foo.js -> foo.js.liquid, foo.scss -> foo.scss.liquid.
    """
    direct = assets_dir / asset_name
    if direct.is_file():
        return asset_name

    if asset_name.endswith(".scss.css"):
        alt = asset_name.replace(".scss.css", ".scss.liquid")
        if (assets_dir / alt).is_file():
            return alt
    if asset_name.endswith(".js"):
        alt = f"{asset_name}.liquid"
        if (assets_dir / alt).is_file():
            return alt
    if asset_name.endswith(".scss"):
        alt = f"{asset_name}.liquid"
        if (assets_dir / alt).is_file():
            return alt
    if asset_name.endswith(".css"):
        alt = f"{asset_name}.liquid"
        if (assets_dir / alt).is_file():
            return alt
        alt2 = asset_name.replace(".css", ".css.liquid")
        if (assets_dir / alt2).is_file():
            return alt2
    return asset_name


def public_asset_url_name(original_ref: str, physical_name: str) -> str:
    """
    Filename to emit in Liquid | asset_url strings.
    - SCSS source (*.scss.liquid on disk): public URL is *.scss.css (compiled asset name).
    - Existing *.scss.css on disk: unchanged in URLs.
    - JS source (*.js.liquid): public URL is *.js.
    - Generic *.css.liquid: public URL is *.css.
    - If the theme already references a plain *.css URL (not *.scss.css), keep it — do not append
      another suffix or rewrite to *.scss.css.
    Theme references that already use the correct public name are unchanged (fallback: original_ref).
    """
    ol = original_ref.lower()
    if ol.endswith(".css") and not ol.endswith(".scss.css"):
        return original_ref

    phys = physical_name
    if phys.endswith(".scss.liquid"):
        return phys[: -len(".scss.liquid")] + ".scss.css"
    if phys.endswith(".scss.css"):
        return phys
    if phys.endswith(".js.liquid"):
        return phys[: -len(".liquid")]
    if phys.endswith(".css.liquid"):
        return phys[: -len(".liquid")]
    return original_ref


def rewrite_asset_references(content: str, assets_dir: Path) -> str:
    refs = sorted(set(ASSET_REF_RE.findall(content)), key=len, reverse=True)
    for asset_name in refs:
        physical = resolve_physical_asset_name(asset_name, assets_dir)
        public = public_asset_url_name(asset_name, physical)
        if public != asset_name:
            content = content.replace(f"'{asset_name}'", f"'{public}'")
            content = content.replace(f'"{asset_name}"', f'"{public}"')
    return content


def has_style_link(content: str) -> bool:
    return bool(STYLE_LINK_RE.search(content) or CSS_ASSET_RE.search(content))


def copy_matching_style_for_stem(assets_dir: Path, module_dir: Path, stem: str) -> str | None:
    direct = assets_dir / f"{stem}.css"
    if direct.is_file():
        target = module_dir / direct.name
        if not target.exists():
            shutil.copy2(direct, target)
        return direct.name

    compiled = assets_dir / f"{stem}.scss.css"
    if compiled.is_file():
        target = module_dir / compiled.name
        if not target.exists():
            shutil.copy2(compiled, target)
        liquid_src = assets_dir / f"{stem}.scss.liquid"
        if liquid_src.is_file():
            liq_target = module_dir / liquid_src.name
            if not liq_target.exists():
                shutil.copy2(liquid_src, liq_target)
        return compiled.name

    wildcard = sorted(assets_dir.glob(f"{stem}*.css"))
    if wildcard:
        src = wildcard[0]
        target = module_dir / src.name
        if not target.exists():
            shutil.copy2(src, target)
        return src.name
    return None


def is_image_asset_filename(name: str) -> bool:
    return Path(name).suffix.lower() in IMAGE_EXTS


def theme_slug_for_assets(theme_label: str) -> str:
    s = re.sub(r"[^\w]+", "_", theme_label.strip()).strip("_")
    return s or "theme"


def _file_fingerprint(path: Path) -> tuple[int, str]:
    data = path.read_bytes()
    return len(data), hashlib.sha1(data).hexdigest()


def allocate_global_image(
    global_assets_dir: Path,
    theme_slug: str,
    src: Path,
    logical_name: str,
) -> str:
    """
    Copy image into components_dir/assets. Returns final filename under that folder.
    On name collision with different content, prefix with theme_slug.
    """
    global_assets_dir.mkdir(parents=True, exist_ok=True)
    preferred = Path(logical_name).name
    dest = global_assets_dir / preferred
    if not dest.exists():
        shutil.copy2(src, dest)
        return preferred
    if _file_fingerprint(src) == _file_fingerprint(dest):
        return preferred
    alt = f"{theme_slug}_{preferred}"
    dest2 = global_assets_dir / alt
    n = 0
    while dest2.exists() and _file_fingerprint(src) != _file_fingerprint(dest2):
        n += 1
        alt = f"{theme_slug}_{n}_{preferred}"
        dest2 = global_assets_dir / alt
    shutil.copy2(src, dest2)
    return alt


def apply_image_renames_in_module_liquids(module_dir: Path, renames: dict[str, str]) -> None:
    """If global image name differs from theme basename, update quoted refs in module .liquid files."""
    if not renames:
        return
    for liquid_path in module_dir.rglob("*.liquid"):
        content = read_text(liquid_path)
        updated = content
        for old, new in sorted(renames.items(), key=lambda x: len(x[0]), reverse=True):
            if old == new:
                continue
            updated = updated.replace(f"'{old}'", f"'{new}'")
            updated = updated.replace(f'"{old}"', f'"{new}"')
            updated = updated.replace(f"url('{old}')", f"url('{new}')")
            updated = updated.replace(f'url("{old}")', f'url("{new}")')
        if updated != content:
            liquid_path.write_text(updated, encoding="utf-8")


def inject_style_link_if_missing(theme_dir: Path, module_dir: Path) -> None:
    assets_dir = theme_dir / "assets"
    if not assets_dir.is_dir():
        return
    for liquid in sorted(module_dir.glob("*.liquid")):
        content = read_text(liquid)
        if has_style_link(content):
            continue
        css_name = copy_matching_style_for_stem(assets_dir, module_dir, liquid.stem)
        if not css_name:
            continue
        url_name = public_asset_url_name(css_name, css_name)
        link = (
            f"<link rel=\"preload\" href=\"{{{{ '{url_name}' | asset_url }}}}\" as=\"style\">\n"
            f"<link rel=\"stylesheet\" href=\"{{{{ '{url_name}' | asset_url }}}}\" />\n"
        )
        liquid.write_text(link + content, encoding="utf-8")


def inject_module_source_comment(
    primary: Path,
    theme_label: str,
    section_kind: str,
    include_name: str,
    primary_filename: str,
) -> None:
    if not primary.is_file():
        return
    block = (
        "{%comment%}\n"
        f"theme={theme_label}\n"
        f"section={section_kind}\n"
        f"module={include_name}\n"
        f"primary_file={primary_filename}\n"
        "{%endcomment%}\n"
    )
    content = read_text(primary)
    stripped = MODULE_SOURCE_COMMENT_RE.sub("", content, count=1)
    primary.write_text(block + stripped)


def copy_settings_subset(theme_dir: Path, snippet_names: set[str], out_file: Path) -> None:
    settings_html = theme_dir / "config" / "settings.html"
    if not settings_html.exists():
        out_file.write_text("<!-- settings.html not found -->\n", encoding="utf-8")
        return
    content = read_text(settings_html)
    keys = collect_settings_keys_from_sources(theme_dir, snippet_names)
    if not keys:
        out_file.write_text("<!-- No settings key found -->\n", encoding="utf-8")
        return
    blocks: list[str] = []
    for m in re.finditer(r"<(input|select|textarea)\b[^>]*>", content):
        tag = m.group(0)
        nm = re.search(r'name="([^"]+)"', tag)
        if nm and nm.group(1) in keys:
            blocks.append(tag)
    out_file.write_text("\n".join(blocks) if blocks else "<!-- No matching settings block -->\n", encoding="utf-8")


def write_module(
    theme_dir: Path,
    include_name: str,
    section_kind: str,
    target: Path,
    theme_label: str,
    components_dir: Path,
) -> None:
    snippets_dir = theme_dir / "snippets"
    assets_dir = theme_dir / "assets"
    global_assets = components_dir / "assets"
    theme_slug = theme_slug_for_assets(theme_label)
    image_renames: dict[str, str] = {}

    nodes = collect_snippet_tree(snippets_dir, [include_name])
    if not nodes:
        return

    def ingest_theme_asset(resolved: str) -> None:
        """Copy non-images into module dir; images into components_dir/assets."""
        src = assets_dir / resolved
        if not src.is_file():
            return
        logical = Path(resolved).name
        if is_image_asset_filename(logical):
            final = allocate_global_image(global_assets, theme_slug, src, logical)
            if final != logical:
                image_renames[logical] = final
        else:
            shutil.copy2(src, target / resolved)

    target.mkdir(parents=True, exist_ok=True)
    snippet_contents: dict[str, str] = {}
    for name in sorted(nodes):
        src = snippets_dir / f"{name}.liquid"
        if not src.exists():
            continue
        content = rewrite_asset_references(read_text(src), assets_dir)
        snippet_contents[name] = content
        (target / f"{name}.liquid").write_text(content, encoding="utf-8")

    referenced_assets = collect_referenced_assets(snippet_contents)
    for asset_name in sorted(referenced_assets):
        resolved = resolve_physical_asset_name(asset_name, assets_dir)
        ingest_theme_asset(resolved)

    for snippet_name in sorted(nodes):
        for src in assets_dir.glob(f"{snippet_name}*"):
            if not src.is_file():
                continue
            lowered = src.name.lower()
            if any(x in lowered for x in (".css", ".js", ".liquid")):
                shutil.copy2(src, target / src.name)
            elif is_image_asset_filename(src.name):
                final = allocate_global_image(global_assets, theme_slug, src, src.name)
                if final != src.name:
                    image_renames[src.name] = final

    for liquid_asset in sorted(target.glob("*.liquid")):
        content = rewrite_asset_references(read_text(liquid_asset), assets_dir)
        liquid_asset.write_text(content, encoding="utf-8")
        nested_refs = set(ASSET_REF_RE.findall(content))
        for asset_name in sorted(nested_refs):
            resolved = resolve_physical_asset_name(asset_name, assets_dir)
            ingest_theme_asset(resolved)

    primary = target / f"{include_name}.liquid"
    body = read_text(primary) if primary.exists() else ""
    stem = safe_primary_stem(body, include_name)
    final_primary = target / f"{stem}.liquid"
    if body and final_primary.resolve() != primary.resolve():
        final_primary.write_text(body, encoding="utf-8")
        primary.unlink()

    inject_style_link_if_missing(theme_dir, target)
    copy_settings_subset(theme_dir, nodes, target / "settings.html")

    apply_image_renames_in_module_liquids(target, image_renames)

    final_primary = target / f"{stem}.liquid"
    inject_module_source_comment(
        final_primary,
        theme_label,
        section_kind,
        include_name,
        f"{stem}.liquid",
    )


def process_theme(theme_dir: Path, theme_label: str, components_dir: Path) -> None:
    ensure_components_roots(components_dir)

    index_includes = resolve_index_includes(theme_dir)
    for idx, include_name in enumerate(index_includes):
        group, category = category_for_include(include_name)
        if idx == 0 and "slider" in include_name.lower():
            group = "hero"
        dir_cat = content_category_dir(category)
        cat_dir = components_dir / "content" / dir_cat
        display_kind = display_kind_for_leaf(include_name, category, group)
        target = next_style_dir(cat_dir, display_kind)
        write_module(theme_dir, include_name, "index", target, theme_label, components_dir)

    header_seeds = resolve_header_seeds(theme_dir)
    for include_name in header_seeds:
        header_parent = components_dir / "content" / "Header"
        target = next_version_dir(
            header_parent,
            "Header-v",
            re.compile(r"Header-v(\d+)"),
        )
        write_module(theme_dir, include_name, "header", target, theme_label, components_dir)

    footer_seeds = resolve_footer_seeds(theme_dir)
    for include_name in footer_seeds:
        footer_parent = components_dir / "content" / "Footer"
        target = next_version_dir(
            footer_parent,
            "Footer-v",
            re.compile(r"Footer-v(\d+)"),
        )
        write_module(theme_dir, include_name, "footer", target, theme_label, components_dir)


def load_theme_jobs(workspace: Path, themes: str | None, zips: str | None, zip_dir: str | None, clean_unzip: bool) -> list[tuple[Path, str]]:
    jobs: list[tuple[Path, str]] = []
    if themes:
        for name in [x.strip() for x in themes.split(",") if x.strip()]:
            td = (workspace / name).resolve()
            if (td / "layout" / "theme.liquid").exists():
                jobs.append((td, name))
            else:
                print(f"[WARN] Invalid theme folder: {td}")
    if zips:
        for raw in [x.strip() for x in zips.split(",") if x.strip()]:
            zp = Path(raw)
            if not zp.is_absolute():
                zp = (workspace / raw).resolve()
            result = unzip_theme(zp, workspace, clean_unzip)
            if result:
                jobs.append((result[0], result[1]))
    if zip_dir:
        zd = Path(zip_dir)
        if not zd.is_absolute():
            zd = (workspace / zip_dir).resolve()
        if not zd.is_dir():
            print(f"[WARN] zip-dir invalid: {zd}")
        else:
            for zp in sorted(zd.glob("*.zip")):
                result = unzip_theme(zp.resolve(), workspace, clean_unzip)
                if result:
                    jobs.append((result[0], result[1]))
    return jobs


def validate_components_output(components_dir: Path) -> bool:
    """Lightweight validation for generated modules."""
    ok = True
    required_roots = [
        components_dir / "assets",
        components_dir / "content",
        components_dir / "hero-slide",
    ]
    for root in required_roots:
        if not root.exists():
            print(f"[WARN] Missing components root: {root}")
            ok = False

    for settings in sorted(components_dir.rglob("settings.html")):
        if not settings.is_file():
            continue
        module_dir = settings.parent
        try:
            rel = module_dir.relative_to(components_dir)
        except ValueError:
            continue
        if not rel.parts or rel.parts[0] not in ("content", "hero-slide"):
            continue

        primary: str | None = None
        for liq in sorted(module_dir.glob("*.liquid")):
            if not liq.is_file():
                continue
            m = MODULE_SOURCE_COMMENT_RE.match(read_text(liq))
            if not m:
                continue
            cand = m.group("primary").strip()
            if cand != liq.name:
                print(f"[WARN] primary_file mismatch in {liq}: meta says {cand!r}, file is {liq.name!r}")
                ok = False
            primary = cand
            break

        if not primary:
            liquid_files = sorted([p.name for p in module_dir.glob("*.liquid") if p.is_file()])
            if len(liquid_files) == 1:
                primary = liquid_files[0]
            else:
                print(
                    f"[WARN] Missing module source Liquid comment block "
                    f"(theme=/section=/module=/primary_file=) at top of primary .liquid: {module_dir}"
                )
                ok = False
                primary = None

        if primary and not (module_dir / primary).exists():
            print(f"[WARN] primary_file missing on disk: {(module_dir / primary)}")
            ok = False

    return ok


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reusable extractor: unzip theme(s) and extract index/header/footer modules into components/",
    )
    parser.add_argument("--workspace", default=".", help="Workspace root path.")
    parser.add_argument(
        "--components-dir",
        default="components_audit",
        help="Target components folder (relative or absolute). Default: components_audit",
    )
    parser.add_argument("--themes", default=None, help='Comma-separated existing theme folder names, e.g. "NeoCafe,Ship Flow".')
    parser.add_argument("--zips", default=None, help='Comma-separated zip file paths, e.g. "NeoCafe.zip,Ship Flow.zip".')
    parser.add_argument("--zip-dir", default=None, help='Directory containing many "*.zip" themes.')
    parser.add_argument("--clean-unzip", action="store_true", help="Delete workspace/<zip_stem> before unzip.")
    parser.add_argument("--validate", action="store_true", help="Run post-extraction validation on components output.")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    components_dir = resolve_components_dir(workspace, args.components_dir)

    jobs = load_theme_jobs(
        workspace=workspace,
        themes=args.themes,
        zips=args.zips,
        zip_dir=args.zip_dir,
        clean_unzip=args.clean_unzip,
    )
    if not jobs:
        print("[ERROR] No valid input. Provide --themes and/or --zips and/or --zip-dir.")
        raise SystemExit(2)

    for theme_dir, label in jobs:
        process_theme(theme_dir, label, components_dir)
        print(f"[OK] Extracted index/header/footer -> {components_dir} from {label}")

    if args.validate:
        if validate_components_output(components_dir):
            print(f"[OK] Validation passed: {components_dir}")
        else:
            print(f"[WARN] Validation found issues: {components_dir}")


if __name__ == "__main__":
    main()


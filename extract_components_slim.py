#!/usr/bin/env python3
"""
extract_components_slim.py
--------------------------
Fork của extract_components_bundle.py — phiên bản slim dành cho Telegram bot / n8n.

Khác biệt so với bản gốc:
- KHÔNG copy assets (ảnh, css, js binary)
- KHÔNG copy settings.html
- KHÔNG inject <link> style
- KHÔNG gom ảnh vào global assets/
- Chỉ copy: *.liquid, *.js.liquid, *.scss.liquid (toàn bộ snippet tree)
- Sau khi tách xong: zip từng module thành <ModuleName>.zip
- Gom tất cả vào 1 file output duy nhất: incoming_out.zip
  cấu trúc bên trong: content/Content/Hero - Style 01.zip, content/Header/Header-v1.zip, ...

Cách chạy:
  python3 extract_components_slim.py --input incoming.zip --output /tmp/incoming_out.zip

  # hoặc chỉ định workspace tạm riêng:
  python3 extract_components_slim.py --input incoming.zip --output /tmp/incoming_out.zip --workspace /tmp/mywork
"""
from __future__ import annotations

import argparse
import difflib
import re
import shutil
import zipfile
from pathlib import Path

# ---------------------------------------------------------------------------
# Regex patterns (giữ nguyên từ bản gốc)
# ---------------------------------------------------------------------------
INCLUDE_RE = re.compile(
    r"\{%-?\s*(?:include|render)\s+['\"]([^'\"]+)['\"]\s*[\s\S]*?-?%\}"
)
DATA_FILENAME_RE = re.compile(r'data-filename\s*=\s*["\']([^"\']+)["\']', re.I)
DYNAMIC_SECTION_RE = re.compile(r'"section_home_(\d+)"\s*:\s*"([^"]+)"')
FOR_BLOCK_RE = re.compile(
    r"\{%-?\s*for\s+([a-zA-Z_]\w*)\s+in\s+\((\d+)\.\.(\d+)\)\s*-?%\}"
    r"(.*?)\{%-?\s*endfor\s*-?%\}",
    re.DOTALL,
)
CAPTURE_RE = re.compile(
    r"\{%-?\s*capture\s+([a-zA-Z_]\w*)\s*-?%\}(.*?)\{%-?\s*endcapture\s*-?%\}",
    re.DOTALL,
)
FOOTER_SEED_RE = re.compile(r"^[a-z0-9]+_footer$")
HEADER_SEED_RE = re.compile(r"^[a-z0-9]+_header$")
MODULE_SOURCE_COMMENT_RE = re.compile(
    r"\A\s*\{%-?\s*comment\s*-?%\}\s*\n"
    r"theme=(?P<theme>[^\n]+)\n"
    r"section=(?P<section>[^\n]+)\n"
    r"module=(?P<module>[^\n]+)\n"
    r"primary_file=(?P<primary>[^\n]+)\n"
    r"\s*\{%-?\s*endcomment\s*-?%\}\s*\n?",
    re.MULTILINE | re.IGNORECASE,
)

SKIP_DIRS  = {"__MACOSX"}
SKIP_FILES = {".DS_Store"}

# Extensions được copy vào module (chỉ liquid/js/scss — không ảnh, không binary)
LIQUID_EXTS = (".liquid",)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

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
    """Duyệt đệ quy toàn bộ include tree từ seed snippets."""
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


# ---------------------------------------------------------------------------
# Unzip helpers
# ---------------------------------------------------------------------------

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


def unzip_safe(zip_path: Path, out_dir: Path) -> None:
    """Giải nén zip an toàn, bỏ qua __MACOSX / .DS_Store."""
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
            with zf.open(info) as src, open(dest, "wb") as dst:
                dst.write(src.read())
    remove_mac_junk(out_dir)


def unzip_incoming(incoming_zip: Path, workspace: Path) -> list[tuple[Path, str]]:
    """
    Giải nén incoming.zip — bên trong có thể là nhiều theme*.zip.
    Trả về list (theme_root_path, label).
    """
    jobs: list[tuple[Path, str]] = []
    tmp = workspace / "_incoming_extracted"
    if tmp.exists():
        shutil.rmtree(tmp)
    unzip_safe(incoming_zip, tmp)

    # Tìm tất cả *.zip bên trong (theme zips)
    inner_zips = sorted(tmp.rglob("*.zip"))

    if not inner_zips:
        # incoming.zip chính là 1 theme
        root = find_theme_root(tmp)
        if (root / "layout" / "theme.liquid").exists():
            jobs.append((root, incoming_zip.stem))
        else:
            print(f"[WARN] Không tìm thấy layout/theme.liquid trong {incoming_zip.name}")
        return jobs

    for zp in inner_zips:
        label = zp.stem
        out = workspace / f"_theme_{label}"
        if out.exists():
            shutil.rmtree(out)
        unzip_safe(zp, out)
        root = find_theme_root(out)
        if (root / "layout" / "theme.liquid").exists():
            jobs.append((root, label))
            print(f"[OK] Found theme: {label} -> {root}")
        else:
            print(f"[WARN] Missing layout/theme.liquid: {zp.name}")

    return jobs


# ---------------------------------------------------------------------------
# Categorisation (giữ nguyên logic từ bản gốc)
# ---------------------------------------------------------------------------

CONTENT_KIND_RULES: list[tuple[str, str]] = [
    ("col-slide",       "Collection"),
    ("col-banner",      "Banner"),
    ("index-banner",    "Banner"),
    ("index-marquee",   "Slide-text"),
    ("index-delivery",  "Delivery"),
    ("index-partner",   "Partner"),
    ("index-review",    "Review"),
    ("index-gallery",   "Gallery"),
    ("index-counter",   "Counter"),
    ("index-policy",    "Message"),
    ("index-message",   "Message"),
    ("index-category",  "Category"),
    ("catelory",        "Category"),
    ("index-col",       "Collection"),
    ("index-ins",       "Partner"),
    ("index-blog",      "Blog"),
    ("index-video",     "Video"),
    ("index-about",     "Core"),
    ("marquee",         "Slide-text"),
    ("delivery",        "Delivery"),
    ("partner",         "Partner"),
    ("review",          "Review"),
    ("gallery",         "Gallery"),
    ("counter",         "Counter"),
    ("policy",          "Message"),
    ("blog",            "Blog"),
    ("video",           "Video"),
    ("about",           "Core"),
    ("banner",          "Banner"),
]


def category_for_include(name: str) -> tuple[str, str]:
    low = name.lower()
    if "hero" in low or "home-slider" in low:
        return "hero", "hero-slide"
    keys = [
        ("about", "About"), ("service", "Service"), ("testimonial", "Testimonial"),
        ("team", "Team"), ("video", "Video"), ("blog", "Blog"),
        ("contact", "Contact"), ("form", "Form"),
        ("collection", "Collection"), ("product", "Product"),
    ]
    for k, cat in keys:
        if k in low:
            return "content", cat
    return "content", "Content"


def content_category_dir(category: str) -> str:
    return "Content" if category == "hero-slide" else category


def display_kind_for_leaf(include_name: str, category: str, group: str) -> str:
    if group == "hero":
        return "Hero"
    if category == "About":
        return "Core"
    if category != "Content":
        return category
    low = include_name.lower()
    for needle, kind in CONTENT_KIND_RULES:
        if needle in low:
            return kind
    if "-index-" in low:
        tail = low.split("-index-", 1)[-1]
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


# ---------------------------------------------------------------------------
# Index include resolution (giữ nguyên từ bản gốc)
# ---------------------------------------------------------------------------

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
                idx, value = int(m.group(1)), m.group(2).strip()
                if value and value != "none":
                    dyn.append((idx, value))
            for _, value in sorted(dyn, key=lambda x: x[0]):
                if value not in includes:
                    includes.append(value)
            # for/capture dynamic pattern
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
                token_plain  = "{{" + loop_var + "}}"
                token_spaced = "{{ " + loop_var + " }}"
                normalized   = key_template.strip().replace(token_spaced, token_plain)
                if token_plain not in normalized:
                    continue
                for idx in range(start_i, end_i + 1):
                    dkey = normalized.replace(token_plain, str(idx))
                    m2 = re.search(rf'"{re.escape(dkey)}"\s*:\s*"([^"]+)"', raw)
                    if not m2:
                        continue
                    value = m2.group(1).strip()
                    if value and value != "none" and value not in includes:
                        includes.append(value)
    return includes


def resolve_header_seeds(theme_dir: Path) -> list[str]:
    layout = theme_dir / "layout" / "theme.liquid"
    if not layout.exists():
        return []
    out: list[str] = []
    for name in parse_includes(read_text(layout)):
        low = name.lower()
        if low in {"header-scripts", "header_scripts"}:
            continue
        if low == "header" or HEADER_SEED_RE.fullmatch(low):
            if name not in out:
                out.append(name)
    return out


def resolve_footer_seeds(theme_dir: Path) -> list[str]:
    layout = theme_dir / "layout" / "theme.liquid"
    if not layout.exists():
        return []
    out: list[str] = []
    for name in parse_includes(read_text(layout)):
        low = name.lower()
        if low in {"footer-scripts", "footer_scripts"}:
            continue
        if low == "footer" or FOOTER_SEED_RE.fullmatch(low):
            if name not in out:
                out.append(name)
    return out


# ---------------------------------------------------------------------------
# Module writer (SLIM: chỉ copy .liquid files, không asset, không settings)
# ---------------------------------------------------------------------------

def safe_primary_stem(body: str, include_name: str) -> str:
    m = DATA_FILENAME_RE.search(body or "")
    if m:
        stem = m.group(1).strip()
        if stem and re.fullmatch(r"[A-Za-z0-9_.-]+", stem):
            return stem
    return include_name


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
    primary.write_text(block + stripped, encoding="utf-8")


def write_module_slim(
    theme_dir: Path,
    include_name: str,
    section_kind: str,
    target: Path,
    theme_label: str,
) -> bool:
    """
    Copy toàn bộ snippet tree (.liquid) vào target/.
    Từ assets/ chỉ copy *.js.liquid và *.scss.liquid — KHÔNG copy ảnh, KHÔNG copy settings.
    Trả về True nếu có file nào được copy.
    """
    snippets_dir = theme_dir / "snippets"
    assets_dir   = theme_dir / "assets"

    nodes = collect_snippet_tree(snippets_dir, [include_name])
    if not nodes:
        return False

    target.mkdir(parents=True, exist_ok=True)

    # 1. Copy snippet .liquid files
    for name in sorted(nodes):
        src = snippets_dir / f"{name}.liquid"
        if src.exists():
            shutil.copy2(src, target / f"{name}.liquid")

    # 2. Copy *.js.liquid và *.scss.liquid từ assets/ (không copy binary/ảnh)
    if assets_dir.is_dir():
        for name in sorted(nodes):
            for src in sorted(assets_dir.glob(f"{name}*")):
                if not src.is_file():
                    continue
                # chỉ copy file .liquid (js.liquid, scss.liquid, v.v.)
                if src.suffix.lower() == ".liquid":
                    shutil.copy2(src, target / src.name)

    # 3. Đổi tên primary file nếu có data-filename
    primary = target / f"{include_name}.liquid"
    body    = read_text(primary) if primary.exists() else ""
    stem    = safe_primary_stem(body, include_name)
    final_primary = target / f"{stem}.liquid"
    if body and final_primary.resolve() != primary.resolve():
        final_primary.write_text(body, encoding="utf-8")
        primary.unlink()

    # 4. Inject provenance comment
    inject_module_source_comment(
        final_primary, theme_label, section_kind, include_name, f"{stem}.liquid"
    )

    return True


# ---------------------------------------------------------------------------
# Process one theme
# ---------------------------------------------------------------------------

def process_theme(theme_dir: Path, theme_label: str, components_dir: Path) -> list[Path]:
    """
    Tách tất cả modules của 1 theme vào components_dir.
    Trả về list các module directories đã tạo.
    """
    (components_dir / "content").mkdir(parents=True, exist_ok=True)
    created: list[Path] = []

    # Index modules
    index_includes = resolve_index_includes(theme_dir)
    for idx, include_name in enumerate(index_includes):
        group, category = category_for_include(include_name)
        if idx == 0 and "slider" in include_name.lower():
            group = "hero"
        dir_cat     = content_category_dir(category)
        cat_dir     = components_dir / "content" / dir_cat
        display_kind = display_kind_for_leaf(include_name, category, group)
        target      = next_style_dir(cat_dir, display_kind)
        ok = write_module_slim(theme_dir, include_name, "index", target, theme_label)
        if ok:
            created.append(target)
            print(f"  [index] {target.relative_to(components_dir)}")

    # Header
    for include_name in resolve_header_seeds(theme_dir):
        header_parent = components_dir / "content" / "Header"
        target = next_version_dir(header_parent, "Header-v", re.compile(r"Header-v(\d+)"))
        ok = write_module_slim(theme_dir, include_name, "header", target, theme_label)
        if ok:
            created.append(target)
            print(f"  [header] {target.relative_to(components_dir)}")

    # Footer
    for include_name in resolve_footer_seeds(theme_dir):
        footer_parent = components_dir / "content" / "Footer"
        target = next_version_dir(footer_parent, "Footer-v", re.compile(r"Footer-v(\d+)"))
        ok = write_module_slim(theme_dir, include_name, "footer", target, theme_label)
        if ok:
            created.append(target)
            print(f"  [footer] {target.relative_to(components_dir)}")

    return created


# ---------------------------------------------------------------------------
# Zip each module folder → bundle into incoming_out.zip
# ---------------------------------------------------------------------------

def zip_module_dir(module_dir: Path) -> Path:
    """
    Zip nội dung của module_dir thành <module_dir>.zip (cùng cấp).
    Trả về path của file .zip vừa tạo.
    """
    zip_path = module_dir.parent / f"{module_dir.name}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(module_dir.rglob("*")):
            if f.is_file():
                zf.write(f, f.relative_to(module_dir))
    return zip_path


def build_output_zip(components_dir: Path, output_path: Path) -> None:
    """
    Duyệt toàn bộ module dirs trong components_dir/content/,
    zip từng cái thành .zip rồi gom vào output_path.

    Cấu trúc bên trong output_path:
      content/Content/Hero - Style 01.zip
      content/Content/Banner - Style 01.zip
      content/Header/Header-v1.zip
      content/Footer/Footer-v1.zip
      ...
    """
    content_root = components_dir / "content"
    module_zips: list[tuple[Path, Path]] = []  # (zip_path, arcname)

    # Tìm tất cả module dirs (leaf dirs có ít nhất 1 .liquid file)
    for category_dir in sorted(content_root.iterdir()):
        if not category_dir.is_dir():
            continue
        for module_dir in sorted(category_dir.iterdir()):
            if not module_dir.is_dir():
                continue
            liquid_files = list(module_dir.glob("*.liquid"))
            if not liquid_files:
                continue
            zip_path = zip_module_dir(module_dir)
            arc_name = Path("content") / category_dir.name / zip_path.name
            module_zips.append((zip_path, arc_name))
            print(f"  [zip] {arc_name}")

    if not module_zips:
        print("[WARN] Không có module nào để bundle.")
        return

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for zip_path, arc_name in module_zips:
            zf.write(zip_path, arc_name)

    print(f"\n[OK] Output: {output_path}  ({len(module_zips)} modules)")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Slim extractor: incoming.zip → mỗi module thành .zip riêng → bundle thành incoming_out.zip"
    )
    parser.add_argument("--input",     required=True,            help="Path đến incoming.zip (chứa các theme*.zip bên trong)")
    parser.add_argument("--output",    default="incoming_out.zip", help="Path file output (default: incoming_out.zip)")
    parser.add_argument("--workspace", default="/tmp/theme_work", help="Thư mục làm việc tạm (default: /tmp/theme_work)")
    args = parser.parse_args()

    incoming_zip  = Path(args.input).resolve()
    output_path   = Path(args.output).resolve()
    workspace     = Path(args.workspace).resolve()

    if not incoming_zip.exists():
        print(f"[ERROR] File không tồn tại: {incoming_zip}")
        raise SystemExit(1)

    # Reset workspace
    if workspace.exists():
        shutil.rmtree(workspace)
    workspace.mkdir(parents=True)

    components_dir = workspace / "components"

    print(f"[*] Đang giải nén {incoming_zip.name} ...")
    jobs = unzip_incoming(incoming_zip, workspace)
    if not jobs:
        print("[ERROR] Không tìm thấy theme hợp lệ trong incoming.zip")
        raise SystemExit(1)

    print(f"[*] Tìm thấy {len(jobs)} theme(s). Bắt đầu tách modules...\n")
    for theme_dir, label in jobs:
        print(f"--- Theme: {label} ---")
        process_theme(theme_dir, label, components_dir)

    print(f"\n[*] Đang đóng gói output zip ...")
    build_output_zip(components_dir, output_path)


if __name__ == "__main__":
    main()

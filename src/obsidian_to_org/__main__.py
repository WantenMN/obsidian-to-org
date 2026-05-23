#!/usr/bin/env python3

import argparse
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

COMMENT_MARKER = "#!#comment:"

# pandoc org writer 会把 Unicode 标点降级成 ASCII，用占位符保护原始字符
_PLACEHOLDER_FMT = "​PLACEHOLDER_{}​"
UNICODE_PRESERVE = [
    ("…", _PLACEHOLDER_FMT.format("ELLIPSIS")),   # … (U+2026)
    ("—", _PLACEHOLDER_FMT.format("EM_DASH")),    # — (U+2014)
    ("–", _PLACEHOLDER_FMT.format("EN_DASH")),    # – (U+2013)
    ("“", _PLACEHOLDER_FMT.format("LDQUO")), # "
    ("”", _PLACEHOLDER_FMT.format("RDQUO")), # "
    ("‘", _PLACEHOLDER_FMT.format("LSQUO")), # '
    ("’", _PLACEHOLDER_FMT.format("RSQUO")), # '
    ("《", _PLACEHOLDER_FMT.format("LANGLE")), # 《
    ("》", _PLACEHOLDER_FMT.format("RANGLE")), # 》
    ("「", _PLACEHOLDER_FMT.format("LCORNER")), # 「
    ("」", _PLACEHOLDER_FMT.format("RCORNER")), # 」
    ("『", _PLACEHOLDER_FMT.format("LDCORNER")), # 『
    ("』", _PLACEHOLDER_FMT.format("RDCORNER")), # 』
    ("【", _PLACEHOLDER_FMT.format("LLENTIC")), # 【
    ("】", _PLACEHOLDER_FMT.format("RLENTIC")), # 】
]
RULER_RE = re.compile(r"^---\n(.+)", re.MULTILINE)
LINK_RE = re.compile(r"\[\[([^|\[\]]*?)\]\]")
LINK_DESCRIPTION_RE = re.compile(r"\[\[([^\[\]]*?)\|([^\[\]]*?)\]\]")

# See https://help.obsidian.md/How+to/Working+with+tags#Allowed+characters
TAGS_RE = re.compile(r"#([A-Za-z][A-Za-z0-9/_-]*)")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?$")

# For example, [[file:foo.org][The Title is Foo]]
FILE_LINK_RE = re.compile(r"\[\[file:(.*?)\]\[(.*?)\]\]")


def fix_markdown_comments(markdown_contents):
    """Turn Obsidian comments into HTML comments."""
    chunks = markdown_contents.split("%%")
    inside_comment = False
    output = []
    for i, chunk in enumerate(chunks):
        if not inside_comment:
            output.append(chunk)
            inside_comment = True
        else:
            if "\n" in chunk:
                lines = chunk.splitlines(True)
                if len(lines) > 0 and lines[0].strip() == "":
                    lines = lines[1:]
                output.extend(f"{COMMENT_MARKER}{line}" for line in lines)
            else:
                output.extend(["<!--", chunk, "-->"])
            inside_comment = False
    return "".join(output)


def restore_comments(org_contents):
    """Restore the comments in org format."""
    return "".join(
        line.replace(COMMENT_MARKER, "# ") for line in org_contents.splitlines(True)
    )


def parse_frontmatter(markdown_contents):
    """Parse YAML frontmatter and return (properties_dict, remaining_content).

    Handles simple key: value pairs and YAML lists (converted to colon-separated strings).
    """
    if not markdown_contents.startswith("---"):
        return {}, markdown_contents

    second = markdown_contents.find("\n---", 3)
    if second == -1:
        return {}, markdown_contents

    frontmatter = markdown_contents[3:second].strip()
    remaining = markdown_contents[second + 4:]
    if remaining.startswith("\n"):
        remaining = remaining[1:]

    props = {}
    current_key = None
    current_list = None

    for line in frontmatter.splitlines():
        stripped = line.strip()
        if not stripped:
            continue

        if stripped.startswith("- ") and current_key:
            if current_list is None:
                current_list = []
            current_list.append(stripped[2:].strip())
            continue

        if current_list is not None and current_key:
            props[current_key] = ":".join(current_list)
            current_list = None
            current_key = None

        if ":" in stripped:
            key, _, value = stripped.partition(":")
            key = key.strip()
            value = value.strip()
            if value:
                props[key] = value
                current_key = None
            else:
                current_key = key

    if current_list is not None and current_key:
        props[current_key] = ":".join(current_list)

    return props, remaining


def prepare_markdown_text(markdown_contents):
    props, remaining = parse_frontmatter(markdown_contents)
    remaining = fix_markdown_comments(remaining)
    remaining = RULER_RE.sub(r"---\n\n\1", remaining)
    for char, placeholder in UNICODE_PRESERVE:
        remaining = remaining.replace(char, placeholder)
    return remaining, props


def fix_links(org_contents):
    """Convert all kinds of links."""
    org_contents = LINK_DESCRIPTION_RE.sub(r"[[file:\1.org][\2]]", org_contents)
    org_contents = LINK_RE.sub(r"[[file:\1.org][\1]]", org_contents)
    return org_contents


def convert_file_links_to_id_links(org_contents, nodes):
    def replace_with_id(match):
        node_id = nodes.get(pathlib.Path(match.group(1)).stem)
        if not node_id:
            return match.group(0)
        return f"[[id:{node_id}][{match.group(2)}]]"

    return FILE_LINK_RE.sub(replace_with_id, org_contents)


def convert_markdown_file(md_file, org_file):
    markdown_contents, frontmatter = prepare_markdown_text(pathlib.Path(md_file).read_text())

    # Convert from md to org
    with tempfile.NamedTemporaryFile("w+", suffix=".md") as fp:
        fp.write(markdown_contents)
        fp.flush()
        subprocess.run(
            [
                "pandoc",
                "--from=markdown-smart-auto_identifiers",
                "--to=org",
                "--wrap=preserve",
                "--output",
                str(org_file),
                fp.name,
            ],
            check=True,
        )

    org_contents = pathlib.Path(org_file).read_text()
    org_contents = restore_comments(org_contents)
    org_contents = fix_links(org_contents)
    for char, placeholder in UNICODE_PRESERVE:
        org_contents = org_contents.replace(placeholder, char)
    pathlib.Path(org_file).write_text(org_contents)
    return frontmatter


def walk_directory(path):
    for p in path.iterdir():
        if p.is_dir():
            yield from walk_directory(p)
            continue
        yield p.resolve()


def single_file():
    parser = argparse.ArgumentParser(
        description="Convert an Obsidian Markdown file into org-mode"
    )
    parser.add_argument(
        "markdown_file", type=pathlib.Path, help="The Markdown file to convert"
    )
    args = parser.parse_args()

    # TODO: Make this an argument.
    output_dir = pathlib.Path("out")
    if not output_dir.is_dir():
        output_dir.mkdir()

    org_file = (output_dir / args.markdown_file.stem).with_suffix(".org")
    convert_markdown_file(args.markdown_file, org_file)
    print(f"Converted {args.markdown_file} to {org_file}")


def find_tags_in_markdown(contents):
    return TAGS_RE.findall(contents)


def add_node_id(org_file, node_id, frontmatter=None):
    contents = pathlib.Path(org_file).read_text()

    # Tags: prefer frontmatter tags, fall back to inline hashtags
    if frontmatter and "tags" in frontmatter:
        tags = frontmatter["tags"]
    else:
        tags = ":".join(set(find_tags_in_markdown(contents)))

    with pathlib.Path(org_file).open("w") as fp:
        fp.write(":PROPERTIES:\n")
        fp.write(f":ID:       {node_id}\n")
        fp.write(":END:\n")
        fp.write(f"#+title: {pathlib.Path(org_file).stem}\n")
        if frontmatter:
            for key, value in frontmatter.items():
                if key == "tags":
                    fp.write(f"#+filetags: :{value}:\n")
                elif key == "title":
                    continue
                elif DATE_RE.match(value):
                    fp.write(f"#+{key}: [{value}]\n")
                else:
                    fp.write(f"#+{key}: {value}\n")
        if tags and (not frontmatter or "tags" not in frontmatter):
            fp.write(f"#+filetags: :{tags}:\n")
        fp.write("\n")
        fp.write(contents)


def _convert_single_file(args):
    """Worker function for parallel markdown conversion."""
    md_path_str, org_path_str, md_dir_str, out_dir_str = args
    md_path = pathlib.Path(md_path_str)
    org_path = pathlib.Path(org_path_str)
    org_path.parent.mkdir(parents=True, exist_ok=True)
    frontmatter = convert_markdown_file(md_path, org_path)
    node_id = str(uuid.uuid4()).upper()
    add_node_id(org_path, node_id, frontmatter)
    stem = org_path.stem
    return stem, node_id, str(org_path.relative_to(out_dir_str))


def _fix_links_in_file(args):
    """Worker function for parallel link fixing."""
    org_path_str, nodes_json = args
    org_path = pathlib.Path(org_path_str)
    contents = org_path.read_text()
    org_path.write_text(convert_file_links_to_id_links(contents, nodes_json))
    return str(org_path)


def convert_directory():
    parser = argparse.ArgumentParser(
        description="Convert a directory of Obsidian markdown files into org-mode"
    )
    parser.add_argument(
        "markdown_directory",
        type=pathlib.Path,
        help="The directory of Markdown files to convert",
    )
    parser.add_argument(
        "output_directory",
        type=pathlib.Path,
        help="The directory to put the org files in",
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=os.cpu_count(),
        help=f"Number of parallel workers (default: {os.cpu_count()})",
    )
    args = parser.parse_args()

    markdown_directory = args.markdown_directory.resolve()
    output_directory = args.output_directory.resolve()

    if not output_directory.is_dir():
        output_directory.mkdir(parents=True, exist_ok=True)

    # --- Phase 0: Scan directory structure ---
    print("Scanning directory structure...")
    md_files = []
    dirs_with_md = set()
    all_files = []

    for path in walk_directory(markdown_directory):
        if path.name == ".DS_Store":
            continue
        all_files.append(path)
        if path.suffix == ".md":
            md_files.append(path)
            rel = path.relative_to(markdown_directory)
            for parent in rel.parents:
                if parent != pathlib.PurePosixPath("."):
                    dirs_with_md.add(markdown_directory / parent)
                else:
                    dirs_with_md.add(markdown_directory)

    total_md = len(md_files)
    print(f"Found {total_md} markdown files to convert")
    print(f"Using {args.jobs} parallel workers\n")

    # --- Phase 1: Copy non-md files & whole folders without md ---
    copied_files = 0
    copied_folders = 0

    # Identify directories with no md files that can be bulk-copied
    dirs_without_md = set()
    for path in all_files:
        if path.suffix == ".md":
            continue
        rel = path.relative_to(markdown_directory)
        dir_path = markdown_directory / rel.parent if rel.parent != pathlib.PurePosixPath(".") else markdown_directory
        if dir_path not in dirs_with_md:
            dirs_without_md.add(dir_path)

    # Track which files are inside dirs_without_md (skip individual copy)
    skip_files = set()
    for dir_path in dirs_without_md:
        copy_to = dir_path.relative_to(markdown_directory)
        dest = output_directory / copy_to
        if dest.exists():
            shutil.rmtree(str(dest))
        shutil.copytree(str(dir_path), str(dest))
        copied_folders += 1
        # Count files copied
        for f in walk_directory(dir_path):
            skip_files.add(f)
            copied_files += 1

    if copied_folders:
        print(f"Bulk copied {copied_folders} folders ({copied_files} files, no md inside)")

    # Copy remaining non-md files individually
    individual_copies = 0
    for path in all_files:
        if path.suffix == ".md" or path in skip_files:
            continue
        copy_to = path.relative_to(markdown_directory)
        copy_path = output_directory / copy_to
        copy_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(str(path), str(copy_path))
        individual_copies += 1

    if individual_copies:
        print(f"Copied {individual_copies} non-md files individually")

    # --- Phase 2: Parallel markdown conversion ---
    if total_md == 0:
        print("No markdown files to convert.")
        return

    nodes = {}
    tasks = []
    for md_path in md_files:
        org_filename = md_path.relative_to(markdown_directory).with_suffix(".org")
        org_path = output_directory / org_filename
        tasks.append((str(md_path), str(org_path), str(markdown_directory), str(output_directory)))

    completed = 0
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        futures = {executor.submit(_convert_single_file, t): t for t in tasks}
        for future in as_completed(futures):
            stem, node_id, rel_path = future.result()
            nodes[stem] = node_id
            completed += 1
            print(f"[{completed}/{total_md}] Converted: {rel_path}")

    print(f"\nAll {total_md} files converted. Fixing cross-file links...")

    # --- Phase 3: Parallel link fixing ---
    org_files = [
        str(p) for p in walk_directory(output_directory)
        if p.suffix == ".org"
    ]

    link_fixed = 0
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        futures = {executor.submit(_fix_links_in_file, (p, nodes)): p for p in org_files}
        for future in as_completed(futures):
            future.result()
            link_fixed += 1
            if link_fixed % 50 == 0 or link_fixed == len(org_files):
                print(f"  Links fixed: {link_fixed}/{len(org_files)}")

    print(f"\nDone! Converted {total_md} markdown files, fixed links in {len(org_files)} org files.")


if __name__ == "__main__":
    convert_directory()

"""Independent, complete synthetic distribution fixtures (no build or network)."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import tarfile
import tomllib
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKILL_NAMES = ("gemini-web-mcp", "gemini-assist")


def source_files(root: Path = ROOT) -> dict[str, bytes]:
    # The public release inputs are explicit. Never use a built archive or
    # the production verifier to define its own expected source evidence.
    patterns = (
        "LICENSE", "MANIFEST.in", "README.md", "README.zh-CN.md", "pyproject.toml",
        "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".gitignore", ".env.example",
        "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md", "uv.lock",
        "src/**/*.py", "src/data/**/*.json", "src/data/**/*.js",
        "tests/**/*.py", "tests/**/*.json", "docs/**/*.md", "docs/**/*.json",
        "docs/assets/**/*.svg", "scripts/**/*.py", "compatibility/**/*.json",
        "evaluations/**/*.xml", "examples/**/*.json", "examples/**/*.toml",
        ".github/**/*.yml", ".github/**/*.yaml", ".github/**/*.md",
        ".agents/skills/gemini-web-mcp/**/*", ".agents/skills/gemini-assist/**/*",
        ".agents/skills/gemini-web-mcp-development/**/*",
    )
    paths = {p for pattern in patterns for p in root.glob(pattern) if p.is_file()
             and "__pycache__" not in p.parts and p.name != ".DS_Store" and p.suffix != ".pyc"}
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(paths)}


def metadata_bytes(source: dict[str, bytes]) -> bytes:
    project = tomllib.loads(source["pyproject.toml"].decode())["project"]
    lines = [
        "Metadata-Version: 2.4", f"Name: {project['name']}", f"Version: {project['version']}",
        f"Summary: {project['description']}", f"Requires-Python: {project['requires-python']}",
        f"License-Expression: {project['license']}", "License-File: LICENSE",
        "Description-Content-Type: text/markdown",
    ]
    lines += [f"Requires-Dist: {requirement}" for requirement in project["dependencies"]]
    for extra, requirements in project["optional-dependencies"].items():
        lines.append(f"Provides-Extra: {extra}")
        lines.extend(f'Requires-Dist: {requirement}; extra == "{extra}"' for requirement in requirements)
    return ("\n".join(lines) + "\n\n").encode() + source["README.md"]


def entrypoint_bytes(source: dict[str, bytes]) -> bytes:
    project = tomllib.loads(source["pyproject.toml"].decode())["project"]
    return ("[console_scripts]\n" + "".join(f"{k} = {v}\n" for k, v in sorted(project["scripts"].items()))).encode()


def record_bytes(files: dict[str, bytes], record: str) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    for name, content in sorted(files.items()):
        if name != record:
            digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
            writer.writerow([name, f"sha256={digest}", len(content)])
    writer.writerow([record, "", ""])
    return output.getvalue().encode()


def zip_files(path: Path, files: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in sorted(files.items()):
            archive.writestr(name, content)


def tar_files(path: Path, files: dict[str, bytes], root: str) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for name, content in sorted(files.items()):
            info = tarfile.TarInfo(f"{root}/{name}")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))


def write_release(outdir: Path, metadata, *, root: Path = ROOT, require_python: bool = True) -> None:
    source = source_files(root)
    outdir.mkdir(parents=True, exist_ok=True)
    if require_python:
        dist = f"{metadata.distribution_basename}-{metadata.version}.dist-info"
        wheel = {name: body for name, body in source.items() if name.startswith("src/")}
        wheel.update({
            f"{dist}/METADATA": metadata_bytes(source),
            f"{dist}/licenses/LICENSE": source["LICENSE"],
            f"{dist}/WHEEL": b"Wheel-Version: 1.0\nGenerator: synthetic\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            f"{dist}/entry_points.txt": entrypoint_bytes(source),
            f"{dist}/top_level.txt": b"src\n",
        })
        record = f"{dist}/RECORD"
        wheel[record] = record_bytes(wheel, record)
        zip_files(outdir / metadata.wheel_filename, wheel)

        egg = f"{metadata.distribution_basename}.egg-info"
        project = tomllib.loads(source["pyproject.toml"].decode())["project"]
        req = "\n".join(project["dependencies"]) + "\n"
        for extra, requirements in sorted(project["optional-dependencies"].items()):
            req += f"\n[{extra}]\n" + "\n".join(requirements) + "\n"
        sdist = dict(source)
        sdist.update({
            "PKG-INFO": metadata_bytes(source),
            "setup.cfg": b"[egg_info]\ntag_build = \ntag_date = 0\n",
            f"{egg}/PKG-INFO": metadata_bytes(source),
            f"{egg}/entry_points.txt": entrypoint_bytes(source),
            f"{egg}/top_level.txt": b"src\n",
            f"{egg}/requires.txt": req.encode(),
            f"{egg}/dependency_links.txt": b"\n",
        })
        sources = f"{egg}/SOURCES.txt"
        sdist[sources] = "\n".join(sorted(
            (set(sdist) - {"PKG-INFO", "setup.cfg"}) | {sources}
        )).encode()
        tar_files(outdir / metadata.sdist_filename, sdist,
                  f"{metadata.distribution_basename}-{metadata.version}")
    for skill_name, filename in zip(SKILL_NAMES, (metadata.skill_filename, metadata.assist_skill_filename), strict=True):
        prefix = f".agents/skills/{skill_name}/"
        zip_files(outdir / filename, {
            f"{skill_name}/{name.removeprefix(prefix)}": contents
            for name, contents in source.items() if name.startswith(prefix)
        })

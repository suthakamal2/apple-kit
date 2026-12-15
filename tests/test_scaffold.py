"""``apple init``: naming rules, template rendering and the generated project files."""

from __future__ import annotations

import json
import re

import pytest

from apple_kit import cli, project, scaffold
from apple_kit import receipt as receipt_mod


def generated(tmp_path, name="demo-app", platforms=("ios", "watchos")):
    """Scaffold ``name`` under a throwaway apps dir and return the app folder."""
    scaffold.generate(name, list(platforms), tmp_path / "apps", force=False)
    return tmp_path / "apps" / scaffold.slugify(name)


@pytest.mark.parametrize("name,slug,module", [
    ("demo", "demo", "Demo"),
    ("demo-app", "demo-app", "DemoApp"),
    ("  Demo  App  ", "demo-app", "DemoApp"),
    ("demo_2", "demo-2", "Demo2"),
    ("v2-app", "v2-app", "V2App"),
    ("Kit.Vision", "kit-vision", "KitVision"),
    ("!!!", "app", "App"),
    ("", "app", "App"),
])
def test_slug_and_module_names(name, slug, module):
    """Kebab-case folders and PascalCase Swift modules, with documented fallbacks."""
    assert scaffold.slugify(name) == slug
    assert scaffold.module_name(name) == module


def test_generated_tree_has_expected_files(tmp_path):
    """The Core package, its tests, gitignore, README and starter apple.toml all land."""
    app = generated(tmp_path)
    core = app / "Core"
    for path in (
        core / "Package.swift",
        core / "Sources" / "DemoAppCore" / "DemoAppCore.swift",
        core / "Tests" / "DemoAppCoreTests" / "DemoAppCoreTests.swift",
        core / ".gitignore",
        app / "README.md",
        app / "apple.toml",
    ):
        assert path.is_file(), path
    assert (core / ".gitignore").read_text().splitlines() == [".build/", ".swiftpm/", "Package.resolved"]


def test_generated_content_is_rendered(tmp_path):
    """Placeholders are substituted with the module and platform literals; no marker survives."""
    app = generated(tmp_path)
    package = (app / "Core" / "Package.swift").read_text()
    assert 'name: "DemoAppCore"' in package
    assert ".iOS(.v16)" in package and ".watchOS(.v9)" in package
    assert ".macOS(.v13)" not in package
    assert "import Foundation" in (app / "Core" / "Sources" / "DemoAppCore" / "DemoAppCore.swift").read_text()
    for path in app.rglob("*"):
        if path.is_file():
            text = path.read_text()
            for marker in ("__SLUG__", "__MODULE__", "__PLATFORMS__"):
                assert marker not in text, f"{marker} left in {path}"


def test_templates_only_use_known_placeholders():
    """Every ``__TOKEN__`` in the bundled templates is one this module substitutes."""
    known = {"__SLUG__", "__MODULE__", "__PLATFORMS__"}
    tokens = set()
    for path in scaffold.TEMPLATES.rglob("*.tmpl"):
        tokens |= set(re.findall(r"__[A-Z_]+__", path.read_text(encoding="utf-8")))
    assert tokens == known


def test_generated_project_file_loads(tmp_path):
    """The starter apple.toml is schema-valid and registers the app at its Core package."""
    app = generated(tmp_path, name="demo")
    loaded = project.load_project(app / "apple.toml")
    found = project.app(loaded, "demo")
    assert found.bundle == "com.example.demo"
    assert found.dir == "Core"
    assert found.scheme == "Demo"
    assert (loaded.root / found.dir).is_dir()


def test_existing_package_needs_force(tmp_path):
    """A second run without --force is refused; --force rewrites the package files."""
    app = generated(tmp_path)
    with pytest.raises(FileExistsError, match="already exists"):
        scaffold.generate("demo-app", ["ios"], tmp_path / "apps", force=False)
    (app / "Core" / "Package.swift").write_text("stale")
    scaffold.generate("demo-app", ["ios"], tmp_path / "apps", force=True)
    assert "swift-tools-version" in (app / "Core" / "Package.swift").read_text()


def test_force_never_overwrites_the_project_file(tmp_path):
    """The starter apple.toml is written only when absent, so local edits survive --force."""
    app = generated(tmp_path)
    local = app / "apple.toml"
    local.write_text("# hand-edited\n")
    scaffold.generate("demo-app", ["ios"], tmp_path / "apps", force=True)
    assert local.read_text() == "# hand-edited\n"


@pytest.mark.parametrize("platform", ["android", "ios,amiga"])
def test_invalid_platform_rejected(tmp_path, platform):
    """Only the mapped Apple platforms are accepted."""
    platforms = [p.strip().lower() for p in platform.split(",") if p.strip()]
    with pytest.raises(ValueError, match="unknown platform"):
        scaffold.generate("demo", platforms, tmp_path / "apps", force=False)


def test_blank_platforms_means_no_platform_list(tmp_path):
    """A blank --platforms leaves an empty SwiftPM platform list rather than inventing one."""
    pkg = scaffold.generate("demo", [], tmp_path / "apps", force=False)
    assert "platforms: []" in (pkg / "Package.swift").read_text()


def test_invalid_name_rejected(tmp_path):
    """A blank or purely punctuated name fails before anything is written."""
    with pytest.raises(ValueError, match="non-empty string"):
        scaffold.generate("   ", ["ios"], tmp_path / "apps", force=False)
    with pytest.raises(ValueError, match="invalid name"):
        scaffold.generate("!!!", ["ios"], tmp_path / "apps", force=False)
    assert not (tmp_path / "apps").exists()


def test_cli_init_core(tmp_path, monkeypatch, capsys):
    """``apple --json init core`` returns exit 0 and writes the tree."""
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path / "evidence")
    apps = tmp_path / "apps"
    assert cli.main(["--json", "init", "core", "demo", "--apps-dir", str(apps)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["command"] == "init core"
    assert (apps / "demo" / "Core" / "Package.swift").is_file()
    assert (apps / "demo" / "apple.toml").is_file()


def test_cli_init_core_existing_dir_fails(tmp_path, monkeypatch, capsys):
    """A second CLI run without --force fails the scaffold stage with the --force hint."""
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path / "evidence")
    apps = tmp_path / "apps"
    assert cli.main(["--json", "init", "core", "demo", "--apps-dir", str(apps)]) == 0
    capsys.readouterr()
    assert cli.main(["--json", "init", "core", "demo", "--apps-dir", str(apps)]) == 1
    payload = json.loads(capsys.readouterr().out)
    stage = payload["stages"][0]
    assert stage["status"] == "failed" and "--force" in stage["detail"]


def test_cli_invalid_platform_fails(tmp_path, monkeypatch, capsys):
    """An unknown --platforms entry fails the scaffold stage with the platform message."""
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path / "evidence")
    apps = tmp_path / "apps"
    assert cli.main(["--json", "init", "core", "demo", "--platforms", "ios,android",
                     "--apps-dir", str(apps)]) == 1
    payload = json.loads(capsys.readouterr().out)
    stage = payload["stages"][0]
    assert stage["status"] == "failed" and "unknown platform 'android'" in stage["detail"]
    assert not (apps / "demo").exists()


def test_cli_list_templates(tmp_path, monkeypatch, capsys):
    """``apple init list-templates`` names the bundled template sets."""
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path / "evidence")
    assert cli.main(["--json", "init", "list-templates"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["stages"][0]["data"]["templates"] == ["core-shell"]


# --------------------------------------------------------------------------- #
# INTENDED-CHANGE: `apple init <name> ...` is shorthand for `init core <name> ...`
# --------------------------------------------------------------------------- #
def _scaffold_tree(tmp_path, monkeypatch, capsys, argv):
    """Run an `apple init ...` invocation and return (code, receipt, apps dir)."""
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path / "evidence")
    apps = tmp_path / "apps"
    code = cli.main(argv + ["--apps-dir", str(apps)])
    payload = json.loads(capsys.readouterr().out)
    return code, payload, apps


def test_expand_shorthand_unit():
    """Verbs, flag-first argv and empty argv pass through unchanged; a name gains `core`."""
    assert scaffold.expand_shorthand(["list-templates"]) == ["list-templates"]
    assert scaffold.expand_shorthand(["core", "x"]) == ["core", "x"]
    assert scaffold.expand_shorthand(["--help"]) == ["--help"]
    assert scaffold.expand_shorthand([]) == []
    assert scaffold.expand_shorthand(["wrist", "--platforms", "ios"]) == \
        ["core", "wrist", "--platforms", "ios"]


def test_init_shorthand_matches_explicit_core(tmp_path, monkeypatch, capsys):
    """`apple init hello-wrist ...` scaffolds exactly what `init core hello-wrist ...` does."""
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path / "evidence")
    long_apps = tmp_path / "long" / "apps"
    short_apps = tmp_path / "short" / "apps"
    long_code = cli.main(["--json", "init", "core", "hello-wrist", "--platforms", "ios,watchos",
                          "--apps-dir", str(long_apps)])
    assert long_code == 0
    json.loads(capsys.readouterr().out)
    short_code = cli.main(["--json", "init", "hello-wrist", "--platforms", "ios,watchos",
                           "--apps-dir", str(short_apps)])
    assert short_code == 0
    json.loads(capsys.readouterr().out)
    rels = ("Core/Package.swift",
            "Core/Sources/HelloWristCore/HelloWristCore.swift",
            "Core/Tests/HelloWristCoreTests/HelloWristCoreTests.swift",
            "Core/.gitignore", "README.md", "apple.toml")
    for rel in rels:
        assert (short_apps / "hello-wrist" / rel).is_file(), rel
    long_app = long_apps / "hello-wrist"
    short_app = short_apps / "hello-wrist"
    long_files = sorted(str(p.relative_to(long_app)) for p in long_app.rglob("*") if p.is_file())
    short_files = sorted(str(p.relative_to(short_app)) for p in short_app.rglob("*") if p.is_file())
    assert short_files == long_files
    for rel in ("Core/Package.swift", "apple.toml"):
        assert (short_app / rel).read_text() == (long_app / rel).read_text()


def test_init_shorthand_flags_pass_through(tmp_path, monkeypatch, capsys):
    """Shorthand name first with trailing flags still reaches the core scaffold."""
    _, payload, apps = _scaffold_tree(
        tmp_path, monkeypatch, capsys,
        ["--json", "init", "demo", "--platforms", "ios,watchos"],
    )
    assert payload["ok"] is True
    assert payload["stages"][0]["data"]["platforms"] == ["ios", "watchos"]
    assert (apps / "demo" / "Core" / "Package.swift").is_file()

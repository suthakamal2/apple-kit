from __future__ import annotations

import subprocess
import sys

import pytest

from apple_kit import sim, toolchain as tc
from apple_kit.receipt import BlockedError


def test_cli_group_registration():
    import argparse

    parser = argparse.ArgumentParser(prog="apple")
    sub = parser.add_subparsers(dest="group", required=True)
    tc.register(sub)
    sim.register(sub)
    assert parser.parse_args(["toolchain", "typecheck"]).verb == "typecheck"
    assert parser.parse_args(["sim", "boot"]).verb == "boot"


def test_imports_are_isolation_and_filesystem_safe():
    for module in ("apple_kit.toolchain", "apple_kit.sim"):
        r = subprocess.run(
            [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, 'src'); " + f"import {module}"],
            capture_output=True, text=True,
        )
        assert r.returncode == 0, r.stderr


DEMO_TOML = """\
schema = 1
[team]
id = "ABCDE12345"
[apps.demo]
bundle = "com.example.demo"
dir = "apps/demo"
project = "Demo.xcodeproj"
scheme = "Demo"
platforms = ["iOS", "watchOS"]
watch_app = { scheme = "DemoWatch", product = "DemoWatch.app", bundle = "com.example.demo.watchkitapp" }
"""


def test_app_cfg_reads_apple_toml(tmp_path, monkeypatch):
    (tmp_path / "apple.toml").write_text(DEMO_TOML, encoding="utf-8")
    (tmp_path / "apps/demo").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    cfg = tc._app_cfg("demo")
    assert cfg["slug"] == "demo"
    assert cfg["bundle"] == "com.example.demo"
    assert cfg["scheme"] == "Demo"
    assert cfg["process"] == "Demo"
    assert cfg["platforms"] == ["iOS", "watchOS"]
    assert cfg["watch"] == []
    assert cfg["watch_app"] == {
        "scheme": "DemoWatch", "product": "DemoWatch.app", "bundle": "com.example.demo.watchkitapp",
    }
    assert cfg["app_dir"] == str((tmp_path / "apps/demo").absolute())
    assert tc._repo_root() == tmp_path


def test_app_cfg_dashless_alias_and_unknown_slug(tmp_path, monkeypatch):
    (tmp_path / "apple.toml").write_text(DEMO_TOML, encoding="utf-8")
    (tmp_path / "apps/demo").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "apps/my-app").mkdir(parents=True)
    with (tmp_path / "apple.toml").open("a", encoding="utf-8") as fh:
        fh.write('\n[apps.myapp]\nbundle = "com.example.myapp"\ndir = "apps/my-app"\n'
                 'project = "MyApp.xcodeproj"\nscheme = "MyApp"\n')
    # project.app also accepts the dashless form: my-app -> myapp.
    assert tc._app_cfg("my-app")["slug"] == "myapp"
    assert tc._app_cfg("myapp")["slug"] == "myapp"
    with pytest.raises(BlockedError, match="unknown app"):
        tc._app_cfg("no-such-app")


def test_sim_project_app_lookup(tmp_path, monkeypatch):
    (tmp_path / "apple.toml").write_text(DEMO_TOML, encoding="utf-8")
    (tmp_path / "apps/demo").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    slug, table, cwd = sim._project_app("demo")
    assert slug == "demo"
    assert table["scheme"] == "Demo"
    assert table["bundle_id_setting"] == "PRODUCT_BUNDLE_IDENTIFIER"
    assert cwd == tmp_path / "apps/demo"
    with pytest.raises(BlockedError, match="unknown app"):
        sim._project_app("nope")

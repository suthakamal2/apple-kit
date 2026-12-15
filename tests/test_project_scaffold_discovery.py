"""Project discovery from an `apple init` scaffold root."""

from apple_kit import project


def test_single_scaffolded_app_is_found_from_root(tmp_path, monkeypatch):
    monkeypatch.delenv(project.PROJECT_ENV, raising=False)
    app = tmp_path / "apps" / "hello"
    app.mkdir(parents=True)
    (app / project.PROJECT_FILE).write_text("schema = 1\n")
    assert project.find_project_file(tmp_path) == app / project.PROJECT_FILE


def test_two_scaffolded_apps_are_ambiguous(tmp_path, monkeypatch):
    monkeypatch.delenv(project.PROJECT_ENV, raising=False)
    for name in ("a", "b"):
        (tmp_path / "apps" / name).mkdir(parents=True)
        (tmp_path / "apps" / name / project.PROJECT_FILE).write_text("schema = 1\n")
    assert project.find_project_file(tmp_path) is None


def test_load_project_names_the_ambiguous_apps(tmp_path, monkeypatch):
    import pytest

    monkeypatch.delenv(project.PROJECT_ENV, raising=False)
    for name in ("a", "b"):
        (tmp_path / "apps" / name).mkdir(parents=True)
        (tmp_path / "apps" / name / project.PROJECT_FILE).write_text("schema = 1\n")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(project.ProjectError, match=r"several apple\.toml.*apps/a/apple\.toml, apps/b/apple\.toml"):
        project.load_project()

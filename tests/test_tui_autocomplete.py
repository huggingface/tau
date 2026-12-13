import os
from pathlib import Path

import pytest
from rich.console import Console

from tau_coding.commands import create_default_command_registry
from tau_coding.prompt_templates import PromptTemplate
from tau_coding.skills import Skill
from tau_coding.tui.autocomplete import (
    CompletionItem,
    CompletionKind,
    CompletionOption,
    CompletionState,
    FileReferenceEntry,
    active_workspace_file_reference,
    build_completion_state,
    iter_file_reference_entries,
    preserve_completion_selection,
    scan_file_reference_entries,
)
from tau_coding.tui.widgets import render_completion_suggestions


def test_command_completion_for_slash_lists_every_registered_command() -> None:
    registry = create_default_command_registry()
    state = build_completion_state(
        "/",
        command_registry=registry,
        skills=(),
        prompt_templates=(),
    )

    assert [item.display for item in state.items] == [
        f"/{command.name}" if command.name != "skill" else "/skill:"
        for command in registry.list_commands()
    ]


def test_slash_completion_groups_commands_and_custom_prompts() -> None:
    state = build_completion_state(
        "/",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(
            PromptTemplate(
                name="example",
                path=Path("example.md"),
                content="Example prompt.",
                description="Run example.",
            ),
        ),
    )

    assert state.items[0].category == "Commands"
    assert state.items[-1].display == "/example"
    assert state.items[-1].category == "Custom prompts"
    console = Console(width=100, record=True)
    console.print(render_completion_suggestions(state))
    rendered = console.export_text()
    assert "Commands" in rendered
    assert "Custom prompts" in rendered
    assert rendered.index("Commands") < rendered.index("/compact")
    assert rendered.index("Custom prompts") < rendered.index("/example")


def test_completion_rendering_aligns_wrapped_descriptions() -> None:
    state = build_completion_state(
        "/skill:r",
        command_registry=create_default_command_registry(),
        skills=(
            Skill(
                name="review",
                path=Path("review.md"),
                content="Review code",
                description="Review code with a long description that wraps onto another line.",
            ),
        ),
        prompt_templates=(),
    )

    console = Console(width=48, record=True)
    console.print(render_completion_suggestions(state))
    rendered = console.export_text()

    assert "› /skill:review" in rendered
    assert "                 another line." in rendered
    assert not any(line.startswith("another line.") for line in rendered.splitlines())


def test_command_completion_suggests_registered_commands() -> None:
    state = build_completion_state(
        "/se",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
    )

    assert [item.display for item in state.items] == ["/session", "/skills"]
    assert state.selected is not None
    assert state.selected.apply("/se") == "/session"


def test_command_completion_matches_search_terms_with_canonical_replacement() -> None:
    clear_state = build_completion_state(
        "/cl",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
    )
    sessions_state = build_completion_state(
        "/sess",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
    )

    assert [item.display for item in clear_state.items] == ["/new"]
    assert clear_state.selected is not None
    assert clear_state.selected.apply("/cl") == "/new"
    assert [item.display for item in sessions_state.items] == ["/session"]
    assert sessions_state.selected is not None
    assert sessions_state.selected.apply("/sess") == "/session"


def test_command_completion_prioritizes_direct_matches_over_search_terms() -> None:
    state = build_completion_state(
        "/res",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
    )

    assert [item.display for item in state.items[:2]] == ["/resume", "/new"]
    assert state.selected is not None
    assert state.selected.apply("/res") == "/resume"


def test_skill_command_is_available_for_command_completion() -> None:
    state = build_completion_state(
        "/ski",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
    )

    assert [item.display for item in state.items] == ["/skill:", "/skills"]
    assert state.selected is not None
    assert state.selected.apply("/ski") == "/skill:"


def test_skill_name_completion_preserves_request_text_for_incomplete_name() -> None:
    state = build_completion_state(
        "/skill:r fix tests",
        command_registry=create_default_command_registry(),
        skills=(
            Skill(
                name="review",
                path=Path("review.md"),
                content="Review code",
                description="Review code",
            ),
        ),
        prompt_templates=(),
    )

    assert [item.display for item in state.items] == ["/skill:review"]
    assert state.selected is not None
    assert state.selected.apply("/skill:r fix tests") == "/skill:review fix tests"


def test_skill_name_completion_hides_after_completed_skill_command_space() -> None:
    trailing_space_state = build_completion_state(
        "/skill:review ",
        command_registry=create_default_command_registry(),
        skills=(
            Skill(
                name="review",
                path=Path("review.md"),
                content="Review code",
                description="Review code",
            ),
        ),
        prompt_templates=(),
    )
    request_state = build_completion_state(
        "/skill:review fix tests",
        command_registry=create_default_command_registry(),
        skills=(
            Skill(
                name="review",
                path=Path("review.md"),
                content="Review code",
                description="Review code",
            ),
        ),
        prompt_templates=(),
    )

    assert trailing_space_state.items == ()
    assert request_state.items == ()


def test_file_reference_completion_works_in_skill_command_arguments(tmp_path: Path) -> None:
    # Regression test for issue #316: @ file references stopped working in the
    # argument text of a /skill invocation.
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")

    state = build_completion_state(
        "/skill:review fix @app",
        command_registry=create_default_command_registry(),
        skills=(
            Skill(
                name="review",
                path=Path("review.md"),
                content="Review code",
                description="Review code",
            ),
        ),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in state.items] == ["@src/app.py"]
    assert state.selected is not None
    assert state.selected.apply("/skill:review fix @app") == "/skill:review fix @src/app.py"


def test_custom_prompt_completion_hides_after_completed_prompt_command_space() -> None:
    trailing_space_state = build_completion_state(
        "/example ",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(
            PromptTemplate(
                name="example",
                path=Path("example.md"),
                content="Example prompt.",
                description="Run example.",
            ),
        ),
    )
    request_state = build_completion_state(
        "/example fix tests",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(
            PromptTemplate(
                name="example",
                path=Path("example.md"),
                content="Example prompt.",
                description="Run example.",
            ),
        ),
    )

    assert trailing_space_state.items == ()
    assert request_state.items == ()


def test_builtin_command_completion_hides_after_completed_command_space() -> None:
    trailing_space_state = build_completion_state(
        "/compact ",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
    )
    request_state = build_completion_state(
        "/compact summarize old context",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
    )

    assert trailing_space_state.items == ()
    assert request_state.items == ()


def test_builtin_command_argument_completion_wins_over_completed_command_hide() -> None:
    state = build_completion_state(
        "/model fak",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        model_names=("fake-model",),
    )

    assert [item.display for item in state.items] == ["fake-model"]


def test_builtin_command_argument_completion_wins_over_custom_prompt_name() -> None:
    state = build_completion_state(
        "/model fak",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(
            PromptTemplate(
                name="model",
                path=Path("model.md"),
                content="Choose a model.",
            ),
        ),
        model_names=("fake-model",),
    )

    assert [item.display for item in state.items] == ["fake-model"]


def test_custom_prompt_completion_reappears_when_deleting_back_to_command_token() -> None:
    state = build_completion_state(
        "/exa",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(
            PromptTemplate(
                name="example",
                path=Path("example.md"),
                content="Example prompt.",
                description="Run example.",
            ),
        ),
    )

    assert [item.display for item in state.items] == ["/example"]


def test_completion_selection_wraps() -> None:
    state = build_completion_state(
        "/s",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
    )

    assert len(state.items) > 1
    assert state.select_previous().selected_index == len(state.items) - 1
    assert state.select_next().selected_index == 1


def test_model_argument_completion_preserves_existing_text() -> None:
    state = build_completion_state(
        "/model fak continue",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        model_names=("fake-model", "other-model"),
    )

    assert [item.display for item in state.items] == ["fake-model"]
    assert state.selected is not None
    assert state.selected.apply("/model fak continue") == "/model fake-model continue"


def test_provider_argument_completion_is_not_available() -> None:
    state = build_completion_state(
        "/provider lo",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        provider_names=("openai", "local"),
    )

    assert state.items == ()


def test_login_argument_completion_uses_available_providers() -> None:
    state = build_completion_state(
        "/login op",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        provider_names=("openai", "openrouter", "anthropic"),
    )

    assert [item.display for item in state.items] == ["openai", "openrouter"]


def test_login_argument_completion_includes_anthropic_auth_aliases() -> None:
    state = build_completion_state(
        "/login anthropic-",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        provider_names=("anthropic", "anthropic-api", "anthropic-subscription"),
    )

    assert [item.display for item in state.items] == [
        "anthropic-api",
        "anthropic-subscription",
    ]


def test_logout_argument_completion_uses_available_providers() -> None:
    state = build_completion_state(
        "/logout op",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        provider_names=("openai", "openrouter", "anthropic"),
    )

    assert [item.display for item in state.items] == ["openai", "openrouter"]


def test_unregistered_thinking_command_has_no_argument_completions() -> None:
    state = build_completion_state(
        "/thinking h",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        thinking_levels=("off", "minimal", "low", "medium", "high", "xhigh"),
    )

    assert state.items == ()


def test_theme_argument_completion_uses_theme_names() -> None:
    state = build_completion_state(
        "/theme tau-",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        theme_names=("tau-dark", "tau-light", "high-contrast"),
    )

    assert [item.display for item in state.items] == ["tau-dark", "tau-light"]
    assert state.selected is not None
    assert state.selected.apply("/theme tau-") == "/theme tau-dark"


def test_resume_argument_completion_uses_session_ids() -> None:
    state = build_completion_state(
        "/resume sess",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        session_ids=("session-1", "other"),
    )

    assert [item.display for item in state.items] == ["session-1"]
    assert state.selected is not None
    assert state.selected.apply("/resume sess") == "/resume session-1"


def test_resume_argument_completion_uses_session_options_with_descriptions() -> None:
    state = build_completion_state(
        "/resume sess",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        session_options=(
            CompletionOption(value="session-2", description="Newer - qwen - /repo"),
            CompletionOption(value="session-1", description="Older - gpt - /repo"),
        ),
    )

    assert [item.display for item in state.items] == ["session-2", "session-1"]
    assert [item.description for item in state.items] == [
        "Newer - qwen - /repo",
        "Older - gpt - /repo",
    ]


def test_file_reference_completion_matches_workspace_files(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Project\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / ".hidden").write_text("secret\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "ignored.js").write_text("", encoding="utf-8")

    state = build_completion_state(
        "please read @app",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in state.items] == ["@src/app.py"]
    assert state.selected is not None
    assert state.selected.apply("please read @app") == "please read @src/app.py"


def test_file_reference_completion_includes_dotfiles_and_dot_directories(
    tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text("TOKEN=value\n", encoding="utf-8")
    (tmp_path / ".agents").mkdir()
    (tmp_path / ".agents" / "rules.md").write_text("# Rules\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()

    state = build_completion_state(
        "please read @.",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert {item.display for item in state.items} == {
        "@.agents/",
        "@.agents/rules.md",
        "@.env",
    }


def test_file_reference_completion_reaches_outside_workspace_with_parent_path(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    sibling = tmp_path / "shared"
    sibling.mkdir()
    (sibling / "notes.md").write_text("shared notes\n", encoding="utf-8")

    parent_state = build_completion_state(
        "read @..",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=project,
    )
    sibling_state = build_completion_state(
        "read @../sha",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=project,
    )
    file_state = build_completion_state(
        "read @../shared/no",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=project,
    )

    assert [item.display for item in parent_state.items] == ["@../"]
    assert [item.display for item in sibling_state.items] == ["@../shared/"]
    assert [item.display for item in file_state.items] == ["@../shared/notes.md"]
    assert file_state.selected is not None
    assert file_state.selected.apply("read @../shared/no") == "read @../shared/notes.md"


def test_external_file_reference_completion_skips_generated_directories(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "notes.md").write_text("notes\n", encoding="utf-8")

    state = build_completion_state(
        "read @../no",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=project,
    )

    assert [item.display for item in state.items] == ["@../notes.md"]


def test_file_reference_entries_use_relative_scandir_paths(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("hello", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("pass", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "ignored.js").write_text("", encoding="utf-8")

    entries = iter_file_reference_entries(tmp_path)

    assert [(entry.relative, entry.is_dir) for entry in entries] == [
        ("README.md", False),
        ("src", True),
        ("src/app.py", False),
    ]


def test_file_reference_entries_handle_symlink_loops(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    try:
        (tmp_path / "src" / "loop").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable on this platform")

    entries = iter_file_reference_entries(tmp_path)
    relatives = [entry.relative for entry in entries]

    assert relatives.count("src/loop") == 1
    assert all(not relative.startswith("src/loop/") for relative in relatives)


def test_file_reference_completion_uses_cached_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_walk(cwd: Path) -> tuple[FileReferenceEntry, ...]:
        raise AssertionError("cached completions should not walk the filesystem")

    monkeypatch.setattr("tau_coding.tui.autocomplete.iter_file_reference_entries", fail_walk)

    state = build_completion_state(
        "read @app",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
        file_entries=(FileReferenceEntry("src/app.py", "src/app.py", False),),
    )

    assert [item.display for item in state.items] == ["@src/app.py"]


def test_file_reference_completion_resolves_a_lazy_entry_source(tmp_path: Path) -> None:
    calls = 0

    def source() -> tuple[FileReferenceEntry, ...]:
        nonlocal calls
        calls += 1
        return (FileReferenceEntry("src/app.py", "src/app.py", False),)

    state = build_completion_state(
        "read @app",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
        file_entries=source,
    )

    assert calls == 1
    assert [item.display for item in state.items] == ["@src/app.py"]


def test_unrelated_prompts_do_not_resolve_file_entries(tmp_path: Path) -> None:
    def fail_source() -> tuple[FileReferenceEntry, ...]:
        raise AssertionError("unrelated prompt triggered a workspace scan")

    for text in (
        "hello",
        "!cat README",
        "/model fak",
        "read @../shared/no",
        "read @~/Doc",
    ):
        build_completion_state(
            text,
            command_registry=create_default_command_registry(),
            skills=(),
            prompt_templates=(),
            cwd=tmp_path,
            file_entries=fail_source,
        )


def test_file_reference_completion_expands_home_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    (home / "Documents" / "notes.md").write_text("", encoding="utf-8")
    (home / "Downloads").mkdir()
    (home / ".ssh").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    root_state = build_completion_state(
        "read @~",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )
    directory_state = build_completion_state(
        "read @~/Doc",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )
    file_state = build_completion_state(
        "read @~/Documents/no",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in root_state.items] == ["@~/"]
    assert [item.display for item in directory_state.items] == ["@~/Documents/"]
    assert [item.display for item in file_state.items] == ["@~/Documents/notes.md"]


def test_file_reference_completion_escapes_workspace_spaces(tmp_path: Path) -> None:
    (tmp_path / "src dir").mkdir()
    (tmp_path / "src dir" / "my file.py").write_text("", encoding="utf-8")

    state = build_completion_state(
        "read @src",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert state.items[0].display == r"@src\ dir/"
    applied = state.items[0].apply("read @src")
    assert applied == r"read @src\ dir/"

    child_state = build_completion_state(
        applied,
        cursor=state.items[0].cursor_after_apply(),
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in child_state.items] == [r"@src\ dir/my\ file.py"]


def test_home_completion_escapes_spaces_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    spaced = home / "Application Support"
    spaced.mkdir(parents=True)
    (spaced / "settings.json").write_text("", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    state = build_completion_state(
        "read @~/Application",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in state.items] == [r"@~/Application\ Support/"]
    applied = state.items[0].apply("read @~/Application")
    assert applied == r"read @~/Application\ Support/"

    child_state = build_completion_state(
        applied,
        cursor=state.items[0].cursor_after_apply(),
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in child_state.items] == [
        r"@~/Application\ Support/settings.json"
    ]


def test_home_completion_normalizes_parent_and_duplicate_slashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home.parent / "sibling").mkdir()
    (home / "usr" / "bin").mkdir(parents=True)
    (home / "usr" / "bin" / "py.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    parent_state = build_completion_state(
        "read @~/..",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )
    sibling_state = build_completion_state(
        "read @~/../sib",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )
    duplicate_slash_state = build_completion_state(
        "read @~//usr/bin/py",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in parent_state.items] == ["@~/../"]
    assert [item.display for item in sibling_state.items] == ["@~/../sibling/"]
    assert [item.display for item in duplicate_slash_state.items] == ["@~/usr/bin/py.py"]


def test_scan_reports_incomplete_when_subdirectory_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("", encoding="utf-8")
    real_scandir = os.scandir

    def fail_nested(path: str | os.PathLike[str]):
        if Path(path) == tmp_path / "src":
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr("tau_coding.tui.autocomplete.os.scandir", fail_nested)

    entries, complete = scan_file_reference_entries(tmp_path)
    relatives = [entry.relative for entry in entries]

    assert complete is False
    assert "src" in relatives
    assert "src/app.py" not in relatives


def test_scan_reports_incomplete_for_missing_root(tmp_path: Path) -> None:
    entries, complete = scan_file_reference_entries(tmp_path / "missing")

    assert entries == ()
    assert complete is False


def test_file_reference_entries_preserve_symlink_aliases(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("", encoding="utf-8")
    try:
        (tmp_path / "alias").symlink_to(tmp_path / "src", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable on this platform")

    relatives = {entry.relative for entry in iter_file_reference_entries(tmp_path)}

    assert {"src/app.py", "alias/app.py"} <= relatives


def test_file_reference_entries_propagate_root_scan_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_scandir = os.scandir

    def fail_root(path: str | os.PathLike[str]):
        if Path(path) == tmp_path:
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr("tau_coding.tui.autocomplete.os.scandir", fail_root)

    with pytest.raises(PermissionError):
        iter_file_reference_entries(tmp_path)


def test_active_workspace_file_reference_detection() -> None:
    assert active_workspace_file_reference("read @app", len("read @app"))
    assert not active_workspace_file_reference("!cat @app", len("!cat @app"))
    assert not active_workspace_file_reference("read @../shared/no", len("read @../shared/no"))
    assert not active_workspace_file_reference("read @~/Doc", len("read @~/Doc"))
    assert not active_workspace_file_reference(
        r"read @~/Application\ Support/", len(r"read @~/Application\ Support/")
    )
    assert not active_workspace_file_reference("hello", len("hello"))


def test_preserve_completion_selection_keeps_matching_item() -> None:
    first = CompletionItem("@app1.py", "@app1.py", 0, 3, CompletionKind.FILE_REFERENCE)
    second = CompletionItem("@app2.py", "@app2.py", 0, 3, CompletionKind.FILE_REFERENCE)
    previous = CompletionState(items=(first, second), selected_index=1)

    preserved = preserve_completion_selection(previous, CompletionState(items=(second, first)))

    assert preserved.selected == second


def test_preserve_completion_selection_falls_back_when_item_is_missing() -> None:
    previous = CompletionState(
        items=(CompletionItem("@app2.py", "@app2.py", 0, 3, CompletionKind.FILE_REFERENCE),),
        selected_index=0,
    )
    current = CompletionState(
        items=(CompletionItem("@app1.py", "@app1.py", 0, 3, CompletionKind.FILE_REFERENCE),)
    )

    assert preserve_completion_selection(previous, current) is current


def test_file_reference_completion_works_in_custom_prompt_arguments(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    text = "/review inspect @app"

    state = build_completion_state(
        text,
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(
            PromptTemplate(
                name="review",
                path=Path("review.md"),
                content="Review:\n{{ arguments }}",
            ),
        ),
        cwd=tmp_path,
    )

    assert [item.display for item in state.items] == ["@src/app.py"]
    assert state.selected is not None
    assert state.selected.apply(text) == "/review inspect @src/app.py"


def test_file_reference_completion_works_in_multiline_custom_prompt_arguments(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    text = "/review inspect\n@app"

    state = build_completion_state(
        text,
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(
            PromptTemplate(
                name="review",
                path=Path("review.md"),
                content="Review:\n{{ arguments }}",
            ),
        ),
        cwd=tmp_path,
    )

    assert [item.display for item in state.items] == ["@src/app.py"]
    assert state.selected is not None
    assert state.selected.apply(text) == "/review inspect\n@src/app.py"


def test_file_reference_completion_uses_cursor_position_mid_text(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    text = "look at @app and fix it"
    cursor = len("look at @app")

    state = build_completion_state(
        text,
        cursor=cursor,
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in state.items] == ["@src/app.py"]
    assert state.selected is not None
    assert state.selected.apply(text) == "look at @src/app.py and fix it"
    assert state.selected.cursor_after_apply() == len("look at @src/app.py")


def test_file_reference_completion_replaces_full_token_for_mid_token_cursor(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    text = "@srcapp.py fix"
    cursor = len("@src")

    state = build_completion_state(
        text,
        cursor=cursor,
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in state.items] == ["@src/", "@src/app.py"]
    assert state.items[1].apply(text) == "@src/app.py fix"


def test_file_reference_completion_skips_identical_replacement(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    text = "read @src/app.py now"

    state = build_completion_state(
        text,
        cursor=len("read @src/app.py"),
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert state.items == ()


def test_file_reference_completion_uses_cursor_position_in_skill_arguments(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    text = "/skill:review fix @ap please"
    cursor = len("/skill:review fix @ap")

    state = build_completion_state(
        text,
        cursor=cursor,
        command_registry=create_default_command_registry(),
        skills=(Skill(name="review", path=Path("review.md"), content="Review code"),),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in state.items] == ["@src/app.py"]
    assert state.selected is not None
    assert state.selected.apply(text) == "/skill:review fix @src/app.py please"


def test_shell_path_completion_replaces_full_token_for_mid_token_cursor(
    tmp_path: Path,
) -> None:
    (tmp_path / "README.md").write_text("# Project\n", encoding="utf-8")
    text = "!cat READx file"

    state = build_completion_state(
        text,
        cursor=len("!cat READ"),
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in state.items] == ["README.md"]
    assert state.items[0].apply(text) == "!cat README.md file"


def test_shell_path_completion_stays_off_before_command_prefix(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Project\n", encoding="utf-8")

    state = build_completion_state(
        "!cat READ",
        cursor=0,
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert state.items == ()


def test_file_reference_completion_stays_off_for_slash_commands(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Project\n", encoding="utf-8")

    state = build_completion_state(
        "/help @read",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert state.items == ()


def test_shell_path_completion_includes_dotfiles_and_dot_directories(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("TOKEN=value\n", encoding="utf-8")
    (tmp_path / ".agents").mkdir()
    (tmp_path / ".agents" / "rules.md").write_text("# Rules\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()

    root_state = build_completion_state(
        "!cat .",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )
    child_state = build_completion_state(
        "!!cat .agents/ru",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert {item.display for item in root_state.items} == {".agents/", ".env"}
    assert [item.display for item in child_state.items] == [".agents/rules.md"]
    assert child_state.selected is not None
    assert child_state.selected.apply("!!cat .agents/ru") == "!!cat .agents/rules.md"


def test_shell_path_completion_preserves_bang_prefix(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Project\n", encoding="utf-8")

    state = build_completion_state(
        "!cat READ",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in state.items] == ["README.md"]
    assert state.selected is not None
    assert state.selected.apply("!cat READ") == "!cat README.md"


def test_shell_path_completion_preserves_double_bang_prefix(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Project\n", encoding="utf-8")

    state = build_completion_state(
        "!!cat READ",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in state.items] == ["README.md"]
    assert state.selected is not None
    assert state.selected.apply("!!cat READ") == "!!cat README.md"


def test_shell_path_completion_matches_relative_paths(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")

    state = build_completion_state(
        "!cat src/ma",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in state.items] == ["src/main.py"]
    assert state.selected is not None
    assert state.selected.apply("!cat src/ma") == "!cat src/main.py"


def test_shell_path_completion_adds_trailing_slash_for_directories(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")

    directory_state = build_completion_state(
        "!cat sr",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )
    child_state = build_completion_state(
        "!cat src/",
        command_registry=create_default_command_registry(),
        skills=(),
        prompt_templates=(),
        cwd=tmp_path,
    )

    assert [item.display for item in directory_state.items] == ["src/"]
    assert directory_state.selected is not None
    assert directory_state.selected.apply("!cat sr") == "!cat src/"
    assert [item.display for item in child_state.items] == ["src/main.py"]

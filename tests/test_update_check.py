from datetime import UTC, datetime, timedelta

from tau_coding.update_check import (
    UPDATE_CHECK_TIMEOUT_SECONDS,
    ReleaseNoteSection,
    ReleaseNotesEntry,
    cached_update_notice,
    default_update_check_cache_path,
    fetch_latest_pypi_version,
    load_release_notes,
    release_notes_between,
    startup_release_notes_notice,
    startup_update_notice,
)


def test_startup_update_notice_reports_newer_stable_release(tmp_path) -> None:
    calls: list[tuple[str, float]] = []

    def fetcher(url: str, timeout: float) -> dict[str, object]:
        calls.append((url, timeout))
        return {"releases": {"0.1.0": [{}], "0.2.0": [{}], "0.3.0rc1": [{}]}}

    notice = startup_update_notice(
        "0.1.0",
        fetcher=fetcher,
        cache_path=tmp_path / "update-check.json",
        now=lambda: datetime(2026, 1, 1, tzinfo=UTC),
        env={},
    )

    assert notice is not None
    assert notice.current_version == "0.1.0"
    assert notice.latest_version == "0.2.0"
    assert "Tau 0.2.0 is available (installed: 0.1.0)" in notice.message
    assert "Run `tau update` to upgrade" in notice.message
    assert notice.package_name == "tau"
    assert calls == [("https://pypi.org/pypi/tau/json", UPDATE_CHECK_TIMEOUT_SECONDS)]


def test_update_check_does_not_share_the_tau_ai_cache() -> None:
    assert default_update_check_cache_path().name == "update-check-tau.json"


def test_startup_update_notice_is_quiet_when_current(tmp_path) -> None:
    notice = startup_update_notice(
        "0.2.0",
        fetcher=lambda _url, _timeout: {"releases": {"0.2.0": [{}]}},
        cache_path=tmp_path / "update-check.json",
        env={},
    )

    assert notice is None


def test_startup_update_notice_uses_fresh_cache(tmp_path) -> None:
    cache_path = tmp_path / "update-check.json"
    cache_path.write_text(
        '{"checked_at":"2026-01-01T00:00:00+00:00","latest_version":"0.2.0"}\n',
        encoding="utf-8",
    )

    notice = startup_update_notice(
        "0.1.0",
        fetcher=lambda _url, _timeout: (_ for _ in ()).throw(AssertionError("no fetch")),
        cache_path=cache_path,
        now=lambda: datetime(2026, 1, 1, 12, tzinfo=UTC),
        env={},
    )

    assert notice is not None
    assert notice.latest_version == "0.2.0"


def test_startup_update_notice_uses_fresh_empty_cache(tmp_path) -> None:
    cache_path = tmp_path / "update-check.json"
    cache_path.write_text(
        '{"checked_at":"2026-01-01T00:00:00+00:00","latest_version":null}\n',
        encoding="utf-8",
    )

    notice = startup_update_notice(
        "0.1.0",
        fetcher=lambda _url, _timeout: (_ for _ in ()).throw(AssertionError("no fetch")),
        cache_path=cache_path,
        now=lambda: datetime(2026, 1, 1, 12, tzinfo=UTC),
        env={},
    )

    assert notice is None


def test_startup_update_notice_refreshes_stale_cache(tmp_path) -> None:
    cache_path = tmp_path / "update-check.json"
    cache_path.write_text(
        '{"checked_at":"2026-01-01T00:00:00+00:00","latest_version":"0.2.0"}\n',
        encoding="utf-8",
    )

    notice = startup_update_notice(
        "0.1.0",
        fetcher=lambda _url, _timeout: {"releases": {"0.3.0": [{}]}},
        cache_path=cache_path,
        now=lambda: datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=2),
        env={},
    )

    assert notice is not None
    assert notice.latest_version == "0.3.0"


def test_startup_update_notice_ignores_failures(tmp_path) -> None:
    def broken_fetcher(_url: str, _timeout: float) -> dict[str, object]:
        raise TimeoutError("offline")

    assert (
        startup_update_notice(
            "0.1.0",
            fetcher=broken_fetcher,
            cache_path=tmp_path / "update-check.json",
            env={},
        )
        is None
    )


def test_startup_update_notice_caches_failures_for_an_hour(tmp_path) -> None:
    cache_path = tmp_path / "update-check.json"
    calls: list[str] = []
    started = datetime(2026, 1, 1, tzinfo=UTC)

    def broken_fetcher(url: str, _timeout: float) -> dict[str, object]:
        calls.append(url)
        raise TimeoutError("offline")

    def check(at: datetime) -> object:
        return startup_update_notice(
            "0.1.0", fetcher=broken_fetcher, cache_path=cache_path, now=lambda: at, env={}
        )

    assert check(started) is None
    assert check(started + timedelta(minutes=30)) is None
    assert len(calls) == 1
    assert cached_update_notice(
        "0.1.0", cache_path=cache_path, now=lambda: started + timedelta(minutes=30), env={}
    ) == (None, False)

    assert check(started + timedelta(hours=2)) is None
    assert len(calls) == 2


def test_cached_update_notice_never_fetches(tmp_path) -> None:
    cache_path = tmp_path / "update-check.json"
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)

    assert cached_update_notice("0.1.0", cache_path=cache_path, now=lambda: now, env={}) == (
        None,
        True,
    )
    assert cached_update_notice(
        "0.1.0", cache_path=cache_path, now=lambda: now, env={"TAU_NO_UPDATE_CHECK": "1"}
    ) == (None, False)

    cache_path.write_text(
        '{"checked_at":"2026-01-01T00:00:00+00:00","latest_version":"0.2.0"}\n',
        encoding="utf-8",
    )
    notice, check_due = cached_update_notice(
        "0.1.0", cache_path=cache_path, now=lambda: now, env={}
    )

    assert notice is not None
    assert notice.latest_version == "0.2.0"
    assert check_due is False
    _, stale_check_due = cached_update_notice(
        "0.1.0", cache_path=cache_path, now=lambda: now + timedelta(days=2), env={}
    )
    assert stale_check_due is True


def test_startup_update_notice_can_be_disabled(tmp_path) -> None:
    notice = startup_update_notice(
        "0.1.0",
        fetcher=lambda _url, _timeout: (_ for _ in ()).throw(AssertionError("no fetch")),
        cache_path=tmp_path / "update-check.json",
        env={"TAU_NO_UPDATE_CHECK": "1"},
    )

    assert notice is None


def test_startup_update_notice_skips_ci(tmp_path) -> None:
    notice = startup_update_notice(
        "0.1.0",
        fetcher=lambda _url, _timeout: (_ for _ in ()).throw(AssertionError("no fetch")),
        cache_path=tmp_path / "update-check.json",
        env={"CI": "true"},
    )

    assert notice is None


def test_load_release_notes_reads_shared_json(tmp_path) -> None:
    notes_path = tmp_path / "releases.json"
    notes_path.write_text(
        """
        [
          {
            "version": "0.1.2",
            "date": "2026-07-03",
            "sections": {"New": ["Feature"], "Fixed": ["Fix"]}
          }
        ]
        """,
        encoding="utf-8",
    )

    notes = load_release_notes(notes_path)

    assert notes == (
        ReleaseNotesEntry(
            version="0.1.2",
            date="2026-07-03",
            sections=(
                ReleaseNoteSection(title="New", items=("Feature",)),
                ReleaseNoteSection(title="Fixed", items=("Fix",)),
            ),
        ),
    )


def test_startup_release_notes_notice_records_first_seen_version(tmp_path) -> None:
    state_path = tmp_path / "release-notes-state.json"

    notice = startup_release_notes_notice(
        "0.1.2",
        state_path=state_path,
        release_notes=(
            ReleaseNotesEntry(
                version="0.1.2",
                date=None,
                sections=(ReleaseNoteSection(title="New", items=("New TUI release notes",)),),
            ),
        ),
    )

    assert notice is None
    assert '"last_seen_version": "0.1.2"' in state_path.read_text(encoding="utf-8")


def test_startup_release_notes_notice_reports_upgrade_once(tmp_path) -> None:
    state_path = tmp_path / "release-notes-state.json"
    state_path.write_text('{"last_seen_version":"0.1.1"}\n', encoding="utf-8")
    release_notes = (
        ReleaseNotesEntry(
            version="0.1.2",
            date=None,
            sections=(ReleaseNoteSection(title="New", items=("New feature", "Bug fix")),),
        ),
    )

    notice = startup_release_notes_notice(
        "0.1.2",
        state_path=state_path,
        release_notes=release_notes,
    )

    assert notice is not None
    assert notice.previous_version == "0.1.1"
    assert notice.current_version == "0.1.2"
    assert notice.notes == ("New feature", "Bug fix")
    assert notice.message == (
        "Tau updated to 0.1.2\n\n- New feature\n- Bug fix\n\n"
        "[Full changelog](https://twotimespi.dev/releases/)"
    )

    second_notice = startup_release_notes_notice(
        "0.1.2",
        state_path=state_path,
        release_notes=release_notes,
    )
    assert second_notice is None


def test_startup_release_notes_notice_survives_missing_release_notes_file(
    tmp_path, monkeypatch
) -> None:
    # Regression test for issue #313: a wheel missing releases.json crashed
    # startup with FileNotFoundError instead of skipping the notice.
    import tau_coding.update_check as update_check_module

    monkeypatch.setattr(
        update_check_module, "RELEASE_NOTES_PATH", tmp_path / "missing" / "releases.json"
    )
    state_path = tmp_path / "release-notes-state.json"
    state_path.write_text('{"last_seen_version":"0.1.1"}\n', encoding="utf-8")

    notice = startup_release_notes_notice("0.1.2", state_path=state_path)

    assert notice is not None
    assert notice.entries == ()


def test_startup_release_notes_notice_survives_malformed_release_notes_file(
    tmp_path, monkeypatch
) -> None:
    import tau_coding.update_check as update_check_module

    broken_path = tmp_path / "releases.json"
    broken_path.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(update_check_module, "RELEASE_NOTES_PATH", broken_path)
    state_path = tmp_path / "release-notes-state.json"
    state_path.write_text('{"last_seen_version":"0.1.1"}\n', encoding="utf-8")

    notice = startup_release_notes_notice("0.1.2", state_path=state_path)

    assert notice is not None
    assert notice.entries == ()


def test_startup_release_notes_notice_limits_highlights_to_installed_version(tmp_path) -> None:
    state_path = tmp_path / "release-notes-state.json"
    state_path.write_text('{"last_seen_version":"0.1.0"}\n', encoding="utf-8")
    release_notes = (
        ReleaseNotesEntry(version="invalid", date=None, sections=()),
        ReleaseNotesEntry(
            version="0.1.1",
            date=None,
            sections=(ReleaseNoteSection(title="Fixed", items=("Skipped fix",)),),
        ),
        ReleaseNotesEntry(
            version="0.1.2.0",  # PEP 440 equivalent to the installed version
            date=None,
            sections=(
                ReleaseNoteSection(title="New", items=("First", "Second")),
                ReleaseNoteSection(title="Fixed", items=("Third", "Fourth")),
            ),
        ),
        ReleaseNotesEntry(
            version="0.1.3",
            date=None,
            sections=(ReleaseNoteSection(title="New", items=("Future change",)),),
        ),
    )

    notice = startup_release_notes_notice(
        "0.1.2",
        state_path=state_path,
        release_notes=release_notes,
    )

    assert notice is not None
    assert notice.entries == (release_notes[2],)
    assert notice.notes == ("First", "Second", "Third")
    assert notice.message == (
        "Tau updated to 0.1.2\n\n- First\n- Second\n- Third\n\n"
        "[Full changelog](https://twotimespi.dev/releases/)"
    )


def test_startup_release_notes_notice_does_not_substitute_an_older_release(tmp_path) -> None:
    state_path = tmp_path / "release-notes-state.json"
    state_path.write_text('{"last_seen_version":"0.1.1"}\n', encoding="utf-8")
    notice = startup_release_notes_notice(
        "0.1.2.post1",
        state_path=state_path,
        release_notes=(
            ReleaseNotesEntry(
                version="0.1.2",
                date=None,
                sections=(ReleaseNoteSection(title="New", items=("Stale change",)),),
            ),
        ),
    )

    assert notice is not None
    assert notice.entries == ()
    assert notice.message == (
        "Tau updated to 0.1.2.post1\n\n[Full changelog](https://twotimespi.dev/releases/)"
    )


def test_release_notes_between_ignores_future_versions() -> None:
    entries = (
        ReleaseNotesEntry(version="0.1.1", date=None, sections=()),
        ReleaseNotesEntry(version="0.1.2", date=None, sections=()),
        ReleaseNotesEntry(version="0.1.3", date=None, sections=()),
    )

    assert release_notes_between("0.1.1", "0.1.2", entries) == (entries[1],)


def test_fetch_latest_pypi_version_falls_back_to_info_version() -> None:
    latest = fetch_latest_pypi_version(
        fetcher=lambda _url, _timeout: {"info": {"version": "0.4.0"}}
    )

    assert latest == "0.4.0"


def test_fetch_latest_pypi_version_skips_malformed_release_versions() -> None:
    latest = fetch_latest_pypi_version(
        fetcher=lambda _url, _timeout: {"releases": {"0.3.0": [{}], "wat": [{}]}}
    )

    assert latest == "0.3.0"


def test_fetch_latest_pypi_version_rejects_malformed_versions() -> None:
    try:
        fetch_latest_pypi_version(fetcher=lambda _url, _timeout: {"info": {"version": "wat"}})
    except Exception as exc:
        assert exc.__class__.__name__ == "InvalidVersion"
    else:
        raise AssertionError("expected InvalidVersion")


def test_load_release_notes_resolves_default_path() -> None:
    """Regression: load_release_notes() resolves the module-level RELEASE_NOTES_PATH
    correctly in both dev and installed layouts."""
    entries = load_release_notes()
    assert len(entries) > 0, "should find at least one release entry"
    assert all(entry.version for entry in entries), "every entry must have a version"

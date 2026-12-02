"""The audit that decides which installed profiles are dead.

A provider retired yesterday leaves a profile behind on every machine that
had it installed: a valid file, a live bridge, and a 400 that reads like the
bridge is down — but only when somebody selects it. The check is derived, so
these tests pin the derivation rather than a list.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

BRIDGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BRIDGE))

import profile_audit  # noqa: E402


def _profile(path: Path, model: str) -> Path:
    path.write_text(json.dumps({
        "env": {
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:4000",
            "ANTHROPIC_MODEL": model,
        },
        "model": model,
    }))
    return path


def _repo(tmp_path: Path, *templates: tuple[str, str]) -> Path:
    """A repository whose rendered templates name the given models."""
    repo = tmp_path / "repo"
    (repo / "providers").mkdir(parents=True)
    for name, model in templates:
        _profile(repo / "providers" / f"{name}.json.example", model)
    return repo


def test_a_profile_naming_a_served_model_is_alive(tmp_path):
    repo = _repo(tmp_path, ("qianfan", "qianfan-deepseek-v4.1-flash[1m]"))
    profiles = tmp_path / "providers"
    profiles.mkdir()
    _profile(profiles / "qianfan.json", "qianfan-deepseek-v4.1-flash[1m]")
    rows = profile_audit.audit(profiles, repo, bridge="")
    assert [r["dead"] for r in rows] == [False], rows


def test_a_bare_profile_survives_a_template_that_gained_the_1m_marker(tmp_path):
    """`foo` and `foo[1m]` are the same model; sync must not archive the old one."""
    repo = _repo(tmp_path, ("aiweber", "claude-sonnet-5-5[1m]"))
    profiles = tmp_path / "providers"
    profiles.mkdir()
    _profile(profiles / "aiweber.json", "claude-sonnet-5-5")
    rows = profile_audit.audit(profiles, repo, bridge="")
    assert [r["dead"] for r in rows] == [False], rows


def test_a_profile_naming_a_retired_model_is_dead(tmp_path):
    repo = _repo(tmp_path, ("qianfan", "qianfan-deepseek-v4.1-flash[1m]"))
    profiles = tmp_path / "providers"
    profiles.mkdir()
    _profile(profiles / "workbuddy.json", "workbuddy-deepseek-v4.1-flash[1m]")
    rows = profile_audit.audit(profiles, repo, bridge="")
    assert rows[0]["dead"] is True
    assert rows[0]["missing"] == ["workbuddy-deepseek-v4.1-flash[1m]"]


def test_the_bridge_is_asked_when_it_is_up(tmp_path):
    """A bridged profile's name is only the bridge's to answer for."""
    repo = _repo(tmp_path)
    profiles = tmp_path / "providers"
    profiles.mkdir()
    _profile(profiles / "qianfan.json", "qianfan-deepseek-v4.1-flash-1017")
    # no template names it, so only the live bridge can clear it
    rows = profile_audit.audit(profiles, repo, bridge="")
    assert rows[0]["dead"] is True


def test_every_model_key_of_a_profile_is_checked(tmp_path):
    repo = _repo(tmp_path, ("qianfan", "qianfan-deepseek-v4.1-flash"))
    profiles = tmp_path / "providers"
    profiles.mkdir()
    (profiles / "mixed.json").write_text(json.dumps({
        "env": {
            "ANTHROPIC_MODEL": "qianfan-deepseek-v4.1-flash",
            "ANTHROPIC_SMALL_FAST_MODEL": "qianfan-glm-5.3-flash",
        },
    }))
    rows = profile_audit.audit(profiles, repo, bridge="")
    assert rows[0]["missing"] == ["qianfan-glm-5.3-flash"], rows


def test_an_unreadable_profile_is_not_a_dead_one(tmp_path):
    """A broken file is a different problem and must not be archived."""
    repo = _repo(tmp_path, ("qianfan", "qianfan-deepseek-v4.1-flash"))
    profiles = tmp_path / "providers"
    profiles.mkdir()
    (profiles / "broken.json").write_text("{not json")
    rows = profile_audit.audit(profiles, repo, bridge="")
    assert rows == [], rows


def test_a_starting_bridge_is_retried_before_its_models_are_called_dead(monkeypatch):
    """A cold bridge answers 5xx for up to ~90s (measured on emily, 2026-11-04).

    Retrying is the difference between "the bridge is late" and a report that
    every bridged profile and every Hermes bot is dead.
    """
    import urllib.error

    calls = {"n": 0}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"data": [{"id": "flash"}]}).encode()

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise urllib.error.HTTPError(req.full_url, 500, "still starting", {}, None)
        return FakeResponse()

    monkeypatch.setattr(profile_audit.urllib.request, "urlopen", fake_urlopen)
    names, error = profile_audit.bridge_models("http://127.0.0.1:4000", attempts=3, delay=0)
    assert names == {"flash"}
    assert error is None
    assert calls["n"] == 3


def test_a_wrong_key_is_not_retried(monkeypatch):
    """401 is a wrong credential, not a slow start; waiting cannot fix it."""
    import urllib.error

    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)

    monkeypatch.setattr(profile_audit.urllib.request, "urlopen", fake_urlopen)
    names, error = profile_audit.bridge_models("http://127.0.0.1:4000", attempts=3, delay=0)
    assert names == set()
    assert error == "HTTP 401"
    assert calls["n"] == 1

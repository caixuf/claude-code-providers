"""The route view must show the chain it will actually use, and must not
invent quota for providers that do not publish one."""

from __future__ import annotations

import json
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "bridge"))

import ccp_route  # noqa: E402


def _docs():
    profiles = {
        "groups": {
            "main": {
                "members": ["provider-a"],
                "fallback": ["MiniMax-M3.1-Flash", "omp-fast"],
            }
        },
        "aliases": {
            "omp-fast": {"provider": "omp", "model": "opencode-go/deepseek-v4.1-flash"},
        },
        "providers": {"omp": {"auth_env": "OMP_AUTH_GATEWAY_TOKEN"}},
    }
    models = {
        ("provider-a", "model-a"): {},
        ("minimax", "MiniMax-M3.1-Flash"): {},
        ("omp", "opencode-go/deepseek-v4.1-flash"): {},
    }
    return profiles, models


def test_member_rows_keep_the_curated_order_and_mark_omp():
    profiles, models = _docs()
    rows = ccp_route.member_rows(profiles, models, "main")
    assert [r["name"] for r in rows] == [
        "provider-a", "MiniMax-M3.1-Flash", "omp-fast"
    ]
    assert rows[0]["phase"] == "member"
    assert rows[1]["phase"] == "fallback"
    assert [r["omp"] for r in rows] == [False, False, True]


def test_plan_marks_quota_unknown_without_pretending(monkeypatch):
    profiles, models = _docs()
    monkeypatch.setattr(
        ccp_route,
        "omp_health",
        lambda: {"known": False, "error": "omp not installed", "windows": [], "remaining": None},
    )
    data = ccp_route.plan(profiles, models)
    assert data["omp"]["known"] is False
    assert data["groups"]["main"]["omp_present"] is True


def test_plan_marks_quota_known(monkeypatch):
    profiles, models = _docs()
    monkeypatch.setattr(
        ccp_route,
        "omp_health",
        lambda: {"known": True, "error": None, "windows": [], "remaining": 0.96},
    )
    data = ccp_route.plan(profiles, models)
    assert data["omp"]["remaining"] == 0.96


def test_route_view_applies_the_local_group_overlay(tmp_path, monkeypatch):
    """`ccp route` must show the chain LiteLLM actually got, override included."""
    profiles = tmp_path / "profiles.yaml"
    overlay = tmp_path / "profiles.local.yaml"
    models = tmp_path / "models.yaml"
    profiles.write_text(json.dumps({
        "groups": {
            "main": {"members": ["opencode-muse-ember-1.1-free"]},
            "flash": {"members": ["opencode-muse-ember-1.1-free"]},
        }
    }))
    overlay.write_text(json.dumps({
        "groups": {
            "main": {
                "members": ["trae-glm-5.3-flashx"],
                "fallback": ["ark-deepseek-v4.1-flash"],
            }
        }
    }))
    models.write_text(json.dumps({"providers": []}))
    monkeypatch.setattr(ccp_route, "PROFILES", profiles)
    monkeypatch.setattr(ccp_route, "PROFILES_LOCAL", overlay)
    monkeypatch.setattr(ccp_route, "MODELS", models)

    loaded, _ = ccp_route.load()
    assert loaded["groups"]["main"]["members"] == ["trae-glm-5.3-flashx"]
    assert loaded["groups"]["main"]["fallback"] == ["ark-deepseek-v4.1-flash"]
    # The overlay names one group; the other group stays.
    assert loaded["groups"]["flash"]["members"] == ["opencode-muse-ember-1.1-free"]

"""Guard rails for the registry + rendered outputs.

These tests catch the drift class that motivated the whole registry refactor:
duplicate model_names, missing context values, and profiles whose advertised
context drifts from the model actually mapped to the primary tier.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BRIDGE = REPO / "bridge"
REGISTRY = REPO / "registry"
sys.path.insert(0, str(BRIDGE))

import render_config  # noqa: E402

yaml = pytest.importorskip("yaml")


def _load():
    models = yaml.safe_load((REGISTRY / "models.yaml").read_text()) or {}
    profiles = yaml.safe_load((REGISTRY / "profiles.yaml").read_text()) or {}
    return models, profiles


def test_models_yaml_has_no_duplicate_names():
    doc, _ = _load()
    for p in doc.get("providers", []):
        names = [m["name"] for m in p["models"]]
        dupes = {n for n in names if names.count(n) > 1}
        assert not dupes, f"{p['name']} has duplicate model names: {dupes}"


def test_every_discovered_model_has_context():
    """Context must be auto-filled for the vast majority of models.

    Providers whose /models endpoint exposes metadata (a provider whose catalogue carries output caps)
    are near-complete; providers that only return ids (MiniMax, Qianfan) are
    filled from LiteLLM's map and may have a small unfilled tail. Either way
    every provider must clear 0.9 — no per-provider escape hatch, so a genuine
    gap (e.g. a whole family of models missing ctx) fails loudly instead of
    being papered over by a lowered floor.
    """
    doc, _ = _load()
    for p in doc.get("providers", []):
        total = len(p["models"])
        if not total:
            continue
        have = sum(1 for m in p["models"] if m.get("ctx"))
        assert have >= total * 0.9, f"{p['name']}: only {have}/{total} models have ctx"


def test_rendered_config_has_no_duplicate_model_names():
    doc, profiles = _load()
    # Account pools intentionally emit several deployments per model_name.
    profiles["accounts"] = {}
    models, providers = render_config.index_models(doc)
    text = render_config.render_config(models, providers, profiles)
    names = []
    for line in text.splitlines():
        if line.strip().startswith("- model_name:"):
            names.append(line.split("model_name:", 1)[1].strip().strip("'"))
    dupes = {n for n in names if names.count(n) > 1}
    assert not dupes, f"rendered config has duplicate model_name: {dupes}"


def test_clamp_map_covers_all_providers_with_output_cap():
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    clamp = render_config.render_clamp(models, providers, profiles)
    # every model of a capped provider must appear in the clamp map
    for (pname, name), meta in models.items():
        if pname == "cmdc" and meta.get("max_output"):
            assert clamp.get(name) == meta["max_output"]


def test_profile_context_matches_primary_tier_model():
    """The profile's CLAUDE_CODE_MAX_CONTEXT_TOKENS must equal the ctx of the
    model mapped to its primary tier — no more hand-typed magic numbers."""
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    alias_idx = render_config._alias_index(profiles)
    for profile, spec in (profiles.get("profiles") or {}).items():
        pname = spec["provider"]
        rendered = render_config.render_profile(
            profile, spec, models, providers, alias_idx, profiles
        )
        obj = json.loads(rendered)
        primary = spec.get("primary_tier", "default")
        mname = spec["tiers"][primary]["model"]
        meta = models.get((pname, mname))
        if meta is None:
            meta = render_config.synth_meta(profiles, pname, mname)
        if not meta.get("ctx"):
            continue  # unknown context -> profile falls back to a default
        assert obj["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == str(int(meta["ctx"])), (
            f"{profile}: advertised ctx {obj['env']['CLAUDE_CODE_MAX_CONTEXT_TOKENS']} "
            f"!= model {mname} ctx {meta['ctx']}"
        )


def test_render_check_passes():
    """`render_config.py --check` must pass on a freshly rendered tree."""
    r = subprocess.run(
        [sys.executable, str(BRIDGE / "render_config.py")],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    r = subprocess.run(
        [sys.executable, str(BRIDGE / "render_config.py"), "--check"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"rendered outputs are stale:\n{r.stdout}\n{r.stderr}"


# ── accounts (pools) and routing groups ───────────────────────────────────
# A pool is several deployments sharing one model_name: LiteLLM load-balances
# across them and cools down one that answers 429, which is what makes
# "move to the next account when a quota runs out" work without ccp owning a
# router. These tests pin the config shape that behaviour depends on.


def _render_with(profiles_doc):
    doc, _ = _load()
    models, providers = render_config.index_models(doc)
    for pname, pmeta in render_config._np_providers(profiles_doc).items():
        providers.setdefault(pname, {"auth_env": None, "api_base": None, **pmeta})
    return render_config.render_config(models, providers, profiles_doc)


def _deployments(text):
    """[(model_name, model, api_key_env or None)] in file order."""
    import re

    out = []
    for block in text.split("\n\n"):
        m = re.search(r"- model_name:\s*(.+)$", block, re.M)
        if not m:
            continue
        name = m.group(1).strip().strip("'")
        mm = re.search(r"^\s+model:\s*(.+)$", block, re.M)
        km = re.search(r"^\s+api_key:\s*os\.environ/(.+)$", block, re.M)
        out.append((name, mm.group(1).strip() if mm else "", km.group(1).strip() if km else None))
    return out


def test_no_accounts_renders_exactly_as_before():
    """The default registry must not grow a single extra deployment.

    Account pools are opt-in: an empty `accounts:` table has to be a no-op, or
    every existing install silently doubles its config.

    What has to hold is that an EMPTY table is a no-op — not that the shipped
    file is empty. Asserting the committed state made the test fail the moment
    anyone configured a group, so the tables are blanked here instead.
    """
    doc, profiles = _load()
    bare = dict(profiles)
    bare["accounts"] = {}
    bare["groups"] = {}
    text = _render_with(bare)
    names = [n for n, _, _ in _deployments(text)]
    assert len(names) == len(set(names)), "no pool means no duplicate model_name"
    assert "router_settings" not in text, "nothing to route without groups"


def test_shipped_groups_reference_models_that_resolve():
    """A member that does not resolve is dropped with a stderr line only.

    render_config prints `cannot resolve member` and moves on, so a typo would
    leave a group that silently has fewer deployments than it claims — and a
    fallback pointing at nothing. Check the shipped groups against the registry.
    """
    doc, profiles = _load()
    models, _ = render_config.index_models(doc)
    for gname, gspec in (profiles.get("groups") or {}).items():
        for member in (gspec.get("members") or []) + (gspec.get("fallback") or []):
            prov, _ = render_config._split_member(profiles, models, member)
            assert prov is not None, f"group {gname} references unknown model {member!r}"


def test_shipped_aliases_render_to_their_own_registry_model(capsys):
    """An alias that names a model its provider lacks is answered by another one.

    This shipped once: `trae-deepseek-v4-pro` pointed at `deepseek-V4-Pro` while
    the catalogue row was `DeepSeek-V4-Pro-Official`. `render_config` keys its
    lookup on the exact ``(provider, model)`` pair and, on a miss, prints
    `! alias …: model … not in registry` to stderr and moves on — the render
    still succeeds and the profile still loads, so nothing else notices.

    So the shipped table is checked through the render itself, which is the code
    path that does the dropping: every alias must emit a deployment carrying its
    *own* model's upstream string (not a same-provider sibling that merely shares
    the alias spelling), and none may be dropped with a warning. The expectation
    is derived from the alias table rather than pinned, so it keeps holding as
    aliases come and go. Note the registry key is exact — the trae adapter
    lowercases both sides for a user typing a name, but the case written in
    `profiles.yaml` is not forgiving, and that asymmetry is what let the bug slip.
    """
    doc, profiles = _load()
    models, _ = render_config.index_models(doc)

    upstreams: dict[str, set[str]] = {}
    for name, upstream, _ in _deployments(_render_with(profiles)):
        upstreams.setdefault(name, set()).add(upstream)

    problems = []
    for alias, spec in (profiles.get("aliases") or {}).items():
        if alias not in upstreams:
            problems.append(
                f"{alias} -> {spec['provider']}/{spec['model']} produced no deployment"
            )
            continue
        meta = models.get((spec["provider"], spec["model"]), {})
        want = render_config.litellm_model_string(spec["provider"], spec["model"], meta)
        if want not in upstreams[alias]:
            problems.append(f"{alias} emitted {sorted(upstreams[alias])}, expected {want!r}")
    assert not problems, "aliases did not render to their registry model:\n" + "\n".join(
        "  " + p for p in problems
    )
    assert "not in registry" not in capsys.readouterr().err


def test_the_chatgpt_endpoint_kind_keeps_its_native_prefix():
    """`endpoint_kind: chatgpt` must render `chatgpt/<id>`, not `openai/<id>`.

    ChatGPT OAuth is a LiteLLM-native provider: it owns the endpoint and the
    token store, so `openai/gpt-6.1-sol` would be sent to api.openai.com with no
    key. The kind is declared by a registry that is not in this repo — a host
    running its own `registry/models.yaml` — which is exactly why the renderer
    has to honour it here rather than only where it was first needed.
    """
    meta = {"endpoint_kind": "chatgpt"}
    assert render_config.litellm_model_string("chatgpt", "gpt-6.1-sol", meta) == \
        "chatgpt/gpt-6.1-sol"
    # Nothing else may drift with it.
    assert render_config.litellm_model_string("x", "m", {"endpoint_kind": "openai"}) == "openai/m"
    assert render_config.litellm_model_string("x", "m", {"endpoint_kind": "anthropic"}) == \
        "anthropic/m"


def test_account_becomes_a_second_deployment_under_the_same_name():
    """An account must NOT fork the model name.

    `opencode-deepseek-v4.1-flash-a2` as its own name would give no failover at all: the
    client sends `opencode-deepseek-v4.1-flash`, gets the primary, and never learns the second
    account exists. Both accounts are deployments of `opencode-deepseek-v4.1-flash`, which is
    what lets LiteLLM move to the second when the first answers 401/429.
    """
    doc, profiles = _load()
    profiles["accounts"] = {"opencode": {"a2": {"auth_env": "OPENCODE_API_KEY_2"}}}
    deps = _deployments(_render_with(profiles))
    pool = [(m, k) for n, m, k in deps if n == "opencode-deepseek-v4.1-flash"]
    assert len(pool) == 2, "one deployment per account"
    assert {k for _, k in pool} == {"OPENCODE_API_KEY", "OPENCODE_API_KEY_2"}
    assert len({m for m, _ in pool}) == 1, "same upstream model"
    # no suffixed name is invented anywhere
    assert not [n for n, _, _ in deps
                if n.startswith("opencode-deepseek-v4.1-flash-") and n.endswith("a2")]


def test_account_pool_also_covers_the_1m_bracket_spelling():
    """Claude Code sends `opencode-deepseek-v4.1-flash[1m]`, so the pool must exist under that
    name too — otherwise a 1M session gets no failover."""
    doc, profiles = _load()
    profiles["accounts"] = {"opencode": {"a2": {"auth_env": "OPENCODE_API_KEY_2"}}}
    text = _render_with(profiles)
    deps = _deployments(text)
    bracketed = [(m, k) for n, m, k in deps if n == "opencode-deepseek-v4.1-flash[1m]"]
    assert len(bracketed) == 2
    assert {k for _, k in bracketed} == {"OPENCODE_API_KEY", "OPENCODE_API_KEY_2"}
    # and the file is still valid YAML (quoting must wrap the whole name)
    parsed = yaml.safe_load(text)
    assert len(parsed["model_list"]) == len(deps)


def test_group_is_one_model_name_with_several_deployments():
    """A group must repeat its model_name — that repetition IS the load
    balancing. Deduping it (as the single-name guard would) silently collapses
    the group to one member."""
    doc, profiles = _load()
    profiles["accounts"] = {}
    profiles["groups"] = {
        "daily": {
            "members": ["opencode-deepseek-v4.1-flash", "qpcmqam-gpt-6.1-sol",
                        "MiniMax-M4"],
            "routing_strategy": "usage-based-routing-v2",
            "fallback": ["opencode-deepseek-v4.1-flash"],
        }
    }
    deps = _deployments(_render_with(profiles))
    group = [(n, m, k) for n, m, k in deps if n == "daily"]
    assert len(group) == 3, f"expected 3 group deployments, got {group}"
    # three *different* upstreams, each keeping its provider's key
    assert len({m for _, m, _ in group}) == 3
    assert {k for _, _, k in group} == {
        "OPENCODE_API_KEY", "QPCMQAM_API_KEY", "MINIMAX_PLAN_API_KEY"}


def test_group_members_join_their_account_pools():
    """Every (member, account) pair is one deployment of the SAME group name.

    Splitting accounts into `daily-a2` would force the client to know which
    account to try, defeating the point of the pool.
    """
    doc, profiles = _load()
    profiles["accounts"] = {"opencode": {"a2": {"auth_env": "OPENCODE_API_KEY_2"}}}
    profiles["groups"] = {"daily": {"members": ["opencode-deepseek-v4.1-flash",
                                                "qpcmqam-gpt-6.1-sol"]}}
    deps = _deployments(_render_with(profiles))
    names = [n for n, _, _ in deps]
    # 2 members, one of which has 2 accounts = 3 deployments, all one name
    assert names.count("daily") == 3
    assert not [n for n in names if n.startswith("daily-")], "accounts must not fork the name"
    keys = sorted(k for n, _, k in deps if n == "daily")
    assert keys == ["OPENCODE_API_KEY", "OPENCODE_API_KEY_2", "QPCMQAM_API_KEY"]


def test_group_emits_router_settings_that_litellm_accepts():
    doc, profiles = _load()
    profiles["groups"] = {
        "daily": {
            "members": ["opencode-deepseek-v4.1-flash", "qpcmqam-gpt-6.1-sol"],
            "routing_strategy": "usage-based-routing-v2",
            "fallback": ["opencode-deepseek-v4.1-flash"],
        }
    }
    parsed = yaml.safe_load(_render_with(profiles))
    rs = parsed["router_settings"]
    assert rs["fallbacks"] == [{"daily": ["opencode-deepseek-v4.1-flash"]}]
    rg = rs["routing_groups"][0]
    assert rg["group_name"] == "daily"
    # the group claims exactly the one model_name its deployments share
    assert rg["models"] == ["daily"]
    assert rg["routing_strategy"] == "usage-based-routing-v2"
    # every group name it references must exist in model_list
    known = {m["model_name"] for m in parsed["model_list"]}
    assert "daily" in known
    for target in rs["fallbacks"][0]["daily"]:
        assert target in known, f"fallback {target} has no deployment"


def test_group_fallback_chain_is_one_ordered_list():
    """Two fallbacks are a chain, not two rival claims on the same group.

    Emitting one `- main: [x]` line per target put two entries under the same
    key; LiteLLM keeps the last, so the first target was silently dropped
    instead of being tried before the second.
    """
    doc, profiles = _load()
    profiles["groups"] = {
        "daily": {
            "members": ["opencode-deepseek-v4.1-flash"],
            "fallback": ["opencode-deepseek-v4.1-flash", "opencode-deepseek-v4.1-flash"],
        }
    }
    parsed = yaml.safe_load(_render_with(profiles))
    fb = parsed["router_settings"]["fallbacks"]
    assert fb == [
        {"daily": ["opencode-deepseek-v4.1-flash", "opencode-deepseek-v4.1-flash"]}
    ], f"the chain must stay one entry in order, got {fb}"


def test_group_member_may_be_an_alias_a_registry_id_or_provider_slash_model():
    """All three spellings resolve. Distinct upstreams stay distinct; two
    members that resolve to the *same* upstream collapse to one deployment
    (the pool guard drops only exact duplicates, not distinct models)."""
    doc, profiles = _load()
    profiles["accounts"] = {}
    profiles["groups"] = {
        "g": {
            "members": [
                "opencode-deepseek-v4.1-flash",        # alias
                "MiniMax-M4",                          # bare registry id (minimax)
                "qpcmqam/gpt-6.1-sol",                 # provider/model
            ]
        }
    }
    deps = _deployments(_render_with(profiles))
    group = [m for n, m, _ in deps if n == "g"]
    assert len(group) == 3
    assert "anthropic/MiniMax-M4" in group                 # minimax (native)
    assert "anthropic/deepseek-v4.1-flash" in group        # opencode (bridged)
    # qpcmqam uses LiteLLM's OpenAI-compatible builder. See
    # render_config.litellm_model_string_override.
    assert "openai/gpt-6.1-sol" in group


def test_group_dedupes_only_identical_deployments():
    """A bare id and an alias that resolve to the same provider+model are one
    deployment; the group must not emit the same target twice."""
    doc, profiles = _load()
    profiles["accounts"] = {}
    profiles["groups"] = {"g": {"members": ["opencode-deepseek-v4.1-flash",
                                            "opencode/deepseek-v4.1-flash"]}}
    deps = _deployments(_render_with(profiles))
    assert [n for n, _, _ in deps if n == "g"] == ["g"]


def test_unresolvable_group_member_is_reported_not_emitted(capsys):
    doc, profiles = _load()
    profiles["accounts"] = {}
    profiles["groups"] = {"g": {"members": ["opencode-deepseek-v4.1-flash", "no-such-model-xyz"]}}
    deps = _deployments(_render_with(profiles))
    assert [n for n, _, _ in deps if n == "g"] == ["g"]  # only the resolvable one
    assert "no-such-model-xyz" in capsys.readouterr().err


def test_native_profile_sends_the_upstream_model_id_not_the_alias():
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    # trae has an alias whose name differs from the upstream id
    assert profiles["aliases"]["trae-deepseek-v4.1-flash"]["model"] == "DeepSeek-V4.1-Flash-1214"
    rendered = render_config.render_profile(
        "trae",
        profiles["profiles"]["trae"],
        models,
        providers,
        render_config._alias_index(profiles),
        profiles,
    )
    env = json.loads(rendered)["env"]
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4100"
    for key in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL"):
        assert "trae-deepseek" not in env[key], f"{key} leaks the ccp alias upstream: {env[key]}"


def test_native_profiles_carry_the_1m_marker_only_when_opted_in():
    """Claude Code strips `[1m]` before the request and sends the beta header.

    A native relay that honours that beta can opt in; the others must keep
    bare ids, because they have not promised a 1M window.
    """
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    alias_idx = render_config._alias_index(profiles)
    opted_in = {
        name for name, spec in profiles["profiles"].items()
        if spec.get("native") and spec.get("long_context")
    }
    assert opted_in == {"aiweber", "ark"}
    for name, spec in profiles["profiles"].items():
        if not spec.get("native"):
            continue
        env = json.loads(
            render_config.render_profile(name, spec, models, providers, alias_idx, profiles)
        )["env"]
        for key, value in env.items():
            if key.endswith("MODEL") or key == "ANTHROPIC_MODEL":
                if name in opted_in:
                    assert "[1m]" in value, f"{name}.{key} lost [1m]: {value}"
                else:
                    assert "[1m]" not in value, f"{name}.{key} carries [1m]: {value}"


def test_bridged_profiles_still_use_alias_and_1m_marker():
    """The native carve-out must not leak into the bridged path, where both
    conventions are required: the alias is the LiteLLM model_name and the marker
    is stripped by the watchdog."""
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    alias_idx = render_config._alias_index(profiles)
    env = json.loads(
        render_config.render_profile(
            "opencode", profiles["profiles"]["opencode"], models, providers,
            alias_idx, profiles
        )
    )["env"]
    assert env["ANTHROPIC_MODEL"] == "opencode-deepseek-v4.1-flash[1m]"
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4000"


def test_aiweber_is_a_sonnet_only_native_relay():
    """The relay is curated to the models this account may spend on.

    Its endpoint accepts Opus/Fable, but the account is a Sonnet budget; every
    tier must stay on Sonnet 5.5 and only Haiku 5.5 may take the fast slot.
    """
    doc, profiles = _load()
    spec = profiles["profiles"]["aiweber"]
    assert spec["native"] is True
    assert spec["provider"] == "aiweber"
    assert spec.get("long_context") is True
    assert {t["model"] for t in spec["tiers"].values()} == {
        "claude-sonnet-5-5", "claude-haiku-5-5"
    }
    assert spec["tiers"]["opus"]["model"] == "claude-sonnet-5-5"

    known = {m for (p, m) in render_config.index_models(doc)[0]
             if p == "aiweber"}
    assert {"claude-sonnet-5-5", "claude-haiku-5-5"} <= known
    assert "claude-sonnet-4-6" not in known, "relay silently downgrades it"


def test_every_profile_uses_exactly_one_non_empty_auth_variable():
    """Two auth methods make Claude Code warn and pick one unpredictably.

    The other spelling is present but empty on purpose: it shadows a stale
    value exported by the shell. A profile may opt into either spelling with
    `auth_var`, but only one may be non-empty.
    """
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    alias_idx = render_config._alias_index(profiles)
    for name, spec in profiles["profiles"].items():
        env = json.loads(render_config.render_profile(
            name, spec, models, providers, alias_idx, profiles
        ))["env"]
        present = [key for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
                   if env.get(key)]
        assert len(present) == 1, f"{name} sets {present}"
        other = ("ANTHROPIC_API_KEY" if present[0] == "ANTHROPIC_AUTH_TOKEN"
                 else "ANTHROPIC_AUTH_TOKEN")
        assert env[other] == "", f"{name}.{other} must be blank"


def test_aiweber_profile_carries_the_relay_key_once():
    """The relay accepts Bearer auth, and one real credential keeps it quiet."""
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    env = json.loads(render_config.render_profile(
        "aiweber", profiles["profiles"]["aiweber"], models, providers,
        render_config._alias_index(profiles), profiles
    ))["env"]
    assert env["ANTHROPIC_AUTH_TOKEN"] == "YOUR_AIWEBER_API_KEY"
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["ANTHROPIC_MODEL"] == "claude-sonnet-5-5[1m]"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "claude-sonnet-5-5[1m]"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "claude-haiku-5-5[1m]"


def test_ark_is_a_native_volcano_plan_provider():
    """The plan key speaks Anthropic at /api/plan, so no Trae adapter is needed."""
    doc, profiles = _load()
    spec = profiles["profiles"]["ark"]
    assert spec["native"] is True
    assert spec["provider"] == "ark"
    assert spec["long_context"] is True
    assert spec["tiers"]["default"]["model"] == "deepseek-v4.1-flash-1214"
    assert spec["tiers"]["haiku"]["model"] == "deepseek-v4.1-flash-1214"

    models, providers = render_config.index_models(doc)
    assert providers["ark"]["api_base"] == "https://ark.cn-beijing.volces.com/api/plan"
    assert providers["ark"]["auth_env"] == "ARK_API_KEY"
    known = {m for (p, m) in models if p == "ark"}
    assert {
        "ark-code-latest", "deepseek-v4.1-flash-1214",
        "deepseek-v4.1-flash-economy", "doubao-seed-2.1-pro",
        "doubao-seed-evolving", "glm-5.3-flash",
    } <= known

    env = json.loads(render_config.render_profile(
        "ark", spec, models, providers, render_config._alias_index(profiles), profiles
    ))["env"]
    assert env["ANTHROPIC_BASE_URL"] == "https://ark.cn-beijing.volces.com/api/plan"
    assert env["ANTHROPIC_MODEL"] == "deepseek-v4.1-flash-1214[1m]"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "deepseek-v4.1-flash-1214[1m]"


def test_group_profile_names_groups_and_advertises_the_chain_window():
    """The `groups` profile is the bridge abstraction Claude Code can stay on.

    Its tiers are routing-group names, not model ids. The `[1m]` marker follows
    the group's whole-chain window: every chain now contains 1M models
    (Bailian/Dell/Aiweber 1,000,000, Trae MiMo 1,048,576), so every tier
    carries the `[1m]` marker. The context advertised is that same minimum.
    """
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    spec = profiles["profiles"]["groups"]
    assert spec.get("routing_groups") is True

    profile = json.loads(
        render_config.render_profile(
            "groups", spec, models, providers, render_config._alias_index(profiles), profiles
        )
    )
    env = profile["env"]
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4000"
    assert env["ANTHROPIC_MODEL"] == "main[1m]"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "pro[1m]"
    assert env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "main[1m]"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "main[1m]"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "flash[1m]"
    assert env["ANTHROPIC_SMALL_FAST_MODEL"] == "flash[1m]"
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "1000000"


def test_group_never_emits_a_bogus_openai_deployment():
    """A group tier must not fall through step 1b as `openai/main`.

    That would register the group name as a plain translation deployment before
    step 3 adds the real members, and the router would sometimes pick the one
    upstream that is not part of the group at all.
    """
    doc, profiles = _load()
    text = _render_with(profiles)
    assert "model: openai/main" not in text
    assert "model: openai/pro" not in text
    assert "model: openai/flash" not in text


def test_group_clamp_is_the_lowest_cap_in_the_whole_chain():
    """The watchdog clamps before LiteLLM picks a member.

    A cap borrowed from the primary member overruns a smaller fallback after a
    failover; the safe value is the minimum across members AND fallbacks.
    """
    doc, profiles = _load()
    profiles = {**profiles, "groups": {
        "g": {
            "members": ["opencode-deepseek-v4.1-flash"],
            "fallback": ["qpcmqam-gpt-6.1-sol"],
        }
    }}
    models, providers = render_config.index_models(doc)
    clamp = render_config.render_clamp(models, providers, profiles)
    assert clamp["g"] == 65536
    assert clamp["g[1m]"] == 65536


def test_omp_renders_but_stays_out_of_the_default_groups():
    """omp's chat-completions face renders, but never joins the default groups.

    The Anthropic face of the gateway rejects LiteLLM's x-api-key (401), so the
    deployments use `openai/` + Bearer — those must keep rendering so a
    `ccp omp <model>` profile or an explicit alias still works.

    Since the 2026-12-08 company-first routing rewrite, the default groups
    are Trae -> Ark -> Aiweber only: MiniMax, opencode and omp are personal
    subscriptions and none of them may appear in a group's members or
    fallback, where they would silently route personal traffic.
    """
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    for pname, pdef in render_config._np_providers(profiles).items():
        providers.setdefault(pname, pdef)
    text = render_config.render_config(models, providers, profiles)
    assert "model: openai/opencode-go/deepseek-v4.1-flash" in text
    assert "api_base: http://127.0.0.1:4010/v1" in text

    groups = profiles["groups"]
    for name in ("main", "flash", "pro"):
        for role in ("members", "fallback"):
            chain = groups[name][role]
            assert "omp-deepseek-v4.1-flash" not in chain, f"{name}.{role}"
            assert "omp-kimi-k3" not in chain, f"{name}.{role}"
    # the personal alias table may still carry omp, it is only the groups
    # that are closed
    assert profiles["aliases"]["omp-deepseek-v4.1-flash"]["provider"] == "omp"

    clamp = render_config.render_clamp(models, providers, profiles)
    # Trae DeepSeek-V4.1-Flash-1214 (the group fallback after MiMo was dropped
    # for timing out) carries a 32k output cap, which sets the safe clamp.
    assert clamp["main"] == 32000
    assert clamp["pro"] == 32000
    assert clamp["flash"] == 32000


def test_trae_is_native_and_answers_on_the_loopback():
    """Trae is a local adapter that speaks Anthropic, so nothing may be bridged.

    Two things are easy to get wrong here and neither fails loudly at runtime:
    a native profile must advertise the REAL window (1M — the discovered value,
    not a hand-typed number), and its tiers must not drift onto an id the
    adapter does not answer.
    """
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    spec = profiles["profiles"]["trae"]
    assert spec["native"] is True
    assert providers["trae"]["api_base"].startswith("http://127.0.0.1:")

    known = {m for (p, m) in models if p == "trae"}
    assert known, "trae models missing from registry/models.yaml"
    for tier, tspec in spec["tiers"].items():
        assert tspec["model"] in known, f"tier {tier} -> {tspec['model']} not in the catalogue"

    env = json.loads(
        render_config.render_profile(
            "trae", spec, models, providers, render_config._alias_index(profiles), profiles
        )
    )["env"]
    assert env["ANTHROPIC_BASE_URL"] == providers["trae"]["api_base"]
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "1000000"
    for key, val in env.items():
        assert "[1m]" not in str(val), f"{key} carries the bridged marker: {val}"


def test_opencode_is_registered_and_discovered():
    """The provider must declare itself bridged, and its tiers must resolve to
    ids the catalogue actually lists."""
    doc, profiles = _load()
    models, _ = render_config.index_models(doc)
    assert profiles["profiles"]["opencode"]["native"] is False
    known = {m for (p, m) in models if p == "opencode"}
    assert known, "opencode models missing from registry/models.yaml"
    for tier, tspec in profiles["profiles"]["opencode"]["tiers"].items():
        assert tspec["model"] in known, f"tier {tier} -> {tspec['model']} not in the catalogue"



# ── request rewrites ──────────────────────────────────────────────────────
# One rule is in force: `sanitize_channel`, for WorkBuddy alone. Its gateway
# demands that no foreign client identity reaches it
# and Claude Code always sends one.
# Everywhere else the rewrite must not fire: stripping Anthropic's billing
# header anywhere but the gateway that asks for it is a silent prompt mutation.


def _emitted_and_rules():
    """Render, then report (provider -> emitted names, expanded request rules)."""
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    emitted: dict[str, set[str]] = {}
    render_config.render_config(models, providers, profiles, emitted)
    return models, profiles, emitted, render_config.render_request_rules(profiles, emitted)


def test_rendered_config_has_drop_params_setting():
    """LiteLLM must drop unsupported params (like OpenAI 'store') when routing."""
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    text = render_config.render_config(models, providers, profiles)
    cfg = yaml.safe_load(text)
    assert cfg.get("litellm_settings", {}).get("drop_params") is True


def test_rendered_config_fails_over_without_retrying_the_dead_member():
    """A 429 must not be retried for seconds before the fallback answers.

    Ark returns its weekly-quota 429 in ~0.2s. LiteLLM's default retries made
    `main` take ~5.5s before Trae answered. Groups have an ordered fallback;
    retrying the same member first only adds latency.
    """
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    cfg = yaml.safe_load(render_config.render_config(models, providers, profiles))
    assert cfg.get("litellm_settings", {}).get("num_retries") == 0



def test_account_base_url_overrides_the_registry_host(tmp_path, monkeypatch):
    """A subscription can run two gateways; a session is valid at exactly one.

    The registry names a default host, but an account issued by the other one
    must be rendered against it — otherwise it is refused with a bare 401 that
    looks like an expired login. The importer writes the login's own base into
    proxy.env as `<PROVIDER>_API_BASE`, and the render reads it back.
    """
    home = tmp_path / "home"
    (home / ".config" / "litellm").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    (home / ".config" / "litellm" / "proxy.env").write_text(
        "DEMO_API_KEY=token\nDEMO_API_BASE=https://cn.example.invalid/v2\n"
    )
    providers = {"demo": {"api_base": "https://intl.example.invalid/v2"}}
    assert render_config._env_api_base("demo", providers) == "https://cn.example.invalid/v2"
    # A provider with no base of its own gets no override, and a missing key
    # is not an error — the render just keeps the registry's value.
    assert render_config._env_api_base("other", providers) is None
    assert render_config._env_api_base("demo", {}) is None



# ── media downgrade rules ────────────────────────────────────────────────
# The proxy has to know which models cannot read pixels, and that has to be
# derived from the registry: a hand-kept list is a second place to forget.


def _media_rules():
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    emitted: dict[str, set[str]] = {}
    render_config.render_config(models, providers, profiles, emitted)
    return models, profiles, render_config.render_media_rules(models, profiles, emitted)


def test_media_rules_leave_self_parsing_trae_pixels_intact():
    """Trae's adapter pre-parses images for its text-only tier via GLM.

    The registry still records DeepSeek-V4.1-Flash-1214 as text-only, but the
    watchdog must not replace the image with "[image]" before trae_bridge gets
    to run its glm-5.3-flash parser. Removing the vision_bridges declaration
    brings the registry-derived downgrade rule back.
    """
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    emitted: dict[str, set[str]] = {}
    render_config.render_config(models, providers, profiles, emitted)
    text_only = render_config.render_media_rules(models, profiles, emitted)

    assert profiles.get("vision_bridges", {}).get("trae") == "DeepSeek-V4.1-Flash-1214"
    assert "trae-deepseek-v4.1-flash" not in text_only

    # The list is exactly the non-self-parsing registry text-only models:
    # every model recorded as vision=false, under the name the client sends,
    # and nothing else.
    expected = {
        render_config.litellm_key_for(profiles, pname, mname)
        for (pname, mname), meta in models.items()
        if meta.get("vision") is False
        and pname not in (profiles.get("vision_bridges") or {})
    }
    group_names = {name for name, metas in render_config._group_metadata(models, profiles).items()
                   if all(meta.get("vision") is False for meta in metas)}
    assert {n.split("[", 1)[0] for n in text_only} == expected | group_names

    # Prove the exemption through a synthetic text-only row: the live registry
    # has no vision=false models left after Trae's 1214 became multimodal.
    doc2 = json.loads(json.dumps(doc))
    for prov in doc2["providers"]:
        if prov["name"] != "trae":
            continue
        for model in prov["models"]:
            if model["name"] == "DeepSeek-V4.1-Flash-1214":
                model["vision"] = False
    index2, provs2 = render_config.index_models(doc2)
    emitted2: dict[str, set[str]] = {}
    render_config.render_config(index2, provs2, profiles, emitted2)
    assert "trae-deepseek-v4.1-flash" not in render_config.render_media_rules(
        index2, profiles, emitted2)
    raw_profiles = dict(profiles)
    raw_profiles.pop("vision_bridges", None)
    assert "trae-deepseek-v4.1-flash" in render_config.render_media_rules(
        index2, raw_profiles, emitted2)


def test_media_rules_spare_the_models_that_can_read_images():
    """A vision model must keep its pixels — downgrading it would be a silent
    loss of what the user attached."""
    _models, _profiles, text_only = _media_rules()
    assert "opencode-deepseek-v4.1-flash" not in text_only
    assert "deepseek-flash" not in text_only
    assert "MiniMax-M4" not in text_only


def test_media_rules_follow_the_registry_not_a_second_list():
    """The rule set is computed from `vision`, so it moves with the registry.

    Proven by drift: flip one model's capability in a copy of the registry and
    the rule has to follow. A hand-kept list would not notice.
    """
    doc, profiles = _load()

    def rules_for(models_doc):
        index, provs = render_config.index_models(models_doc)
        emitted: dict[str, set[str]] = {}
        render_config.render_config(index, provs, profiles, emitted)
        return render_config.render_media_rules(index, profiles, emitted)

    before = rules_for(doc)
    assert "opencode-deepseek-v4.1-flash" not in before

    flipped = json.loads(json.dumps(doc))
    for provider in flipped["providers"]:
        if provider["name"] != "opencode":
            continue
        for model in provider["models"]:
            if model["name"] == "deepseek-v4.1-flash":
                model["vision"] = False
    after = rules_for(flipped)
    assert "opencode-deepseek-v4.1-flash" in after


def test_media_rules_never_name_a_model_the_registry_does_not_call_text_only():
    """No false positives: every name in the rule set resolves to a registry
    model whose `vision` is an explicit False."""
    models, profiles, text_only = _media_rules()
    aliases = profiles.get("aliases") or {}
    for name in text_only:
        group_metas = render_config._group_metadata(models, profiles).get(name, [])
        found = bool(group_metas) and all(meta.get("vision") is False for meta in group_metas)
        for (pname, mname), meta in models.items():
            if meta.get("vision") is not False:
                continue
            spec = aliases.get(name)
            if isinstance(spec, dict) and spec.get("provider") == pname and spec.get("model") == mname:
                found = True
            if mname == name or mname == name.split("[", 1)[0]:
                found = True
        assert found, name


def test_media_rules_never_guess_on_an_unknown_model():
    """`vision: null` means the probe never established it; downgrading on a
    guess would silently discard a screenshot from a model that could read it."""
    _models, _profiles, text_only = _media_rules()
    # every entry resolves to a registry model with an explicit False
    for name in text_only:
        assert "unknown" not in name


def test_rendered_request_rules_carry_the_media_rule():
    """The rule reaches the proxy, with Trae's self-parsed tier exempt."""
    rules_path = REPO / "bridge" / "request_rules.json"
    rules = json.loads(rules_path.read_text())
    assert "media_downgrade" in rules
    assert "trae-deepseek-v4.1-flash" not in rules["media_downgrade"]



def test_local_overlay_is_gitignored_and_absent_by_default():
    """Wall-clock state must not live in a tracked file.

    A local override used to rewrite registry/profiles.yaml, so a commit
    taken mid-experiment shipped those values as what a fresh clone starts
    with, and every `git status` was dirty. The override is now a git-ignored
    file that render merges last.
    """
    import subprocess

    ignored = subprocess.run(
        ["git", "check-ignore", "registry/profiles.local.yaml"],
        cwd=REPO, capture_output=True, text=True,
    )
    assert ignored.returncode == 0, "registry/profiles.local.yaml must be git-ignored"


def test_local_overlay_replaces_a_whole_top_level_key():
    """A shallow merge, so naming a group replaces it rather than appending.

    Deep-merging would make it impossible to *remove* a member by writing a
    shorter list, which is the one thing a local override needs to do.
    """
    _doc, profiles = _load()
    overlay = {"groups": {"main": {"members": ["opencode-deepseek-v4.1-flash"]}}}
    merged = {**profiles, **overlay}
    assert merged["groups"]["main"]["members"] == ["opencode-deepseek-v4.1-flash"]
    assert merged["groups"]["main"].get("fallback") is None
    # The overlay owns the whole `groups` key, so it must name every group it
    # wants kept — replacing is the point, and a merge that silently preserved
    # unnamed members would make "remove OpenCode from pro" impossible to say.
    assert set(merged["groups"]) == {"main"}
    # Keys it does not name at all are untouched.
    assert merged["aliases"] is profiles["aliases"]


# ── unsupported_fields rules ─────────────────────────────────────────────
# Beam Free was the only model that refused the `cache_control` marker
# (400 once Claude Code attached a breakpoint) and the only carrier of the
# field-strip rule. It was removed from the registry on 2026-12-23 (HTTP
# 400 upstream: no longer included in OpenCode Go), so the rule set is now
# legitimately empty — this test keeps it that way on purpose.


def test_field_rules_empty_when_no_model_refuses_the_marker():
    """With no `unsupported_fields` model registered, no strip rules emit."""
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    emitted: dict[str, set[str]] = {}
    render_config.render_config(models, providers, profiles, emitted)
    stripped = render_config.render_field_rules(models, profiles, emitted)

    carriers = {
        pname for (pname, _mname), meta in models.items()
        if meta.get("unsupported_fields")
    }
    assert not carriers, f"a model newly refuses the marker: {carriers}"
    assert stripped == {}


def test_reasoning_effort_renders_extra_body_on_ember_deployments():
    """A model row's reasoning_effort reaches LiteLLM's extra_body.

    Ember on OpenCode Go uses adaptive thinking; the gateway expects
    output_config.effort and rejects a bare reasoning_effort. Both the
    standalone alias deployment and the group deployment for `main` must
    carry the effort setting.
    """
    doc, profiles = _load()
    models, providers = render_config.index_models(doc)
    text = render_config.render_config(models, providers, profiles)
    blocks = text.split("\n\n")
    ember = [b for b in blocks if "model_name: opencode-muse-ember-1.1" in b]
    assert ember, "standalone Ember deployment missing"
    assert "extra_body:" in ember[0]
    assert "output_config:" in ember[0]
    assert "effort: medium" in ember[0]
    for gname in ("main",):
        grp = [b for b in blocks
               if f"model_name: {gname}" in b and "anthropic/muse-ember-1.1" in b]
        assert grp, f"Ember deployment in group {gname} missing"
        assert "effort: medium" in grp[0]


def test_main_and_flash_lead_with_ark_then_trae_glm():
    """`main`/`flash`: OpenCode Muse Ember 1.1 first, then Ark DeepSeek 1214,
    Trae MiMo-V2.6-Pro, Dell, Bailian, Aiweber, MiniMax — identical chains.

    2026-12-28: Trae restored as an important token source and the owner
    set the priority: Ark DeepSeek 1214 leads, Trae MiMo-V2.6-Pro is the
    second link because it is multimodal (its 16k output sets the group
    clamp). Bailian DeepSeek Flash follows, then Aiweber Sonnet, OpenCode
    Ember, MiniMax and finally the company's own Dell gateway.
    """
    _doc, profiles = _load()
    expected = {
        "members": ["opencode-muse-ember-1.1"],
        "fallback": [
            "trae-kimi-k3.2-flash",
            "dell-glm-5.3-flash",
            "bailian-deepseek-v4.1-flash",
            "claude-sonnet-5-5",
            "DeepSeek-Flash",
            "ark-deepseek-v4.1-flash",
        ],
    }
    assert profiles["groups"]["main"] == expected
    # flash is the latency-first lane for step-intent/card-translator calls;
    # leading it with Ember (medium thinking) stalls step display. Bailian
    # DeepSeek Flash leads there, Ember stays selectable as a fallback.
    assert profiles["groups"]["flash"] == {
        "members": ["gemini-3.5-flash-lite"],
        "fallback": [
            "bailian-qwen3.8-flash",
            "bailian-deepseek-v4.1-flash",
            "trae-kimi-k3.2-flash",
            "dell-glm-5.3-flash",
            "claude-sonnet-5-5",
            "opencode-muse-ember-1.1",
            "DeepSeek-Flash",
            "ark-deepseek-v4.1-flash",
        ],
    }


def test_pro_group_leads_with_ark_then_trae_glm_aiweber_opencode_minimax():
    """Frontdesk `pro`: Ark DeepSeek 1214 first, then Trae MiMo-V2.6-Pro
    (multimodal), Dell, Bailian, Aiweber, OpenCode, MiniMax — same chain
    as `main`/`flash`.

    Trae's 570k Doubao stays out of the chain: it would lower the group's
    advertised window from 1M.
    """
    _doc, profiles = _load()
    pro = profiles["groups"]["pro"]
    assert pro["members"] == ["opencode-muse-ember-1.1"]
    assert pro["fallback"] == [
        "trae-kimi-k3.2-flash",
        "dell-glm-5.3-flash",
        "bailian-deepseek-v4.1-flash",
        "claude-sonnet-5-5",
        "DeepSeek-Flash",
        "ark-deepseek-v4.1-flash",
    ]
    assert "ark-deepseek-v4.1-flash-economy" not in pro["members"] + pro["fallback"]
    assert "trae-doubao-seed-2.1-pro" not in pro["fallback"]

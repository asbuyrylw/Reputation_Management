"""Unit tests for rep_engine.preflight (no network, no DB, no .env)."""
from __future__ import annotations

import sys

import pytest

from rep_engine import preflight as pf


# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------
class Cur:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row


class Conn:
    """Fake connection. raise_on: substring of SQL that raises."""

    def __init__(self, raise_on=None, row=None):
        self.raise_on = raise_on
        self.row = row
        self.sqls = []
        self.params = []

    def execute(self, sql, params=None):
        self.sqls.append(sql)
        self.params.append(params)
        if self.raise_on and self.raise_on in sql:
            raise RuntimeError("boom: " + self.raise_on)
        return Cur(self.row)


class Db:
    """Callable returning a context manager that yields a fresh/shared Conn."""

    def __init__(self, conns=None, exc=None):
        self.conns = list(conns or [])
        self.exc = exc
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        conn = self.conns[min(self.calls - 1, len(self.conns) - 1)]
        return _Ctx(conn)


class _Ctx:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *a):
        return False


# --------------------------------------------------------------------------
# print helpers
# --------------------------------------------------------------------------
def test_ok_warn_bad_print_markers(capsys):
    pf.ok("a")
    pf.warn("b")
    pf.bad("c")
    out = capsys.readouterr().out
    assert "[OK]" in out and "a" in out
    assert "[! ]" in out and "b" in out
    assert "[X ]" in out and "c" in out
    assert pf.GREEN in out and pf.YEL in out and pf.RED in out


# --------------------------------------------------------------------------
# check_config
# --------------------------------------------------------------------------
def test_check_config_passed_with_no_messages(monkeypatch, capsys):
    monkeypatch.setattr("rep_engine.config.validate_or_explain", lambda: (True, []))
    assert pf.check_config() is True
    out = capsys.readouterr().out
    assert "0. Configuration validation" in out
    assert "configuration valid" in out


def test_check_config_passed_with_messages_marks_ok(monkeypatch, capsys):
    monkeypatch.setattr("rep_engine.config.validate_or_explain",
                        lambda: (True, ["configured engines: openai", "note x"]))
    assert pf.check_config() is True
    out = capsys.readouterr().out
    assert "configured engines: openai" in out
    assert "note x" in out
    assert "[! ]" not in out
    assert "configuration valid" not in out


def test_check_config_failed_warns_but_engines_line_is_ok(monkeypatch, capsys):
    monkeypatch.setattr("rep_engine.config.validate_or_explain",
                        lambda: (False, ["configured engines: none", "missing REP_DB_DSN"]))
    assert pf.check_config() is False
    out = capsys.readouterr().out
    lines = {ln for ln in out.splitlines()}
    engine_line = [ln for ln in lines if "configured engines: none" in ln][0]
    missing_line = [ln for ln in lines if "missing REP_DB_DSN" in ln][0]
    assert "[OK]" in engine_line
    assert "[! ]" in missing_line
    assert "configuration valid" not in out


# --------------------------------------------------------------------------
# check_db
# --------------------------------------------------------------------------
def test_check_db_success(monkeypatch, capsys):
    conn = Conn()
    monkeypatch.setattr(pf.m, "db", Db([conn]))
    monkeypatch.setattr(pf._db, "DB_DSN", "postgres://user:pw@host:5432/dbname")
    assert pf.check_db() is True
    out = capsys.readouterr().out
    assert "connected: host:5432/dbname" in out
    assert "pw" not in out
    assert "core tables present" in out
    joined = " ".join(conn.sqls)
    assert "SELECT 1" in joined
    for t in ("businesses", "audit_runs", "answers"):
        assert f"FROM {t} LIMIT 1" in joined


def test_check_db_connect_failure(monkeypatch, capsys):
    monkeypatch.setattr(pf.m, "db", Db(exc=RuntimeError("no route")))
    monkeypatch.setattr(pf._db, "DB_DSN", "postgres://u:p@h/d")
    assert pf.check_db() is False
    out = capsys.readouterr().out
    assert "cannot connect to REP_DB_DSN" in out
    assert "no route" in out
    assert "core tables" not in out


def test_check_db_select_one_failure(monkeypatch, capsys):
    monkeypatch.setattr(pf.m, "db", Db([Conn(raise_on="SELECT 1")]))
    monkeypatch.setattr(pf._db, "DB_DSN", "postgres://u:p@h/d")
    assert pf.check_db() is False
    assert "cannot connect to REP_DB_DSN" in capsys.readouterr().out


def test_check_db_missing_tables(monkeypatch, capsys):
    conns = [Conn(), Conn(raise_on="FROM answers")]
    monkeypatch.setattr(pf.m, "db", Db(conns))
    monkeypatch.setattr(pf._db, "DB_DSN", "postgres://u:p@h/d")
    assert pf.check_db() is False
    out = capsys.readouterr().out
    assert "connected: h/d" in out
    assert "core tables missing" in out
    assert "alembic upgrade head" in out


def test_check_db_dsn_without_at_sign(monkeypatch, capsys):
    monkeypatch.setattr(pf.m, "db", Db([Conn()]))
    monkeypatch.setattr(pf._db, "DB_DSN", "dbname=x host=y")
    assert pf.check_db() is True
    assert "connected: dbname=x host=y" in capsys.readouterr().out


# --------------------------------------------------------------------------
# check_keys
# --------------------------------------------------------------------------
def _set_keys(monkeypatch, anthropic="", openai="", perplexity="", gemini="", orch="anthropic"):
    monkeypatch.setattr(pf.m, "ANTHROPIC_API_KEY", anthropic)
    monkeypatch.setattr(pf.m, "OPENAI_API_KEY", openai)
    monkeypatch.setattr(pf.m, "PERPLEXITY_API_KEY", perplexity)
    monkeypatch.setattr(pf.m, "GEMINI_API_KEY", gemini)
    monkeypatch.setattr(pf.m, "ORCHESTRATOR", orch)


def test_check_keys_all_configured(monkeypatch, capsys):
    _set_keys(monkeypatch, "k1", "k2", "k3", "k4", orch="anthropic")
    status = pf.check_keys()
    assert status == {"anthropic": True, "openai": True, "perplexity": True, "gemini": True}
    out = capsys.readouterr().out
    assert "2. API keys / orchestrator" in out
    assert "anthropic: configured" in out
    assert "orchestrator = anthropic (key present)" in out
    assert "[X ]" not in out


def test_check_keys_placeholders_are_unset(monkeypatch, capsys):
    _set_keys(monkeypatch, "YOUR_ANTHROPIC_KEY", "YOUR_OPENAI_KEY",
              "YOUR_PERPLEXITY_KEY", "YOUR_GEMINI_KEY", orch="anthropic")
    status = pf.check_keys()
    assert status == {"anthropic": False, "openai": False, "perplexity": False, "gemini": False}
    out = capsys.readouterr().out
    assert "not set (will be skipped)" in out
    assert "no API keys configured" in out
    assert "orchestrator = anthropic but its key is not set" in out


def test_check_keys_orchestrator_key_missing_but_others_present(monkeypatch, capsys):
    _set_keys(monkeypatch, "YOUR_ANTHROPIC_KEY", "sk-real", "", "", orch="anthropic")
    status = pf.check_keys()
    assert status["anthropic"] is False
    assert status["openai"] is True
    out = capsys.readouterr().out
    assert "no API keys configured" not in out
    assert "orchestrator = anthropic but its key is not set" in out


def test_check_keys_unknown_orchestrator(monkeypatch, capsys):
    _set_keys(monkeypatch, "k", "", "", "", orch="mystery")
    pf.check_keys()
    assert "orchestrator = mystery but its key is not set" in capsys.readouterr().out


# --------------------------------------------------------------------------
# probe_engine
# --------------------------------------------------------------------------
class Eng:
    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc
        self.prompts = []

    def answer(self, prompt):
        self.prompts.append(prompt)
        if self.exc is not None:
            raise self.exc
        return self.result


def test_probe_engine_ok(capsys):
    e = Eng({"text": "  ok  "})
    assert pf.probe_engine(e, "lbl") is True
    out = capsys.readouterr().out
    assert "lbl: live response shape verified" in out
    assert "'ok'" in out
    assert e.prompts == ["Reply with the single word: ok."]


def test_probe_engine_truncates_text_to_40(capsys):
    e = Eng({"text": "x" * 100})
    assert pf.probe_engine(e, "lbl") is True
    out = capsys.readouterr().out
    assert "x" * 40 in out
    assert "x" * 41 not in out


def test_probe_engine_failed(capsys):
    e = Eng({"failed": True, "error": "HTTP 401"})
    assert pf.probe_engine(e, "lbl") is False
    out = capsys.readouterr().out
    assert "lbl: call failed -- HTTP 401" in out


def test_probe_engine_skipped_counts_as_true(capsys):
    e = Eng({"skipped": True})
    assert pf.probe_engine(e, "lbl") is True
    assert "lbl: skipped (no key)" in capsys.readouterr().out


@pytest.mark.parametrize("res", [{"text": ""}, {"text": "   "}, {"text": None}, {}])
def test_probe_engine_empty_text(res, capsys):
    assert pf.probe_engine(Eng(res), "lbl") is False
    assert "returned empty text" in capsys.readouterr().out


def test_probe_engine_exception(capsys):
    assert pf.probe_engine(Eng(exc=ValueError("kaput")), "lbl") is False
    assert "lbl: exception -- kaput" in capsys.readouterr().out


def test_probe_engine_failed_takes_precedence_over_skipped(capsys):
    e = Eng({"failed": True, "skipped": True, "error": "e1"})
    assert pf.probe_engine(e, "lbl") is False
    assert "call failed" in capsys.readouterr().out


# --------------------------------------------------------------------------
# check_engines
# --------------------------------------------------------------------------
def _install_engines(monkeypatch, results):
    """results: dict class-attr-name -> result dict. Returns list of called names."""
    called = []

    def make(name):
        class _E:
            def answer(self, prompt):
                called.append(name)
                r = results.get(name, {"text": "ok"})
                if isinstance(r, Exception):
                    raise r
                return r
        return _E

    for attr in ("PerplexityEngine", "OpenAISearchEngine", "AnthropicEngine", "GeminiEngine"):
        monkeypatch.setattr(pf.m, attr, make(attr))
    return called


def test_check_engines_probes_only_configured(monkeypatch, capsys):
    called = _install_engines(monkeypatch, {})
    status = {"perplexity": False, "openai": True, "anthropic": False, "gemini": True}
    assert pf.check_engines(status) is True
    assert called == ["OpenAISearchEngine", "GeminiEngine"]
    out = capsys.readouterr().out
    assert "3. Live engine probes" in out
    assert "openai_search: live response shape verified" in out
    assert "gemini: live response shape verified" in out
    assert "no engine returned a usable response" not in out


def test_check_engines_all_probed_in_order(monkeypatch):
    called = _install_engines(monkeypatch, {})
    status = {"perplexity": True, "openai": True, "anthropic": True, "gemini": True}
    assert pf.check_engines(status) is True
    assert called == ["PerplexityEngine", "OpenAISearchEngine", "AnthropicEngine", "GeminiEngine"]


def test_check_engines_none_configured(monkeypatch, capsys):
    called = _install_engines(monkeypatch, {})
    assert pf.check_engines({}) is False
    assert called == []
    assert "no engine returned a usable response" in capsys.readouterr().out


def test_check_engines_all_fail(monkeypatch, capsys):
    _install_engines(monkeypatch, {
        "PerplexityEngine": {"failed": True, "error": "x"},
        "AnthropicEngine": RuntimeError("y"),
    })
    status = {"perplexity": True, "anthropic": True}
    assert pf.check_engines(status) is False
    out = capsys.readouterr().out
    assert "perplexity: call failed -- x" in out
    assert "anthropic: exception -- y" in out
    assert "no engine returned a usable response" in out


def test_check_engines_one_good_one_bad(monkeypatch):
    _install_engines(monkeypatch, {"PerplexityEngine": {"failed": True, "error": "x"}})
    assert pf.check_engines({"perplexity": True, "gemini": True}) is True


# --------------------------------------------------------------------------
# check_orchestrator_json
# --------------------------------------------------------------------------
def test_orchestrator_json_ok(monkeypatch, capsys):
    seen = {}

    def fake(system, user, *a, **k):
        seen["system"] = system
        seen["user"] = user
        return {"status": "ok"}

    monkeypatch.setattr(pf.m, "orchestrator_json", fake)
    assert pf.check_orchestrator_json() is True
    out = capsys.readouterr().out
    assert "4. Orchestrator structured-output probe" in out
    assert "orchestrator returns parseable JSON" in out
    assert "strict JSON" in seen["system"]
    assert '"status":"ok"' in seen["user"]


def test_orchestrator_json_unexpected(monkeypatch, capsys):
    monkeypatch.setattr(pf.m, "orchestrator_json", lambda *a, **k: {"status": "nope"})
    assert pf.check_orchestrator_json() is False
    out = capsys.readouterr().out
    assert "came back unexpected" in out
    assert "nope" in out


def test_orchestrator_json_empty_dict(monkeypatch, capsys):
    monkeypatch.setattr(pf.m, "orchestrator_json", lambda *a, **k: {})
    assert pf.check_orchestrator_json() is False
    assert "came back unexpected" in capsys.readouterr().out


def test_orchestrator_json_exception(monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("no model")

    monkeypatch.setattr(pf.m, "orchestrator_json", boom)
    assert pf.check_orchestrator_json() is False
    out = capsys.readouterr().out
    assert "orchestrator JSON probe failed: no model" in out


# --------------------------------------------------------------------------
# check_budget
# --------------------------------------------------------------------------
def test_check_budget_with_config_row(monkeypatch, capsys):
    conn = Conn(row={"monthly_budget_usd": 75})
    monkeypatch.setattr(pf.m, "db", Db([conn]))
    monkeypatch.setattr(pf.cost, "month_spend", lambda bid: 12.345)
    assert pf.check_budget(7) is True
    out = capsys.readouterr().out
    assert "5. Budget guard" in out
    assert "monthly budget cap set: $75" in out
    assert "spent this month so far: $12.35" in out or "spent this month so far: $12.34" in out
    assert conn.params == [(7,)]
    assert "business_config" in conn.sqls[0]


def test_check_budget_without_config_row(monkeypatch, capsys):
    monkeypatch.setattr(pf.m, "db", Db([Conn(row=None)]))
    monkeypatch.setattr(pf.cost, "month_spend", lambda bid: 0)
    assert pf.check_budget(1) is True
    out = capsys.readouterr().out
    assert "no business_config row" in out
    assert "spent this month so far: $0.00" in out


def test_check_budget_passes_business_id_to_cost(monkeypatch):
    seen = []
    monkeypatch.setattr(pf.m, "db", Db([Conn(row=None)]))
    monkeypatch.setattr(pf.cost, "month_spend", lambda bid: seen.append(bid) or 1.0)
    pf.check_budget(42)
    assert seen == [42]


def test_check_budget_db_error_is_nonfatal(monkeypatch, capsys):
    monkeypatch.setattr(pf.m, "db", Db(exc=RuntimeError("db down")))
    assert pf.check_budget(1) is True
    out = capsys.readouterr().out
    assert "could not read budget (non-fatal): db down" in out


def test_check_budget_cost_error_is_nonfatal(monkeypatch, capsys):
    monkeypatch.setattr(pf.m, "db", Db([Conn(row=None)]))

    def boom(bid):
        raise RuntimeError("ledger gone")

    monkeypatch.setattr(pf.cost, "month_spend", boom)
    assert pf.check_budget(1) is True
    assert "could not read budget (non-fatal): ledger gone" in capsys.readouterr().out


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def _patch_checks(monkeypatch, db_ok=True, status=None, eng_ok=True, json_ok=True, orch="anthropic"):
    calls = {"engines": 0, "json": 0, "budget": [], "config": 0, "db": 0, "keys": 0}
    if status is None:
        status = {"anthropic": True, "openai": False, "perplexity": False, "gemini": False}

    def cfg():
        calls["config"] += 1
        return True

    def db():
        calls["db"] += 1
        return db_ok

    def keys():
        calls["keys"] += 1
        return status

    def engines(st):
        calls["engines"] += 1
        calls["engines_arg"] = st
        return eng_ok

    def js():
        calls["json"] += 1
        return json_ok

    def budget(bid):
        calls["budget"].append(bid)
        return True

    monkeypatch.setattr(pf, "check_config", cfg)
    monkeypatch.setattr(pf, "check_db", db)
    monkeypatch.setattr(pf, "check_keys", keys)
    monkeypatch.setattr(pf, "check_engines", engines)
    monkeypatch.setattr(pf, "check_orchestrator_json", js)
    monkeypatch.setattr(pf, "check_budget", budget)
    monkeypatch.setattr(pf.m, "ORCHESTRATOR", orch)
    return calls


def _run_main(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["preflight", *args])
    with pytest.raises(SystemExit) as ei:
        pf.main()
    return ei.value.code


def test_main_ready_exits_zero(monkeypatch, capsys):
    calls = _patch_checks(monkeypatch)
    code = _run_main(monkeypatch)
    assert code == 0
    out = capsys.readouterr().out
    assert "First-Live-Run Preflight" in out
    assert "READY" in out and "NOT READY" not in out
    assert calls["budget"] == [1]
    assert calls["config"] == calls["db"] == calls["keys"] == calls["engines"] == calls["json"] == 1


def test_main_business_id_arg(monkeypatch):
    calls = _patch_checks(monkeypatch)
    assert _run_main(monkeypatch, "--business-id", "5") == 0
    assert calls["budget"] == [5]


def test_main_db_failure_not_ready(monkeypatch, capsys):
    _patch_checks(monkeypatch, db_ok=False)
    assert _run_main(monkeypatch) == 1
    assert "NOT READY" in capsys.readouterr().out


def test_main_engine_failure_not_ready(monkeypatch):
    _patch_checks(monkeypatch, eng_ok=False)
    assert _run_main(monkeypatch) == 1


def test_main_json_failure_not_ready(monkeypatch):
    _patch_checks(monkeypatch, json_ok=False)
    assert _run_main(monkeypatch) == 1


def test_main_no_keys_skips_engines_and_json(monkeypatch, capsys):
    status = {"anthropic": False, "openai": False, "perplexity": False, "gemini": False}
    calls = _patch_checks(monkeypatch, status=status)
    assert _run_main(monkeypatch) == 1
    assert calls["engines"] == 0
    assert calls["json"] == 0
    assert calls["budget"] == [1]
    assert "NOT READY" in capsys.readouterr().out


def test_main_orchestrator_key_missing_skips_json(monkeypatch):
    status = {"anthropic": False, "openai": True, "perplexity": False, "gemini": False}
    calls = _patch_checks(monkeypatch, status=status, orch="anthropic")
    assert _run_main(monkeypatch) == 1
    assert calls["engines"] == 1
    assert calls["engines_arg"] == status
    assert calls["json"] == 0


def test_main_invalid_business_id_exits_with_argparse_error(monkeypatch):
    _patch_checks(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["preflight", "--business-id", "abc"])
    with pytest.raises(SystemExit) as ei:
        pf.main()
    assert ei.value.code == 2

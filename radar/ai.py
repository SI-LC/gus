"""One way to call an AI model, whichever provider you picked in Settings.

claude_subscription  Claude Code CLI, logged in with your Claude plan
anthropic_api        Claude Code CLI with your Anthropic API key (no login needed, e.g. on a Pi)
openai_compatible    any /chat/completions endpoint: OpenAI, OpenRouter, Ollama… (no tools)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.request
from datetime import date

from radar import usage
from radar.matching import load_config
from radar.paths import DATA, ROOT
from radar.settings import daily_limit, secret


class BudgetReached(RuntimeError):
    """Today's AI limit is used up; runs resume tomorrow or when the limit is raised."""


class LoginExpired(RuntimeError):
    """The Claude sign-in Gus uses has expired; nothing that needs AI works until you sign in again from the cockpit."""


class LimitReached(BudgetReached):
    """Claude says the allowance on your plan (or your API credit) is used up. Like Gus's own daily limit, nothing that needs
    AI works until it resets, so everything that stops for one stops for the other."""


SIGN_IN = "Sign in again in Settings, AI."
EXPIRED_FLAG = DATA / "login_expired"  # {"since": ..., "notified": date}: there while the last Claude run failed for want of a login
_EXPIRED = re.compile(r"oauth|authenticat|logged in|log in|/login|session expired", re.I)


def login_expired() -> dict | None:
    """When the last Claude run failed because the sign-in had expired, or None when AI last worked."""
    try:
        return json.loads(EXPIRED_FLAG.read_text())
    except (OSError, ValueError):
        return None


def _login_failed(detail: str) -> LoginExpired:
    """Record that the sign-in has expired and push once a day until a run works again."""
    from datetime import datetime
    from radar.notify import notify, cockpit_url
    state = login_expired() or {"since": datetime.now().astimezone().isoformat(timespec="seconds")}
    today = str(date.today())
    if state.get("notified") != today:
        state["notified"] = today
        here = f"{cockpit_url().rstrip('/')}/#settings/ai" if cockpit_url() else ""
        notify("Your Claude sign-in has expired", "", "New roles won't be scored until you sign in again. " + ("Tap to sign in." if here else SIGN_IN), click=here)
    EXPIRED_FLAG.parent.mkdir(parents=True, exist_ok=True)
    EXPIRED_FLAG.write_text(json.dumps(state))
    return LoginExpired(f"Claude sign-in has expired. {SIGN_IN} ({detail.strip()[:200]})")


def login_works():
    """A Claude run (or a fresh sign-in) worked, so the warning comes down."""
    try:
        EXPIRED_FLAG.unlink()
    except OSError:
        pass


# What Claude Code says when a plan's allowance or an account's credit runs out (code.claude.com/docs/en/errors):
# "You've hit your session limit · resets 3:45pm", "...weekly limit", "...Opus limit", "...monthly spend limit",
# "spend limit reached", "Credit balance is too low".
LIMIT_FLAG = DATA / "limit_reached"  # {"since", "says", "notified"}: there while the last Claude run was turned away for a limit
_LIMIT = re.compile(r"hit your [\w' ]*limit|spend limit reached|usage limit reached|credit balance is too low", re.I)


def limit_reached() -> dict | None:
    """When Claude last turned a run away because a limit was reached, and what it said, or None when AI last worked."""
    try:
        return json.loads(LIMIT_FLAG.read_text())
    except (OSError, ValueError):
        return None


def _limit_hit(detail: str) -> LimitReached:
    """Record that Claude's limit is reached, in Claude's own words, and push once a day until a run works again."""
    from datetime import datetime
    from radar.notify import notify, cockpit_url
    says = " ".join(detail.split())[:160]
    state, today = limit_reached(), str(date.today())
    if not state or state.get("day") != today:  # one line a day in the record, however many runs are turned away
        usage.record(kind="limit", says=says)
    state = {**(state or {"since": datetime.now().astimezone().isoformat(timespec="seconds")}), "says": says, "day": today}
    if state.get("notified") != today:
        state["notified"] = today
        here = f"{cockpit_url().rstrip('/')}/#health" if cockpit_url() else ""
        notify("Claude's limit is reached", "", f"Claude says: {says}. New roles won't be scored until it resets. Gus tries again on each run.", click=here)
    LIMIT_FLAG.parent.mkdir(parents=True, exist_ok=True)
    LIMIT_FLAG.write_text(json.dumps(state))
    return LimitReached(f"Claude's limit is reached. Claude says: {says}")


def limit_lifted():
    """A Claude run worked, so the warning comes down."""
    try:
        LIMIT_FLAG.unlink()
    except OSError:
        pass


def check_budget(cfg):
    limit = daily_limit(cfg)  # 0 means no AI runs at all; only the switch in Settings means "no limit"
    if limit is not None and usage.today_cost() >= limit:
        flag = DATA / "budget_notified"
        today = str(date.today())
        if not flag.exists() or flag.read_text() != today:
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.write_text(today)
            from radar.notify import notify
            if limit:
                notify(f"Today's ${limit:g} AI limit is used up", "", "Scoring starts again tomorrow. Raise the limit in Settings, AI.")
            else:
                notify("AI is off", "", "New roles aren't being scored. Turn it on in Settings, AI.")
        raise BudgetReached("AI runs are off: the daily limit is $0" if not limit else f"Daily AI limit of ${limit:g} reached")


# Small answers only: no tools, project files, session history or extended thinking. Thinking alone was 3 of the 10 seconds.
QUICK = ["--strict-mcp-config", "--setting-sources", "", "--no-session-persistence", "--tools", "", "--effort", "low",
         "--system-prompt", "You answer with JSON only."]


class NeedsTools(Exception):
    """The chosen provider can't search the web or edit files."""


def _claude_env(provider):
    env = dict(os.environ)
    if provider == "anthropic_api":
        key = secret("anthropic_api_key")
        if not key:
            raise RuntimeError("Anthropic API key not set (Settings → AI)")
        env["ANTHROPIC_API_KEY"] = key
    else:
        env.pop("ANTHROPIC_API_KEY", None)  # use the subscription login, not a stray key
    return env


def run(prompt: str, task: str = "scoring", tools: list[str] | None = None, timeout: int = 900,
        deny: list[str] | None = None, budget: bool = True, settings: dict | None = None, on_step=None) -> str:
    """task picks the model (scoring | people | agent | quick; anything else, such as links, uses the default). tools are Claude Code tool rules.
    settings are Claude Code settings for this run alone, such as a hook that checks each tool call.
    on_step(tool, input) is called for each tool the run uses, as it uses it (Claude providers only)."""
    cfg = load_config()
    if budget:
        check_budget(cfg)
    provider = cfg.get("ai_provider", "claude_subscription")
    if provider == "openai_compatible":
        if tools:
            raise NeedsTools(f"{task} needs web search and tools, which only the Claude providers have")
        return _openai(prompt, cfg, task)
    model = cfg.get(f"model_{task}", "sonnet")
    args = ["claude", "-p", "--model", model, "--output-format", "json"] if not on_step else \
        ["claude", "-p", "--model", model, "--output-format", "stream-json", "--verbose"]  # one line for each thing it does, the result last
    if tools:
        args += ["--allowedTools", ",".join(tools)]
    if deny:
        args += ["--disallowedTools", ",".join(deny)]
    if settings:
        args += ["--settings", json.dumps(settings)]
    if task == "quick":
        args += QUICK
    where = dict(cwd=tempfile.gettempdir() if task == "quick" else ROOT,
                 env={**_claude_env(provider), "MAX_THINKING_TOKENS": "0"} if task == "quick" else _claude_env(provider))
    out = _stepwise(args, prompt, timeout, on_step, **where) if on_step else \
        subprocess.run(args, input=prompt, capture_output=True, text=True, timeout=timeout, **where)
    try:
        d = json.loads(out.stdout)
    except ValueError:
        d = {}
    if d:
        t = tokens(d)
        usage.record(kind="ai", task=task, provider=provider, model=model, model_id=ran_as(d), cost_usd=d.get("total_cost_usd"),
                     input_tokens=t["fresh"] + t["cache_read"] + t["cache_write"], output_tokens=t["output"],
                     cache_read_tokens=t["cache_read"], cache_write_tokens=t["cache_write"],
                     searches=searches(d), turns=d.get("num_turns"), refused=len(d.get("permission_denials") or []),
                     duration_ms=d.get("duration_ms"), ok=not d.get("is_error"))
    if out.returncode != 0 or d.get("is_error"):
        detail = (d.get("result") or out.stderr or out.stdout).strip()[:300]
        if provider == "claude_subscription" and _EXPIRED.search(detail):
            raise _login_failed(detail)
        if _LIMIT.search(detail):
            raise _limit_hit(detail)
        hint = " (if it says you're not logged in, sign in again from Settings → AI)" if provider == "claude_subscription" else " (check Settings → AI)"
        raise RuntimeError(f"Claude Code failed{hint}: {detail}")
    if provider == "claude_subscription":
        login_works()
    limit_lifted()
    return d.get("result") or out.stdout


def _stepwise(args, prompt, timeout, on_step, **where):
    """Run Claude Code reading what it does line by line, and hand each tool call to on_step as it happens. Answers as
    subprocess.run would, with the run's last line (its result, in the shape `--output-format json` gives) as stdout."""
    late = threading.Event()
    with tempfile.TemporaryFile("w+") as err:
        p = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True, **where)

        def stop():
            late.set()
            p.kill()
        timer = threading.Timer(timeout, stop)
        timer.start()
        result, loose = "", []
        try:
            try:
                p.stdin.write(prompt)
                p.stdin.close()
            except OSError:
                pass  # it stopped before reading the prompt: its exit code and stderr say why
            for line in p.stdout:
                try:
                    d = json.loads(line)
                except ValueError:
                    loose.append(line)
                    continue
                if not isinstance(d, dict):
                    continue
                if d.get("type") == "result":
                    result = line
                elif d.get("type") == "assistant":
                    for b in (d.get("message") or {}).get("content") or []:
                        if isinstance(b, dict) and b.get("type") == "tool_use":
                            try:
                                on_step(b.get("name") or "", b.get("input") or {})
                            except Exception:
                                pass  # keeping the record never stops the run
            code = p.wait()
        finally:
            timer.cancel()
            if p.poll() is None:
                p.kill()
        if late.is_set():
            raise subprocess.TimeoutExpired(args, timeout)
        err.seek(0)
        return subprocess.CompletedProcess(args, code, result or "".join(loose), err.read())


def tokens(reply: dict) -> dict:
    """What a run read and wrote, every model in it counted. The run's own `usage` leaves out the helpers that read pages
    for it, so the per-model counts are used when Claude Code gives them. `cache_read` is the conversation so far, read
    again at each step; `cache_write` is what was new at that step."""
    used = list((reply.get("modelUsage") or {}).values())
    if any("inputTokens" in m for m in used):
        total = lambda k: sum(m.get(k) or 0 for m in used)
        return {"fresh": total("inputTokens"), "cache_read": total("cacheReadInputTokens"),
                "cache_write": total("cacheCreationInputTokens"), "output": total("outputTokens")}
    u = reply.get("usage") or {}
    return {"fresh": u.get("input_tokens") or 0, "cache_read": u.get("cache_read_input_tokens") or 0,
            "cache_write": u.get("cache_creation_input_tokens") or 0, "output": u.get("output_tokens") or 0}


def searches(reply: dict) -> int:
    """Web searches a run made. Claude Code counts them per model and leaves the run's own `server_tool_use` at 0."""
    per_model = sum(m.get("webSearchRequests") or 0 for m in (reply.get("modelUsage") or {}).values())
    return per_model or ((reply.get("usage") or {}).get("server_tool_use") or {}).get("web_search_requests") or 0


def ran_as(reply: dict) -> str | None:
    """The exact model Claude Code says did the work: "sonnet" in Settings means whichever Sonnet is newest, and that changes.
    A run can lean on a second, smaller model for odd jobs, so this is the one that did most of it."""
    used = reply.get("modelUsage") or {}
    return max(used, key=lambda m: used[m].get("costUSD") or 0) if used else None


def _openai(prompt, cfg, task):
    base = cfg.get("openai_base_url", "https://api.openai.com/v1").rstrip("/")
    headers = {"Content-Type": "application/json"}
    if secret("openai_api_key"):
        headers["Authorization"] = f"Bearer {secret('openai_api_key')}"
    body = {"model": cfg.get("openai_model"), "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request(f"{base}/chat/completions", data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=300) as r:
        d = json.load(r)
    u = d.get("usage") or {}
    usage.record(kind="ai", task=task, provider="openai_compatible", model=cfg.get("openai_model"), cost_usd=None,
                 input_tokens=u.get("prompt_tokens"), output_tokens=u.get("completion_tokens"), ok=True)
    return d["choices"][0]["message"]["content"]


def status() -> dict:
    """Is AI ready? For a Claude login this answers in a blink, with no AI used. Anything less clear gets a real test."""
    provider = load_config().get("ai_provider", "claude_subscription")
    if provider == "openai_compatible":
        return test()
    if not shutil.which("claude"):
        return {"ok": False, "reply": "Claude Code isn't installed on this machine."}
    if provider == "anthropic_api":
        return test() if secret("anthropic_api_key") else {"ok": False, "reply": "No API key yet."}
    if login_expired():  # `claude auth status` still says yes with a saved login that no longer refreshes
        return {"ok": False, "reply": f"Your Claude sign-in has expired. {SIGN_IN}"}
    try:
        out = subprocess.run(["claude", "auth", "status"], capture_output=True, text=True, timeout=8, env=_claude_env(provider))
        return {"ok": bool(json.loads(out.stdout).get("loggedIn")), "reply": "Not logged in to Claude yet."}
    except (OSError, ValueError, subprocess.SubprocessError):
        return test()


_login = None
LOGIN_MINUTES = 10


def login_start() -> dict:
    """Start Claude's own sign-in. With no terminal it gives a link, and the sign-in page gives back a code to paste, so this
    works from the cockpit even on a machine with no browser. Gus never sees your password."""
    global _login
    if not shutil.which("claude"):
        return {"ok": False, "reply": "Claude Code isn't installed on this machine."}
    if _login and _login.poll() is None:
        _login.kill()
    _login = subprocess.Popen(["claude", "auth", "login"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, env=_claude_env("claude_subscription"))
    timer = threading.Timer(LOGIN_MINUTES * 60, _login.kill)  # a sign-in you walked away from doesn't wait for ever
    timer.daemon = True
    timer.start()
    for line in _login.stdout:
        found = re.search(r"https://\S+", line)
        if found:
            return {"ok": True, "url": found[0]}
    return {"ok": False, "reply": "Claude's sign-in didn't start. Try again."}


def login_finish(code: str) -> dict:
    if not (_login and _login.poll() is None):
        return {"ok": False, "reply": "That sign-in has ended. Start again."}
    try:
        _login.stdin.write(code.strip() + "\n")
        _login.stdin.flush()
        _login.wait(timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        _login.kill()
        return {"ok": False, "reply": "That didn't work. Start again and paste the new code."}
    if _login.returncode != 0:
        return {"ok": False, "reply": "Claude didn't accept that code. Start again to get a new one."}
    login_works()
    return status()


def test() -> dict:
    """Small round-trip used by the cockpit's Test connection button."""
    try:
        text = run('Reply with exactly: {"ok": true}', task="scoring", timeout=120, budget=False)
        return {"ok": '"ok"' in text, "reply": text.strip()[:200]}
    except Exception as e:
        return {"ok": False, "reply": str(e)[:300]}

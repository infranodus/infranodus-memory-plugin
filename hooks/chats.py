"""The chats graph: one statement per chat held in a project.

/infranodus-memory:chats builds a graph (chats-<project>) in which every
statement describes one chat with the agent and ends with a way back to it,
so the user can see which concepts recur across chats and find a past one.
The agent writes the statements and uploads them through the InfraNodus MCP
tools; this module does the parts that need the machine:

    digest(cwd)   reads the project's session transcripts, writes a short
                  digest of every chat that is new or has grown, and tells
                  the agent where it is
    check(cwd)    checks the statements the agent wrote, before the upload
    done(cwd)     records them, so the next run covers only what is new

Nothing here is sent anywhere. Local state, per project, in
~/.infranodus/chats/<project>/:
    digests.json     the chats of this run, for the agent to read
    statements.json  written by the agent: the statements of this run
    state.json       every chat already in the graph: its statement, tags and
                     the transcript size it was written from

A chat is one transcript: Claude Code's <session id>.jsonl in the project's
transcript folder, or a Codex rollout whose session_meta names the folder.
"""

import json
import os
import re
import time

import excerpt

GRAPH_PREFIX = "chats-"
GRAPH_NAME_MAX = 28
# The API cuts a statement at 1000 characters and at every line break, and
# stores the parts as separate statements.
STATEMENT_MAX = 1000
TAGS_MAX_PER_STATEMENT = 2
TAGS_MAX_PER_GRAPH = 12
CHATS_PER_RUN = 40
DIGEST_CHARS = 4000
PROMPT_CHARS = 500
PROMPT_SHORT_CHARS = 160
ANSWER_CHARS = 500
TIME_BUDGET_S = 25.0  # the command hook is stopped at 40 s
ENTITIES_SHOWN = 150
CLAUDE_LINK = "https://claude.ai/code/session_"
BRIDGE_PREFIX = "cse_"
RETENTION_DEFAULT_DAYS = 30

WIKILINK = re.compile(r"\[\[([^\[\]]+)\]\]")


def graph_name(project):
    slug = re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9]+", "-", project.lower())).strip("-")
    return (GRAPH_PREFIX + (slug or "project")[: GRAPH_NAME_MAX - len(GRAPH_PREFIX)]).rstrip("-")


def chats_dir(home, project):
    return os.path.join(home, "chats", re.sub(r"[^A-Za-z0-9._-]", "-", project))


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Transcripts
# ---------------------------------------------------------------------------


def claude_transcripts(folder):
    """[(session id, path)] of the Claude Code sessions kept for a folder."""
    try:
        names = [n for n in os.listdir(folder) if n.endswith(".jsonl")]
    except OSError:
        return []
    return [(n[: -len(".jsonl")], os.path.join(folder, n)) for n in names]


def codex_transcripts(cwd):
    """[(session id, path)] of the Codex rollouts started in cwd."""
    root = os.path.join(
        os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex"),
        "sessions",
    )
    real = os.path.realpath(cwd)
    found = []
    for folder, _dirs, names in os.walk(root):
        for name in names:
            if not (name.startswith("rollout-") and name.endswith(".jsonl")):
                continue
            path = os.path.join(folder, name)
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    meta = json.loads(f.readline() or "{}")
            except (OSError, ValueError):
                continue
            payload = meta.get("payload") if isinstance(meta, dict) else None
            if not isinstance(payload, dict) or meta.get("type") != "session_meta":
                continue
            if os.path.realpath(payload.get("cwd") or "") == real:
                found.append((payload.get("id") or payload.get("session_id") or name[len("rollout-"): -len(".jsonl")], path))
    return found


def _claude_turns(lines):
    """(turns, title, bridge id, first timestamp, last timestamp).

    Tool calls and their results are most of a transcript and say nothing a
    one-paragraph description needs, so those lines are not even parsed."""
    turns, title, bridge, first, last = [], "", "", "", ""
    for line in lines:
        if '"tool_use_id"' in line or '"type":"tool_use"' in line:
            continue
        if '"type":"user"' not in line and '"type":"assistant"' not in line \
                and '"ai-title"' not in line and '"bridge-session"' not in line:
            continue
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if not isinstance(o, dict):
            continue
        t = o.get("type")
        if t == "ai-title":
            title = o.get("aiTitle") or title
            continue
        if t == "bridge-session":
            bridge = o.get("bridgeSessionId") or bridge
            continue
        if t not in ("user", "assistant") or o.get("isSidechain") or o.get("isMeta") or o.get("isCompactSummary"):
            continue
        stamp = o.get("timestamp") or ""
        content = (o.get("message") or {}).get("content")
        texts = [content] if isinstance(content, str) else [
            b.get("text", "") for b in content or []
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        for text in texts:
            if not text.strip():
                continue
            if t == "user":
                if text.lstrip().startswith(excerpt.NOT_A_PROMPT):
                    continue
                turns.append({"prompt": text, "answer": ""})
            elif turns:
                turns[-1]["answer"] = text  # the last text of a turn is its answer
            else:
                continue
            first = first or stamp
            last = stamp or last
    return turns, title, bridge, first, last


def _codex_turns(lines):
    turns, first, last = [], "", ""
    stamps = []
    for line in lines[:1] + lines[-1:]:
        try:
            stamps.append(json.loads(line).get("timestamp") or "")
        except (ValueError, AttributeError):
            stamps.append("")
    first, last = (stamps + ["", ""])[:2]
    for kind, data in excerpt.events_codex(lines):
        if kind == "prompt":
            turns.append({"prompt": data, "answer": ""})
        elif kind == "text" and turns:
            turns[-1]["answer"] = data
    return turns, "", "", first, last


def _is_command(prompt):
    return prompt.lstrip().startswith("/") and "\n" not in prompt.strip()


def _body(turns):
    """The chat as USER / AGENT lines within DIGEST_CHARS. The prompts say
    what a chat was about, so they are kept the longest: answers go first
    (from the middle), then the prompts are shortened, and of a chat that is
    still too long an even sample of prompts across its whole length is kept,
    not only its start and end."""
    n = len(turns)

    def fits(blocks):
        return sum(len(b) + 2 for b in blocks) <= DIGEST_CHARS

    def render(prompt_chars, with_answer):
        blocks = []
        for i, turn in enumerate(turns):
            block = "USER: %s" % excerpt.clip(turn["prompt"], prompt_chars)
            if turn["answer"] and with_answer(i):
                block += "\nAGENT: %s" % excerpt.clip(turn["answer"], ANSWER_CHARS)
            blocks.append(block)
        return blocks

    attempts = (
        (PROMPT_CHARS, lambda i: True),
        (PROMPT_CHARS, lambda i: i < 2 or i >= n - 3),
        (PROMPT_CHARS, lambda i: i == n - 1),
        (PROMPT_SHORT_CHARS, lambda i: False),
    )
    for prompt_chars, with_answer in attempts:
        blocks = render(prompt_chars, with_answer)
        if fits(blocks):
            return "\n\n".join(blocks)
    shown = max(2, DIGEST_CHARS // (PROMPT_SHORT_CHARS + 10))
    picked = sorted({round(i * (n - 1) / (shown - 1)) for i in range(shown)})
    while not fits([blocks[i] for i in picked]) and len(picked) > 2:
        picked.pop(len(picked) // 2)
    return "[%d of the chat's %d prompts, spread evenly]\n\n" % (len(picked), n) + "\n\n".join(
        blocks[i] for i in picked)


def digest_of(session_id, path):
    """The digest of one chat, or None when it holds no prompt."""
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    codex = excerpt.transcript_format(lines) == "codex"
    turns, title, bridge, first, last = _codex_turns(lines) if codex else _claude_turns(lines)
    if not turns:
        return None
    if bridge:
        way_back = CLAUDE_LINK + (bridge[len(BRIDGE_PREFIX):] if bridge.startswith(BRIDGE_PREFIX) else bridge)
    elif codex:
        way_back = "Codex session %s" % session_id
    else:
        way_back = "claude --resume %s" % session_id
    return {
        "session": session_id,
        "client": "codex" if codex else "claude-code",
        "title": excerpt.redact(title or excerpt.clip(turns[0]["prompt"], 80)),
        "started": first,
        "ended": last,
        "wayBack": way_back,
        "prompts": len(turns),
        # A chat of slash commands only: fold several into one statement, or skip.
        "trivial": all(_is_command(t["prompt"]) for t in turns),
        "body": excerpt.redact(_body(turns)),
    }


# ---------------------------------------------------------------------------
# The three steps
# ---------------------------------------------------------------------------


def _vocabulary(state):
    tags, entities = {}, {}
    for entry in state.get("sessions", {}).values():
        for tag in entry.get("tags") or []:
            tags[tag] = tags.get(tag, 0) + 1
        for name in set(WIKILINK.findall(entry.get("statement") or "")):
            entities[name] = entities.get(name, 0) + 1
    by_use = lambda counts: [k for k, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))]
    return by_use(tags), by_use(entities)


def _retention_note(oldest_started):
    """Claude Code deletes transcripts that had no activity for
    cleanupPeriodDays (30 unless set), and with them the chats."""
    settings = _read_json(os.path.join(os.path.expanduser("~"), ".claude", "settings.json"), {})
    days = settings.get("cleanupPeriodDays")
    if isinstance(days, (int, float)) and days > RETENTION_DEFAULT_DAYS:
        return ""
    return (
        "Claude Code keeps transcripts for %d days after their last activity (cleanupPeriodDays in "
        "~/.claude/settings.json), so older chats are already gone%s. Tell the user and offer to raise it."
        % (days if isinstance(days, (int, float)) else RETENTION_DEFAULT_DAYS,
           " (the oldest here started %s)" % oldest_started[:10] if oldest_started else "")
    )


def digest(cwd, project, home, transcripts_folder):
    started = time.time()
    folder = chats_dir(home, project)
    state = _read_json(os.path.join(folder, "state.json"), {})
    known = state.get("sessions", {})
    sessions = claude_transcripts(transcripts_folder) + codex_transcripts(cwd)
    if not sessions:
        return (
            "No session transcripts for %s on this machine (looked in %s and in Codex's sessions), "
            "so there are no past chats to graph. Only this chat can be added: describe it from the conversation."
            % (project, transcripts_folder)
        )
    pending, unchanged, empty, left = [], 0, 0, 0
    for session_id, path in sorted(sessions, key=lambda s: os.path.getmtime(s[1])):
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        before = known.get(session_id)
        if before and before.get("size") == size:
            unchanged += 1
            continue
        if len(pending) >= CHATS_PER_RUN or time.time() - started > TIME_BUDGET_S:
            left += 1
            continue
        try:
            entry = digest_of(session_id, path)
        except OSError:
            continue
        if not entry:
            empty += 1
            continue
        entry["size"] = size
        if before and before.get("statement"):
            entry["status"] = "continued"
            entry["previousStatement"] = before["statement"]
            entry["previousTags"] = before.get("tags") or []
        else:
            entry["status"] = "new"
        pending.append(entry)
    pending.sort(key=lambda e: e["started"])
    digests_path = os.path.join(folder, "digests.json")
    _write_json(digests_path, {"project": project, "graph": graph_name(project), "chats": pending})
    statements_path = os.path.join(folder, "statements.json")
    try:
        os.remove(statements_path)  # the statements of an earlier run
    except OSError:
        pass
    tags, entities = _vocabulary(state)
    new = sum(1 for e in pending if e["status"] == "new")
    lines = [
        "Project: %s. Chats graph: %s." % (project, graph_name(project)),
        "Chats to describe in this run: %d new, %d continued since they were added (%d of them slash commands only). "
        "Already in the graph and unchanged: %d.%s%s"
        % (new, len(pending) - new, sum(1 for e in pending if e["trivial"]), unchanged,
           " Without any prompt, left out: %d." % empty if empty else "",
           " Not read in this run: %d; run the command again after this one is done." % left if left else ""),
    ]
    if not pending:
        lines.append("Nothing to add: the graph is up to date." if unchanged else "There is nothing to describe.")
        return "\n".join(lines)
    lines += [
        "Digests (read this file): %s" % digests_path,
        "Write the statements to: %s" % statements_path,
        "Tags in use (%d of at most %d): %s" % (len(tags), TAGS_MAX_PER_GRAPH, ", ".join(tags) or "none yet"),
        "Entity names in use (%d%s): %s" % (
            len(entities), ", the %d most used shown" % ENTITIES_SHOWN if len(entities) > ENTITIES_SHOWN else "",
            ", ".join(entities[:ENTITIES_SHOWN]) or "none yet"),
    ]
    note = _retention_note(pending[0]["started"]) if not known else ""
    if note:
        lines.append(note)
    return "\n".join(lines)


def _load_run(folder):
    digests = _read_json(os.path.join(folder, "digests.json"), {}).get("chats") or []
    written = _read_json(os.path.join(folder, "statements.json"), {})
    return {d["session"]: d for d in digests}, written


def _problems(pending, written, state):
    """(errors, warnings) for the statements the agent wrote."""
    errors, warnings = [], []
    statements = written.get("statements")
    if not isinstance(statements, list) or not statements:
        return ["statements.json holds no \"statements\" list."], warnings
    covered = set(written.get("skipped") or [])
    tags_in_use = set(_vocabulary(state)[0])
    for i, item in enumerate(statements):
        where = "statement %d" % (i + 1)
        text = item.get("statement") if isinstance(item, dict) else None
        ids = item.get("sessions") if isinstance(item, dict) else None
        tags = item.get("tags") if isinstance(item, dict) else None
        if not isinstance(text, str) or not text.strip() or not isinstance(ids, list) or not ids:
            errors.append("%s needs \"sessions\" (a list of session ids) and \"statement\"." % where)
            continue
        unknown = [s for s in ids if s not in pending]
        if unknown:
            errors.append("%s names sessions that are not in this run's digests: %s" % (where, ", ".join(unknown)))
        covered.update(ids)
        if len(text) > STATEMENT_MAX:
            errors.append("%s is %d characters; the limit is %d (shorten it by %d)." % (
                where, len(text), STATEMENT_MAX, len(text) - STATEMENT_MAX))
        if "\n" in text.strip() or "\r" in text.strip():
            errors.append("%s has a line break; a statement is one paragraph." % where)
        if not isinstance(tags, list) or not 1 <= len(tags) <= TAGS_MAX_PER_STATEMENT:
            errors.append("%s needs one or two tags." % where)
        else:
            tags_in_use.update(tags)
        if excerpt.redact(text) != text:
            errors.append("%s holds something that looks like a key or secret; leave it out." % where)
        ways_back = [pending[s]["wayBack"] for s in ids if s in pending]
        if ways_back and not any(w in text for w in ways_back):
            warnings.append("%s does not end with its way back (%s)." % (where, ways_back[0]))
        if len(set(WIKILINK.findall(text))) < 2:
            warnings.append("%s names fewer than two [[entities]]." % where)
    missing = [s for s in pending if s not in covered]
    if missing:
        errors.append("Not in any statement and not under \"skipped\": %s" % ", ".join(missing))
    if len(tags_in_use) > TAGS_MAX_PER_GRAPH:
        errors.append("%d different tags with these statements; the graph takes at most %d: %s" % (
            len(tags_in_use), TAGS_MAX_PER_GRAPH, ", ".join(sorted(tags_in_use))))
    return errors, warnings


def check(project, home):
    folder = chats_dir(home, project)
    pending, written = _load_run(folder)
    if not pending:
        return "No digests for %s: run /infranodus-memory:chats first." % project
    state = _read_json(os.path.join(folder, "state.json"), {})
    errors, warnings = _problems(pending, written, state)
    if errors:
        return "Not ready to upload. Fix these in statements.json and check again:\n" + "\n".join(
            "- %s" % e for e in errors + warnings)
    statements = written["statements"]
    continued = [s for s in statements if any(pending[i]["status"] == "continued" for i in s["sessions"])]
    lines = [
        "Ready to upload to %s: %d statements, the longest %d characters."
        % (graph_name(project), len(statements), max(len(s["statement"]) for s in statements)),
        "New (create_knowledge_graph): %d. Continued (update_statements, matched by previousStatement): %d."
        % (len(statements) - len(continued), len(continued)),
    ]
    return "\n".join(lines + ["- %s" % w for w in warnings])


def done(project, home):
    folder = chats_dir(home, project)
    pending, written = _load_run(folder)
    state_path = os.path.join(folder, "state.json")
    state = _read_json(state_path, {})
    errors, _ = _problems(pending, written, state) if pending else (["There are no digests."], [])
    if errors:
        return "Nothing recorded: the statements do not pass the check (run `chats check`)."
    sessions = state.setdefault("sessions", {})
    for item in written["statements"]:
        for session_id in item["sessions"]:
            entry = pending[session_id]
            sessions[session_id] = {
                "size": entry["size"],
                "started": entry["started"],
                "ended": entry["ended"],
                "wayBack": entry["wayBack"],
                "statement": item["statement"],
                "tags": item["tags"],
            }
    for session_id in written.get("skipped") or []:
        if session_id in pending:
            sessions[session_id] = {"size": pending[session_id]["size"], "skipped": True}
    state["project"], state["graph"] = project, graph_name(project)
    _write_json(state_path, state)
    for name in ("digests.json", "statements.json"):
        try:
            os.remove(os.path.join(folder, name))
        except OSError:
            pass
    described = sum(1 for e in sessions.values() if e.get("statement"))
    return "Recorded. %s now covers %d chats of %s; their statements are kept in %s." % (
        graph_name(project), described, project, state_path)

#!/usr/bin/env python3
"""InfraNodus memory: hook runtime and the /infranodus-memory:* commands.

Standard library only, so it starts fast and needs nothing installed.

    memory.py hook-prompt     UserPromptSubmit hook (stdin: the hook JSON)
    memory.py hook-file       PostToolUse hook on Read / Edit / Write (stdin:
                              the hook JSON): the learnings that name the
                              opened file, from the session's local copy
    memory.py hook-flush      PreCompact / SessionEnd hook (stdin: the hook
                              JSON): starts the upload worker and returns
    memory.py hook-command    UserPromptExpansion hook (stdin: the hook JSON):
                              the user typed /infranodus-memory:<command>;
                              does what needs the API key and hands the
                              result to the agent as context
    memory.py ingest-worker   (detached) trims the new part of the session,
                              uploads it to /api/v1/ingest, retries the queue
    memory.py off|on|status|save|forget-last|recall QUERY|optimize|dream|remember
                              the same commands from a shell, for the project
                              in cwd (clients without the expansion hook)
    memory.py chats [check|done]
                              the chats graph (hooks/chats.py): digest the
                              project's chats, check the statements written
                              from them, record them after the upload

The API key is optional and has one source: the plugin's settings. Claude Code
hands every plugin option to the plugin's hooks as CLAUDE_PLUGIN_OPTION_*, and
leaves the variable out when the user left the option empty. The key is read
from no other variable and from no file, and it is only ever sent to
infranodus.com or to a server on this machine. Without a key the hooks send
nothing; the commands then work through the InfraNodus MCP tools the agent has
(the user's InfraNodus connector), which need no key here. Clients without
plugin settings (Codex, Grok Build) go through codex/key.py.

Clients: Claude Code and Codex run the same hooks.json and send the same
snake_case payload (session_id, cwd, prompt, transcript_path); Grok Build
loads Claude Code plugins and sends camelCase (hookEventName, sessionId,
cwd, workspaceRoot) plus GROK_* variables. normalize_event() makes them one
shape and detect_client() names the client, which every API call carries.
Grok ignores a hook's stdout, so for it the recall block is also written to
<project>/.grok/rules/infranodus-memory.md, a rules file Grok always loads.

The hook never slows Claude down or gets in its way (design doc, "Performance:
never slow the agent down"): it does work only on the first prompt of a
session and on the first one after a compaction, calls /api/v1/recall once
with a 4 s timeout (2 s when the recall setting is graph or words, see
recall_mode), and on any failure prints nothing and exits 0. The file hook
makes no call at all: it reads the file map that recall left on disk.

Local state lives in ~/.infranodus/ (design doc, "Where memory state lives"):
    memory.json     {"off": [projects], "told": [projects], "keyWarned": bool,
                     "toldNoKey": [projects told once how to add a key],
                     "reported": {project: last session reported as saved}}
    sessions/<id>   one empty file per session that already had its recall
    sessions/<id>.compacted   the session was compacted: its next prompt
                    gets a recall again, and the "save learnings as you go"
                    instruction
    sessions/<id>.files.json  the files the project's learnings name, with
                    those learnings, and what this session was already shown
    uploaded/<id>   the transcript line up to which the session was uploaded
    queue/*.json    uploads that failed, retried by the next worker
    timings.log     one line per hook run, rotated
    recalls.log     one JSON line per recall: what asked for it, how the
                    server answered and what the agent was given, rotated
The server stores no on/off state: a project listed in "off" is skipped here
before anything is sent.
"""

import json
import os
import sys
import time

CLIENT = "claude-code"  # set from detect_client() when a hook or worker starts
CLIENTS = ("claude-code", "codex", "grok")
GROK_RULES_FILE = os.path.join(".grok", "rules", "infranodus-memory.md")
DEFAULT_API_BASE = "https://infranodus.com/api/v1"
RECALL_TIMEOUT_S = 2.0
COMMAND_TIMEOUT_S = 15.0  # a typed command may wait; a prompt may not
COMMAND_PREFIX = "infranodus-memory:"
COMMANDS = ("off", "on", "status", "save", "forget-last", "recall", "optimize", "dream", "remember", "chats")
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
INGEST_TIMEOUT_S = 30.0
MIN_EXCERPT_CHARS = 500  # less than this carries nothing worth an AI call
QUEUE_MAX_AGE_S = 7 * 24 * 3600
QUEUE_MAX_ITEMS = 20
SESSION_MARKER_MAX_AGE_S = 7 * 24 * 3600
TIMINGS_MAX_BYTES = 256 * 1024
RECALLS_MAX_BYTES = 512 * 1024
RECALL_LOG_PROMPT_CHARS = 300
RECALL_LOG_ITEM_CHARS = 120
PROJECT_MARKERS = (
    ".git",
    "package.json",
    "pyproject.toml",
    "setup.py",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "Gemfile",
    "composer.json",
    ".obsidian",
    os.path.join("infranodus", "manifest.json"),
)


# ---------------------------------------------------------------------------
# Local state
# ---------------------------------------------------------------------------


def home_dir():
    return os.environ.get("INFRANODUS_HOME") or os.path.join(
        os.path.expanduser("~"), ".infranodus"
    )


def settings_path():
    return os.path.join(home_dir(), "memory.json")


def load_settings():
    """A missing or unreadable file means the defaults: on, nobody told."""
    try:
        with open(settings_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings(data):
    os.makedirs(home_dir(), exist_ok=True)
    tmp = settings_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, settings_path())


def listed(settings, key, project):
    return project in (settings.get(key) or [])


def set_listed(settings, key, project, present):
    items = [p for p in (settings.get(key) or []) if p != project]
    if present:
        items.append(project)
    settings[key] = sorted(items)


def first_prompt_of_session(session_id):
    """True once per session: leaves a marker file, prunes old ones."""
    if not session_id:
        return False
    folder = os.path.join(home_dir(), "sessions")
    os.makedirs(folder, exist_ok=True)
    safe = "".join(c for c in session_id if c.isalnum() or c in "-_")[:80]
    marker = os.path.join(folder, safe or "unknown")
    if os.path.exists(marker):
        return False
    open(marker, "w").close()
    if hash(safe) % 20 == 0:  # prune now and then, not on every session
        cutoff = time.time() - SESSION_MARKER_MAX_AGE_S
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                pass
    return True


def log_timing(event, project, started, outcome):
    try:
        path = os.path.join(home_dir(), "timings.log")
        if os.path.exists(path) and os.path.getsize(path) > TIMINGS_MAX_BYTES:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as f:
            f.write(
                "%s\t%s\t%s\t%dms\t%s\n"
                % (
                    time.strftime("%Y-%m-%dT%H:%M:%S"),
                    event,
                    project or "-",
                    (time.time() - started) * 1000,
                    outcome,
                )
            )
    except Exception:
        pass


def recalls_log_path():
    return os.path.join(home_dir(), "recalls.log")


def _clipped(text, limit):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def log_recall(trigger, project, session_id, started, **details):
    """One JSON line per recall, so what recall does can be read back: what
    asked for it (first prompt, compaction, a file), how the server answered
    and what the agent was given. Stays on this machine."""
    try:
        path = recalls_log_path()
        if os.path.exists(path) and os.path.getsize(path) > RECALLS_MAX_BYTES:
            os.replace(path, path + ".1")
        entry = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "trigger": trigger,
            "project": project,
            "session": session_id or "",
            "ms": int((time.time() - started) * 1000),
        }
        entry.update({k: v for k, v in details.items() if v not in (None, "", [])})
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Clients
# ---------------------------------------------------------------------------


def detect_client(event=None):
    """Which agent runs the hook. Grok sets GROK_* variables and sends
    camelCase; Codex sets PLUGIN_ROOT (next to CLAUDE_PLUGIN_ROOT) and adds
    turn_id / model to the payload; Claude Code is the default."""
    forced = (os.environ.get("INFRANODUS_CLIENT") or "").strip().lower()
    if forced in CLIENTS:
        return forced
    env = os.environ
    if env.get("GROK_HOOK_EVENT") or env.get("GROK_SESSION_ID") or env.get("GROK_PLUGIN_ROOT"):
        return "grok"
    if isinstance(event, dict) and any(k in event for k in ("hookEventName", "sessionId", "workspaceRoot")):
        return "grok"
    if env.get("PLUGIN_ROOT") or env.get("CODEX_HOME"):
        return "codex"
    if isinstance(event, dict) and ("turn_id" in event or "model" in event):
        return "codex"
    return "claude-code"


def normalize_event(event):
    """One payload shape for every client: snake_case keys, with the Grok
    camelCase keys and GROK_* variables folded in."""
    event = dict(event) if isinstance(event, dict) else {}
    for camel, snake in (
        ("sessionId", "session_id"),
        ("hookEventName", "hook_event_name"),
        ("transcriptPath", "transcript_path"),
        ("workspaceRoot", "workspace_root"),
        ("lastAssistantMessage", "last_assistant_message"),
    ):
        if camel in event and not event.get(snake):
            event[snake] = event[camel]
    env = os.environ
    if not event.get("session_id"):
        event["session_id"] = env.get("GROK_SESSION_ID") or ""
    if not event.get("hook_event_name"):
        event["hook_event_name"] = env.get("GROK_HOOK_EVENT") or ""
    if not event.get("cwd"):
        event["cwd"] = event.get("workspace_root") or env.get("GROK_WORKSPACE_ROOT") or os.getcwd()
    return event


def write_grok_rules(cwd, block):
    """Grok reads every *.md in <project>/.grok/rules/ at session start and
    ignores a hook's stdout, so the recall goes there too. Rewritten on each
    recall; one file, under 2 KB."""
    path = os.path.join(cwd, GROK_RULES_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(
            "<!-- Generated by the InfraNodus memory plugin on each session's first prompt. "
            "Do not edit; /infranodus-memory:off removes the need for it. "
            "Keep it out of commits with .git/info/exclude if you don't want it in the repo. -->\n\n"
            "# Project memory (InfraNodus)\n\n" + block.strip() + "\n"
        )
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Project identity
# ---------------------------------------------------------------------------


def find_up(start, name, stop):
    path = os.path.abspath(start)
    while True:
        if os.path.exists(os.path.join(path, name)):
            return path
        parent = os.path.dirname(path)
        if parent == path or path == stop:
            return None
        path = parent


def git_remote_name(repo_root):
    """Basename of the origin remote, read from .git/config (no subprocess)."""
    config = os.path.join(repo_root, ".git", "config")
    if not os.path.isfile(config):  # worktree or submodule: .git is a file
        return None
    try:
        with open(config, encoding="utf-8") as f:
            section, url = None, None
            for line in f:
                line = line.strip()
                if line.startswith("["):
                    section = line
                elif section == '[remote "origin"]' and line.startswith("url"):
                    url = line.split("=", 1)[1].strip()
                    break
        if not url:
            return None
        name = url.rstrip("/").replace(":", "/").split("/")[-1]
        return name[:-4] if name.endswith(".git") else name
    except Exception:
        return None


def project_for(cwd):
    """The project name for cwd, or None when cwd isn't a project.

    The git remote's name when there is one, else the folder name of the repo
    (or of the nearest folder with a project marker). The same name an agent
    passes as `project` to get_project_learnings, so both reach one graph.
    Home, temp folders and folders without any project marker are not
    projects: nothing is recalled there.
    """
    if not cwd:
        return None
    home = os.path.expanduser("~")
    real = os.path.realpath(cwd)
    if real == os.path.realpath(home):
        return None
    for tmp in ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders"):
        if real == tmp or real.startswith(tmp + "/"):
            return None
    repo = find_up(cwd, ".git", home)
    if repo:
        return git_remote_name(repo) or os.path.basename(repo)
    for marker in PROJECT_MARKERS[1:]:
        root = find_up(cwd, marker, home)
        if root and os.path.realpath(root) != os.path.realpath(home):
            return os.path.basename(root)
    return None


def excluded(cwd):
    """True when cwd matches the `exclude_paths` setting (globs separated by
    commas or new lines, ~ allowed): nothing is recalled or sent there."""
    raw = os.environ.get("CLAUDE_PLUGIN_OPTION_EXCLUDE_PATHS", "")
    if not raw.strip() or not cwd:
        return False
    import fnmatch

    real = os.path.realpath(cwd)
    for pattern in raw.replace("\n", ",").split(","):
        pattern = pattern.strip()
        if not pattern:
            continue
        pattern = os.path.expanduser(pattern).rstrip("/")
        if fnmatch.fnmatch(real, pattern) or fnmatch.fnmatch(real, pattern + "/*"):
            return True
    return False


def active_project(cwd, settings):
    """The project to work for, or None when memory must not run here."""
    if os.environ.get("INFRANODUS_MEMORY_DISABLE") == "1" or excluded(cwd):
        return None
    project = project_for(cwd)
    if not project or listed(settings, "off", project):
        return None
    return project


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def _setting(value):
    """A plugin setting, or "" when it is unset or arrived unsubstituted (a
    literal ${user_config.x}, or the placeholder Claude Code puts where it
    does not pass a sensitive option on)."""
    value = (value or "").strip()
    if value.startswith("${") or value.startswith("[sensitive option"):
        return ""
    return value


def plugin_key():
    """The API key from the plugin's settings, or "". Claude Code gives the
    plugin's hooks each option the user filled in as CLAUDE_PLUGIN_OPTION_*;
    an option left empty is not passed at all. Nothing else is read: no
    other variable, no file."""
    return _setting(os.environ.get("CLAUDE_PLUGIN_OPTION_API_KEY"))


def api_base():
    """The production API. INFRANODUS_API_BASE overrides it for development."""
    return (_setting(os.environ.get("INFRANODUS_API_BASE")) or DEFAULT_API_BASE).rstrip("/")


def key_allowed_for(url):
    """The key is an InfraNodus credential: it may only reach InfraNodus's
    own hosts or a server on this machine."""
    import urllib.parse

    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host == "infranodus.com" or host.endswith(".infranodus.com") or host in LOOPBACK_HOSTS


def api_settings():
    """(key, base). The key is "" when none is set, and also when the API
    address is not one the key may be sent to, so no caller can send it
    there."""
    base = api_base()
    key = plugin_key()
    if key and not key_allowed_for(base):
        key = ""
    return key, base


SAVE_OPTIONS = ("learnings", "memories", "both")


def save_setting():
    """What uploads keep: both (default), learnings or memories."""
    value = _setting(os.environ.get("CLAUDE_PLUGIN_OPTION_SAVE")).lower()
    return value if value in SAVE_OPTIONS else "both"


PROPOSE_OPTIONS = ("off", "ask", "auto")
PROPOSE_DEFAULT = "ask"
PROPOSE_MAX_PER_PAUSE = 5


def propose_setting():
    """Saving learnings during a session, not only at its end: ask (the
    default: the agent proposes statements and saves the approved ones),
    auto (it saves them and says what it saved) or off."""
    value = _setting(os.environ.get("CLAUDE_PLUGIN_OPTION_PROPOSE")).lower()
    return value if value in PROPOSE_OPTIONS else PROPOSE_DEFAULT


def propose_instruction(project):
    """What the agent is told at the start of a session (and again after a
    compaction) so it saves learnings as the work goes. "" when off."""
    mode = propose_setting()
    if mode == "off":
        return ""
    if mode == "ask":
        at_pause = (
            "At a pause, if anything is worth keeping, show the user at most %d "
            "statements as a numbered list and ask which to save. Save the ones "
            "they approve with the InfraNodus add_project_learnings tool "
            '(project "%s", one type per statement, confirm: true). If the tool '
            "answers that the project is not enabled, ask before enabling it. "
            "Do not propose again what the user declined."
        ) % (PROPOSE_MAX_PER_PAUSE, project)
    else:
        at_pause = (
            "At a pause, if anything is worth keeping, save at most %d statements "
            "with the InfraNodus add_project_learnings tool "
            '(project "%s", one type per statement, confirm: true), then tell the '
            "user in one line how many were saved and list them, so they can ask "
            "you to remove any. If the tool answers that the project is not "
            "enabled, save nothing and say so once."
        ) % (PROPOSE_MAX_PER_PAUSE, project)
    return "\n".join(
        [
            "[infranodus-memory] Saving learnings during this session (project: %s)." % project,
            "While you work, note durable facts about how to work in this project that "
            "a few reads of the code would not show: where something lives, a trap, a "
            "convention, a decision with its reason, a workflow, an open question. Only "
            "what this session verified. Nothing about the user, no secrets, "
            "credentials or host names.",
            "Hold them until a natural pause: a task is finished, a commit is about to "
            "be made, or the user changes subject. Never interrupt work in progress, "
            "and bring them up at most once per pause.",
            at_pause,
            "Each statement: one learning, at most two sentences and 400 characters, "
            "with every important thing it names as a [[wikilink]]: files, functions, "
            "modules, endpoints, services, commands, settings and concepts. Usually "
            "two to four per statement, at least two.",
            "Leave out what is already saved or already in the recalled memory. Having "
            "nothing to save is normal: then say nothing about it. If no InfraNodus "
            "tool is connected, skip all of this silently.",
        ]
    )


def _session_marker(session_id, suffix=""):
    safe = "".join(c for c in (session_id or "") if c.isalnum() or c in "-_")[:80]
    return os.path.join(home_dir(), "sessions", (safe or "unknown") + suffix)


COMPACTED_SUFFIX = ".compacted"


def mark_compacted(session_id):
    """A compaction can drop the recalled memory and the instruction from
    the agent's context: note it, so the next prompt of the session gets
    both again."""
    try:
        os.makedirs(os.path.dirname(_session_marker(session_id)), exist_ok=True)
        open(_session_marker(session_id, COMPACTED_SUFFIX), "w").close()
    except OSError:
        pass


def take_compacted(session_id):
    try:
        os.remove(_session_marker(session_id, COMPACTED_SUFFIX))
        return True
    except OSError:
        return False


def session_started_at(session_id):
    """When the session's first prompt ran (ISO 8601, UTC), or None."""
    try:
        started = os.path.getmtime(_session_marker(session_id))
    except OSError:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))


RECALL_MODES = (
    "words",
    "graph",
    "graph-similarity",
    "graph-similarity-fallback",
    "similarity",
    "similarity-graph",
    "similarity-graph-sim",
    "similarity-graph-sim-span",
    "similarity-wide-graph-sim",
)
RECALL_DEFAULT = "similarity-graph-sim"
# These run a similarity search on the server, which embeds the learnings
# the first time (about 1.5 s on 300 of them), so the hook waits longer.
RECALL_VECTOR_MODES = tuple(m for m in RECALL_MODES if m not in ("words", "graph"))
RECALL_VECTOR_TIMEOUT_S = 4.0


def recall_mode():
    """How the server matches learnings to the prompt: similarity-graph-sim
    (the default: the learnings closest to the prompt in meaning, then the
    ones the graph links to them, closest first), similarity-graph-sim-span
    (the same, following only the links that lead out of the closest four),
    similarity-wide-graph-sim
    (the graph starts from all eight closest, and what it links replaces the
    less close four),
    similarity-graph (the same as the default,
    the linked ones in the graph's order), similarity (the closest only),
    graph-similarity (four through the graph's edges and four by similarity),
    graph-similarity-fallback (the edges, with a similarity search when little
    matched; graph-vector, its earlier name, is read as it), graph (the edges
    only, faster) or words (shared words and entities). A server that does not know
    a mode uses its own default.
    The recall setting picks it; INFRANODUS_RECALL_MODE, when set to one of
    them, comes first (for clients without a settings screen)."""
    for value in (
        os.environ.get("INFRANODUS_RECALL_MODE"),
        os.environ.get("CLAUDE_PLUGIN_OPTION_RECALL"),
    ):
        mode = _setting(value).lower()
        if mode == "graph-vector":
            mode = "graph-similarity-fallback"
        if mode in RECALL_MODES:
            return mode
    return RECALL_DEFAULT


def recall_body(project, prompt, timeout, files=False):
    """`waitMs` tells the server how long this call waits, so it answers by
    word ranking in time instead of being cut off. `files` asks for the map
    of the files the learnings name (see hook_file)."""
    body = {
        "project": project,
        "prompt": prompt,
        "client": CLIENT,
        "mode": recall_mode(),
        "waitMs": int(timeout * 1000),
    }
    if files:
        body["files"] = True
    return body


def recall_timeout():
    if recall_mode() in RECALL_VECTOR_MODES:
        return RECALL_VECTOR_TIMEOUT_S
    return RECALL_TIMEOUT_S


def post(base, key, path, body, timeout):
    """Returns (status, json body or None). Raises on network errors."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
            "X-Infranodus-Client": "memory-plugin",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode("utf-8"))
        except Exception:
            return error.code, None


# ---------------------------------------------------------------------------
# Hook: first prompt of a session
# ---------------------------------------------------------------------------


def no_key_notice(project):
    where = "in /plugin" if CLIENT == "claude-code" else "(see codex/README.md in the plugin folder)"
    return (
        "InfraNodus memory: add an API key %s to turn on automatic memory for %s."
        % (where, project)
    )


def _with_context(output, text):
    """Adds text to what the hook hands the agent, after what is there."""
    if not text:
        return output
    specific = output.setdefault(
        "hookSpecificOutput", {"hookEventName": "UserPromptSubmit", "additionalContext": ""}
    )
    specific["additionalContext"] = "\n\n".join(
        part for part in (specific["additionalContext"], text) if part
    )
    return output


def hook_prompt(event):
    """Returns the hook's JSON output (dict) or None for no output. The
    dict's "outcome" is for the timings log and is not part of the output."""
    settings = load_settings()
    project = active_project(event.get("cwd") or os.getcwd(), settings)
    if not project:
        return None
    if (event.get("prompt") or "").lstrip().startswith("/" + COMMAND_PREFIX):
        return None  # one of the plugin's commands: hook-command answers it
    session_id = event.get("session_id")
    first = first_prompt_of_session(session_id)
    if not first and not take_compacted(session_id):
        return None
    trigger = "first" if first else "compacted"
    started = time.time()

    instruction = propose_instruction(project)
    instructed = lambda output: (
        dict(_with_context(output, instruction), outcome="instructed")
        if instruction
        else output or None
    )

    key, base = api_settings()
    if not key:
        # No key was set: say once per project how to turn automatic memory
        # on, then stay silent. A key that is set but may not be sent to the
        # configured address says nothing here (status explains it).
        if not first or plugin_key() or listed(settings, "toldNoKey", project):
            return instructed({})
        set_listed(settings, "toldNoKey", project, True)
        save_settings(settings)
        return instructed({"systemMessage": no_key_notice(project)})
    prompt = event.get("prompt") or ""
    logged = lambda **details: log_recall(
        trigger,
        project,
        session_id,
        started,
        prompt=_clipped(prompt, RECALL_LOG_PROMPT_CHARS),
        requested=recall_mode(),
        **details
    )
    try:
        status, body = post(
            base,
            key,
            "/recall",
            recall_body(project, prompt, recall_timeout(), files=True),
            recall_timeout(),
        )
    except Exception as error:
        logged(failed=type(error).__name__)
        if not instruction:
            raise
        return instructed({})  # recall failed: the instruction still goes out
    cwd = event.get("cwd") or os.getcwd()

    output = {}
    if status in (401, 403):
        if not settings.get("keyWarned"):
            settings["keyWarned"] = True
            save_settings(settings)
            output["systemMessage"] = (
                "InfraNodus memory: the API key was rejected, so memory is "
                "inactive. Update it with /plugin (infranodus-memory > Configure)."
            )
        return instructed(output)
    if status != 200 or not isinstance(body, dict):
        logged(failed="status %s" % status)
        return instructed({})
    items = [i for i in (body.get("items") or []) if isinstance(i, dict)]
    logged(
        mode=body.get("mode"),
        fallback=body.get("fallback"),
        serverMs=body.get("timings"),
        count=len(items),
        items=[_clipped(i.get("text"), RECALL_LOG_ITEM_CHARS) for i in items],
        gap=body.get("gap"),
    )
    save_file_learnings(session_id, body.get("fileLearnings"), items)
    if settings.get("keyWarned"):
        settings.pop("keyWarned", None)
        save_settings(settings)

    block = body.get("block") or ""
    if block:
        output["hookSpecificOutput"] = {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": block,
        }
        output["outcome"] = "recalled"
        if CLIENT == "grok":
            try:
                write_grok_rules(cwd, block)
            except OSError:
                pass
    _with_context(output, instruction)
    if instruction:
        output.setdefault("outcome", "instructed")
    lines = []
    if not first:
        return output or None
    if not listed(settings, "told", project):
        set_listed(settings, "told", project, True)
        url = body.get("graphUrl") or ""
        lines.append(
            "InfraNodus memory is on for %s%s. "
            "/infranodus-memory:off to stop for this project."
            % (project, (" → " + url) if url else "")
        )
    saved = body.get("saved") or {}
    reported = settings.setdefault("reported", {})
    if saved.get("sessionId") and saved.get("count") and reported.get(project) != saved["sessionId"]:
        reported[project] = saved["sessionId"]
        lines.append(
            "InfraNodus memory saved %d learning%s from your last session in %s "
            "(/infranodus-memory:forget-last to undo)."
            % (saved["count"], "" if saved["count"] == 1 else "s", project)
        )
    if lines:
        save_settings(settings)
        output["systemMessage"] = " ".join(lines)
    return output or None


# ---------------------------------------------------------------------------
# Hook: a file is opened (PostToolUse on Read, Edit, Write)
# ---------------------------------------------------------------------------

FILES_SUFFIX = ".files.json"
FILE_RECALL_ITEMS = 3
FILE_RECALL_MAX_PER_SESSION = 15  # files, so a long session is not flooded


def _load_file_learnings(session_id):
    try:
        with open(_session_marker(session_id, FILES_SUFFIX), encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or not isinstance(state.get("byFile"), dict):
        return None
    return state


def _write_file_learnings(session_id, state):
    path = _session_marker(session_id, FILES_SUFFIX)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def save_file_learnings(session_id, file_learnings, recalled):
    """Keeps the recall's map of files to learnings for hook_file. What the
    recall block already holds counts as shown."""
    if not session_id or not isinstance(file_learnings, dict):
        return
    statements = file_learnings.get("statements")
    by_file = file_learnings.get("byFile")
    if not isinstance(statements, list) or not isinstance(by_file, dict) or not by_file:
        return
    in_block = [" ".join(str(i.get("text") or "").split()) for i in recalled]
    shown = [
        index
        for index, statement in enumerate(statements)
        if isinstance(statement, dict)
        and statement.get("text")
        # The map's texts are clipped by the server; the items are not
        and any(text.startswith(statement["text"].rstrip("…")) for text in in_block)
    ]
    try:
        _write_file_learnings(
            session_id,
            {"statements": statements, "byFile": by_file, "shown": shown, "opened": []},
        )
    except OSError:
        pass


def forget_shown_file_learnings(session_id):
    """After a compaction the agent no longer has what it was shown."""
    state = _load_file_learnings(session_id)
    if not state:
        return
    state["shown"], state["opened"] = [], []
    try:
        _write_file_learnings(session_id, state)
    except OSError:
        pass


def names_file(name, path):
    """True when a learning's file name (`lib/graph.js`, `LazyGraph.jsx`) is
    the opened path or its end. A bare `index.*` names too many files."""
    if "/" not in name and name.startswith("index."):
        return False
    return path == name or path.endswith("/" + name)


def hook_file(event):
    """Returns the hook's JSON output (dict) with the learnings that name
    the opened file, or None. No network: everything comes from the map the
    session's recall saved. A file is answered once per session, and a
    learning is shown once."""
    session_id = event.get("session_id")
    if not session_id or not os.path.exists(_session_marker(session_id, FILES_SUFFIX)):
        return None
    tool_input = event.get("tool_input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    if not isinstance(path, str) or not path:
        return None
    path = path.replace(os.sep, "/")
    state = _load_file_learnings(session_id)
    if not state:
        return None
    opened = state.get("opened") or []
    if path in opened or len(opened) >= FILE_RECALL_MAX_PER_SESSION:
        return None
    statements = state.get("statements") or []
    shown = set(state.get("shown") or [])
    names = sorted(
        (n for n in state["byFile"] if names_file(n, path)), key=len, reverse=True
    )
    indexes = []
    for name in names:
        for index in state["byFile"][name]:
            if (
                isinstance(index, int)
                and 0 <= index < len(statements)
                and index not in shown
                and index not in indexes
            ):
                indexes.append(index)
    indexes = indexes[:FILE_RECALL_ITEMS]
    if not indexes:
        return None
    cwd = event.get("cwd") or os.getcwd()
    project = active_project(cwd, load_settings())
    if not project:
        return None
    started = time.time()
    state["opened"] = opened + [path]
    state["shown"] = sorted(shown | set(indexes))
    _write_file_learnings(session_id, state)

    shown_path = path
    root = cwd.replace(os.sep, "/").rstrip("/") + "/"
    if path.startswith(root):
        shown_path = path[len(root):]
    lines = ["[infranodus-memory] Learnings in project memory that name %s:" % shown_path]
    for index in indexes:
        statement = statements[index] if isinstance(statements[index], dict) else {}
        label = "learning: %s" % statement["type"] if statement.get("type") else "learning"
        lines.append("- [%s] %s" % (label, statement.get("text") or ""))
    log_recall(
        "file",
        project,
        session_id,
        started,
        file=shown_path,
        count=len(indexes),
        items=[
            _clipped((statements[i] or {}).get("text"), RECALL_LOG_ITEM_CHARS)
            for i in indexes
        ],
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": event.get("hook_event_name") or "PostToolUse",
            "additionalContext": "\n".join(lines),
        }
    }


# ---------------------------------------------------------------------------
# Hook: session upload (PreCompact, SessionEnd)
# ---------------------------------------------------------------------------


def hook_flush(event):
    """Starts the upload in a detached process and returns at once, so
    compaction and exit never wait on it."""
    cwd = event.get("cwd") or os.getcwd()
    project = active_project(cwd, load_settings())
    if project and event.get("hook_event_name") == "PreCompact":
        mark_compacted(event.get("session_id"))
        forget_shown_file_learnings(event.get("session_id"))
    if os.environ.get("INFRANODUS_MEMORY_DISABLE_CAPTURE") == "1":
        return
    if not project or not api_settings()[0]:
        return
    transcript = event.get("transcript_path") or ""
    if not transcript or not os.path.isfile(transcript):
        return
    import subprocess

    subprocess.Popen(
        [
            sys.executable,
            os.path.abspath(__file__),
            "ingest-worker",
            transcript,
            event.get("session_id") or "",
            cwd,
            event.get("hook_event_name") or "",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=dict(os.environ, INFRANODUS_CLIENT=CLIENT),
    )


def _safe(session_id):
    return "".join(c for c in session_id if c.isalnum() or c in "-_")[:80]


def _queue_dir():
    return os.path.join(home_dir(), "queue")


def _upload(base, key, item):
    """'done', 'retry' (network, 429, 5xx) or 'drop' (refused for good)."""
    try:
        status, _ = post(
            base,
            key,
            "/ingest",
            {
                "project": item["project"],
                "excerpt": item["excerpt"],
                "sessionId": item["sessionId"],
                "client": CLIENT,
                "save": item.get("save") or "both",
                **(
                    {"sessionStartedAt": item["sessionStartedAt"]}
                    if item.get("sessionStartedAt")
                    else {}
                ),
            },
            INGEST_TIMEOUT_S,
        )
    except Exception:
        return "retry"
    if status in (200, 202):
        return "done"
    # 404: the server doesn't have /ingest yet (an older or restarting
    # server), so keep the upload for later instead of losing it.
    if status in (404, 429) or status >= 500:
        return "retry"
    return "drop"


def _retry_queue(base, key):
    folder = _queue_dir()
    if not os.path.isdir(folder):
        return
    cutoff = time.time() - QUEUE_MAX_AGE_S
    for name in sorted(os.listdir(folder))[:QUEUE_MAX_ITEMS]:
        path = os.path.join(folder, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                continue
            with open(path, encoding="utf-8") as f:
                item = json.load(f)
            outcome = _upload(base, key, item)
            if outcome == "retry":
                return  # still failing: leave the rest for later
            os.remove(path)
        except Exception:
            try:
                os.remove(path)
            except OSError:
                pass


def ingest_worker(transcript, session_id, cwd, event_name):
    """Upload the part of the session not uploaded yet. Returns an outcome
    word for the timings log."""
    settings = load_settings()
    project = active_project(cwd, settings)
    key, base = api_settings()
    if not project or not key or not session_id:
        return "skipped"
    _retry_queue(base, key)

    folder = os.path.join(home_dir(), "uploaded")
    os.makedirs(folder, exist_ok=True)
    marker = os.path.join(folder, _safe(session_id))
    lock = marker + ".lock"
    try:  # one worker per session at a time (PreCompact and SessionEnd)
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        if time.time() - os.path.getmtime(lock) < 300:
            return "busy"
    try:
        try:
            with open(marker) as f:
                start = int(f.read().strip() or 0)
        except (OSError, ValueError):
            start = 0
        import excerpt as excerpt_module

        text, end, turns = excerpt_module.build_excerpt(transcript, start)
        if turns == 0 or len(text) < MIN_EXCERPT_CHARS:
            if event_name != "SessionEnd":
                return "too-small"  # keep it for the next upload
            with open(marker, "w") as f:
                f.write(str(end))
            return "too-small"
        item = {
            "project": project,
            "excerpt": text,
            "sessionId": session_id,
            "save": save_setting(),
            # So the server does not count what the agent saved during the
            # session a second time when the upload finds it again
            "sessionStartedAt": session_started_at(session_id),
        }
        outcome = _upload(base, key, item)
        if outcome == "retry":
            os.makedirs(_queue_dir(), exist_ok=True)
            name = "%d-%s-%d.json" % (time.time(), _safe(session_id), start)
            with open(os.path.join(_queue_dir(), name), "w", encoding="utf-8") as f:
                json.dump(item, f)
        with open(marker, "w") as f:
            f.write(str(end))
        return "uploaded" if outcome == "done" else outcome
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Commands: /infranodus-memory:off, :on, :status
# ---------------------------------------------------------------------------


def transcripts_dir(cwd):
    """Where Claude Code keeps this folder's session transcripts:
    ~/.claude/projects/<the path with every non-alphanumeric as '-'>."""
    import re

    root = os.environ.get("INFRANODUS_TRANSCRIPTS") or os.path.join(
        os.path.expanduser("~"), ".claude", "projects"
    )
    return os.path.join(root, re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(cwd)))


def current_transcript(cwd, session_id):
    """(path, session id) of the session to save: the one named by
    --session when Claude Code filled it in, else the folder's most recently
    written transcript, which is the session running the command."""
    folder = transcripts_dir(cwd)
    if session_id and os.path.isfile(os.path.join(folder, session_id + ".jsonl")):
        return os.path.join(folder, session_id + ".jsonl"), session_id
    try:
        files = [
            os.path.join(folder, n) for n in os.listdir(folder) if n.endswith(".jsonl")
        ]
    except OSError:
        files = []
    if not files:
        return codex_transcript(cwd)
    newest = max(files, key=os.path.getmtime)
    return newest, os.path.basename(newest)[: -len(".jsonl")]


def codex_transcript(cwd):
    """The newest Codex rollout started in cwd (its session_meta line names
    the cwd), under $CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl."""
    root = os.path.join(
        os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex"),
        "sessions",
    )
    real = os.path.realpath(cwd)
    best = None
    for folder, _dirs, names in os.walk(root):
        for name in names:
            if not (name.startswith("rollout-") and name.endswith(".jsonl")):
                continue
            path = os.path.join(folder, name)
            try:
                mtime = os.path.getmtime(path)
                if best and mtime <= best[0]:
                    continue
                with open(path, encoding="utf-8", errors="replace") as f:
                    meta = json.loads(f.readline() or "{}")
                payload = meta.get("payload") or {}
                if meta.get("type") == "session_meta" and os.path.realpath(payload.get("cwd") or "") == real:
                    best = (mtime, path, payload.get("id") or payload.get("session_id") or name[len("rollout-"):-len(".jsonl")])
            except (OSError, ValueError):
                continue
    return (best[1], best[2]) if best else (None, None)


def save_now(cwd, transcript=None, session_id=None):
    """/infranodus-memory:save: upload the part of the current session not
    uploaded yet, as the session-end hook would. It stays counted, so the
    session end sends only what comes after. The hook passes the session's
    transcript; from a shell it is looked up."""
    started = time.time()
    settings = load_settings()
    project = active_project(cwd, settings)
    if not project:
        return (
            "InfraNodus memory isn't running here (it's off for this project, "
            "the folder is excluded, or it isn't a project), so nothing was saved."
        )
    if not api_settings()[0]:
        return (
            "%s Nothing was uploaded. Save what this session learned with the "
            "InfraNodus tools instead: add_project_learnings, project \"%s\"."
            % (no_key_line(), project)
        )
    if not (transcript and session_id and os.path.isfile(transcript)):
        transcript, session_id = current_transcript(
            cwd, _setting(os.environ.get("INFRANODUS_SESSION_ID"))
        )
    if not transcript:
        return "Couldn't find this session's transcript, so nothing was saved."
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    outcome = ingest_worker(transcript, session_id, cwd, "Manual")
    log_timing("save", project, started, outcome)
    graph = "learn-" + project
    return {
        "uploaded": (
            "Sent this session to InfraNodus (saving: %s). Learnings appear in %s "
            "within about a minute%s; the next session here says how many were saved."
            % (
                save_setting(),
                graph,
                ", and facts about clients or subjects, if any, in their memory-<topic> graphs"
                if save_setting() != "learnings"
                else "",
            )
        ),
        "too-small": "Nothing new to save since the last save (or too little to be worth it).",
        "retry": "InfraNodus couldn't be reached; the upload is queued and retried automatically.",
        "drop": "InfraNodus refused the upload (check the API key in /plugin; /infranodus-memory:status shows what is set).",
        "busy": "An upload for this session is already running; try again in a moment.",
    }.get(outcome, "Nothing was saved (%s)." % outcome)


def learnings_graph_name(project):
    """learn-<slug>, as the app names it (lib/memory/core.js)."""
    import re

    slug = re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9]+", "-", project.lower())).strip("-")
    return ("learn-" + (slug or "project")[: 28 - len("learn-")]).rstrip("-")


def list_memory_graphs(project):
    """The memory graphs /optimize and /dream work on from this project: its learnings
    graph, every topic memory graph, and personal memory. Returns a printable
    list, or an explanation."""
    key, base = api_settings()
    if not key:
        return "%s List the memory graphs with the InfraNodus list_graphs tool." % no_key_line()
    try:
        status, body = post(base, key, "/listGraphs", {"query": ""}, COMMAND_TIMEOUT_S)
    except Exception as error:
        return "Couldn't reach InfraNodus: %s" % error
    if status != 200 or not isinstance(body, list):
        return "InfraNodus refused the graph list (%s)." % status
    own = learnings_graph_name(project)
    rows = []
    for graph in body:
        name = graph.get("contextName") or ""
        if str(graph.get("contextType", "")).upper() != "MEMORY":
            continue
        if name == own:
            rows.append((0, "- %s: learnings for this project (project name: %s)" % (name, project)))
        elif name.startswith("memory-"):
            rows.append((1, "- %s: topic memory (topic: %s)" % (name, name[len("memory-"):])))
        elif name.startswith("personal-"):
            rows.append((2, "- %s: personal memory" % name))
    if not rows:
        return "No memory graphs yet for %s." % project
    return "Memory graphs for %s:\n%s" % (project, "\n".join(r for _, r in sorted(rows)))


def claude_memory_files(cwd):
    """Claude Code's own memory for this folder (the auto-memory notes in
    ~/.claude/projects/<folder>/memory/), so /optimize can analyse them too."""
    folder = os.path.join(transcripts_dir(cwd), "memory")
    try:
        files = sorted(
            f for f in os.listdir(folder) if f.endswith(".md") and f != "MEMORY.md"
        )
    except OSError:
        files = []
    if not files:
        return "Claude's own memory for this folder: none."
    return "Claude's own memory for this folder: %d notes in %s" % (len(files), folder)


def session_transcripts(cwd):
    """Where /dream finds the sessions the learnings came from: a learning's
    session-<id> category is the name of its transcript in this folder."""
    folder = transcripts_dir(cwd)
    try:
        count = sum(1 for n in os.listdir(folder) if n.endswith(".jsonl"))
    except OSError:
        count = 0
    if not count:
        return "Session transcripts for this folder: none on this machine."
    return "Session transcripts for this folder: %d in %s (<session id>.jsonl)" % (count, folder)


def no_key_line():
    """Why the API is not used, for the agent to act on."""
    if plugin_key():  # set, but the address is not one the key may reach
        return (
            "The API key is set but not sent: the API address %s is not "
            "infranodus.com or this machine." % api_base()
        )
    return "No API key is set in the plugin's settings."


def project_line(project):
    return "Project: %s (learnings graph: %s)" % (project, learnings_graph_name(project))


def last_runs(project):
    """When the hooks last recalled and uploaded for the project, read from
    timings.log: (recall, upload), each "time outcome" or ""."""
    recall = upload = ""
    try:
        with open(os.path.join(home_dir(), "timings.log"), encoding="utf-8") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 5 or parts[2] != project:
                    continue
                when = parts[0].replace("T", " ")[:16]
                if parts[1] == "prompt" and parts[4] != "skipped":
                    recall = "%s (%s)" % (when, parts[4])
                elif parts[1] in ("upload", "save"):
                    upload = "%s (%s)" % (when, parts[4])
    except OSError:
        pass
    return recall, upload


def status_text(project, settings):
    off = listed(settings, "off", project)
    key, base = api_settings()
    if os.environ.get("INFRANODUS_MEMORY_DISABLE") == "1":
        automatic = "inactive: INFRANODUS_MEMORY_DISABLE is set"
    elif off:
        automatic = "inactive: memory is off for this project (/infranodus-memory:on turns it on)"
    elif not key:
        automatic = "inactive: " + (
            no_key_line() if plugin_key()
            else "no API key. Add one in /plugin to turn it on" if CLIENT == "claude-code"
            else "no API key (see codex/README.md in the plugin folder)"
        )
    elif settings.get("keyWarned"):
        automatic = "inactive: InfraNodus rejected the API key at the last recall. Update it in /plugin"
    else:
        automatic = (
            "active: recall at the first prompt of a session, after a compaction "
            "and when a file the learnings name is opened; saving at its end"
        )
        if os.environ.get("INFRANODUS_MEMORY_DISABLE_CAPTURE") == "1":
            automatic = "recall only: INFRANODUS_MEMORY_DISABLE_CAPTURE is set, so no session is sent"
    recall, upload = last_runs(project)
    lines = [
        project_line(project),
        "Memory: %s for this project (settings: %s)" % ("off" if off else "on", settings_path()),
        "API key: %s" % ("set" if plugin_key() else "not set"),
        "Automatic memory: %s" % automatic,
        "Commands: recall, optimize, dream, remember and save work through the InfraNodus "
        "MCP tools when the agent has them; with an API key, recall, save and "
        "forget-last also work without them",
        "Last recall: %s" % (recall or "none yet"),
        "Last upload: %s" % (upload or "none yet"),
        "Recall log: %s" % recalls_log_path(),
        "Client: %s" % CLIENT,
        "Saves: %s" % save_setting(),
        "Recall: %s" % recall_mode(),
        "During a session: %s"
        % {
            "off": "nothing is saved until it ends",
            "ask": "the agent proposes learnings at pauses and saves the ones you approve",
            "auto": "the agent saves learnings at pauses and says what it saved",
        }[propose_setting()],
    ]
    if base != DEFAULT_API_BASE:
        lines.append("API address: %s" % base)
    return "\n".join(lines)


# First word of /infranodus-memory:recall and :dream that asks for the ideas a
# dream brought in from outside the memory (category `transcend`).
TRANSCEND_WORD = "transcend"


def recall_now(project, query):
    """/infranodus-memory:recall when a key is set: the same /recall call the
    first prompt makes, for the user's query, so recall also works when the
    agent has no InfraNodus tools."""
    lines = [project_line(project)]
    key, base = api_settings()
    if not key:
        lines.append("%s Look it up with the InfraNodus tools." % no_key_line())
        return "\n".join(lines)
    query = (query or "").strip()
    if query.split(" ", 1)[0].lower() == TRANSCEND_WORD:
        # The API recall never returns transcend ideas, so there is nothing
        # to add here: the skill reads them with the InfraNodus tools.
        lines.append(
            "Transcend ideas are not part of the recall through the API. "
            "Read them with the InfraNodus tools."
        )
    elif query:
        try:
            status, body = post(
                base, key, "/recall",
                recall_body(project, query, COMMAND_TIMEOUT_S),
                COMMAND_TIMEOUT_S,
            )
        except Exception as error:
            status, body = 0, None
            lines.append("Couldn't reach InfraNodus for the recall (%s)." % type(error).__name__)
        if status == 200 and isinstance(body, dict):
            block = (body.get("block") or "").strip()
            lines.append(
                "Recall through the API for \"%s\":\n%s" % (query, block) if block
                else "Recall through the API: nothing in memory matches \"%s\"." % query
            )
        elif status in (401, 403):
            lines.append("InfraNodus rejected the API key (update it in /plugin).")
        elif status:
            lines.append("InfraNodus refused the recall (%s)." % status)
    else:
        lines.append("No query came with the command: use what the user asked in the conversation.")
    lines.append(list_memory_graphs(project))
    return "\n".join(lines)


def forget_last(project):
    key, base = api_settings()
    if not key:
        return (
            "%s forget-last needs the key: it undoes a session the hooks "
            "uploaded, and without a key nothing was uploaded. Learnings saved "
            "by hand can be removed with the InfraNodus delete_statements tool "
            "(graph %s)." % (no_key_line(), learnings_graph_name(project))
        )
    try:
        status, body = post(base, key, "/memory/forget", {"project": project}, COMMAND_TIMEOUT_S)
    except Exception as error:
        return "Couldn't reach InfraNodus: %s" % type(error).__name__
    if status != 200 or not isinstance(body, dict):
        return "InfraNodus refused (%s): %s" % (status, (body or {}).get("error", ""))
    count = body.get("forgotten", 0)
    if not count:
        return body.get("message") or "Nothing to forget for %s." % project
    return "Removed the %d learning%s saved from the last session in %s." % (
        count, "" if count == 1 else "s", project)


def command(name, cwd, args="", event=None):
    """One of the plugin's commands, for the project in cwd. Returns the text
    for the agent to relay or act on. `event` is the hook payload when the
    command came through the expansion hook."""
    project = project_for(cwd)
    if not project:
        return (
            "This folder isn't a project (no git repo or project file found), "
            "so InfraNodus memory doesn't run here and has no memory graph for it."
        )
    event = event or {}
    settings = load_settings()
    if name == "off":
        set_listed(settings, "off", project, True)
        save_settings(settings)
        return (
            "InfraNodus memory is now off for %s on this machine: nothing is "
            "recalled or sent for it. The graph %s is kept; "
            "/infranodus-memory:on turns memory back on."
            % (project, learnings_graph_name(project))
        )
    if name == "on":
        set_listed(settings, "off", project, False)
        save_settings(settings)
        return "InfraNodus memory is on for %s again." % project
    if name == "save":
        return save_now(cwd, event.get("transcript_path"), event.get("session_id"))
    if name == "forget-last":
        return forget_last(project)
    if name == "recall":
        return recall_now(project, args)
    if name in ("optimize", "graphs"):
        return "\n\n".join(
            [project_line(project), list_memory_graphs(project), claude_memory_files(cwd)]
        )
    if name == "dream":
        return "\n\n".join(
            [project_line(project), list_memory_graphs(project), session_transcripts(cwd)]
        )
    if name == "remember":
        return project_line(project)
    if name == "chats":
        import chats

        step = args.strip().split(" ")[0]
        if step == "check":
            return chats.check(project, home_dir())
        if step == "done":
            return chats.done(project, home_dir())
        return chats.digest(cwd, project, home_dir(), transcripts_dir(cwd))
    return status_text(project, settings)


def hook_command(event):
    """UserPromptExpansion: the user typed /infranodus-memory:<command>.

    A command (a skill) is never given the API key, so the part of a command
    that needs it runs here, where Claude Code provides the plugin's
    settings, and reaches the agent as context next to the skill's text.
    Returns (hook JSON output or None, command name)."""
    name = event.get("command_name") or ""
    args = event.get("command_args") or ""
    if not name:  # a client that sends only the typed line
        typed = (event.get("prompt") or "").strip()
        if typed.startswith("/"):
            name, _, args = typed[1:].partition(" ")
    if not name.startswith(COMMAND_PREFIX):
        return None, ""
    name = name[len(COMMAND_PREFIX):]
    if name not in COMMANDS:
        return None, ""
    text = command(name, event.get("cwd") or os.getcwd(), args, event)
    output = {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptExpansion",
            "additionalContext": "[infranodus-memory] Result of /infranodus-memory:%s "
            "from the plugin's hook:\n%s" % (name, text),
        }
    }
    return output, name


def main():
    global CLIENT
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "hook-prompt":
        started = time.time()
        project, outcome = None, "skipped"
        try:
            event = normalize_event(json.load(sys.stdin))
            CLIENT = detect_client(event)
            project = project_for(event.get("cwd") or os.getcwd())
            result = hook_prompt(event)
            if result:
                outcome = result.pop("outcome", "notice")
                sys.stdout.write(json.dumps(result))
        except Exception as error:  # never block or disturb the prompt
            outcome = "error:%s" % type(error).__name__
        log_timing("prompt", project, started, outcome)
        return 0
    if action == "hook-file":
        started = time.time()
        try:
            event = normalize_event(json.load(sys.stdin))
            CLIENT = detect_client(event)
            result = hook_file(event)
            if result:
                sys.stdout.write(json.dumps(result))
                log_timing(
                    "file", project_for(event.get("cwd") or os.getcwd()), started, "recalled"
                )
        except Exception as error:  # never disturb the tool call
            log_timing("file", None, started, "error:%s" % type(error).__name__)
        return 0
    if action == "hook-flush":
        started = time.time()
        outcome = "started"
        try:
            event = normalize_event(json.load(sys.stdin))
            CLIENT = detect_client(event)
            hook_flush(event)
        except Exception as error:
            outcome = "error:%s" % type(error).__name__
        log_timing("flush", None, started, outcome)
        return 0
    if action == "hook-command":
        started = time.time()
        project, outcome = None, "skipped"
        try:
            event = normalize_event(json.load(sys.stdin))
            CLIENT = detect_client(event)
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            result, name = hook_command(event)
            if result:
                project = project_for(event.get("cwd") or os.getcwd())
                sys.stdout.write(json.dumps(result))
                outcome = name
        except Exception as error:  # the command still runs, without the hook's part
            outcome = "error:%s" % type(error).__name__
        log_timing("command", project, started, outcome)
        return 0
    if action == "ingest-worker" and len(sys.argv) >= 6:
        started = time.time()
        CLIENT = detect_client()
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            outcome = ingest_worker(*sys.argv[2:6])
        except Exception as error:
            outcome = "error:%s" % type(error).__name__
        log_timing("upload", project_for(sys.argv[4]), started, outcome)
        return 0
    if action in COMMANDS or action == "graphs":
        CLIENT = detect_client()
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        print(command(action, os.getcwd(), " ".join(sys.argv[2:])))
        return 0
    print(
        "usage: memory.py hook-prompt | hook-file | hook-flush | hook-command | "
        + " | ".join(COMMANDS),
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

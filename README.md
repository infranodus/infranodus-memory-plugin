# InfraNodus Graph Memory plugin

The `infranodus-memory` plugin: memory for coding agents, stored as InfraNodus
knowledge graphs in your own account. Because memory is a graph, recall is
GraphRAG (it follows the links between concepts by hop distance, so it also
finds learnings reachable only through an intermediate concept) and can say
what the memory is missing.

It works in two ways:

- **Commands, through your InfraNodus connector.** `/infranodus-memory:recall`,
  `:save`, `:remember`, `:optimize` and `:dream` use the InfraNodus MCP tools
  you already have connected. No setup, no API key.
- **Automatic memory, with an optional API key.** On the first prompt of a
  session it recalls what earlier sessions learned about the project; at the
  end of a session it saves new learnings.

The plugin brings no MCP server of its own, so it never hides or duplicates
the InfraNodus connector or server you have.

## What is sent and when

Without an API key the plugin sends nothing by itself. The commands only do
what you ask, through your InfraNodus connector.

With an API key:

- **First prompt of a session:** that prompt and the project name, to recall
  related learnings. Later prompts send nothing.
- **End of a session and before a compaction:** a trimmed excerpt of the
  session (your prompts, Claude's final answers, failed tool calls, files
  edited, commands that worked). Secrets and `<private>…</private>` text are
  removed before it leaves your machine.
- **Where it goes:** to infranodus.com only, into graphs in your own
  InfraNodus account (`learn-<project>`, and `memory-<topic>` for facts about
  clients or subjects). The key is sent nowhere else.
- **Not sent:** anything from your home folder, temp folders, folders without
  a git repo or project file, and folders listed in `exclude_paths`.
- **Turning it off:** `/infranodus-memory:off` for one project;
  `INFRANODUS_MEMORY_DISABLE=1` for everything;
  `INFRANODUS_MEMORY_DISABLE_CAPTURE=1` keeps recall but sends no sessions;
  removing the key in `/plugin` stops all of it.
- **Kept on your machine,** in `~/.infranodus/`: which projects are off, which
  sessions were recalled and uploaded, uploads waiting for a retry, and a
  timing log. The key is not stored there.
- **The chats graph** (`/infranodus-memory:chats`) reads the session
  transcripts of the project on your machine and writes short, redacted
  digests of them to `~/.infranodus/chats/`. The hook sends none of it: only
  the one-paragraph statements Claude writes from the digests go to your
  InfraNodus account, through the connector, when you run the command.

## Install

### Claude Code

```
/plugin marketplace add infranodus/plugins
/plugin install infranodus-memory@infranodus-plugins
```

No setup is required. Connect the InfraNodus connector (claude.ai Settings →
Connectors, or `claude mcp add --transport http infranodus https://mcp.infranodus.com`)
and the commands work. The install dialog offers three optional fields; leave
them empty, or enter an API key from https://infranodus.com/api-access to turn
on automatic memory. You can add or remove the key later in `/plugin`.

[`infranodus/plugins`](https://github.com/infranodus/plugins) is the marketplace
for InfraNodus plugins; it also lists the core `infranodus` plugin (the
`/infranodus` skill). Straight from this repo instead:
`/plugin marketplace add infranodus/infranodus-memory-plugin`, then
`/plugin install infranodus-memory@infranodus-memory`; from a local clone,
`/plugin marketplace add ~/path/to/infranodus-memory-plugin` and the same
install line. The skills have their own marketplace,
[`infranodus/skills`](https://github.com/infranodus/skills).

### Other clients (experimental)

Claude Code is the supported client. The same files also load in Codex
(OpenAI) and Grok Build (xAI); that support is built on their published hook
formats and not tested against every release. See
[`codex/README.md`](https://github.com/infranodus/infranodus-memory-plugin/blob/master/codex/README.md)
in the repository.

## What automatic memory does

With an API key set:

- **On the first prompt of a session** in a project, it sends the prompt and
  the project name to InfraNodus (`/api/v1/recall`) and gives Claude up to 5
  related learnings from the project's `learn-<project>` graph: the direct
  matches, then learnings linked to them through a shared concept, plus at most
  one gap the memory doesn't cover. Up to two of the five are learnings a
  dream marked `core`, given whatever the prompt is. Later prompts send
  nothing.
- **After a compaction**, the next prompt gets a recall again, for that
  prompt, because a compaction drops what was recalled before.
- **When Claude reads or edits a file that learnings name**, it is given up
  to 3 of them, once per file and at most 15 files a session. Nothing is sent
  at that moment: the first prompt's recall brings the list of files the
  project's learnings name, and it is kept on your machine for the session.
- **At the end of a session** (and before a compaction), it trims what
  happened (your prompts, Claude's final answers, failed tool calls, files
  edited, commands that worked; secrets and `<private>…</private>` text
  removed) and sends it to InfraNodus (`/api/v1/ingest`), which extracts the
  durable learnings into `learn-<project>`, creating it the first time. This
  runs in the background and never delays exit or compaction.
- **The next session** tells you once what was saved: "InfraNodus memory
  saved 3 learnings from your last session (/infranodus-memory:forget-last to
  undo)."
- **The first time in a project**, it tells you once: "InfraNodus memory is on
  for `<project>` → graph link."
- **It never slows Claude down:** a 2 s limit on the one call (4 s with the
  default `similarity-graph-sim` recall), which the server is told, so it answers by
  shared words in time when the graph search is slow; on any error or
  timeout it does nothing and says nothing.
- **Without an API key** none of the above runs and nothing is sent. The
  first prompt in a project says once: "InfraNodus memory: add an API key in
  /plugin to turn on automatic memory for `<project>`."
- **Not a project, nothing sent:** your home folder, temp folders and folders
  without a git repo or project file are skipped.

## Commands

| Command | What it does |
|---|---|
| `/infranodus-memory:recall [transcend] <concept or question>` | Look something up in memory mid-session, following the graph's links: for a concept, what it is connected to by hop distance and the learnings on those links; for a question, the most relevant learnings, including ones linked through another concept. Claude also runs it when you ask what memory says about something. With `transcend` first, it lists the transcend ideas instead (see `dream`); they are never recalled otherwise |
| `/infranodus-memory:remember <what>` | Save specific content you name (rules, a list, a fact, a decision) to memory, one statement per item. Claude also runs it when you say "remember this" or "save these to InfraNodus" |
| `/infranodus-memory:save` | Save what this session learned now instead of at its end. Claude also runs it when you ask in plain words ("save what we learned to memory") |
| `/infranodus-memory:optimize [learnings \| <topic> \| claude \| claude-mem \| mem0 \| all]` | Analyse the project's memory with InfraNodus `optimize_knowledge_base`: its InfraNodus learnings and topic graphs, and also Claude's own memory notes, claude-mem or mem0 when present (sent as they are, not stored). Then it proposes statements that bridge the gaps it finds and saves only the ones you approve |
| `/infranodus-memory:dream [transcend] [area or concept]` | Consolidate the project's learnings. Claude replays up to 30 of them, the oldest unchecked ones first, against the repo and the transcripts of the sessions they came from, then shows one plan: which to correct, which to retire as outdated or duplicate, and which few to mark `core` so that every session gets them. It also asks the question that connects the graph's insight clusters (the ones InfraNodus picks for the state of the graph, as highlighted in the app), and answers it from the repo; a question the repo can't answer is saved as an open question. Nothing changes until you approve it. Retired learnings are kept in the graph, left out of recall. Each dream goes on where the last one stopped. With `transcend` first, it also looks outward after consolidating: up to two ideas that link the memory to concepts beyond it. They are unverified, so they are labelled `transcend`, kept out of all recall, and retired by a later dream if no session took them up within 60 days |
| `/infranodus-memory:chats [what to find]` | Build or update a graph of the chats held in this project (`chats-<project>`): one statement per chat with the features and tools it was about as `[[entities]]`, one or two theme tags, and a link back to the chat. Reads the session transcripts on this machine and sends only the statements Claude writes, through the connector. With a question, it finds the chat where something was discussed |
| `/infranodus-memory:forget-last` | Remove the learnings automatic memory saved from the last session |
| `/infranodus-memory:status` | Show the project name, whether memory is on, whether a key is set, whether the InfraNodus tools are available, and which features are active |
| `/infranodus-memory:off`, `:on` | Turn automatic memory off or back on for the current project on this machine. The graph is kept |

What each command needs:

| Command | InfraNodus connector | API key, no connector | Neither |
|---|---|---|---|
| `recall` | works | works when you type the command | asks you to connect the connector |
| `remember`, `optimize`, `dream` | work | need the connector | ask you to connect the connector |
| `save` | works (with a key it uploads the session, otherwise Claude writes the learnings) | works when you type the command | asks you to connect the connector |
| `forget-last` | needs the key | works | says it needs the key |
| `status`, `off`, `on` | work | work | work |

A command is never given the API key. When you type one, a hook of the plugin
does the part that needs the key and hands Claude the result.

They are namespaced, so they don't clash with Claude Code's own `/memory`.

## Settings and local files

- `api_key` (optional): your InfraNodus API key, kept in your system's secure
  store. It turns on automatic memory. Add, change or remove it in `/plugin`.
- `save` (optional): what sessions save. `both` (the default), `learnings`
  (how to work in each project) or `memories` (facts about clients,
  companies, cases, each in its own `memory-<topic>` graph).
- `recall` (optional): how learnings are matched to your first prompt.
  `similarity-graph-sim` (the default: the four learnings closest to your
  prompt in meaning, then up to four the memory graph links to them; the
  hook waits up to 4 s for it), `similarity-graph-sim-span` (the same,
  following only the links that lead out of the closest four),
  `similarity-wide-graph-sim` (the graph
  starts from all eight closest, and what it links replaces the less close
  four), `similarity-wide-graph-sim-nospan` (the same, following every
  link), `similarity-wide-graph-sim-turns` (that start, with one linked learning
  per close learning, kept only next to the one it adds to),
  `similarity-graph` (the same as the default, with the
  linked ones in the graph's order), `similarity` (the eight closest only),
  `graph-vector` (the earlier default: GraphRAG through the graph's
  relations and two hops, plus a similarity search when the prompt matched
  fewer than three learnings directly), `graph` (the relations only:
  faster, a 2 s wait, and nothing is recalled when nothing matches) or
  `words` (shared words and entities).
- `propose` (optional): saving learnings while you work, not only when the
  session ends. `ask` (the default: at a pause in the work, such as a
  finished task or before a commit, Claude proposes up to five learnings
  and saves the ones you approve), `auto` (it saves them and tells you what
  it saved) or `off` (learnings are saved only when the session ends). It works through your InfraNodus connector, with or
  without an API key. What was saved this way is not counted a second time
  when the session is uploaded at its end.
- `exclude_paths` (optional): folders where memory never runs, e.g.
  `~/clients/*, ~/private`.
- `~/.infranodus/memory.json`: the projects turned off and the projects you
  were already told about. Kept outside the project so a setting is never
  committed for your teammates.
- `~/.infranodus/sessions/`, `~/.infranodus/uploaded/`: which sessions already
  had their recall, and how far each was uploaded.
- `~/.infranodus/queue/`: uploads that failed, retried later (kept 7 days).
- `~/.infranodus/chats/<project>/`: for the chats graph, the digests of the
  current run and `state.json`, the statement and tags of every chat already
  in the graph.
- `~/.infranodus/sessions/<id>.files.json`: for a session, the files the
  project's learnings name, with those learnings.
- `~/.infranodus/timings.log`: how long each hook run took.
- `~/.infranodus/recalls.log`: one line per recall, to see what recall does:
  what asked for it (first prompt, compaction, a file), the first 300
  characters of the prompt, how the server answered (the mode, whether it
  fell back to shared words, its timings) and the start of each learning
  given. It stays on your machine.

## Development

```
python3 -m unittest discover -s tests          # hook and command tests (no network)
claude plugin validate . --profile directory   # manifest and plugin directory checks
claude --plugin-dir .                          # load the plugin from this folder
```

For a local InfraNodus server, start Claude Code with
`INFRANODUS_API_BASE=http://localhost:3000/api/v1` in the shell and set the
key in `/plugin`. The key is only sent to infranodus.com or to a server on
this machine; any other address is refused.

`INFRANODUS_RECALL_MODE` (one of the `recall` values) comes before the
`recall` setting, for clients without a settings screen.

- Build plan and tasks: `docs/plan.md` and `docs/todo/` in the
  [repository](https://github.com/infranodus/infranodus-memory-plugin)
- The copy for Anthropic's plugin directory: `scripts/release-directory.sh`
- Design: `mcp-server-infranodus/docs/drafts/infranodus-memory-system.md`

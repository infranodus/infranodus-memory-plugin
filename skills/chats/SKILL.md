---
name: chats
description: Build and keep current a knowledge graph of the chats held with the agent in this project. One statement per chat says what it was about and ends with a link back to it, so the user can see which concepts recur across chats and find a past chat. Use when the user asks to graph their chats or conversations ("build me an InfraNodus graph from all my Claude interactions here", "make a graph of our chats"), to update that graph, or to find the chat where something was discussed. Not for what a session learned about the code, which is /infranodus-memory:save.
argument-hint: "[what to find]"
---

## The block

When the user types this command, the plugin's hook reads the project's session transcripts on this machine and puts a block starting with `[infranodus-memory]` into your context: the project, the graph name (`chats-<project>`), how many chats are new or have continued, the file with their digests, the file to write the statements to, and the tags and entity names the graph already uses.

If no such block is in your context (you started this yourself, or the client has no such hook), run `python3 <plugin root>/hooks/memory.py chats` from the project folder and use its output as the block. The plugin root is the folder two levels above this file. In Codex or Grok Build run `python3 <plugin root>/codex/key.py chats` instead.

Nothing is sent by the hook. The statements reach InfraNodus only through the InfraNodus MCP tools you call. Without those tools, say "Connect the InfraNodus connector to build the chats graph." and stop.

## Finding a chat

If the user asked where something was discussed ($ARGUMENTS, or their question) and the block says the graph is up to date or only this chat is new, skip the build:

- A question or a description: `retrieve_from_knowledge_base` with the graph name and the question as `prompt`. If the right chat is not among the first results, call it once more with `wikilinksMode: "wikilinksAndConcepts"`, which also matches ordinary words.
- "Which chats touched X": `get_node_neighborhood` with the graph name and `node` X.
- Answer with the chat's title, its date and its link or resume command, quoted from the statement. If nothing fits, say so; a chat older than the transcripts kept on this machine is not in the graph.

## Building or updating the graph

1. **Read the digests file.** Each chat has `session`, `title`, `started`, `wayBack` (a link, or the command that resumes it), `status` (`new` or `continued`), `trivial` and `body` (what the user asked, with some of the agent's answers). The body is a trimmed and redacted sample of the chat, not all of it.

2. **Write one statement per chat:**
   - One paragraph of plain sentences, at most 1000 characters with the ending, no line breaks. InfraNodus cuts a longer statement into two.
   - Start with the title as a short sentence, then say what was asked, what was found or built, and what was decided.
   - Mark every feature, page, tool, service, file and concept the statement names as a `[[wikilink]]`. Use a name from the block's list when the thing is already there, in exactly that spelling; add a new name only for something the list lacks, never for a synonym. Write the brackets as you write the sentence, so it still reads as a sentence.
   - End with `Chat from <started, as YYYY-MM-DD>: <wayBack>`.
   - Leave out names of people and customers, figures the user would not want stored, and anything that looks like a key.
   - A `continued` chat: rewrite its `previousStatement` to cover the whole chat and keep its `previousTags` unless the subject changed.
   - `trivial` chats (slash commands only): one statement for several of them on the same subject, or list their sessions under `skipped`.

3. **Tag each statement** with one or two themes from the block's tag list. A graph has at most 12 tags, so a tag is a working area ("billing", "onboarding", "infrastructure"), never the title of one chat. On the first build, choose the whole list after reading all digests. Later, add a tag only when no existing one fits and it would suit several chats.

4. **Write the statements file** at the path the block gives:

   ```json
   {
     "statements": [
       { "sessions": ["<session>"], "statement": "…", "tags": ["…"] }
     ],
     "skipped": ["<session>"]
   }
   ```

   Every chat of the digests is in one statement's `sessions` or under `skipped`.

5. **Check it:** run `python3 <plugin root>/hooks/memory.py chats check` from the project folder. Fix what it lists and run it again until it says the statements are ready. Do not count characters yourself.

6. **On the first build, show the user** the tag list and three of the statements and ask whether to upload. On later runs, upload without asking.

7. **Upload:**
   - New chats: one `create_knowledge_graph` call with `graphName` from the block, `statements`, `categories` (each statement's tags) and `timestamps` (each chat's `started` date), and `wikilinksMode: "wikilinksOnly"`. The same call with the same `graphName` adds to an existing graph. If the tool refuses the size, send two halves.
   - Continued chats: `update_statements` with the graph name, `edits: [{ "match": <previousStatement>, "content": <the new statement> }]` and `confirm: true`. If it finds no match, add the statement with `create_knowledge_graph` instead and tell the user the old one is still in the graph.

8. **Record it:** run `python3 <plugin root>/hooks/memory.py chats done` from the project folder. Without this the next run describes the same chats again.

9. **Tell the user** the graph's name and link, how many chats it covers, the tags, and anything the block said about chats not read in this run or transcripts that were already deleted. If the block says more chats remain, offer to run the command again.

## Without transcripts

When the block says there are no transcripts on this machine (a chat app, or a client that keeps none), only this chat can be added: write its statement from the conversation, with the same rules, and upload it with `create_knowledge_graph`. Say that earlier chats cannot be read from here.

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

- A question or a description: `retrieve_from_knowledge_base` with the graph name and the question as `prompt`. Only the `[[entities]]` of the statements are nodes, so a question matches best when it uses a name from the block's entity list. If the right chat is not among the first results, call it once more with `wikilinksMode: "wikilinksAndConcepts"`, which also matches ordinary words.
- "Which chats touched X": `get_node_neighborhood` with the graph name and `node` X, where X is one of the entity names; for an ordinary word add `wikilinksMode: "wikilinksAndConcepts"`.
- **The search always returns some chats, also when none fits.** Read the statements it returns and name a chat only when its statement is about what was asked. Otherwise say that no chat in the graph covers it, and that the graph holds only this project's chats still kept on this machine: the work may have been done in another project's folder.
- Answer with the chat's title, its date and its link or resume command, quoted from the statement.

## Building or updating the graph

1. **Read the digests file.** Each chat has `session`, `title`, `started`, `wayBack` (a link, or the command that resumes it), `status` (`new` or `continued`), `trivial` and `body` (what the user asked, with some of the agent's answers). The body is a trimmed and redacted sample of the chat, not all of it.

2. **Write one statement per chat:**
   - One paragraph of plain sentences, at most 1000 characters with the ending, no line breaks. InfraNodus cuts a longer statement into two.
   - Start with a title as a short sentence: the chat's `title`, reworded when it is cut off, a branch name, misspelt, or holds a person's or an account's name. Then say what was asked, what was found or built, and what was decided. The body often lacks the agent's answers: when it does not show how something ended, say what was asked and worked on, and do not make up an outcome.
   - Mark every feature, page, tool, service, file and concept the statement names as a `[[wikilink]]`. Use a name from the block's list when the thing is already there, in exactly that spelling; add a new name only for something the list lacks, never for a synonym. For a new name use the project's own spelling of the thing (the name of the tool, file or repository as it is written), and one name per thing across all statements of the run. Write the brackets as you write the sentence, so it still reads as a sentence.
   - Also name the one or two subject areas the chat belongs to, as entities in the sentence: the broad part of the product or the work, such as `[[onboarding]]`, `[[billing]]`, `[[paid conversion]]` or `[[deployment]]`. A question asked later in loose words ("why did conversions drop after the onboarding change") holds no specific name, and matches only through these. Take them from the block's list when they are there. On the first build, settle the areas after reading all digests, as with the tags: about as many areas as tags, the same words as the tags where one fits, and none that only one chat would carry. Use the same one for every chat on that subject, and no more than two per chat, or they stop telling chats apart. Work them into the sentences where they belong; do not close every statement with the same phrase.
   - End with `Chat from <started, as YYYY-MM-DD>: <wayBack>`.
   - Leave out names of people, customers and accounts, paths that hold a user name, business figures (revenue, conversion rates, user counts), and anything that looks like a key.
   - A `continued` chat: rewrite its `previousStatement` to cover the whole chat and keep its `previousTags` unless the subject changed.
   - Several chats that only repeat one short request, and `trivial` chats (slash commands only): one statement for all of them, with every session in its `sessions`, or list them under `skipped`.

3. **Tag each statement** with one or two themes from the block's tag list. A graph has at most 12 tags, so a tag is a working area ("billing", "onboarding", "infrastructure"), never the title of one chat. On the first build the list is empty: choose it after reading all digests, six to ten tags, so that later chats still have room. Later, add a tag only when no existing one fits and it would suit several chats.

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
   - New chats: one `create_knowledge_graph` call with `graphName` from the block, `statements`, `categories` (each statement's tags), `timestamps` (each chat's `started` value, without the milliseconds, e.g. `2026-11-03T10:00:00Z`) and `wikilinksMode: "wikilinksOnly"`. The same call with the same `graphName` adds to an existing graph. If the tool refuses the size, send two halves.
   - Continued chats: `update_statements` with the graph name, `edits: [{ "match": <previousStatement>, "content": <the new statement> }]` and `confirm: true`; add `categories` to an edit only when the tags changed. The user's request to update the graph is the approval, so there is no dry run first. If it reports an edit as unmatched, add that statement with `create_knowledge_graph` instead and tell the user the old one is still in the graph.
   - The tools ask for further required fields, such as `context`: fill them as their schemas say.
   - **"Graph not found" just after the build:** for a few minutes a graph that was just created is not found by some calls ("select an existing graph", "was not found in your account"). The graph is there: wait a minute and repeat the call, up to three times, before telling the user.

8. **Record it:** run `python3 <plugin root>/hooks/memory.py chats done` from the project folder. Without this the next run describes the same chats again.

9. **Tell the user** the graph's name and link, how many chats it covers, the tags, and what the block said was not covered: chats "without any prompt" (sessions in which nothing was typed but slash commands), chats not read in this run, and transcripts that were already deleted. If the block says more chats remain, offer to run the command again. A chat that is still going, this one included, shows as continued on the next run; that is expected.

## Without transcripts

When the block says there are no transcripts on this machine (a chat app, or a client that keeps none), only this chat can be added: write its statement from the conversation, with the same rules, and upload it with `create_knowledge_graph`. Say that earlier chats cannot be read from here.

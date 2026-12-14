---
tags: [agent]
---
# Your vault agent

An AI assistant works in this vault from an always-on machine. It never deletes, moves or renames anything without your approval, and every run is a separate git commit you can review or undo.

## How to ask it something
Write `@agent` followed by your request on its own line, in any note:

    @agent what are the main risks in this plan?
    @agent /summarize
    @agent /todos

Within a few minutes (it waits until you've stopped typing for a minute), its answer appears in a callout right under your request. That callout is how it knows the request is done: edit the request line to ask again.

**Skills** are shortcuts starting with `/`. Each one is a note in [[Agent/Skills]]; edit them, or add your own by creating a new note there (the note's name is the command). Current skills: `/summarize`, `/todos`, `/format`, `/answer`, `/plan`, `/cleanup`.

## Every morning
The routine in [[Agent/Routines/Daily]] runs every morning (07:00 unless you changed the schedule) on the notes that changed since the day before: cleanup and formatting, summaries, todos, answers to open questions, and a briefing in `Agent/Daily/`. Edit that note to change what it does.

Leave a question for it by starting a line with `Q:` or tagging it `#question`.

## Which model it uses
It picks the smallest model that will do the job well. Skills have a default size (set by `model:` in the skill's properties: `/format` uses small, `/summarize`, `/todos`, `/cleanup` use medium, `/answer` and `/plan` use large). Free-form requests are triaged by a quick call to the small model. The daily routine uses medium, or large when many notes changed. If a run fails it retries once on the next size up, and if the AI service is unavailable (for example you've hit your plan's usage limit) it moves to the next service you set up. To choose the size yourself, write `@agent large: ...` (or `small:` / `medium:`). [[Agent/Activity]] shows which model ran and why.

## How to recognise its work
- **Purple callouts with a robot icon** (`> [!agent]`) are written by the agent, with a timestamp. Nothing else uses this style.
- **Orange callouts with a lightbulb** (`> [!agent-suggestion]`) are suggestions waiting for you in [[Agent/Suggestions]]. Tick **Approve** to have it done; delete the block to dismiss it.
- Notes it edited get an `agent_edited` date in their properties; notes it created get `agent_created` and the `#agent` tag.
- [[Agent/Activity]] lists every run: what it touched, which model, how many tokens.

## Edits vs. suggestions
It edits directly: formatting, small fixes, adding summaries, todos, answers and plans as agent callouts, and its own notes in `Agent/`.
It only suggests: moving, renaming, merging, splitting or trashing notes, rewriting your wording, changing existing properties, creating notes outside `Agent/`.

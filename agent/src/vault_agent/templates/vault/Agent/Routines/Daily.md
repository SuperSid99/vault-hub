---
tags: [agent]
# provider: claude   # optional: use a different provider for this routine
---
# Daily routine

Runs every morning. Edit this note to change what the agent does each day. Work only on the notes listed as changed, plus the open-questions search.

1. **Cleanup and organisation.** Fix formatting directly in changed notes: broken Markdown, inconsistent heading levels, list markers, stray whitespace, malformed tags or links. Anything structural (a note in the wrong folder, duplicates to merge, an empty or abandoned note) goes in as a suggestion, never done directly.
2. **Summaries.** For each changed note that's longer than about 300 words, add a short summary block at the end (kind `summary`), or update the existing agent summary in that note instead of adding a second one.
3. **Todos.** Turn clear action items buried in prose into `- [ ]` todos in an agent `todo` block in the same note. Don't duplicate todos that already exist.
4. **Open questions.** Search the vault for questions the owner left: lines starting with `Q:` or `?`, lines tagged `#question`, and questions under headings like "Questions" or "Open questions". If the vault has what's needed, answer right under the question (kind `answer`); if not, say briefly what's missing. Skip questions that already have an agent answer under them.
5. **Briefing.** Write today's briefing note with these sections:
   - **Summary of changes**: what changed in the vault since the last run, as short bullets with [[links]].
   - **Todos**: open `- [ ]` items across the changed notes, grouped by note, with [[links]].
   - **What's next**: a short, prioritised plan for the owner's next steps, based on the todos and recent notes.
   - **Questions answered**: links to anything answered in step 4.
   - **Suggestions**: one line per suggestion made today (the details are in Agent/Suggestions).
   - **Changes I made**: every note edited, with one line on what changed.

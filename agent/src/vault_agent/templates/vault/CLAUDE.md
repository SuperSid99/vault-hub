# Instructions for AI agents working in this vault

This is an Obsidian vault. It may be open on several devices at once and synced between them.

- **Notes are Markdown** (`.md`). Use Obsidian conventions: `[[wikilinks]]`, `#tags`, `![[embeds]]`.
- **Keep the existing folder structure.** Do not move, rename or reorganise folders or notes unless explicitly asked. Renaming breaks links on other devices.
- **Preserve frontmatter.** Keep the YAML block at the top of a note (between `---` lines) intact: do not drop, reorder or reformat existing keys. Only add or change a key when the task needs it, matching the existing style.
- **Do not edit `.obsidian/`.** It holds app settings, plugins and themes for every device.
- **Never touch** `.git/`, `.stfolder`, `.stignore`, `.stversions/` or `.trash/`.
- **Make small, focused edits.** Change only what the task needs; don't rewrite or reformat whole notes. Other devices may be editing at the same time, and small edits avoid sync conflicts.
- **Don't delete notes** unless explicitly asked.
- If you find files named `*.sync-conflict-*`, report them; don't merge or delete them on your own.
- Filenames must not contain `: * ? " < > | \ /`.

## Agent markings (reserved)
The vault agent marks everything it does; other tools and agents must not imitate these markers.
- `> [!agent]` and `> [!agent-suggestion]` callouts are written only by the vault agent. Don't create, edit or remove them unless asked.
- The `agent_edited` and `agent_created` properties and the `#agent` tag are set only by the vault agent.
- `Agent/` holds the agent's own notes (briefings, suggestions, activity log, skills and routines). The owner edits `Agent/Skills/` and `Agent/Routines/` to change what it does.
- Lines starting with `@agent` are requests for the vault agent; leave them for it.

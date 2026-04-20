# claude-vault-exporter

Export your entire Claude.ai workspace (chats + projects + memories) into an Obsidian vault — and keep it in sync automatically. Optionally migrate Claude.ai **Projects** into Claude Code **Skills** so your project personas follow you into the CLI.

## Why

Claude.ai is great for chatting. It is not great for searching across months of work, linking ideas, or owning your own data. This tool bridges the gap:

- **Phase 1** — One-shot full export from the official ZIP (`Settings → Privacy → Export data`)
- **Phase 2** — Daily incremental sync via the undocumented `claude.ai/api` endpoints using your own sessionKey cookie
- **Phase 3** — Convert Claude.ai Projects (custom instructions) into Claude Code SKILL.md files

Everything lands in your vault as plain Markdown with YAML frontmatter. Dataview-friendly. RAG-friendly. Grep-friendly.

## Feature matrix

|                                  | This tool | agoramachina/claude-exporter | withLinda/claude-project-conversations-exporter | ryanschiang/claude-export |
|----------------------------------|-----------|------------------------------|-------------------------------------------------|---------------------------|
| Official ZIP → Markdown          | ✅         | —                             | —                                                | ✅ (JSON only)             |
| Daily incremental sync            | ✅         | —                             | —                                                | —                          |
| Project custom-instructions       | ✅         | —                             | ✅                                                | —                          |
| Project → Claude Code SKILL.md    | ✅         | —                             | —                                                | —                          |
| Obsidian frontmatter + tags       | ✅         | —                             | —                                                | —                          |
| Artifacts extraction              | ✅         | partial                       | —                                                | —                          |
| Post-sync hook (indexer / RAG)    | ✅         | —                             | —                                                | —                          |

## Install

Requires Python 3.9+.

```bash
git clone https://github.com/pastorsai/claude-vault-exporter.git
cd claude-vault-exporter
pip install httpx
```

Then create `~/.claude-vault-exporter/.env`:

```ini
# Point at your vault (defaults to ~/Obsidian/Vault if unset)
VAULT_PATH=~/Obsidian/MyVault

# Archive sub-folder inside the vault (defaults to "Claude Archive")
CLAUDE_ARCHIVE_SUBPATH=Claude Archive

# Only needed for Phase 2 (daily sync). See "Getting sessionKey" below.
CLAUDE_SESSION_KEY=sk-ant-sid01-...

# Optional: any script you want to run after a successful sync
# (good for triggering your own RAG indexer)
POST_SYNC_HOOK=~/bin/reindex.sh
```

## Phase 1 — Full export from ZIP

1. Go to [claude.ai](https://claude.ai) → **Settings → Privacy → Export data**
2. Click **Export**. You'll get an email with a ZIP when it's ready.
3. Download the ZIP.
4. Run:

```bash
python export_zip.py ~/Downloads/data-export-*.zip
```

Output structure:

```
$VAULT_PATH/Claude Archive/
├── .sync-state.json           # tracks what's already synced
├── _backup/                    # original JSON files, cold storage
├── chats/                      # all conversations, flat by date
│   └── 2026-04-15_sermon-prep_abc123.md
└── projects/                   # project-grouped conversations (if any)
    └── health-training/
        └── 2026-04-15_xxx.md
```

Flags:
- `--dry-run` — show what would be written, don't touch disk

## Phase 2 — Daily incremental sync

After Phase 1, wire up the sessionKey and run this daily.

### Getting sessionKey

1. Open [claude.ai](https://claude.ai) in your browser, logged in.
2. DevTools → **Application → Cookies → https://claude.ai**
3. Copy the `sessionKey` value (long string starting with `sk-ant-sid01-`).
4. Paste into `~/.claude-vault-exporter/.env` as `CLAUDE_SESSION_KEY=...`

Heads up: the sessionKey expires every 2–4 weeks. When sync starts failing, re-copy.

### Run

```bash
python sync_incremental.py              # sync anything new/updated
python sync_incremental.py --dry-run    # show diff, don't write
python sync_incremental.py --full       # re-download everything
```

### Schedule it (macOS launchd)

Create `~/Library/LaunchAgents/com.claude-vault-exporter.daily.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.claude-vault-exporter.daily</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>-lc</string>
        <string>cd /path/to/claude-vault-exporter && python sync_incremental.py</string>
    </array>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key><integer>3</integer>
        <key>Minute</key><integer>30</integer>
    </dict>
    <key>StandardOutPath</key>
    <string>/tmp/claude-vault-exporter.log</string>
    <key>StandardErrorPath</key>
    <string>/tmp/claude-vault-exporter.err</string>
</dict>
</plist>
```

Then `launchctl load ~/Library/LaunchAgents/com.claude-vault-exporter.daily.plist`.

### Schedule it (Linux / cron)

```cron
30 3 * * *  cd /path/to/claude-vault-exporter && /usr/bin/python3 sync_incremental.py >> /tmp/cve.log 2>&1
```

## Phase 3 — Projects → Claude Code Skills

Claude.ai Projects have custom instructions ("Project knowledge"). Claude Code Skills are a near-identical concept — tiny `SKILL.md` files that inject persona + instructions. This script migrates one to the other.

```bash
# After running Phase 1 (so _projects/ exists in your vault):
python projects_to_skills.py --from-vault

# Or directly from the ZIP:
python projects_to_skills.py ~/Downloads/data-export-*.zip
```

Output: `~/.claude/skills/<slug>/SKILL.md` for each project that has custom instructions.

### Non-ASCII project names

Project slugs must be kebab-case ASCII. If your projects are in Chinese / Japanese / etc., provide a mapping file:

```bash
# ~/my-skill-map.json
{
  "我的健康助理": "health-assistant",
  "講道助理": "sermon-assistant"
}
```

```bash
SKILL_NAME_MAP=~/my-skill-map.json python projects_to_skills.py --from-vault
```

Other env vars:
- `SKILLS_DIR` — where to write skills (default `~/.claude/skills`)
- `SKILL_PREFIX` — prefix every skill name (e.g. `SKILL_PREFIX=my-` → `my-sermon-assistant`)

## Limitations

- **Phase 1 ZIP does not preserve chat-project associations.** Anthropic's official export gives you conversations and projects separately but doesn't link them. Phase 2 (undocumented API) does preserve this — so after Phase 1 + one Phase 2 run, your `projects/` folder fills in correctly.
- **sessionKey is account-scoped and expires.** There is no official auth flow. You'll re-copy it every few weeks.
- **Rate limit.** Phase 2 sleeps 1.2s between requests. 500 chats ≈ 10 min on first full pull.
- **Attachment file bytes are not downloaded.** Only metadata (filename, size, mime) is preserved in the markdown. This is a limitation of what the API returns.

## Data ownership & legality

This tool only accesses data from your own account, using your own auth cookie, via endpoints your own browser uses. That's GDPR data-portability territory. It is *not* scraping someone else's content. Don't use it against accounts that aren't yours.

## Contributing

Issues and PRs welcome. The codebase is three self-contained scripts — easy to read, easy to change.

## License

MIT — see [LICENSE](LICENSE).

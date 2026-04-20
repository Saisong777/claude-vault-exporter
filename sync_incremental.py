"""claude-vault-exporter · Phase 2
用 sessionKey（從瀏覽器 DevTools 抓）透過 Claude undocumented API
每日自動抓新對話 → 寫進 vault → 觸發 RAG reindex

取得 sessionKey：
  1. 瀏覽器開 https://claude.ai（登入）
  2. Chrome/Safari devtools → Application → Cookies → https://claude.ai
  3. 複製 sessionKey 的 value（一長串）
  4. 加到 ~/.claude-vault-exporter/.env：
       CLAUDE_SESSION_KEY=sk-ant-sid01-...
       VAULT_PATH=~/Obsidian/Vault
       CLAUDE_ARCHIVE_SUBPATH=Claude Archive     # 可選：預設 "Claude Archive"
       POST_SYNC_HOOK=~/bin/reindex.sh          # 可選：同步完觸發的腳本

注意：
  - sessionKey 2-4 週會過期（要重貼）
  - 只撈你自己帳號的資料（合法，GDPR portability 保障）
  - rate limit：每個 request 之間 sleep 1.2 秒

用法：
  python sync_incremental.py                   # 增量同步
  python sync_incremental.py --full            # 強制全量重下
  python sync_incremental.py --dry-run         # 只看差異不寫
"""
from __future__ import annotations
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

# 載入 .env（optional，允許用 env var override）
_env_file = Path(os.environ.get("CVE_ENV_FILE", str(Path.home() / ".claude-vault-exporter" / ".env"))).expanduser()
if _env_file.exists():
    for line in _env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k.startswith("export "):
            k = k[7:].strip()
        os.environ.setdefault(k, v.strip().strip('"').strip("'"))

DEFAULT_VAULT = Path.home() / "Obsidian" / "Vault"
VAULT = Path(os.environ.get("VAULT_PATH", str(DEFAULT_VAULT))).expanduser()
OUT_SUB = os.environ.get("CLAUDE_ARCHIVE_SUBPATH", "Claude Archive")
OUT = VAULT / OUT_SUB
STATE_FP = OUT / ".sync-state.json"
LOG_FP = Path(os.environ.get("CVE_LOG_FILE", str(Path.home() / ".claude-vault-exporter" / "sync.log"))).expanduser()

CLAUDE_SESSION_KEY = os.environ.get("CLAUDE_SESSION_KEY", "").strip()
CLAUDE_API = "https://claude.ai/api"
REQUEST_DELAY = 1.2  # 禮貌間隔


def _log(msg: str) -> None:
    LOG_FP.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_FP, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.now().isoformat(timespec='seconds')}] {msg}\n")


def _safe_slug(text: str, maxlen: int = 40) -> str:
    s = re.sub(r"[\\/:*?\"<>|#^\[\]\n\r]", "_", text or "")
    s = re.sub(r"\s+", "_", s).strip("_")
    s = re.sub(r"_+", "_", s)
    return s[:maxlen] or "untitled"


def _load_state() -> dict:
    if STATE_FP.exists():
        try:
            return json.loads(STATE_FP.read_text())
        except Exception:
            pass
    return {"synced": {}, "last_run": None, "last_org_id": None}


def _save_state(s: dict) -> None:
    STATE_FP.parent.mkdir(parents=True, exist_ok=True)
    STATE_FP.write_text(json.dumps(s, ensure_ascii=False, indent=2))


class ClaudeClient:
    def __init__(self, session_key: str):
        self.session_key = session_key
        self.client = httpx.Client(
            headers={
                "Cookie": f"sessionKey={session_key}",
                "User-Agent": "Mozilla/5.0 claude-vault-exporter/1.0",
                "Accept": "application/json",
            },
            timeout=60,
        )

    def org_id(self) -> str:
        r = self.client.get(f"{CLAUDE_API}/organizations")
        r.raise_for_status()
        orgs = r.json()
        if not orgs:
            raise RuntimeError("No organizations found — sessionKey 可能過期")
        return orgs[0]["uuid"]

    def list_conversations(self, org: str) -> list[dict]:
        """列所有對話 metadata（不含 messages 內容）。"""
        r = self.client.get(f"{CLAUDE_API}/organizations/{org}/chat_conversations")
        r.raise_for_status()
        return r.json()

    def get_conversation(self, org: str, conv_id: str) -> dict:
        """取單個對話完整內容（含 messages + attachments metadata）。"""
        r = self.client.get(
            f"{CLAUDE_API}/organizations/{org}/chat_conversations/{conv_id}",
            params={"tree": "False", "rendering_mode": "messages"},
        )
        r.raise_for_status()
        return r.json()


def _chat_to_md(chat: dict) -> tuple[str, str, str | None]:
    """轉對話成 markdown。回 (filename, content, project_name)。"""
    uuid = chat.get("uuid", "")
    title = chat.get("name", "").strip() or "untitled"
    created = chat.get("created_at", "")[:19]
    updated = chat.get("updated_at", created)
    model = chat.get("model", "")
    project = chat.get("project") or {}
    project_name = project.get("name", "") if isinstance(project, dict) else ""
    date_prefix = created[:10] if created else "0000-00-00"
    fname = f"{date_prefix}_{_safe_slug(title)}_{uuid[:8]}.md"

    fm_lines = [
        "---",
        f'title: "{title.replace(chr(34), chr(39))}"',
        "type: claude-chat",
        "source: claude.ai",
        f"claude_uuid: {uuid}",
    ]
    if project_name:
        fm_lines.append(f'claude_project: "{project_name.replace(chr(34), chr(39))}"')
    fm_lines += [
        f"model: {model}",
        f"created_at: {created}",
        f"updated_at: {updated}",
        "synced_via: undoc-api",
        "tags:",
        "  - source/claude",
        "  - type/claude-chat",
    ]
    if project_name:
        fm_lines.append(f"  - project/{_safe_slug(project_name, 30)}")
    fm_lines.append("---")

    body = [f"\n# {title}\n"]
    for msg in chat.get("chat_messages", []):
        sender = msg.get("sender", "?")
        text = msg.get("text", "") or ""
        ts = msg.get("created_at", "")[:19]
        role = "👤 **Sai**" if sender == "human" else "🤖 **Claude**"
        body.append(f"\n## {role}  <sub>{ts}</sub>\n\n{text}\n")

    return fname, "\n".join(fm_lines) + "\n".join(body), project_name


def sync(full: bool = False, dry_run: bool = False) -> int:
    if not CLAUDE_SESSION_KEY:
        print("✗ CLAUDE_SESSION_KEY 未設 — 看 docstring 取得方式")
        _log("missing_session_key")
        return 1

    print(f"[{datetime.now().isoformat(timespec='seconds')}] sync 開始")
    state = _load_state()
    if full:
        state["synced"] = {}

    try:
        cli = ClaudeClient(CLAUDE_SESSION_KEY)
        org = state.get("last_org_id") or cli.org_id()
        state["last_org_id"] = org
    except Exception as e:
        print(f"✗ API 連線失敗：{e}")
        _log(f"api_error: {e}")
        return 2

    # 1. 列所有對話 metadata
    try:
        metas = cli.list_conversations(org)
    except Exception as e:
        print(f"✗ list_conversations 失敗：{e}")
        _log(f"list_failed: {e}")
        return 3

    print(f"  遠端總對話數：{len(metas)}")

    # 2. Diff
    to_fetch = []
    for m in metas:
        uuid = m["uuid"]
        updated = m.get("updated_at", "")
        if state["synced"].get(uuid) != updated:
            to_fetch.append(m)

    print(f"  需同步：{len(to_fetch)}")

    if dry_run:
        print("  (dry-run，不實際抓)")
        for m in to_fetch[:10]:
            print(f"    · [{m.get('updated_at','')[:10]}] {m.get('name','')[:50]}")
        return 0

    if not to_fetch:
        print("  ✓ 全部已同步")
        state["last_run"] = datetime.now().isoformat(timespec="seconds")
        _save_state(state)
        return 0

    # 3. Fetch 每個新/變動對話
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "chats").mkdir(exist_ok=True)
    ok = fail = 0
    for i, m in enumerate(to_fetch, 1):
        uuid = m["uuid"]
        try:
            full_chat = cli.get_conversation(org, uuid)
        except Exception as e:
            fail += 1
            _log(f"fetch_failed {uuid}: {e}")
            continue

        fname, content, project_name = _chat_to_md(full_chat)
        if project_name:
            tdir = OUT / "projects" / _safe_slug(project_name)
            tdir.mkdir(parents=True, exist_ok=True)
        else:
            tdir = OUT / "chats"
        (tdir / fname).write_text(content, encoding="utf-8")
        state["synced"][uuid] = m.get("updated_at", "")
        ok += 1

        if i % 10 == 0 or i == len(to_fetch):
            print(f"  [{i}/{len(to_fetch)}] ok={ok} fail={fail}")
        time.sleep(REQUEST_DELAY)

    state["last_run"] = datetime.now().isoformat(timespec="seconds")
    _save_state(state)
    _log(f"sync_done ok={ok} fail={fail}")

    # 4. Optional post-sync hook（給有接 RAG / indexer 的人用）
    #    設 POST_SYNC_HOOK=/path/to/script.sh 就會在同步完成後執行
    post_hook = os.environ.get("POST_SYNC_HOOK", "").strip()
    if ok > 0 and post_hook:
        hook_path = Path(post_hook).expanduser()
        if hook_path.exists():
            import subprocess
            subprocess.Popen([str(hook_path)], start_new_session=True)
            print(f"  ✓ post-sync hook triggered: {hook_path.name}")

    print(f"\n完成：ok={ok}  fail={fail}  total_synced={len(state['synced'])}")
    return 0 if fail == 0 else 2


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    return sync(full=args.full, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())

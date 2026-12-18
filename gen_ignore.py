"""把 .ignore 同步到 .gitignore 与 Claude Code 的 permissions.deny。

运行：python gen_ignore.py
生成：.gitignore、.claude/settings.json
不生成 .claudeignore / .codexignore（Claude 官方已改用 .gitignore + deny；
Codex 官方无 .codexignore，用 AGENTS.md 约束）。
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / ".ignore"
GITIGNORE = ROOT / ".gitignore"
CLAUDE_SETTINGS = ROOT / ".claude" / "settings.json"

HEADER = (
    "# 由 gen_ignore.py 从 .ignore 自动生成，请勿手工编辑。\n"
    "# 真相源：.ignore。修改后运行 python gen_ignore.py。\n\n"
)


def read_rules(path: Path) -> list[str]:
    rules: list[str] = []
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            rules.append(stripped)
    return rules


def to_deny(rule: str) -> str | None:
    """只对「目录」和「大二进制/密钥」硬拦截；小文件靠 .gitignore 过滤搜索。"""
    rule = rule.strip()
    if rule.startswith("!"):
        return f"Read(!{rule[1:]})"
    if rule.endswith("/"):
        return f"Read({rule}**)"
    if rule.startswith("/"):
        return f"Read(.{rule})"
    if rule.startswith(("*.exe", "*.msi", "*.dll", "*.so", "*.pyd", "*.whl",
                        "*.db", "*.sqlite", "*.zip", "*.tar", "*.gz", "*.7z", "*.rar")):
        return f"Read({rule})"
    if rule in (".env", ".env.*", "state.key", "*.key", "*.pem", "secrets.json"):
        return f"Read({rule})"
    if rule.endswith(".min.js"):
        return f"Read({rule})"
    return None


def main() -> None:
    if not SOURCE.exists():
        raise SystemExit(f"缺少真相源：{SOURCE}")
    rules = read_rules(SOURCE)
    GITIGNORE.write_text(HEADER + "\n".join(rules) + "\n", encoding="utf-8")
    deny = [item for r in rules if (item := to_deny(r))]
    cfg = {"$schema": "https://json.schemastore.org/claude-code-settings.json",
           "permissions": {"deny": deny}}
    CLAUDE_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    CLAUDE_SETTINGS.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"synced {len(rules)} rules -> .gitignore, .claude/settings.json")


if __name__ == "__main__":
    main()

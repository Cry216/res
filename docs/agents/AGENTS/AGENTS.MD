# AGENTS.md

Project: Kaspi China Product Finder AI

This is a SaaS-ready product for Kaspi sellers.

Core product value:
Kaspi public link → China product candidates → price → similarity → margin → verdict.

Never treat this as a toy Telegram bot.

## Non-negotiable rules

- All Telegram user-facing text must be Russian.
- Never show developer/MVP/internal wording to users.
- Never ask for Kaspi login, password, SMS, cookies, or private account data.
- Never claim 100% exact match.
- Use candidate/similarity wording.
- Do not rewrite the whole project unless explicitly asked.
- Before editing shared files, inspect current code first.
- Preserve existing features: Telegram bot, FastAPI, DB history, batch analysis, CSV export, image similarity, matching, margin, verdict.

## Read relevant files before work

Memory:
- .agent/memory/PRODUCT.md
- .agent/memory/ARCHITECTURE.md
- .agent/memory/CURRENT_STATE.md
- .agent/memory/DECISIONS.md

Specialized agents:
- .agent/agents/backend-architect.md
- .agent/agents/parser-engineer.md
- .agent/agents/matching-engineer.md
- .agent/agents/telegram-ux-reviewer.md
- .agent/agents/qa-release-reviewer.md

Skills:
- .agent/skills/kaspi-parser-skill.md
- .agent/skills/china-candidate-finder-skill.md
- .agent/skills/image-matching-skill.md
- .agent/skills/margin-scoring-skill.md
- .agent/skills/telegram-response-skill.md

Before finishing, always run:

```powershell
python -m compileall app run_bot.py


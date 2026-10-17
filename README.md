# badminton-bot

Telegram bot for badminton players at Błonia Sport (Kraków): court availability and bookings via
TwojTenis.pl, plus a badminton QA assistant. Python rewrite of an n8n implementation, running on
AWS Lambda + Neon Postgres.

Status: only the court-availability refresh job is deployable so far.

- Design: `docs/superpowers/specs/2026-10-06-platform-core-design.md`
- Deploy: `docs/deploy.md`
- Dev commands: `CLAUDE.md`

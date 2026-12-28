# Ronove Repository Instructions

If the user opens this repository and asks to configure, personalize, or set up Ronove (for example: "let's configure this", "set up ronove", "vamos a configurar esto", "configure my voice"), immediately read and follow `skills/ronove-setup/SKILL.md`.

## Developing Ronove

- Core engine lives in `core/` (pure Python 3.10+ stdlib, zero third-party runtime dependencies).
- CLI entry points live in `bin/` (`ronove`, `heavy-run`, `lane-run`, `wt-run`).
- Skills live in `skills/{ronove-setup,ronove-orchestrate,ronove-review,ronove-remote}`.
- Run the full offline test suite before committing:
  ```bash
  python3 -m unittest discover -s tests -p "test_*.py" -v
  ```
- Never commit personal data, credentials, private URLs, or machine-specific paths into the public templates. `tests/test_hygiene_and_public.py` enforces clean templates.

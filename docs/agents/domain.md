# Domain Docs

How the engineering skills should consume this repo's domain documentation when exploring the codebase.

This repo is **single-context**: the runtime (`continuo_python_runtime`), the engine contract (`contract/`) and the engine adapters (`adapters/*`) share one domain vocabulary, so there is one glossary and one ADR folder at the repo root.

## Before exploring, read these

- **`GLOSSARY.md`** at the repo root. It holds only the runtime's own words; words continuo defines (node, project, release, release check, seed, …) come from [continuo's glossary](https://github.com/carolsimone/continuo/blob/main/GLOSSARY.md), and this repo uses them exactly as defined there.
- **`docs/adr/`**: read ADRs that touch the area you're about to work in.
- **`docs/boundary-contract.md`** and **`docs/superpowers/`**: existing design docs and specs; read the ones that touch your area alongside the ADRs.

If any of these files don't exist, **proceed silently**. Don't flag their absence; don't suggest creating them upfront. The `/matt-domain-modeling` skill (reached via `/matt-grill-with-docs` and `/matt-improve-codebase-architecture`) creates them lazily when terms or decisions actually get resolved.

## File structure

```
/
├── GLOSSARY.md
├── docs/adr/
│   ├── 0001-<decision>.md
│   └── 0002-<decision>.md
├── continuo_python_runtime/
├── contract/
└── adapters/
```

## Use the glossary's vocabulary

When your output names a domain concept (in an issue title, a refactor proposal, a hypothesis, a test name), use the term as defined in `GLOSSARY.md`. Don't drift to synonyms the glossary explicitly avoids.

If the concept you need isn't in the glossary yet, that's a signal: either you're inventing language the project doesn't use (reconsider) or there's a real gap (note it for `/matt-domain-modeling`).

## Flag ADR conflicts

If your output contradicts an existing ADR, surface it explicitly rather than silently overriding:

> _Contradicts ADR-0007 (event-sourced orders), but worth reopening because…_

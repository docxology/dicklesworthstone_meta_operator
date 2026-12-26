# Getting started

The Dicklesworthstone Meta-Operator inventories a public GitHub repository corpus, verifies local clones against their upstream default branches, and generates a dashboard and catalog. The tracked outputs capture historical runs and support the research manuscript.

## Run the local checks

```bash
python -m pytest -q
```

Inspect [../verification.md](../verification.md) for what each check proves and
[../repository-standard.md](../repository-standard.md) for the repository
contract.

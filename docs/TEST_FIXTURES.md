# Synthetic scan data

The self-scan workflow scans the repository filesystem, including these intentional test inputs.

- `tests/fixtures/` contains synthetic detector samples in plaintext, Python, JSON, dotenv and PEM formats.
- `tests/examples/` contains a sample environment file, database and Compose configuration, a partial SSH key, a deployment script, JavaScript and Terraform examples.

Keep synthetic data separate from runnable scanner code. Never deploy the examples or add live credentials. GitHub secret scanning ignores only the detector samples and the example environment file. The TruffleHog self-scan still reads these files.

Run `python -m pytest tests` from the repository root to check processing logic. Use the [self-scan workflow](../.github/workflows/self-scan.yml) to check detection with TruffleHog itself.

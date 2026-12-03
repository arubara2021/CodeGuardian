"""Module entrypoint: `python -m codeguardian` launches the headless daemon."""

from codeguardian.cli.main import main

if __name__ == "__main__":
    raise SystemExit(main())

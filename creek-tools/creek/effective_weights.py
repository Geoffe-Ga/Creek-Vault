"""Print the weight maps a vault really runs with (#1949).

A ``creek_config.yaml`` may set one entry of a weight map and keep the rest of
the defaults, so the file alone no longer shows the numbers in force. This
prints them after the merge, as YAML an operator can compare or paste back:

``python -m creek.effective_weights --vault <path>``

It reads configuration only: no fragment, no fingerprint and no key.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from creek.config import CONFIG_LOAD_FAILURES, load_vault_config

if TYPE_CHECKING:
    from creek.config import CreekConfig


def effective_weights(config: CreekConfig) -> dict[str, dict[str, object]]:
    """Return every weight map in *config*, defaults and overrides merged.

    Args:
        config: A loaded configuration.

    Returns:
        Config section to its weight maps, keyed as ``creek_config.yaml`` is.
    """
    sections = {
        "ai_style": config.ai_style,
        "voice_audience_weighting": config.voice_audience_weighting,
    }
    return {
        name: {
            key: value
            for key, value in block.model_dump(mode="json").items()
            if isinstance(value, dict)
        }
        for name, block in sections.items()
    }


def main(argv: list[str] | None = None) -> int:
    """Print the effective weight maps for one vault's configuration.

    Args:
        argv: Arguments after the program name; ``None`` reads ``sys.argv``.

    Returns:
        ``0``. A config that cannot load exits ``2``, naming what is wrong.
    """
    parser = argparse.ArgumentParser(prog="python -m creek.effective_weights")
    parser.add_argument("--vault", type=Path, help="vault whose config to read")
    parser.add_argument("--config", type=Path, help="config file to read instead")
    args = parser.parse_args(argv)
    try:
        config = load_vault_config(
            args.vault, explicit=args.config, warn_on_missing=True
        )
    except CONFIG_LOAD_FAILURES as exc:
        parser.exit(2, f"the configuration did not load: {exc}\n")
    yaml.safe_dump(effective_weights(config), sys.stdout, sort_keys=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

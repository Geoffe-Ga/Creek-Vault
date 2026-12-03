"""One fleet-wide Fly Machine size for the worker and the router (#2196).

The worker creates each vault Machine and volume at the size its ``--fly-*``
flags name, and the router routes to a Machine only when its guest, root
filesystem and volume match its own policy exactly. Both processes register
the flags and read them back through this module, so a fleet deployed at a
non-default size cannot provision Machines that its router then refuses.
"""

from __future__ import annotations

import argparse
from typing import TypedDict

from creek_mcp.provisioning.fly import (
    DEFAULT_CPU_KIND,
    DEFAULT_CPUS,
    DEFAULT_MEMORY_MB,
    DEFAULT_ROOTFS_GB,
    DEFAULT_VOLUME_GB,
)


class FlyMachineSize(TypedDict):
    """The ``FlyProviderPolicy`` fields that size a vault Machine."""

    cpu_kind: str
    cpus: int
    memory_mb: int
    rootfs_size_gb: int
    volume_size_gb: int


def add_fly_machine_size_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the Machine-size flags, defaulting to the policy's defaults.

    Args:
        parser: The worker, router or pilot parser.
    """
    parser.add_argument("--fly-cpu-kind", default=DEFAULT_CPU_KIND)
    parser.add_argument("--fly-cpus", type=_positive_int, default=DEFAULT_CPUS)
    parser.add_argument(
        "--fly-memory-mb", type=_positive_int, default=DEFAULT_MEMORY_MB
    )
    parser.add_argument(
        "--fly-rootfs-size-gb", type=_positive_int, default=DEFAULT_ROOTFS_GB
    )
    parser.add_argument(
        "--fly-volume-size-gb", type=_positive_int, default=DEFAULT_VOLUME_GB
    )


def fly_machine_size(args: argparse.Namespace) -> FlyMachineSize:
    """Return the Machine size the parsed flags name.

    Args:
        args: Arguments parsed by a parser given
            :func:`add_fly_machine_size_arguments`.

    Returns:
        The size, as ``FlyProviderPolicy`` keyword arguments.
    """
    return FlyMachineSize(
        cpu_kind=args.fly_cpu_kind,
        cpus=args.fly_cpus,
        memory_mb=args.fly_memory_mb,
        rootfs_size_gb=args.fly_rootfs_size_gb,
        volume_size_gb=args.fly_volume_size_gb,
    )


def _positive_int(value: str) -> int:
    """Parse a size flag that must be greater than zero.

    Args:
        value: The flag's text.

    Returns:
        The integer.

    Raises:
        argparse.ArgumentTypeError: When it is zero or negative.
    """
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed

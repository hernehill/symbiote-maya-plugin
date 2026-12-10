"""Which ``symbiote`` CLI versions can run a microagent for this panel."""

from __future__ import annotations

import re
from dataclasses import dataclass

from symbiote_dcc.adapter import TrustBase

# `symbiote version` prints a `features:` line, and the panel needs every one of these:
# the tool server asks for a token (#2165), and the server needs each tool's tier label
# (dcc-pr3). Features, not a version number: a CLI built from main reports the last
# release's number, and every CLI too old for the panel lacks one of them. busy-refusal:
# a CLI that queues a second command lets a dialog answer a call the server gave up on, so
# the panel needs one that refuses it instead.
REQUIRED_FEATURES = ("tool-server-token", "tool-tiers", "busy-refusal")
# Required only of a DCC whose trust base is the RHEL store (Maya on Linux, 5f-2b): the panel
# runs the microagent with --trust-rhel-store, so the CLI trusts the panel's anchors.
RHEL_STORE_FEATURES = ("rhel-ca-store",)
# The first CLI release that lists rhel-ca-store. A placeholder until release-please cuts 5f-2b's
# CLI release; the follow-up before the plugin's release fills it in from symbiote-cli/CHANGELOG.md
# (review N4-1). No plugin with a "rhel-store" DCC ships while it is a placeholder.
RELEASE_DATE = "RELEASE-DATE-PENDING"
# Optional (#2187): a CLI that lists it exits when the DCC does, given --exit-with-parent.
PARENT_WATCH_FEATURE = "exit-with-parent"
_VERSION_PATTERN = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def parse_version(output: str) -> tuple[int, int, int] | None:
    match = _VERSION_PATTERN.search(output)
    if match is None:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def label(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


def features(output: str) -> frozenset[str]:
    """The words on the ``features:`` line of ``symbiote version``; empty when there is none."""
    for line in output.splitlines():
        name, separator, listed = line.partition(":")
        if separator and name.strip() == "features":
            return frozenset(listed.replace(",", " ").split())
    return frozenset()


def missing_features(output: str, trust_base: TrustBase) -> list[str]:
    """The features this DCC needs that the ``features:`` line of ``symbiote version`` does not list."""
    listed = features(output)
    required = REQUIRED_FEATURES + (RHEL_STORE_FEATURES if trust_base == "rhel-store" else ())
    return [feature for feature in required if feature not in listed]


def update_sentence(missing: list[str]) -> str:
    """What to do about ``missing``: a missing rhel-ca-store names the release that added it."""
    if any(feature in RHEL_STORE_FEATURES for feature in missing):
        return f"update the symbiote CLI to a release from {RELEASE_DATE} or later"
    return "upgrade the symbiote CLI"


@dataclass(frozen=True)
class CliCheck:
    """What one run of ``symbiote version`` says: why the CLI is unusable, and what it can do."""

    problem: str | None
    features: frozenset[str]

    def has(self, feature: str) -> bool:
        return feature in self.features

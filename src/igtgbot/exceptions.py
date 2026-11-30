#!/usr/bin/env python3
class InvalidMessageEntity(Exception):
    """Exception raised when one attempts to add an invalid entity to FormattedText"""


class MediaUnavailable(Exception):
    """Instagram did not supply a usable media URL after refreshing metadata."""

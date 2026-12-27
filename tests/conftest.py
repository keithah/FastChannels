"""Shared fixtures. Run with: python -m pytest tests"""
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def make_channel(source='roku', channel_id='abc', *, bridge_method='', number=None,
                 name='Channel', id=1, **extra):
    """A stand-in for a Channel row, for code that only reads attributes."""
    return SimpleNamespace(
        id=id, name=name, number=number, source_channel_id=channel_id,
        source=SimpleNamespace(name=source, bridge_method=bridge_method, display_name=source),
        **extra,
    )


@pytest.fixture
def channel():
    return make_channel
